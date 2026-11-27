"""Command line entry point: `jarvis "open gmail"`, `jarvis --wav clip.wav`, `jarvis --ptt`, `jarvis doctor`."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import threading
from typing import Any

from . import platform as plat
from .agent import Agent
from .audio import BlockStream, MicError, Recorder, has_speech
from .config import DEFAULT_WAKE, ConfigError, ignored_config_symlinks, load_config, load_fallback
from .linux._run import default_run
from .linux_voice import VoiceConfigError
from .llm import FallbackLLM, LLMClient, LLMError
from .stt import Transcriber, make_transcriber
from .tools import Toolbox


def _ask_yes_no(prompt: str) -> bool:
    return input(f"Confirm: {prompt} [y/N] ").strip().lower() in ("y", "yes")


def _hands_free_confirm(prompt: str) -> bool:
    """Hands-free cannot ask: waiting on the keyboard would freeze the microphone loop (and queue audio). Decline."""
    print(f"  (not run: needs your confirmation, which hands-free mode cannot ask for: {prompt[:80]})")
    return False



def _doctor_typing() -> None:
    try:
        from .typers import ACCESSIBILITY_HELP, accessibility_trusted, secure_input_on
    except ImportError:
        print("typing: voice extras not installed (uv pip install -e '.[voice]')")
        return
    if accessibility_trusted():
        note = "; NOTE secure input is on right now" if secure_input_on() else ""
        print(f"typing: ok (Accessibility granted){note}")
    else:
        print(f"typing: NOT READY. {ACCESSIBILITY_HELP}")
        pane = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
        print(f'        open the pane: open "{pane}"')


DEFAULT_SESSION_MIN = 0.0
_AX_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
_REC_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"


def _doctor_screen() -> None:
    """Read-only: asks macOS whether the two screen permissions are granted and what policy says about the front app.
    Never clicks, never takes a screenshot, never prompts, and never raises (no pyobjc just reads as "not granted")."""
    try:
        from .screen import ax, policy, vision

        trusted, recording, front = ax.trusted(), vision.screen_capture_allowed(), ax.frontmost_app()
    except Exception as e:  # noqa: BLE001  the doctor must always finish, whatever the platform
        print(f"screen: unavailable ({type(e).__name__}); install the voice extras: uv pip install -e '.[voice]'")
        return
    if trusted:
        print("screen click: Accessibility granted")
    else:
        print("screen click: NOT READY. Accessibility is not granted (or the pyobjc extras are missing).")
        print("        fix: System Settings > Privacy & Security > Accessibility > switch on your terminal app,")
        print(f'        then restart it. Open the pane: open "{_AX_PANE}"')
    if recording:
        print("screen vision: Screen Recording granted (only used with --vision)")
    else:
        print("screen vision: Screen Recording not granted (optional: only --vision needs it)")
        print("        fix: System Settings > Privacy & Security > Screen & System Audio Recording > switch on your")
        print(f'        terminal app, then restart it. Open the pane: open "{_REC_PANE}"')
    if front is None:
        print("screen front app: unknown, so a click would be refused")
        return
    why = policy.app_refusal(front[0], front[1])
    label = front[0] or front[1] or "unknown"
    from .screen.trust import TrustStore

    trust = TrustStore()
    if why is None:
        if "JARVIS_SCREEN_APPS" in os.environ or trust.is_trusted(front[0], front[1]):
            print(f"screen front app: {label}, a click would be allowed")
        else:
            print(f"screen front app: {label}, a click would ask first: you have not allowed this app yet")
    else:
        print(f"screen front app: {label}, a click would be refused ({why}). Doctor runs in your terminal, which is")
        print("        always refused; this line is only informative for other apps (JARVIS_SCREEN_APPS / _DENY).")
    print(f"screen allowed apps: {len(trust.entries())} in {trust.path} (clicking is opt-in per app: you are asked")
    print("        once, by voice; `jarvis trust list|add|remove` manages the list)")
    print("        note: if jarvis is killed with kill -9, Chrome or Electron may keep their accessibility mode on;")
    print("        quit and reopen that app to reset it")


class _ScreenOff:
    """`--no-screen`: stands in for the screen controller so every click (spoken, typed or model-chosen) is refused
    before anything is read, and no pyobjc is imported."""

    pending = None
    off = True  # tools.py asks this before touching `.backend`, which a stand-in does not have

    def click(self, target: str):
        from .screen.controller import ScreenResult

        return ScreenResult(False, "Screen clicking is switched off (--no-screen).", "Screen clicking is off.")

    def repeat(self):
        return self.click("")

    def answer(self, text: str):
        return None


def _trust(args: list[str]) -> int:
    """jarvis trust list | add <bundle id> | remove <bundle id>: the apps spoken clicks and key presses may act in."""
    from .screen import policy
    from .screen.trust import TrustStore

    store = TrustStore()
    if args[:1] == ["list"] and len(args) == 1:
        entries = sorted(store.entries())
        print("\n".join(entries) if entries else f"no apps are allowed yet ({store.path})")
        return 0
    if len(args) == 2 and args[0] == "add":
        why = policy.app_refusal("", args[1])
        if why:
            print(f"not added: {why}")
            return 1
        if not store.add("", args[1]):
            print("not added: that is not a plain bundle id (letters, digits, dots, hyphens)")
            return 1
        print(f"allowed: {args[1].lower()}")
        return 0
    if len(args) == 2 and args[0] == "remove":
        keep = store.entries()
        want = args[1].strip().lower()
        if want not in keep:
            print("not in the list")
            return 1
        keep.discard(want)
        store.path.write_text("".join(f"{k}\n" for k in sorted(keep)), encoding="utf-8")
        print(f"removed: {want}")
        return 0
    print("usage: jarvis trust list | add <bundle id, e.g. com.google.Chrome> | remove <bundle id>")
    return 2


NO_COMMANDS_HINT = ("no custom commands yet; 'jarvis command preset install dev' adds claude, claude help, codex, "
                    "...; 'preset install shell' adds git status, git diff, ... (see: jarvis command preset list)")
AUDIO_HELP = ("Audio cues (--listen): a short sound for every command; a failed command also says what went wrong "
              "and what to do next (the same line at most once in 10 s); --speak also reads successful replies; "
              "--quiet turns all sound off. Only fixed lines are spoken, never page or window titles, links or "
              "what the model said, and the microphone is muted while speaking.")


def _custom_cli(args: list[str]) -> int:
    """jarvis command list | add "<phrase>" --run/--keys/--open ... | remove "<phrase>" | test "<phrase>" |
    preset list | preset install dev|shell.
    Your own spoken phrases: a command typed in a terminal, a keyboard shortcut, or something to open."""
    from . import custom

    ap = argparse.ArgumentParser(prog="jarvis command", description=_custom_cli.__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="show your commands and any entries that cannot be used")
    add = sub.add_parser("add", help="add or replace one")
    add.add_argument("phrase", help='what you will say after the wake word, e.g. "claude help"')
    what = add.add_mutually_exclusive_group(required=True)
    what.add_argument("--run", metavar="CMD",
                      help="type this command line into a terminal (write --run=... if it starts with -)")
    what.add_argument("--keys", metavar="CHORDS", help='press these shortcuts, e.g. "ctrl+tab" or "cmd+k, cmd+l"')
    what.add_argument("--open", metavar="TARGET", help="open a web address, a folder (downloads) or an app (Safari)")
    what.add_argument("--project", metavar="FOLDER",
                      help='name a project folder: the phrase is its spoken name '
                           f'("{DEFAULT_WAKE}, claude in myapp" then '
                           'starts claude there; the run entry needs --projects)')
    add.add_argument("--enter", action="store_true", help="--run: press Return after typing (default: you press it)")
    add.add_argument("--new", action="store_true",
                     help="--run: in a new terminal window (default: the terminal in front)")
    add.add_argument("--app", default=None,
                     help="--run --new: terminal app (auto, terminal, iterm, ghostty, ...; default terminal; auto: "
                          "the terminal in front, else $JARVIS_TERMINAL, else iTerm2 if installed, else Terminal)")
    add.add_argument("--projects", action="store_true",
                     help='--run --new: also answer "<phrase> in <project>" (starts in that project\'s folder)')
    add.add_argument("--alias", action="append", default=[], metavar="PHRASE",
                     help='another exact phrase for the same command, e.g. --alias "cloud help" (repeatable)')
    add.add_argument("--ambient", action="store_true",
                     help="--keys/--open: also works without the wake word in the open window")
    rm = sub.add_parser("remove", help="delete one")
    rm.add_argument("phrase")
    tst = sub.add_parser("test", help="say what a phrase would do, without doing it")
    tst.add_argument("phrase")
    pre = sub.add_parser("preset", help="starter packs of commands: preset list | preset install dev|shell")
    pre.add_argument("action", choices=["list", "install"])
    pre.add_argument("name", nargs="?", help="the preset to install: dev or shell")
    try:
        a = ap.parse_args(args)
    except SystemExit as e:
        return int(e.code or 0)
    if a.cmd == "list":
        cmds = custom.load()
        for phrase, c in sorted(cmds.items()):
            if c.kind != "project":
                print(f"{phrase!r}: {c.summary}")
        projects = sorted((p, c) for p, c in cmds.items() if c.kind == "project")
        if projects:
            print("projects (say '<command> in <project>' for a command marked so):")
        for phrase, c in projects:
            print(f"  {phrase!r}: {c.summary}")
        if not cmds:
            print(f"no custom commands yet ({custom.COMMANDS_FILE}); add one with: jarvis command add --help,")
            print("  or a starter pack: jarvis command preset install dev|shell  (see: jarvis command preset list)")
        bad = custom.problems()
        for line in bad:
            print(f"  not usable: {line}")
        return 1 if bad else 0
    if a.cmd == "remove":
        try:
            removed = custom.remove(a.phrase)
        except custom.CorruptFile as e:
            print(f"not removed: {e}")
            return 1
        if removed:
            print(f"removed: {a.phrase!r}")
            return 0
        print("no such command")
        return 1
    if a.cmd == "test":
        return _custom_test(a.phrase)
    if a.cmd == "preset":
        return _custom_preset(a.action, a.name)
    entry: dict = {}
    if a.run is not None:
        entry = {"run": a.run}
        if a.new:
            entry["in"] = "new"
        if a.enter:
            entry["enter"] = True
        if a.app:
            entry["app"] = a.app
        if a.projects:
            entry["projects"] = True
    elif a.keys is not None:
        entry = {"keys": a.keys}
    elif a.project is not None:
        entry = {"project": os.path.abspath(os.path.expanduser(a.project))}
    else:
        entry = {"open": a.open}
    if a.ambient:
        entry["ambient"] = True
    if a.alias:
        entry["aliases"] = a.alias
    if a.run is None and (a.enter or a.new or a.app or a.projects):
        print("not added: --enter, --new, --app and --projects only apply to --run")
        return 1
    why = custom.add(a.phrase, entry)
    if why:
        print(f"not added: {why}")
        return 1
    c = custom.load().get(" ".join(a.phrase.lower().split()))
    print(f"added {a.phrase!r}: {c.summary if c else ''}")
    from .sessions import TELL_PREFIX

    shadowed = [p for p in (a.phrase, *a.alias) if TELL_PREFIX.match(" ".join(p.split()))]
    if shadowed:  # "tell claude ..." is read first, as typing into Claude Code / codex
        print(f"Note: {shadowed[0]!r} starts like 'tell claude ...' / 'ask codex ...', which types into that agent "
              "instead, so said that way this phrase will never run. Pick another phrase.")
    if a.run is not None:
        print("Anyone who says the wake word and this phrase can run it, so keep run commands you are happy to be typed"
              + ("; Return is pressed for you (--enter)." if a.enter else "; you press Return yourself."))
    if a.project is not None:
        takers = sorted(p for p, x in custom.load().items() if x.kind == "run" and x.projects)
        print(f"Say e.g. '{DEFAULT_WAKE}, {takers[0]} in {c.phrase if c else a.phrase}'." if takers else
              "No command takes a project yet: add one with --run ... --new --projects (the dev preset has them).")
    return 0


def _custom_test(phrase: str) -> int:
    """What the listener would really do with this sentence after the wake word: the router's answer, not a guess."""
    from . import custom
    from .router import ONE_AT_A_TIME, describe, project_and_hint, route, route_all, shell_command_mix
    from .sessions import ANSWER_LIKE_SPOKEN, KIND_WORDS, parse_tell_command
    from .tools import Toolbox

    tell = parse_tell_command(phrase)  # the listener reads this shape first, before the router and the model
    if tell is not None:
        refused = {"short": f"say tell {tell.kind}, then what to type", "answer": ANSWER_LIKE_SPOKEN.rstrip(".")}
        if tell.problem in refused:
            print(f"'tell {tell.kind} ...': refused, nothing would be typed: {refused[tell.problem]}")
            return 1
        n = len(Toolbox.tell_text(tell.text))  # the length only: the text itself is not echoed
        print(f"'tell {tell.kind} ...': after the wake word the listener types {n} characters once into the "
              f"{KIND_WORDS[tell.kind]} terminal, presses nothing, wake word needed every time (typed at the prompt "
              "it is refused)")
        return 1
    r = route(phrase)
    hint = project_and_hint(phrase) if r is None and route_all(phrase) is None else None
    if hint:  # "claude and jarvis": the listener's answer, and nothing runs
        print(f"refused, nothing would run: {hint}")
        return 1
    if r is None and route_all(phrase) is None and shell_command_mix(phrase):  # the same check the listener makes
        print(f"refused, nothing would run: {ONE_AT_A_TIME}")
        return 1
    if r is None:
        print("not understood by any command: after the wake word it would go to the language model")
        return 1
    if r.tool != "run_custom":
        print(f"a built-in command: {describe([r])} (not one of your custom commands)")
        return 1
    mine = custom.load()
    c = mine.get(str(r.args.get("name", "")))
    if c is None:
        print("that is not one of your custom commands")
        return 1
    if r.args.get("loose"):
        print(f"close to your command {c.phrase!r} (heard loosely): {c.summary}")
        if c.kind == "run" and c.enter:
            print("  a loose match never presses Return, so this one would NOT run: say the phrase exactly")
        return 0
    if r.args.get("project"):
        proj = mine.get(str(r.args["project"]))
        folder = proj.value if proj is not None else "?"
        print(f"your command {c.phrase!r} (exact) in project {r.args['project']!r} ({folder}): {c.summary}; "
              f"it first changes to that folder")
        return 0
    how = "exact, said another way" if r.args.get("phrased") else "exact"  # "new claude" for "claude"
    print(f"your command {c.phrase!r} ({how}): {c.summary}")
    return 0


