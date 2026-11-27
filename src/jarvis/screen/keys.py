"""Spoken keyboard shortcuts ("press command s", "undo", "select all"): parse, judge, send.

Safety design, in the order it is applied (the Toolbox runs the steps, this module holds the rules):
  parse   - an allowlist of modifiers and keys; free text is never a key name, so anything unknown is None
  judge   - `assess`: refuse (lock screen, log out, empty trash without a dialog), or ask for a spoken confirm code
            (quit, close window, delete, force quit, anything with command+control, Return in a browser, mail or chat
            app where it could send or submit), or allow
  send    - Quartz keyboard events, imported lazily; every event carries its flags explicitly so a held modifier can
            never leak into later typing
The front app and secure-input checks are in tools.Toolbox.press_keys, behind the same deny-list as click."""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..typers import CHAT_APPS, TERMINALS, safe_return_apps

# Quartz modifier masks (kCGEventFlagMask*).
FLAG_SHIFT, FLAG_CONTROL, FLAG_OPTION, FLAG_COMMAND = 0x20000, 0x40000, 0x80000, 0x100000
_MOD_FLAGS = {"cmd": FLAG_COMMAND, "ctrl": FLAG_CONTROL, "opt": FLAG_OPTION, "shift": FLAG_SHIFT}
_MOD_ORDER = ("cmd", "ctrl", "opt", "shift")  # canonical order of a chord's modifiers
_MOD_WORDS = {"command": "cmd", "cmd": "cmd", "control": "ctrl", "ctrl": "ctrl", "option": "opt", "opt": "opt",
              "alt": "opt", "shift": "shift"}  # fmt: skip
_MOD_SPOKEN = {"cmd": "command", "ctrl": "control", "opt": "option", "shift": "shift"}

# US-layout virtual key codes (kVK_ANSI_*). A non-US layout types different characters for letter keys; shortcuts
# such as command+C are position-based on the keyboard in practice, so the US codes are the ones to send.
_LETTER_CODES = dict(zip("asdfhgzxcvbqweryt", [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 13, 14, 15, 16, 17], strict=True))
_LETTER_CODES.update(zip("oupiljkn", [31, 32, 35, 34, 37, 38, 40, 45], strict=True))
_LETTER_CODES["m"] = 46
_DIGIT_CODES = {"1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25, "0": 29}
_NAMED_CODES = {
    "return": 36, "tab": 48, "space": 49, "delete": 51, "escape": 53, "forwarddelete": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
    "f11": 103, "f12": 111,
    "leftbracket": 33, "rightbracket": 30,  # kVK_ANSI_LeftBracket / RightBracket: "[" and "]" on a US layout
}  # fmt: skip
KEYCODES: dict[str, int] = {**_LETTER_CODES, **_DIGIT_CODES, **_NAMED_CODES}

_KEY_WORDS = {
    "return": "return", "enter": "return", "escape": "escape", "esc": "escape", "tab": "tab", "space": "space",
    "spacebar": "space", "space bar": "space", "delete": "delete", "backspace": "delete",
    "forward delete": "forwarddelete",
    "left arrow": "left", "right arrow": "right", "up arrow": "up", "down arrow": "down",
}  # fmt: skip
_DIRECTIONS = {"left", "right", "up", "down"}
# "[" and "]" only with a modifier, like letters: a bare bracket is typing a character, not a shortcut.
_BRACKET_WORDS = {"left bracket": "leftbracket", "open bracket": "leftbracket", "leftbracket": "leftbracket",
                  "[": "leftbracket", "right bracket": "rightbracket", "close bracket": "rightbracket",
                  "rightbracket": "rightbracket", "]": "rightbracket"}  # fmt: skip
_DIGIT_WORDS = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
                "seven": "7", "eight": "8", "nine": "9"}  # fmt: skip
