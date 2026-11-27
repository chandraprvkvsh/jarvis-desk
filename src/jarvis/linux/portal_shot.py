"""Whole-screen screenshot through the desktop portal (org.freedesktop.portal.Screenshot), for GNOME and KDE on Wayland.

Run as a program by the system Python, because PyGObject is a system package: `python3 portal_shot.py OUT.png`. It
asks the portal for a non-interactive screenshot, waits for the answer, copies the file to OUT.png and removes the
portal's own copy. The desktop may ask the user once to allow screenshots; a refusal or a timeout exits 1 and
writes nothing. Nothing is sent anywhere and no other file is touched."""

import os
import shutil
import sys
import urllib.parse

TIMEOUT_SECONDS = 30


def main(out: str) -> int:
    import gi

    gi.require_version("Gio", "2.0")
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    loop = GLib.MainLoop()
    answer: dict = {}
    token = f"jarvis{os.getpid()}"
    sender = bus.get_unique_name()[1:].replace(".", "_")
    handle = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

    def on_response(_c, _s, _p, _i, _sig, params):
        code, results = params.unpack()
        answer["code"], answer["uri"] = code, results.get("uri")
        loop.quit()

    bus.signal_subscribe("org.freedesktop.portal.Desktop", "org.freedesktop.portal.Request", "Response", handle, None,
                         Gio.DBusSignalFlags.NONE, on_response)
    options = {"handle_token": GLib.Variant("s", token), "interactive": GLib.Variant("b", False)}
    bus.call_sync("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop",
                  "org.freedesktop.portal.Screenshot", "Screenshot", GLib.Variant("(sa{sv})", ("", options)), None,
                  Gio.DBusCallFlags.NONE, 10000, None)
    GLib.timeout_add_seconds(TIMEOUT_SECONDS, loop.quit)
    loop.run()
    uri = answer.get("uri")
    if answer.get("code") != 0 or not uri or not uri.startswith("file://"):
        print("the desktop portal refused or did not answer the screenshot request", file=sys.stderr)
        return 1
    source = urllib.parse.unquote(uri[len("file://"):])
    shutil.copyfile(source, out)
    try:
        os.unlink(source)
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]) if len(sys.argv) == 2 else 2)