def _custom_preset(action: str, name: str | None) -> int:
    from . import custom

    if action == "list":
        for key, (about, entries) in custom.PRESETS.items():
            print(f"{key}: {about}  (jarvis command preset install {key})")
            for phrase, raw in entries.items():
                c = custom.parse_entry(phrase, raw)
                print(f"  {phrase!r}: {c.summary if isinstance(c, custom.Custom) else c}")
        return 0
    if not name:
        print(f"usage: jarvis command preset install <name>   (one of: {', '.join(custom.PRESETS)})")
        return 2
    res = custom.install_preset(name)
    if res.error:
        print(f"nothing installed: {res.error}")
        return 1
    for p in res.added:
        print(f"added {p!r}")
    for p, why in res.skipped:
        print(f"skipped {custom._safe_text(p)!r}: {why}")
    for n in res.notes:
        print(f"note: {custom._safe_text(n)}")
    print(f"{len(res.added)} added, {len(res.skipped)} skipped, in {custom.COMMANDS_FILE}")
    if res.added:
        print(_PRESET_USAGE.get(name.strip().lower(), "Say the wake word first."))
    return 0


# What to say after `preset install <name>`: true for that pack only (shell lines go to the terminal in FRONT).
_PRESET_USAGE = {
    "dev": "Say your configured wake word first, e.g. 'jarvis, claude help' (or 'jarvis, new claude'). "
           "Each one opens a new terminal window and runs the command; 'jarvis, claude help in iterm' picks the app. "
           "To start in a project folder: "
           "jarvis command add \"myapp\" --project ~/code/myapp, then 'jarvis, claude in myapp'.",
    "shell": "Say your configured wake word first, e.g. 'jarvis, git status'. "
             "Each one is typed into the terminal in FRONT (no new "
             "window, no 'in iterm'); Return is pressed only when that terminal's shell is idle, so inside a running "
             "Claude Code or codex session you press Return yourself.",
}