_F_KEY = re.compile(r"f ?(\d{1,2})")
_KEY_SUFFIX = re.compile(r"\s+key$")  # "press the escape key"
_SPEC_SEP = re.compile(r"[+\s-]+")


@dataclass(frozen=True)
class Chord:
    mods: tuple[str, ...]  # canonical names (cmd, ctrl, opt, shift), in canonical order, no repeats
    key: str  # canonical key name: "s", "7", "return", "escape", "left", "f5", ...

    @property
    def spec(self) -> str:
        """The compact form the router passes around: "cmd+shift+t"."""
        return "+".join((*self.mods, self.key))

    @property
    def spoken(self) -> str:
        """Fixed words made only from this module's vocabulary: safe to speak and to print. On Linux the keys that are
        really sent: Command goes out as Ctrl (linux/typer.py), so "command w" is shown as "ctrl+w"."""
        from .. import platform as plat

        if plat.is_linux():
            sent = {"cmd": "ctrl", "ctrl": "ctrl", "opt": "alt", "shift": "shift"}
            return "+".join((*dict.fromkeys(sent[m] for m in self.mods), self.key))
        names = {"return": "return", "escape": "escape", "forwarddelete": "forward delete",
                 "leftbracket": "left bracket", "rightbracket": "right bracket"}
        key = names.get(self.key, f"{self.key} arrow" if self.key in _DIRECTIONS else self.key)
        return " ".join((*(_MOD_SPOKEN[m] for m in self.mods), key))

    @property
    def keycode(self) -> int:
        return KEYCODES[self.key]

    @property
    def flags(self) -> int:
        out = 0
        for m in self.mods:
            out |= _MOD_FLAGS[m]
        return out


def _key_of(words: list[str], has_mod: bool) -> str | None:
    phrase = _KEY_SUFFIX.sub("", " ".join(words))
    if phrase in _KEY_WORDS:
        return _KEY_WORDS[phrase]
    if phrase in _DIRECTIONS and has_mod:  # a bare "up" or "left" is ordinary speech; "command left" is not
        return phrase
    if phrase in _BRACKET_WORDS and has_mod:
        return _BRACKET_WORDS[phrase]
    m = _F_KEY.fullmatch(phrase)
    if m and f"f{int(m.group(1))}" in _NAMED_CODES:
        return f"f{int(m.group(1))}"
    if len(phrase) == 1 and phrase in KEYCODES and has_mod:  # a bare letter or digit is typing, not a shortcut
        return phrase
    if phrase in _DIGIT_WORDS and has_mod:
        return _DIGIT_WORDS[phrase]
    return None


def parse_chord(text: str) -> Chord | None:
    """"command shift t", "cmd+shift+t", "escape", "control tab" -> Chord; anything not entirely made of known
    modifiers and one known key (a stray word, a repeated modifier, modifiers only, a bare letter) -> None."""
    words = [w for w in _SPEC_SEP.split(str(text).lower().strip()) if w]
    if not words or len(words) > 8:
        return None
    mods: list[str] = []
    i = 0
    while i < len(words) and words[i] in _MOD_WORDS:
        mods.append(_MOD_WORDS[words[i]])
        i += 1
    if len(set(mods)) != len(mods):
        return None
    key = _key_of(words[i:], bool(mods))
    if key is None:
        return None
    return Chord(tuple(m for m in _MOD_ORDER if m in mods), key)


# --- policy ---------------------------------------------------------------------------------------------------------
REFUSED: dict[frozenset[str], str] = {
    frozenset({"cmd", "ctrl", "q"}): "that locks the screen",
    frozenset({"cmd", "shift", "q"}): "that logs you out",
    frozenset({"cmd", "opt", "shift", "q"}): "that logs you out at once",
    frozenset({"cmd", "opt", "shift", "delete"}): "that empties the Trash without asking",
}
CONFIRM_CHORDS: dict[frozenset[str], str] = {
    frozenset({"cmd", "q"}): "it quits the app",
    frozenset({"cmd", "w"}): "it closes the window",
    frozenset({"cmd", "shift", "w"}): "it closes the window",
    frozenset({"cmd", "opt", "w"}): "it closes every window",
    frozenset({"cmd", "delete"}): "it deletes",
    frozenset({"cmd", "shift", "delete"}): "it empties the Trash",
    frozenset({"cmd", "opt", "escape"}): "it opens Force Quit",
}

