"""Which desktop Jarvis is running on, which backends that means, and what works there.

One place decides. Everything else (tools, typing, windows, desktops, screen control, doctor) asks this module, so the
macOS paths stay exactly as they were and the Linux paths are chosen in one spot.

Kinds: "macos", "x11" (Linux with an X server), "wayland" (Linux, Wayland session; XWayland clients are reachable
through X tools, native Wayland windows are not), "other" (Windows, BSD, a headless Linux with neither display).

Override (tests, containers): JARVIS_PLATFORM=macos|x11|wayland|other.

Honesty rule for the whole port: a backend that cannot do something on this session says so (`Capability.status`
"unavailable" or "degraded" plus a one-line reason and an install hint), and the tool answers "not available on this
session". Nothing here clicks or types on a guess.

Public API (stable, used by other modules and by the Linux voice backend):
    current() -> Session            is_macos() / is_linux() / is_wayland() / is_x11()
    label() / where()               "macOS" / "this Mac", "Linux (X11)" / "this computer"
    capabilities() -> list[Capability]; doctor_lines() -> list[str]
    make_* factories                typer, window backend, desktop controller, screen backend, launcher, capture
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

KINDS = ("macos", "x11", "wayland", "other")
OVERRIDE_ENV = "JARVIS_PLATFORM"


@dataclass(frozen=True)
class Session:
    kind: str  # one of KINDS
    display: str = ""  # $DISPLAY (an X server, or XWayland on a Wayland session)
    wayland_display: str = ""  # $WAYLAND_DISPLAY
    session_type: str = ""  # $XDG_SESSION_TYPE as given (lower case)
    desktop: str = ""  # $XDG_CURRENT_DESKTOP (lower case), e.g. "ubuntu:gnome"; decides the Wayland capture tool

    @property
    def is_macos(self) -> bool:
        return self.kind == "macos"

    @property
    def is_linux(self) -> bool:
        return self.kind in ("x11", "wayland")

    @property
    def is_wayland(self) -> bool:
        return self.kind == "wayland"

    @property
    def is_x11(self) -> bool:
        return self.kind == "x11"

    @property
    def has_xwayland(self) -> bool:
        """A Wayland session that also offers an X display (X tools reach its X clients only)."""
        return self.kind == "wayland" and bool(self.display)


def detect(env: Mapping[str, str] | None = None, sys_platform: str | None = None) -> Session:
    """Pure: environment + sys.platform -> Session. No process is started, no file is read."""
    e = os.environ if env is None else env
    plat = sys.platform if sys_platform is None else sys_platform
    display = (e.get("DISPLAY") or "").strip()
    wayland = (e.get("WAYLAND_DISPLAY") or "").strip()
    stype = (e.get("XDG_SESSION_TYPE") or "").strip().lower()
    forced = (e.get(OVERRIDE_ENV) or "").strip().lower()
    if forced in KINDS:
        kind = forced
    elif plat == "darwin":
        kind = "macos"
    elif plat.startswith("linux"):
        # WAYLAND_DISPLAY and the session type decide; DISPLAY alone on a Wayland session means XWayland.
        if stype == "wayland" or (wayland and stype != "x11"):
            kind = "wayland"
        elif stype == "x11" or display:
            kind = "x11"
        elif wayland:
            kind = "wayland"
        else:
            kind = "other"
    else:
        kind = "other"
    desktop = (e.get("XDG_CURRENT_DESKTOP") or "").strip().lower()
    return Session(kind, display, wayland, stype, desktop)


def current() -> Session:
    """The session of this process, read fresh from the environment (cheap, and tests change the environment)."""
    return detect()


def is_macos() -> bool:
    return current().is_macos


def is_linux() -> bool:
    return current().is_linux


def is_wayland() -> bool:
    return current().is_wayland


def is_x11() -> bool:
    return current().is_x11


def label(s: Session | None = None) -> str:
    s = s or current()
    return {"macos": "macOS", "x11": "Linux (X11)", "wayland": "Linux (Wayland)", "other": "this system"}[s.kind]


def where(s: Session | None = None) -> str:
    """For user-facing sentences: 'I cannot read the desktops on this Mac' / '... on this computer'."""
    return "this Mac" if (s or current()).is_macos else "this computer"


def pick(mac: str, other: str, s: Session | None = None) -> str:
    """Wording that differs by platform: `mac` on macOS (the exact original text), `other` everywhere else."""
    return mac if (s or current()).is_macos else other


def x_blocker(s: Session, missing: list[str], reachable: bool) -> tuple[str, str, str]:
    """Why wmctrl/xdotool cannot serve windows and desktops, as (code, why, hint). One cause is named, in this order:
    the tools are not installed ("tools"); there is no X display at all ("display", or "wayland" on a Wayland session
    without XWayland, where native Wayland windows are out of reach of these tools anyway); the display is set but does
    not answer ("unreachable"). `missing` lists the absent tools among wmctrl and xdotool."""
    native = ("; native Wayland windows are invisible to these tools even when they are installed"
              if s.is_wayland else "")
    if "wmctrl" in missing:
        return ("tools", " and ".join(missing) + " not installed" + native, "sudo apt install wmctrl xdotool")
    if not s.display:
        if s.is_wayland:
            return ("wayland", "this Wayland session has no X display (XWayland): native Wayland windows cannot be "
                    "listed by wmctrl and xdotool", "use an X11 session, or enable XWayland")
        return ("display", "DISPLAY is not set, so there is no X display for wmctrl and xdotool",
                "run inside a graphical session with DISPLAY set")
    if not reachable:
        return ("unreachable", f"the X display {s.display} did not answer wmctrl or xdotool" + native,
                "check that DISPLAY (and XAUTHORITY) belong to the session you are logged in to")
    return ("ok", "", "")


def access_help(s: Session | None = None) -> str:
    """What to do when input control is not allowed. macOS keeps its exact original text (typers.ACCESSIBILITY_HELP)."""
    s = s or current()
    if s.is_macos:
        from .typers import ACCESSIBILITY_HELP

        return ACCESSIBILITY_HELP
    if s.is_wayland:
        return ("Typing and key presses on Wayland need ydotool: sudo apt install ydotool, start ydotoold, and let "
                "your user write to /dev/uinput (see `jarvis doctor`).")
    if s.is_x11:
        return "Typing and key presses on X11 need xdotool and a running X session: sudo apt install xdotool."
    return "Desktop control is not available on this system (see `jarvis doctor`)."


def access_spoken(s: Session | None = None) -> str:
    return "I need Accessibility access to do that." if (s or current()).is_macos else "Input control is not set up."


# --- terminals, chat apps and lock screens by Linux app id ---------------------------------------------------------
# An app id on Linux is the lower-cased window class (X11 WM_CLASS class part, or the Wayland app id / AT-SPI app name).
# These are merged into the macOS sets in typers.py, so the Return and dictation rules apply identically.
LINUX_TERMINALS = frozenset({
    "xterm", "uxterm", "gnome-terminal", "gnome-terminal-server", "org.gnome.terminal", "org.gnome.console", "kgx",
    "konsole", "org.kde.konsole", "xfce4-terminal", "tilix", "com.gexperts.tilix", "terminator", "alacritty",
    "kitty", "wezterm", "org.wezfurlong.wezterm", "foot", "footclient", "st", "st-256color", "urxvt", "rxvt",
    "lxterminal", "mate-terminal", "qterminal", "terminology", "ghostty", "com.mitchellh.ghostty", "ptyxis",
    "org.gnome.ptyxis", "blackbox", "cool-retro-term", "guake", "yakuake", "sakura", "hyper", "tabby",
})  # fmt: skip
LINUX_CHAT_APPS = frozenset({
    "slack", "discord", "telegram-desktop", "org.telegram.desktop", "signal", "signal-desktop", "element",
    "teams", "teams-for-linux", "whatsapp", "zulip", "thunderbird", "evolution", "claude", "geary",
})  # fmt: skip
LINUX_NEVER_TYPE = frozenset({
    "gnome-screensaver", "gnome-shell", "xscreensaver", "i3lock", "swaylock", "light-locker", "slock", "gdm",
    "gdm-password", "lightdm", "sddm", "xfce4-screensaver", "cinnamon-screensaver", "kscreenlocker_greet",
    "polkit-gnome-authentication-agent-1", "polkit-kde-authentication-agent-1", "pinentry", "pinentry-gtk-2",
    "pinentry-gnome3", "gcr-prompter", "zenity-password",
})  # fmt: skip
LINUX_SAFE_RETURN_APPS = frozenset({
    "gedit", "org.gnome.gedit", "org.gnome.texteditor", "gnome-text-editor", "kate", "org.kde.kate", "mousepad",
    "pluma", "xed", "libreoffice-writer", "soffice", "obsidian", "sublime_text", "subl",
})  # fmt: skip
# Apps where a stray click or key can expose secrets: merged into screen/policy.py's deny lists.
LINUX_DENY_APPS = frozenset({
    "gnome-control-center", "org.gnome.settings", "gnome-system-monitor", "gnome-disks", "seahorse",
    "org.gnome.seahorse.application", "keepassxc", "org.keepassxc.keepassxc", "bitwarden", "1password",
    "enpass", "gnome-keyring", "gufw", "synaptic", "software-properties-gtk", "update-manager", "gparted",
    "kwalletmanager", "systemsettings", "org.kde.systemsettings", "xfce4-settings-manager", "nm-connection-editor",
})  # fmt: skip


# --- capability report ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Capability:
    feature: str
    status: str  # "ok" | "degraded" | "unavailable" | "n/a"
    detail: str = ""
    hint: str = ""  # actionable: an apt package or a setting


def _tool(which: Callable[[str], str | None], name: str) -> bool:
    return which(name) is not None


def capabilities(session: Session | None = None, which: Callable[[str], str | None] = shutil.which,
                 probes: Any = None) -> list[Capability]:
    """What works on this session. Read-only; starts no GUI program and sends no key. `probes` (tests) may provide
    `atspi() -> (bool, str)`, `ydotool_ready() -> (bool, str)` and `x_reachable() -> bool`."""
    s = session or current()
    if s.is_macos:
        return [Capability("session", "ok", "macOS (Accessibility, AppleScript, Quartz)")]
    if not s.is_linux:
        return [Capability("session", "unavailable", f"{sys.platform}: desktop control supports macOS and Linux",
                           "run on macOS or Ubuntu; routing and --dry-run still work")]
    from .linux import probes as default_probes

    p = probes or default_probes
    caps: list[Capability] = []
    kind = "Wayland" if s.is_wayland else "X11"
    extra = " with XWayland (X apps only are reachable)" if s.has_xwayland else ""
    caps.append(Capability("session", "ok", f"Linux, {kind} session{extra}"))
    x_ok = bool(s.display) and p.x_reachable()
    # opening things
    if _tool(which, "gio") or _tool(which, "gtk-launch"):
        caps.append(Capability("open apps", "ok", "gio launch / gtk-launch on installed .desktop entries"))
    else:
        caps.append(Capability("open apps", "unavailable", "neither gio nor gtk-launch found",
                               "sudo apt install libglib2.0-bin"))
    if _tool(which, "xdg-open"):
        caps.append(Capability("open urls and folders", "ok", "xdg-open"))
    else:
        caps.append(Capability("open urls and folders", "unavailable", "xdg-open not found",
                               "sudo apt install xdg-utils"))
    # windows and desktops
    if x_ok and _tool(which, "wmctrl"):
        det = "wmctrl + xdotool"
        if s.is_wayland:
            caps.append(Capability("windows", "degraded", det + ": only XWayland windows are listed; native Wayland "
                                   "windows are invisible to X tools", "run apps with GDK_BACKEND=x11 / "
                                   "QT_QPA_PLATFORM=xcb, or use an X11 session"))
        elif not _tool(which, "xdotool"):
            caps.append(Capability("windows", "degraded", "wmctrl only: the active window cannot be read",
                                   "sudo apt install xdotool"))
        else:
            caps.append(Capability("windows", "ok", det))
        caps.append(Capability("desktops", "degraded" if s.is_wayland else "ok",
                               "wmctrl (EWMH virtual desktops of the window manager)"
                               + ("; XWayland windows only" if s.is_wayland else "")))
    else:
        missing = [t for t in ("wmctrl", "xdotool") if not _tool(which, t)]
        code, why, hint = x_blocker(s, missing, bool(s.display) and "wmctrl" not in missing and p.x_reachable())
        caps.append(Capability("windows", "unavailable", why, hint))
        caps.append(Capability("desktops", "unavailable", why,
                               "sudo apt install wmctrl" if code == "tools" else hint))
    # typing
    if s.is_wayland:
        ok, why = p.ydotool_ready()
        if ok:
            caps.append(Capability("typing and keys", "ok", "ydotool (ASCII text; chords by key code)"))
        else:
            caps.append(Capability("typing and keys", "unavailable", "ydotool is not ready: " + why,
                                   "sudo apt install ydotool; start ydotoold; make /dev/uinput writable for you"))
    elif x_ok and _tool(which, "xdotool"):
        caps.append(Capability("typing and keys", "ok", "xdotool"))
    else:
        caps.append(Capability("typing and keys", "unavailable", "xdotool missing or no X display",
                               "sudo apt install xdotool"))
    # screen control and the password guard
    ok, why = p.atspi()
    if ok:
        caps.append(Capability("screen click (AT-SPI)", "ok", "click by label through the accessibility tree; a "
                               "control is pressed by its AT-SPI action, never by a blind pointer click"))
        caps.append(Capability("password-field guard", "ok", "AT-SPI reports the focused field: password fields "
                               "refuse typing and keys"))
    else:
        hint = "sudo apt install at-spi2-core python3-gi gir1.2-atspi-2.0; enable accessibility in GNOME settings"
        caps.append(Capability("screen click (AT-SPI)", "unavailable", why + "; 'click ...' will say so and never "
                               "clicks blindly", hint))
        caps.append(Capability("password-field guard", "unavailable", why + "; typing is refused outside terminals "
                               "(fail closed)", hint))
    # screenshots (--vision)
    shots = _screenshot_tool(s, which)
    if shots:
        caps.append(Capability("screenshots (--vision)", "ok", shots))
    else:
        wanted = screenshot_tools(s)
        first = wanted[0] if wanted else "scrot"
        install = "xdg-desktop-portal-gnome python3-gi libglib2.0-bin" if first == "portal" else first
        detail = f"no capture tool for {kind}"
        if s.is_wayland and wanted and wanted[0] != "grim" and _tool(which, "grim"):
            detail = (f"{s.desktop or 'this desktop'} does not support grim (no wlr-screencopy), and X tools only see "
                      "a blank X root window on Wayland")
        caps.append(Capability("screenshots (--vision)", "unavailable", detail, f"sudo apt install {install}"))
    caps.append(Capability("highlight overlay", "unavailable",
                           "no overlay on Linux: the control you asked for is named in the answer instead; nothing "
                           "is drawn", ""))
    if s.is_wayland and _tool(which, "wl-copy"):
        caps.append(Capability("clipboard", "ok", "wl-copy (not used for typing)"))
    elif _tool(which, "xclip"):
        caps.append(Capability("clipboard", "ok", "xclip (not used for typing)"))
    return caps


def screenshot_tools(s: Session) -> list[str]:
    """Capture tools that can work on this session, best first. On Wayland the compositor decides: GNOME and KDE do
    not implement the screencopy protocol grim needs, and scrot/import only see the X root window there (black on
    GNOME), so they are never offered for a Wayland session."""
    if s.is_wayland:
        if "gnome" in s.desktop:
            return ["portal"]
        if "kde" in s.desktop or "plasma" in s.desktop:
            return ["portal", "spectacle"]
        return ["grim"]
    if s.is_x11:
        return ["scrot", "import"]
    return []


PORTAL_PYTHON = "/usr/bin/python3"  # PyGObject is a system package, so the portal helper runs under the system Python


def _screenshot_tool(s: Session, which: Callable[[str], str | None]) -> str:
    for t in screenshot_tools(s):
        if t == "portal":
            if _tool(which, "gdbus") and os.path.exists(PORTAL_PYTHON):
                return "desktop portal (xdg-desktop-portal)"
        elif _tool(which, t):
            return t
    return ""


def doctor_lines(session: Session | None = None, **kw: Any) -> list[str]:
    """The capability report as `jarvis doctor` prints it: one line per feature, a `fix:` line when something is
    missing."""
    out: list[str] = []
    for c in capabilities(session, **kw):
        mark = {"ok": "ok", "degraded": "LIMITED", "unavailable": "NOT AVAILABLE", "n/a": "n/a"}[c.status]
        out.append(f"platform {c.feature}: {mark}" + (f" ({c.detail})" if c.detail else ""))
        if c.hint and c.status != "ok":
            out.append(f"        fix: {c.hint}")
    return out


# --- factories: the one place that picks a backend -----------------------------------------------------------------
def make_typer() -> Any:
    """A Typer for this session (macOS: QuartzTyper, exactly as before)."""
    if is_linux():
        from .linux.typer import LinuxTyper

        return LinuxTyper()
    from .typers import QuartzTyper

    return QuartzTyper()


def make_window_backend() -> Any:
    if is_linux():
        from .linux.windows import LinuxWindows

        return LinuxWindows()
    from .windows import AXWindows

    return AXWindows()


def make_desktop_controller(sleep: Callable[[float], None] | None = None) -> Any:
    import time

    from .desktops import Desktops, MacDesktops

    s = sleep or time.sleep
    if is_linux():
        from .linux.desktops import LinuxDesktops

        return LinuxDesktops(sleep=s)
    return Desktops(MacDesktops(), sleep=s)


def make_screen_backend() -> Any:
    """The accessibility backend behind `click`. On Linux: AT-SPI, or an honest 'not available' stand-in."""
    if is_linux():
        from .linux.atspi import make_screen_backend as make

        return make()
    from .screen.ax import AXScreen

    return AXScreen()


def make_launcher() -> Any:
    from .linux.launch import LinuxLauncher

    return LinuxLauncher()


def make_capture() -> Callable[..., Any] | None:
    """capture(pid) -> (png bytes, (w, h)) | None for --vision, or None to use the macOS default."""
    if is_linux():
        from .linux.capture import capture_window_png

        return capture_window_png
    return None


def front_app() -> tuple[str, str, int] | None:
    """(name, app id, pid) of the front app on this session, or None when it cannot be told (callers refuse)."""
    if is_linux():
        from .linux.windows import front_app as linux_front

        return linux_front()
    from .screen.ax import frontmost_app

    return frontmost_app()