def _set_endpoint(args: list[str], check: bool, ask: bool = True) -> int:
    from .endpoint import set_endpoint

    if len(args) != 1:
        print("usage: jarvis set-endpoint <url>   (e.g. https://api.example.com)")
        return 2
    try:
        print(set_endpoint(args[0], check=check, confirm=_ask_yes_no if ask else None))
    except ConfigError as e:
        print(e)
        return 1
    return 0


def _mic_inputs() -> list[str]:
    """Names of the input devices macOS reports. Read-only: nothing is opened or recorded. Raises if it cannot ask."""
    import sounddevice as sd

    return [str(d.get("name", "?")) for d in sd.query_devices() if int(d.get("max_input_channels", 0)) > 0]


_mic_run = default_run  # runs arecord / pw-record (fixed argv, no shell); tests replace it
_mic_files: tuple | None = None  # model.env files that may hold JARVIS_AUDIO_BACKEND (None: the defaults)


def _mic_status(env: Any = None, files: Any = None, run: Any = None) -> tuple[bool, str]:
    """Linux and anything that is not macOS: (ok, one `microphone:` line) for the backend JARVIS_AUDIO_BACKEND picks
    (sounddevice, arecord, pw-record or auto). Asks the tool that will really record; nothing is recorded."""
    from .linux_voice import VoiceConfigError, audio_backend

    run = run or _mic_run
    try:
        backend = audio_backend(env, _mic_files if files is None else files)
    except VoiceConfigError as e:
        return False, f"microphone: {e}"

    def via_sounddevice() -> tuple[bool, str]:
        try:
            mics = _mic_inputs()
        except ImportError:
            return False, ("microphone: the Python module sounddevice is not installed "
                           "(pip install sounddevice, or sudo apt install python3-sounddevice)")
        except OSError:
            return False, "microphone: PortAudio is missing (sudo apt install libportaudio2)"
        except Exception as e:  # noqa: BLE001  PortAudio broken: report, never crash
            return False, f"microphone: sounddevice cannot list input devices ({type(e).__name__})"
        if not mics:
            return False, "microphone: NOT FOUND. Connect a microphone; --listen and --ptt need one"
        return True, f"microphone: ok ({len(mics)} input device{'s' if len(mics) != 1 else ''}, sounddevice)"

    def via_tool(tool: str) -> tuple[bool, str]:
        if tool == "arecord":
            cp = run(["arecord", "-l"])
            if cp.returncode == 127:
                return False, "microphone: arecord is not installed (sudo apt install alsa-utils)"
            cards = [ln for ln in cp.stdout.splitlines() if ln.startswith("card ")]
            if cp.returncode != 0 or not cards:
                return False, "microphone: NOT FOUND by arecord -l. Connect a microphone; --listen and --ptt need one"
            return True, f"microphone: ok ({len(cards)} input device{'s' if len(cards) != 1 else ''}, arecord)"
        cp = run(["pw-record", "--help"])
        if cp.returncode != 0:
            return False, "microphone: pw-record is not installed (sudo apt install pipewire-bin)"
        return True, ("microphone: pw-record is installed (PipeWire picks the default input; set JARVIS_AUDIO_DEVICE "
                      "to choose one; its devices cannot be listed with this tool)")

    if backend == "sounddevice":
        return via_sounddevice()
    if backend in ("arecord", "pw-record"):
        return via_tool(backend)
    first = via_sounddevice()  # auto: sounddevice, else arecord, else pw-record (the order the recorder uses)
    if first[0]:
        return first
    for tool in ("arecord", "pw-record"):
        got = via_tool(tool)
        if got[0]:
            return True, got[1] + f" [auto: {first[1].removeprefix('microphone: ')}]"
    return False, ("microphone: no audio input works with JARVIS_AUDIO_BACKEND=auto: sounddevice, arecord and "
                   "pw-record all failed (sudo apt install alsa-utils libportaudio2)")