_CMD_W = frozenset({"cmd", "w"})
# What Command-W closes in a terminal (the menu items in the sources listed above TERMINAL_NAV below).
CLOSE_IN_TERMINAL = {
    "com.apple.terminal": "it closes this tab, or the window if it has one tab",
    "com.googlecode.iterm2": "it closes this pane, or the tab if it has one pane",
}

_BROWSER_BUNDLE_PREFIXES = ("com.google.chrome", "com.apple.safari", "org.mozilla.", "com.brave.browser",
                            "com.microsoft.edgemac", "company.thebrowser.", "com.operasoftware.", "com.vivaldi.",
                            "org.chromium.", "com.kagi.", "com.duckduckgo.")  # fmt: skip
_MAIL_BUNDLE_PREFIXES = ("com.apple.mail", "com.microsoft.outlook", "com.readdle.smartemail", "it.bloop.airmail",
                         "com.mimestream.", "com.superhuman.", "org.mozilla.thunderbird", "com.freron.mailmate",
                         "com.postbox-inc.", "com.canarymail.")  # fmt: skip
_BROWSER_NAMES = {"google chrome", "chrome", "safari", "firefox", "brave browser", "microsoft edge", "arc", "opera",
                  "vivaldi", "chromium", "orion", "duckduckgo"}  # fmt: skip
_CHAT_BUNDLES = {c.lower() for c in CHAT_APPS}
_MAIL_NAMES = {"mail", "microsoft outlook", "outlook", "spark", "airmail", "thunderbird", "mimestream", "superhuman",
               "mailmate", "postbox", "canary mail"}  # fmt: skip


# Linux app ids are lower-cased window classes (linux/windows.py app_id), flatpak ids included. Only consulted on Linux.
_LINUX_BROWSER_IDS = {"firefox", "firefox-esr", "firefox-developer-edition", "librewolf", "waterfox", "floorp", "zen",
                      "zen-browser", "tor-browser", "google-chrome", "google-chrome-stable", "google-chrome-beta",
                      "chromium", "chromium-browser", "chrome", "brave", "brave-browser", "brave-browser-stable",
                      "microsoft-edge", "microsoft-edge-stable", "vivaldi", "vivaldi-stable", "opera", "midori",
                      "epiphany", "org.gnome.epiphany", "falkon", "org.kde.falkon", "qutebrowser", "nyxt",
                      "yandex-browser", "ungoogled-chromium"}  # fmt: skip
_LINUX_BROWSER_PREFIXES = ("org.mozilla.firefox", "org.gnome.epiphany", "com.google.chrome", "com.brave.browser",
                           "com.microsoft.edge", "org.chromium.", "com.vivaldi.", "io.gitlab.librewolf",
                           "one.ablaze.floorp", "app.zen_browser.")  # fmt: skip
_LINUX_MAIL_IDS = {"thunderbird", "evolution", "geary", "kmail", "kmail2", "claws-mail", "mailspring", "balsa",
                   "sylpheed", "org.gnome.evolution", "org.gnome.geary", "org.kde.kmail2", "betterbird"}  # fmt: skip


