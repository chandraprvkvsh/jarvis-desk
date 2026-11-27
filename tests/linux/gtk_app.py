"""A tiny GTK3 program for the AT-SPI end-to-end tests. Every button press and every text change is appended to the
state file given as argv[1], so the test can see what really happened. Run only inside the e2e container."""

import sys

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

STATE = sys.argv[1]


def log(line: str) -> None:
    with open(STATE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def main() -> None:
    GLib.set_prgname("jarvis-test-app")
    GLib.set_application_name("jarvis-test-app")
    win = Gtk.Window(title="Jarvis test window")
    win.set_default_size(420, 260)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    win.add(box)
    for label in ("Open", "Delete account"):
        b = Gtk.Button(label=label)
        b.connect("clicked", lambda _b, name=label: log(f"clicked:{name}"))
        box.add(b)
    entry = Gtk.Entry()
    entry.set_placeholder_text("Name")
    entry.connect("changed", lambda e: log(f"text:{e.get_text()}"))
    box.add(entry)
    pw = Gtk.Entry()
    pw.set_visibility(False)
    pw.set_placeholder_text("Secret")
    pw.connect("changed", lambda e: log("password-changed"))
    if "nopw" not in sys.argv:  # a window without a password field: plain clicks need no code
        box.add(pw)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    # keyboard focus starts in the plain entry; the test moves it with focus_widget commands through a file
    entry.grab_focus()

    def poll() -> bool:
        try:
            cmd = open(STATE + ".cmd", encoding="utf-8").read().strip()
        except OSError:
            return True
        import os

        os.unlink(STATE + ".cmd")
        {"focus-password": pw.grab_focus, "focus-name": entry.grab_focus}.get(cmd, lambda: None)()
        return True

    GLib.timeout_add(100, poll)
    log("ready")
    Gtk.main()


main()