def _desktop_layout():
    """The main display's desktops, read-only (SkyLight); None if they cannot be read."""
    return plat.make_desktop_controller().layout()


AUTOMATION_TIMEOUT_S = 3.0
# One harmless Apple event per terminal app. The running check comes first and is not an Apple event to that app, so an
# app that is not running is never launched (telling it anything would launch it).
_AUTOMATION_SCRIPT = ('if application id "{b}" is not running then return "not running"\n'
                      'tell application id "{b}" to count windows')
_AUTOMATION_HELP = ("allow it in System Settings > Privacy & Security > Automation: under the app you run jarvis in, "
                    "switch {app} on")


def _automation_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=AUTOMATION_TIMEOUT_S, check=False)


def automation_lines(runner=None, installed=None) -> list[str]:
    """`doctor`: may jarvis send Apple events to Terminal and iTerm2? Asked only of an app that is installed AND
    already running (one `count windows`, 3 s). Never launches or activates anything; never raises."""
    from .sessions import APPS, ITERM, TERMINAL, default_installed

    run = runner or _automation_runner
    have = installed or default_installed
    lines = []
    for bundle in (TERMINAL, ITERM):
        app = APPS[bundle]
        try:
            if not have(bundle):
                lines.append(f"automation: {app} not installed")
                continue
            cp = run(["osascript", "-e", _AUTOMATION_SCRIPT.format(b=bundle)])
        except subprocess.TimeoutExpired:
            lines.append(f"automation: {app} timed out after {AUTOMATION_TIMEOUT_S:.0f} s (a permission question may "
                         "be open: answer it, then run doctor again)")
            continue
        except Exception:  # noqa: BLE001  osascript missing or broken: report, never crash
            lines.append(f"automation: cannot check {app} (osascript could not start)")
            continue
        out, err = (cp.stdout or "").strip(), cp.stderr or ""
        if cp.returncode == 0:
            lines.append(f"automation: {app} not running (not checked; nothing was launched)" if out == "not running"
                         else f"automation: {app} ok")
        elif re.search(r"\(-1743\)|not authori[sz]ed", err, re.IGNORECASE):
            lines.append(f"automation: {app} NOT ALLOWED (-1743): {_AUTOMATION_HELP.format(app=app)}")
        else:
            code = re.search(r"\((-?\d{1,6})\)", err)  # the number only: a message could quote a window title
            lines.append(f"automation: {app} answered with AppleScript error {code.group(1) if code else '?'}")
    return lines