def app_kind(name: str, bundle: str) -> str:
    """"browser", "mail", "chat" or "" for the front app: where a bare Return can submit a form or send a message."""
    n, b = name.strip().lower(), bundle.strip().lower()
    from .. import platform as plat

    if plat.is_linux():
        if b in _LINUX_MAIL_IDS or b.startswith(("org.mozilla.thunderbird", "org.gnome.evolution")):
            return "mail"
        if b in _LINUX_BROWSER_IDS or b.startswith(_LINUX_BROWSER_PREFIXES):
            return "browser"
    if b.startswith(_MAIL_BUNDLE_PREFIXES) or n in _MAIL_NAMES:
        return "mail"
    if b.startswith(_BROWSER_BUNDLE_PREFIXES) or n in _BROWSER_NAMES:
        return "browser"
    if b in _CHAT_BUNDLES:
        return "chat"
    return ""


@dataclass(frozen=True)
class Verdict:
    kind: str  # "allow" | "confirm" | "refuse"
    reason: str = ""


def _assess_one(chord: Chord, app_name: str = "", bundle: str = "") -> Verdict:
    parts = frozenset((*chord.mods, chord.key))
    if parts in REFUSED:
        return Verdict("refuse", REFUSED[parts])
    if parts == _CMD_W and bundle.strip().lower() in CLOSE_IN_TERMINAL:  # there it closes a tab (or pane), not always
        return Verdict("confirm", CLOSE_IN_TERMINAL[bundle.strip().lower()])  # the window: say what really happens
    if parts in CONFIRM_CHORDS:
        return Verdict("confirm", CONFIRM_CHORDS[parts])
    if "cmd" in chord.mods and "ctrl" in chord.mods:
        return Verdict("confirm", "command with control is used for system shortcuts")
    kind = app_kind(app_name, bundle)
    if chord.key == "return" and kind:
        return Verdict("confirm", f"Return could submit or send in {kind} apps")
    if chord.key in ("delete", "forwarddelete") and kind == "mail":
        return Verdict("confirm", "it could delete a message")
    return Verdict("allow")


# --- Linux: the chord that is actually sent --------------------------------------------------------------------------
# The Linux typer sends Command as Ctrl (linux/typer.py _X_MODS), so Ctrl+Q there is what Command+Q is on a Mac. On
# Linux every chord is therefore judged as typed AND as its Command twin, and the strongest verdict wins. The tables
# below are keyed on the physical modifiers (ctrl, alt/opt, shift, super) and match any chord that contains them, so an
# extra Shift cannot weaken a verdict. "super" has no spoken word today (parse_chord refuses it); the entries are a
# second line of defence for a chord built any other way.
_LINUX_MOD_NAMES = {"cmd": "cmd", "command": "cmd", "ctrl": "ctrl", "control": "ctrl", "opt": "opt", "option": "opt",
                    "alt": "opt", "shift": "shift", "super": "super", "windows": "super", "win": "super",
                    "meta": "super"}
LINUX_REFUSED: dict[frozenset[str], str] = {
    **{frozenset({"ctrl", "opt", f"f{n}"}): "that switches to another virtual console" for n in range(1, 13)},
    frozenset({"ctrl", "opt", "forwarddelete"}): "that opens the shutdown or log-out screen",
    frozenset({"ctrl", "opt", "delete"}): "that can kill the graphical session",
    frozenset({"ctrl", "opt", "l"}): "that locks the screen",
    frozenset({"super", "l"}): "that locks the screen",
    frozenset({"opt", "sysrq"}): "that sends a kernel SysRq command",
}
LINUX_CONFIRM_CHORDS: dict[frozenset[str], str] = {
    frozenset({"super", "q"}): "it closes the window",
    frozenset({"super", "w"}): "it closes the window",
    frozenset({"super", "shift", "q"}): "it could close the window or log you out",
    frozenset({"super", "shift", "e"}): "it could log you out",
    frozenset({"super", "delete"}): "it could log you out or shut down",
    frozenset({"super", "forwarddelete"}): "it could log you out or shut down",
    frozenset({"opt", "f4"}): "it closes the window or quits the app",  # Alt+F4; also Alt+Shift+F4
    frozenset({"ctrl", "f4"}): "it closes the tab or document",  # Ctrl+F4, the Linux twin of Command-W
    frozenset({"opt", "f2"}): "it opens the run-a-command dialog",  # Alt+F2 in GNOME, KDE, Xfce
    frozenset({"opt", "space"}): "it opens the window menu or a command launcher",  # Alt+Space (KRunner, Ulauncher)
}