def _doctor_local() -> bool:
    """Everything that needs no model endpoint: microphone, desktops, terminals, your commands file. Read-only, never
    raises. False if something a feature depends on is missing."""
    from . import custom
    from .desktops import mission_control_shortcuts_on

    ok = True
    try:
        mics = _mic_inputs()
        if mics:
            print(f"microphone: ok ({len(mics)} input device{'s' if len(mics) != 1 else ''})")
        else:
            ok = False
            print("microphone: NOT FOUND. Connect a microphone (or headset); --listen and --ptt need one")
    except ImportError:
        print("microphone: voice extras not installed (uv pip install -e '.[voice]')")
    except Exception as e:  # noqa: BLE001  PortAudio missing or broken: report, never crash
        ok = False
        print(f"microphone: cannot list input devices ({type(e).__name__})")
    shortcuts = mission_control_shortcuts_on()
    if shortcuts is False:
        ok = False
        print("desktops: Mission Control shortcuts 'Move left/right a space' are OFF, so desktops cannot be switched.")
        print("        fix: System Settings > Keyboard > Keyboard Shortcuts > Mission Control > switch both on")
    else:
        print(f"desktops: shortcuts 'Move left/right a space' {'on' if shortcuts else 'unknown (on by default)'}")
    try:
        lay = _desktop_layout()
    except Exception:  # noqa: BLE001
        lay = None
    if lay is None or not lay.spaces:
        print(f"desktops: cannot read the desktop layout on {plat.where()}; desktop commands will say so and "
              "do nothing")
    elif lay.displays > 1:
        print(f"desktops: {lay.displays} displays: desktop commands only work with one display for now")
    else:
        print(f"desktops: ok, {lay.count} desktop{'s' if lay.count != 1 else ''}, on desktop {lay.index}, one display")
    try:
        from .apps import installed_apps

        apps = installed_apps()
    except Exception:  # noqa: BLE001
        apps = {}
    terms = sorted({label for key, label in custom.APP_LABEL.items() if key.lower() in apps or label.lower() in apps})
    print(f"terminals: {', '.join(terms) if terms else 'none found in /Applications'}")
    try:
        cmds, bad = custom.load(), custom.problems()
    except Exception as e:  # noqa: BLE001
        cmds, bad = {}, [f"cannot check ({type(e).__name__})"]
    missing = sorted({c.app for c in cmds.values() if c.kind == "run" and c.where == "new" and c.app != custom.AUTO
                      and c.app not in apps and custom.APP_LABEL.get(c.app, c.app).lower() not in apps})  # fmt: skip
    if bad:
        ok = False
        print(f"commands: {len(bad)} problem{'s' if len(bad) != 1 else ''} in {custom.COMMANDS_FILE}:")
        for b in bad[:10]:
            print(f"        {b}")
    else:
        print(f"commands: ok, {len(cmds)} custom command{'s' if len(cmds) != 1 else ''}")
    if not cmds and not bad:
        print(f"commands: {NO_COMMANDS_HINT}")
    if missing:
        ok = False
        print(f"commands: these terminal apps are used by your commands but not installed: {', '.join(missing)}")
    try:
        from .hooks import doctor_line

        print(doctor_line())  # read-only; alerts are optional, so this never makes the doctor fail
    except Exception as e:  # noqa: BLE001
        print(f"alerts: cannot check the hooks ({type(e).__name__})")
    try:
        for line in automation_lines():  # never makes the doctor fail: only the session features need it
            print(line)
    except Exception as e:  # noqa: BLE001
        print(f"automation: cannot check ({type(e).__name__})")
    return ok


def _doctor_other() -> bool:
    """Linux (and anything that is not macOS): the platform capability report, then the checks that do not depend on
    the OS. Read-only, never raises."""
    from . import custom

    print(f"platform: {plat.label()} (set JARVIS_PLATFORM=macos|x11|wayland to override detection)")
    for line in plat.doctor_lines():
        print(line)
    ok = True
    mic_ok, mic_line = _mic_status()
    print(mic_line)
    ok = ok and mic_ok
    try:
        lay = _desktop_layout() if plat.is_linux() else None
    except Exception:  # noqa: BLE001
        lay = None
    if lay is not None and lay.spaces:
        print(f"desktops: ok, {lay.count} desktop{'s' if lay.count != 1 else ''}, on desktop {lay.index}")
    try:
        from .apps import installed_apps

        apps = installed_apps()
        found = sorted({label for key, label in custom.APP_LABEL.items() if key.lower() in apps
                        or label.lower() in apps})
        if plat.is_linux():  # the macOS labels above never match a Linux desktop entry: look for the Linux terminals
            found = sorted({label for key, label in apps.items() if key.lower() in plat.LINUX_TERMINALS})
        print(f"terminals: {', '.join(found) if found else 'none of the known terminal apps found'}")
        cmds, bad = custom.load(), custom.problems()
    except Exception as e:  # noqa: BLE001
        cmds, bad = {}, [f"cannot check ({type(e).__name__})"]
    if bad:
        ok = False
        print(f"commands: {len(bad)} problem{'s' if len(bad) != 1 else ''} in {custom.COMMANDS_FILE}:")
        for b in bad[:10]:
            print(f"        {b}")
    else:
        print(f"commands: ok, {len(cmds)} custom command{'s' if len(cmds) != 1 else ''}")
    try:
        from .hooks import doctor_line

        print(doctor_line())
    except Exception as e:  # noqa: BLE001
        print(f"alerts: cannot check the hooks ({type(e).__name__})")
    return ok


def doctor() -> int:
    if plat.is_macos():
        _doctor_typing()
        _doctor_screen()
        local_ok = _doctor_local()
    else:
        local_ok = _doctor_other()
    try:
        cfg = load_config()
    except ConfigError as e:
        print(f"config: FAIL ({e})")
        return 1
    print(f"config: ok (model={cfg.model}, endpoint host set, key hidden)")
    healthy = local_ok
    try:
        models = LLMClient(cfg).list_models()
    except LLMError as e:
        print(f"endpoint: FAIL ({e})")
        print("          if the provider URL changed: jarvis set-endpoint <new-url>")
        healthy = False
    else:
        print(f"endpoint: ok, models={models}")
        if cfg.model not in models:
            print(f"model: WARN '{cfg.model}' not in list")
            healthy = False
    # the fallback matters most when the primary is down, so it is always checked and reported
    return 0 if _doctor_fallback() and healthy else 1


def _doctor_fallback() -> bool:
    """Print the fallback status. False only for an invalid configuration; an unreachable fallback is a warning."""
    try:
        fb = load_fallback()
    except ConfigError as e:
        print(f"fallback: FAIL ({e})")
        return False
    if fb is None:
        ignored = ignored_config_symlinks()
        hint = f" (ignored symlinked config file: {', '.join(ignored)}; use a regular file)" if ignored else ""
        print(f"fallback: not configured (set JARVIS_FALLBACK_BASE_URL and JARVIS_FALLBACK_MODEL to enable it){hint}")
        return True
    try:
        ok = fb.model in LLMClient(fb).list_models()
        print(f"fallback: {'ok' if ok else 'WARN model missing'} (model={fb.model})")
    except LLMError as e:
        print(f"fallback: unreachable ({e}); check the configured fallback endpoint and server")
    return True


def _fallback_note(llm: object) -> str:
    """One provider-neutral line when the fallback model answered. The primary's error text holds a status or an
    exception type only, never a URL or a key; control characters are dropped and the length capped anyway."""
    if getattr(llm, "last_used", "primary") != "fallback":
        return ""
    why = re.sub(r"[\x00-\x1f\x7f]", " ", str(getattr(llm, "last_error", "") or "unavailable"))[:120]
    return f"(fallback model answered; primary: {why})"


def _run(agent: Agent, text: str) -> bool:
    llm = agent.llm
    if hasattr(llm, "last_used"):
        llm.last_used = "primary"  # a reply from the router alone must not repeat the previous command's note
    result = agent.handle(text)
    from .handsfree import with_wake

    print(with_wake(result.text, getattr(agent.toolbox, "wake", DEFAULT_WAKE)))  # prompts name the wake word in use
    note = _fallback_note(llm)
    if note:
        print(note, file=sys.stderr)
    for c in result.calls:
        print(f"  -> {c}", file=sys.stderr)
    return result.ok


def _record_into(recorder: Recorder, stop: threading.Event, box: list) -> None:
    box.append(recorder.record(stop))


def _push_to_talk(agent: Agent, stt: Transcriber, recorder: Recorder) -> int:
    """Press Enter to start, Enter to stop; 'q' quits. A global hotkey can replace the Enter presses later."""
    while True:
        if input("Enter = talk, q = quit > ").strip().lower() == "q":
            return 0
        stop = threading.Event()
        box: list = []
        t = threading.Thread(target=_record_into, args=(recorder, stop, box), daemon=True)
        t.start()
        input("Listening... Enter = stop > ")
        stop.set()
        t.join()
        samples = box[0] if box else []
        if not has_speech(samples):
            print("(heard nothing)")
            continue
        text = stt.transcribe_samples(samples)
        print(f"heard: {text!r}")
        if text:
            _run(agent, text)


def _warm_everything(agent: Agent, stt: Transcriber, has_llm: bool, keep_warm_s: float) -> None:
    """Pay the one-time costs now, not on the first command: speech model compile, and the model's prompt cache."""
    warm = getattr(stt, "warm_up", None)
    if warm:
        print("Warming up the speech model...", flush=True)
        warm()
    if has_llm:
        threading.Thread(target=agent.warm_up, daemon=True).start()  # overlaps with the user starting to talk
        if keep_warm_s > 0:
            from .listen import keep_warm

            threading.Thread(target=keep_warm, args=(agent, threading.Event(), keep_warm_s), daemon=True).start()