def _linux_chord(chord: Chord) -> tuple[set[str], str]:
    mods = {_LINUX_MOD_NAMES.get(str(m).strip().lower(), str(m).strip().lower()) for m in chord.mods}
    return mods, str(chord.key).strip().lower()


def _linux_return_safe(bundle: str) -> bool:
    """A Return on Linux is allowed only in a known-safe app (editors, terminals, the user's JARVIS_RETURN_APPS);
    every other id, unknown or empty, fails closed. macOS keeps its own rule (_assess_one)."""
    b = bundle.strip().lower()
    return bool(b) and b in {a.lower() for a in safe_return_apps()} | {t.lower() for t in TERMINALS}


def _linux_assess(chord: Chord, app_name: str, bundle: str) -> Verdict:
    app_name, bundle = str(app_name or ""), str(bundle or "")
    mods, key = _linux_chord(chord)
    sent = {"ctrl" if m == "cmd" else m for m in mods}  # what the keyboard actually carries
    twin = {"cmd" if m == "ctrl" else m for m in mods}  # the same chord with Ctrl read as the primary key
    found = [_assess_one(Chord(tuple(m for m in _MOD_ORDER if m in mods_), key), app_name, bundle)
             for mods_ in (twin, mods) if mods_ <= set(_MOD_ORDER)]
    have = frozenset({*sent, key})
    for table, kind in ((LINUX_REFUSED, "refuse"), (LINUX_CONFIRM_CHORDS, "confirm")):
        for pattern, why in table.items():
            if pattern <= have:
                found.append(Verdict(kind, why))
    if key == "return" and not _linux_return_safe(bundle):
        kind_ = app_kind(app_name, bundle)
        found.append(Verdict("confirm", f"Return could submit or send in {kind_} apps" if kind_
                             else "Return could submit or send in this app"))
    rank = {"refuse": 2, "confirm": 1, "allow": 0}
    return max(found or [Verdict("allow")], key=lambda v: rank[v.kind])  # a tie keeps the first (the twin's reason)


def assess(chord: Chord, app_name: str = "", bundle: str = "") -> Verdict:
    """Is this chord fine to send now? `refuse`: never. `confirm`: only after the user says a spoken code.
    On Linux the chord is judged as actually sent (Command goes out as Ctrl): see _linux_assess."""
    from .. import platform as plat

    if plat.is_linux():
        return _linux_assess(chord, app_name, bundle)
    return _assess_one(chord, app_name, bundle)


# --- terminals: an allow-list of navigation chords ------------------------------------------------------------------
# Every key press is refused while a terminal is in front (the screen deny-list): a key there can run a command. These
# chords are the exception, per app, and nothing else is: each one is a MENU shortcut the app takes for itself (a
# Command chord is never sent to the shell), and each only changes the view or opens an empty shell. Not here, so
# still refused: Control chords (ctrl+c/d/z/j/m reach the shell), Return, Tab, Escape, arrows, letters, cmd+v (the
# clipboard may hold a newline), cmd+k (clears), and every Option chord (Option-as-Meta sends ESC sequences).
# cmd+w is listed so "close tab" can work, but assess() still asks for a spoken code before it is pressed.
# CAVEAT: a profile key mapping (Terminal: Settings > Profiles > Keyboard; iTerm2: Settings > Keys / Profiles > Keys)
# can turn any chord into text sent to the shell. The table cannot see that; the README says so.
#
# Sources: read from the apps' own menu definitions (MainMenu.nib), without launching them:
#   Terminal (recent macOS): cmd+t New Tab, cmd+n New Window, cmd+d Split Pane, cmd+shift+d Close Split Pane (closes
#     the view only; the shell keeps running), cmd+w Close Window/Tab, cmd+1..9 "Window 1..9" (selects that tab or
#     window). NOT in the nib (AppKit adds the window-tab items, Apple's Terminal shortcut guide lists them; UNVERIFIED
#     here): cmd+shift+] / cmd+shift+[ next / previous tab. ctrl+tab would also work there, but an unhandled Control
#     chord reaches the shell, an unhandled Command chord does not, so the Command form is used.
#   iTerm2 (current): cmd+shift+] / cmd+shift+[ Select Next / Previous Tab, cmd+t New Tab, cmd+n New Window, cmd+d Split
#     Vertically, cmd+shift+d Split Horizontally, cmd+] / cmd+[ Next / Previous Pane, cmd+w Close (the current pane,
#     or the tab when it has one pane). cmd+1..9 is not a menu item: it is the default of Settings > Keys > Navigation
#     "Shortcut to select a tab" (UNVERIFIED as a default across macOS versions and user key-binding changes).
_TERMINAL_TABS = {f"tab_{n}": f"cmd+{n}" for n in range(1, 10)}
TERMINAL_NAV: dict[str, dict[str, str]] = {
    "com.apple.terminal": {
        "next_tab": "cmd+shift+rightbracket", "prev_tab": "cmd+shift+leftbracket", "new_tab": "cmd+t",
        "new_window": "cmd+n", "split": "cmd+d", "close_pane": "cmd+shift+d", "close_tab": "cmd+w", **_TERMINAL_TABS,
    },
    "com.googlecode.iterm2": {
        "next_tab": "cmd+shift+rightbracket", "prev_tab": "cmd+shift+leftbracket", "new_tab": "cmd+t",
        "new_window": "cmd+n", "split": "cmd+d", "split_vertical": "cmd+d", "split_horizontal": "cmd+shift+d",
        "next_pane": "cmd+rightbracket", "prev_pane": "cmd+leftbracket", "close_pane": "cmd+w", "close_tab": "cmd+w",
        **_TERMINAL_TABS,
    },
}  # fmt: skip


def nav_allowed(chord: Chord, bundle: str) -> bool:
    """Is this chord one of the navigation shortcuts of this terminal (by bundle id, exactly)? Everything else: no."""
    table = TERMINAL_NAV.get(bundle.strip().lower())
    return table is not None and chord.spec in table.values()


# --- terminals: keys that reach the program running in the shell (Claude Code, codex) -------------------------------
# Unlike TERMINAL_NAV these DO reach the shell, so the list is tiny and the rules are strict (tools.Toolbox applies
# them): Terminal.app and iTerm2 only (by bundle id), the wake word every time (never the open window, never the
# model), and the usual Accessibility, secure-input and per-minute checks.
#   ctrl+c and escape are always allowed: they stop things (an interrupt; Claude Code's "stop" key) and never start
#     anything.
#   return and the digits 1-9 answer prompts ("1. Yes  2. Yes, and don't ask again  3. No"). They APPROVE things, so
#     they are off until the user turns them on with `jarvis terminal-keys allow return,1,2,3`. Trade-off: anyone
#     whose voice reaches the microphone and says "jarvis, press enter" can then approve a prompt.
# Never allowed, whatever the file says: tab, ctrl+d/z/j/m, letters, cmd+v, option chords and everything else.
TERMINAL_KEY_APPS = frozenset({"com.apple.terminal", "com.googlecode.iterm2"})
TERMINAL_KEYS_ALWAYS = ("ctrl+c", "escape")
TERMINAL_KEYS_OPTIONAL = ("return", "1", "2", "3", "4", "5", "6", "7", "8", "9")
TERMINAL_KEYS_FILE = Path.home() / ".config" / "jarvis" / "terminal_keys.json"
_TK_WORDS = {"enter": "return", "return": "return", **_DIGIT_WORDS}
_TK_MAX_BYTES = 4096