def _listen(agent: Agent, stt: Transcriber, args: argparse.Namespace, stream: BlockStream | None = None) -> int:
    from .feedback import ActivityLog, Feedback  # voice-only imports stay out of the plain text path
    from .handsfree import HandsFree
    from .listen import run_listener
    from .segmenter import Segmenter
    from .typers import DryTyper

    typer = DryTyper() if args.dry_run else plat.make_typer()
    fb = Feedback(enabled=not args.quiet, speak=args.speak)
    agent.confirm = _hands_free_confirm
    ctl = HandsFree(stt, agent, typer, fb, ActivityLog(), wake="" if args.no_wake else args.wake,
                    show_heard=args.show_heard, session_s=max(0.0, args.session_minutes) * 60)  # fmt: skip
    stop = threading.Event()
    wake = f"say '{args.wake}, ...'" if not args.no_wake else "just speak"
    if args.session_minutes > 0 and not args.no_wake:
        wake += f"; then {args.session_minutes:g} min with no need to repeat it"
    print(f"Listening ({wake}). Try: 'open gmail', or 'type' to dictate, 'stop typing' to end. Ctrl-C quits.")
    problem = typer.ready()
    if problem:
        print(f"Note: dictation is unavailable until fixed: {problem}")

    def show(o) -> None:
        if o.kind == "ignored" and o.detail:
            print(f"[ignored] heard: {o.detail!r}")
        elif o.kind not in ("silence", "ignored"):
            print(f"[{o.kind}] {o.detail}".rstrip())

    def tell(msg: str, cue: str = "error") -> None:
        """A fixed line from our own code (never what was heard): printed, and spoken with --speak, else a cue. A
        problem (cue "error") is also spoken by default, like a failed command (not with --quiet)."""
        print(f"[note] {msg}", flush=True)
        if fb.speak:
            fb.say(msg)
            return
        if cue:
            fb.cue(cue)
        if cue == "error":
            fb.say_failure(msg)

    from . import custom, desktops

    def commands_problem(bad: list[str]) -> None:
        print(f"[note] your commands file {custom.COMMANDS_FILE} has a problem; the last working commands stay in use:")
        for b in bad[:5]:
            print(f"        {b}")
        tell("Your commands file has a problem, so I kept the commands that worked. See the terminal.")

    for llm in {id(x): x for x in (agent.llm, getattr(agent.toolbox, "llm", None)) if x is not None}.values():
        voice = getattr(llm, "for_voice", None)
        if voice is not None:
            voice()  # short model timeouts: the microphone is not read while the model is thinking
    from .config import VOICE_BUDGET_S

    agent.budget_s = VOICE_BUDGET_S
    mic = stream or BlockStream()
    if hasattr(mic, "on_problem"):
        mic.on_problem = lambda m: tell(m, "ok" if m.endswith("back.") else "error")
    old_hooks = custom.on_problem, desktops.on_progress
    custom.on_problem = commands_problem
    desktops.on_progress = lambda m: tell(m, "")  # no cue: a chime half-way through would sound like "done"
    service = _start_alerts(agent, fb, args)
    try:
        if not custom.load():  # check the commands file now, so a typo is heard at startup and not at the first phrase
            print(f"[note] {NO_COMMANDS_HINT}")
        run_listener(mic, Segmenter(), ctl, stop, show, alerts=service)
    except KeyboardInterrupt:
        stop.set()
    except MicError as e:
        print(f"Cannot listen: {e}")
        return 1
    finally:
        custom.on_problem, desktops.on_progress = old_hooks
        if service is not None:
            service.stop.set()
    return 0


def _start_alerts(agent: Agent, fb, args: argparse.Namespace):
    """Agent alerts (alerts.py) for this listener, unless --no-alerts or JARVIS_ALERTS=off. Returns the running
    service or None. Without the hooks installed nothing ever arrives, so it costs one stat a second."""
    import queue

    from . import alerts

    if getattr(args, "no_alerts", False) or alerts.alerts_disabled():
        return None
    board = alerts.AlertBoard()
    watcher = alerts.AlertWatcher(board=board, quiet=alerts.parse_quiet(os.environ.get("JARVIS_ALERT_QUIET", "")))
    agent.toolbox.alerts = board
    return alerts.AlertService(watcher, alerts.AlertSpeaker(fb, queue.Queue(maxsize=20), board=board)).start()