def terminal_key_name(word: str) -> str | None:
    """"enter" / "Return" / "one" / "1" -> the canonical opt-in name; None for anything that can never be opted in."""
    w = " ".join(str(word).lower().split())
    w = _TK_WORDS.get(w, w)
    return w if w in TERMINAL_KEYS_OPTIONAL else None


def terminal_chord(key: str) -> Chord | None:
    """The chord for one terminal key name ("ctrl+c", "escape", "return", "1" ...). A bare digit is not a chord the
    shortcut grammar accepts (it is typing), so it is built here, and only for these names."""
    if key in TERMINAL_KEYS_ALWAYS or key == "return":
        return parse_chord(key)
    if key in TERMINAL_KEYS_OPTIONAL:
        return Chord((), key)
    return None


def load_terminal_keys(path: Path | None = None) -> frozenset[str]:
    """The keys the user allowed beyond ctrl+c and escape. Empty on ANY doubt: a missing, unreadable, oversized,
    symlinked, foreign-owned or group/world-writable file, bad JSON, or a name that can never be allowed (skipped)."""
    p = path or TERMINAL_KEYS_FILE
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return frozenset()
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022 or st.st_size > _TK_MAX_BYTES:
            return frozenset()
        data = json.loads(os.read(fd, _TK_MAX_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        return frozenset()
    finally:
        os.close(fd)
    allow = data.get("allow") if isinstance(data, dict) else None
    if not isinstance(allow, list):
        return frozenset()
    return frozenset(k for k in (terminal_key_name(x) for x in allow if isinstance(x, str)) if k)


def save_terminal_keys(keys: set[str] | frozenset[str], path: Path | None = None) -> None:
    """Write the opt-in list: owner-only directory and file, through a temp file and a rename (never half-written)."""
    p = path or TERMINAL_KEYS_FILE
    bad = [k for k in keys if k not in TERMINAL_KEYS_OPTIONAL]
    if bad:
        raise ValueError(f"cannot allow {', '.join(sorted(bad))}")
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if p.is_symlink():
        raise ValueError(f"{p} is a symbolic link; remove it first")
    body = json.dumps({"allow": [k for k in TERMINAL_KEYS_OPTIONAL if k in keys]}) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", dir=p.parent)  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def terminal_key_allowed(chord: Chord, bundle: str, allowed: frozenset[str] | None = None) -> bool:
    """Is this chord a terminal key the user has allowed, in Terminal.app or iTerm2 (bundle id, exactly)?"""
    if bundle.strip().lower() not in TERMINAL_KEY_APPS:
        return False
    if chord.spec in TERMINAL_KEYS_ALWAYS:
        return True
    extra = load_terminal_keys() if allowed is None else allowed
    return chord.spec in TERMINAL_KEYS_OPTIONAL and chord.spec in extra


_ALWAYS_ON_WORDS = frozenset({"control c", "ctrl c", "control+c", "ctrl+c", "ctrl-c", "control-c", "escape", "esc"})


def _always_on_key(word: str) -> bool:
    """"control c" / "ctrl+c" / "escape": the keys that always work (TERMINAL_KEYS_ALWAYS), never opted in or out."""
    return " ".join(str(word).lower().split()) in _ALWAYS_ON_WORDS


def _terminal_key_words(raw: str) -> list[str]:
    """"return,1, two" -> ["return", "1", "two"]; "control c, 1" -> ["control c", "1"]. Commas separate keys; inside one
    comma part a whole key phrase ("control c") stays one item, otherwise each word is its own key ("return 1 2")."""
    out: list[str] = []
    for part in raw.split(","):
        p = " ".join(part.split())
        if not p:
            continue
        if terminal_key_name(p) is not None or _always_on_key(p):
            out.append(p)
        else:
            out.extend(p.split())
    return out


def terminal_keys_cli(args: list[str], path: Path | None = None) -> int:
    """jarvis terminal-keys [list] | allow return,1,2,3 | deny return | reset"""
    p = path or TERMINAL_KEYS_FILE
    have = set(load_terminal_keys(p))
    usage = ("usage: jarvis terminal-keys list | allow return,1,2,3 | deny <keys> | reset\n"
             "  control c and escape always work in Terminal and iTerm2 (with the wake word).")  # fmt: skip
    if not args or args == ["list"]:
        extra = ", ".join(k for k in TERMINAL_KEYS_OPTIONAL if k in have) or "nothing else"
        print(f"terminal keys: control c, escape (always); allowed by you: {extra}")
        if have:
            print("  anyone who says the wake word and 'press enter' / 'press one' can approve a prompt in a terminal")
        return 0
    if args == ["reset"]:
        save_terminal_keys(set(), p)
        print("terminal keys: back to control c and escape only")
        return 0
    if len(args) < 2 or args[0] not in ("allow", "deny"):
        print(usage)
        return 2
    words = _terminal_key_words(" ".join(args[1:]))
    names = [terminal_key_name(w) for w in words]
    always = [w for w in words if _always_on_key(w)]
    bad = [w for w, n in zip(words, names, strict=True) if n is None and w not in always]
    if always or bad:
        verb = "allowed" if args[0] == "allow" else "denied"
        why = []
        if always:
            why.append(f"{' and '.join(always)} {'is' if len(always) == 1 else 'are'} always on in Terminal and iTerm2 "
                       f"and cannot be {verb} here")
        if bad:
            why.append(f"{', '.join(bad)} {'is' if len(bad) == 1 else 'are'} not a terminal key you can "
                       f"{args[0]} (only return and the digits 1-9 can be {verb})")
        print(f"not changed: {'; '.join(why)}")
        return 1
    new = have | set(names) if args[0] == "allow" else have - set(names)  # type: ignore[operator]
    save_terminal_keys(new, p)  # type: ignore[arg-type]
    shown = ", ".join(k for k in TERMINAL_KEYS_OPTIONAL if k in new) or "nothing beyond control c and escape"
    print(f"terminal keys allowed: {shown}")
    if args[0] == "allow":
        print("  trade-off: anyone who says the wake word and 'press enter' or 'press one' near your microphone can "
              "now approve a prompt in Terminal or iTerm2")
    return 0


# --- sending --------------------------------------------------------------------------------------------------------
def send(chord: Chord, quartz: Any = None, sleep: Any = time.sleep, gap_s: float = 0.01) -> None:
    """Press and release the chord's key with its modifier flags set on each event. Raises on any Quartz failure.
    If the press went out but the release did not, a flag-free release is sent so no key is left held down."""
    q = quartz
    if q is None:
        import Quartz as q  # needs the `voice` extra; imported here so importing this module needs no GUI libraries

    def post(down: bool, flags: int) -> None:
        ev = q.CGEventCreateKeyboardEvent(None, chord.keycode, down)
        q.CGEventSetFlags(ev, flags)  # always set, including 0: a physically held key must not change the shortcut
        q.CGEventPost(q.kCGHIDEventTap, ev)

    post(True, chord.flags)
    try:
        sleep(gap_s)
        post(False, chord.flags)
    except Exception:
        post(False, 0)  # the flags are cleared and the key released even if the first release failed
        raise
    if chord.flags:
        # macOS keeps the modifier flags of the LAST event it was given as the "held" state. Without this flag-free
        # release, Control (or Command ...) stays logically held after the chord, so the next mouse click anywhere is
        # a Control-click until a physical key resets it. Observed on recent macOS: 0x40000 left behind, 0 after this.
        post(False, 0)