def main(
    argv: list[str] | None = None,
    stt: Transcriber | None = None,
    recorder: Recorder | None = None,
    stream: BlockStream | None = None,
) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] == ["notify-hook"]:  # run by Claude Code / codex hooks: exit 0 and print nothing, whatever happens
        from .alerts import hook_main

        if len(raw) not in (2, 3):  # claude: the JSON comes on stdin; codex: as the one argument after "codex"
            return 0
        return hook_main(raw[1], raw[2:], sys.stdin)
    if raw[:1] == ["hooks"]:  # jarvis hooks status|install|uninstall [--write]: agent alerts from Claude Code / codex
        from .hooks import hooks_cli

        return hooks_cli(raw[1:])
    if raw[:1] == ["history"]:  # jarvis history: the last commands from the activity log (names and ok, never text)
        from .history import history_cli

        return history_cli(raw[1:])
    if raw[:1] == ["command"]:  # jarvis command add|list|remove|test: your own spoken commands
        return _custom_cli(raw[1:])
    if raw[:1] == ["terminal-keys"]:  # jarvis terminal-keys list|allow|deny|reset: Return and digits in terminals
        from .screen.keys import terminal_keys_cli

        return terminal_keys_cli(raw[1:])
    p = argparse.ArgumentParser(prog="jarvis", epilog=AUDIO_HELP)
    p.add_argument("command", nargs="*", help="a command to run, 'doctor', 'trust', 'set-endpoint' or 'command'")
    p.add_argument("--dry-run", action="store_true", help="print actions instead of executing them")
    p.add_argument("--offline", action="store_true", help="router only; never call the model")
    p.add_argument("--wav", metavar="FILE", help="transcribe this audio file and run it as the command")
    p.add_argument("--ptt", action="store_true", help="push-to-talk from the microphone (Enter to start/stop)")
    p.add_argument("--listen", action="store_true", help="hands-free: always listening, wake phrase, dictation")
    p.add_argument("--wake", default=DEFAULT_WAKE, help=f"wake word for --listen (default: {DEFAULT_WAKE})")
    p.add_argument("--session-minutes", type=float, default=DEFAULT_SESSION_MIN, metavar="N",
                   help="--listen: after the wake word, simple commands need no wake word for N minutes "
                        f"(default {DEFAULT_SESSION_MIN:g}; 0 = always say it)")
    p.add_argument("--no-wake", action="store_true", help="--listen without a wake word (any speech is a command)")
    p.add_argument("--speak", action="store_true",
                   help="also read successful replies aloud (failures are spoken by default)")
    p.add_argument("--quiet", action="store_true", help="no sound at all: no cues, no spoken failures")
    p.add_argument("--no-alerts", action="store_true",
                   help="--listen: do not watch for Claude Code / codex alerts (also: JARVIS_ALERTS=off)")
    p.add_argument("--force", action="store_true", help="set-endpoint: save even if the new endpoint fails the check")
    p.add_argument("--yes", action="store_true", help="set-endpoint: do not ask before testing a new host")
    p.add_argument(
        "--show-heard",
        action="store_true",
        help=plat.pick("--listen: print ignored speech to stdout (Jarvis does not store it; a launchd log or redirect "
                       "would)", "--listen: print ignored speech to stdout (Jarvis does not store it; a systemd "
                       "journal or redirect would)"),
    )
    p.add_argument("--no-boost", action="store_true", help="do not bias speech recognition toward known names")
    p.add_argument("--vision", action="store_true",
                   help=plat.pick("sends a screenshot of the front window to your model, needs Screen Recording",
                                  "sends a screenshot of the front window to your model, needs a capture tool "
                                  "(the desktop portal on GNOME, grim on other Wayland "
                                  "desktops, scrot or imagemagick on X11)"))
    p.add_argument("--no-screen", action="store_true", help="refuse every 'click ...' command (no screen reading)")
    p.add_argument("--keep-warm", type=float, default=300.0, metavar="SECONDS",
                   help="re-prime the model's prompt cache after this much idle time (0 = off)")  # fmt: skip
    a = p.parse_args(argv)
    text = " ".join(a.command).strip()
    if text == "doctor":
        return doctor()
    if a.command and a.command[0] == "trust":
        return _trust(a.command[1:])
    if a.command and a.command[0] == "set-endpoint":
        return _set_endpoint(a.command[1:], check=not a.force, ask=not a.yes)
    if not (text or a.wav or a.ptt or a.listen):
        p.print_usage()
        return 2
    llm = None
    if not a.offline:
        try:
            llm = LLMClient(load_config())
        except ConfigError as e:
            print(f"(model disabled: {e})", file=sys.stderr)
        else:
            try:
                fallback = load_fallback()
                if fallback is not None:
                    llm = FallbackLLM(llm, LLMClient(fallback))
            except ConfigError as e:
                print(f"(fallback disabled: {e}; primary unaffected)", file=sys.stderr)
    if a.vision:
        os.environ["JARVIS_SCREEN_VISION"] = "1"  # read by Toolbox.screen when it builds the controller
    from .screen.trust import TrustStore

    toolbox = Toolbox(dry_run=a.dry_run, screen=_ScreenOff() if a.no_screen else None, trust=TrustStore())
    toolbox.wake = a.wake  # typed and push-to-talk prompts name the wake word in use (--listen sets its own)
    agent = Agent(llm, toolbox, confirm=_ask_yes_no)
    if a.listen or a.ptt:
        if stt is None:
            from .vocab import vocabulary_source

            # rebuilt when commands.json changes: a phrase you add is boosted from the next utterance on
            try:
                stt = make_transcriber(vocabulary=None if a.no_boost else vocabulary_source(a.wake))
            except VoiceConfigError as exc:
                print(f"jarvis: {exc}", file=sys.stderr)
                return 2
        _warm_everything(agent, stt, llm is not None, a.keep_warm)
        if a.listen:
            return _listen(agent, stt, a, stream)
        return _push_to_talk(agent, stt, recorder or Recorder())
    if a.wav:
        try:
            text = (stt or make_transcriber()).transcribe_file(a.wav)
        except VoiceConfigError as exc:
            print(f"jarvis: {exc}", file=sys.stderr)
            return 2
        print(f"heard: {text!r}")
        if not text:
            return 1
    return 0 if _run(agent, text) else 1


if __name__ == "__main__":
    raise SystemExit(main())
