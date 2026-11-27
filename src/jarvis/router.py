"""Deterministic fast path: map common spoken commands straight to a tool call, no LLM.

Reliability and latency: the commonest commands never wait on (or get mangled by) a model. Anything the
patterns don't match returns None and falls through to the LLM agent.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from typing import Any

from .apps import installed_apps
from .custom import find as find_custom
from .custom import find_phrased, find_soft, project_and
from .custom import load as load_custom
from .desktops import parse_desktop_command
from .screen.keys import parse_chord
from .sessions import parse_session_command
from .terminals import parse_tab_command
from .tools import BUILTIN_SITES, FOLDERS, get_sites
from .windows import parse_window_command

# whole words only: never inside names like the-verge.com or hey.com
# "desktop computer" is a thing, not a desktop plus the old wake word, so "computer" survives right after "desktop".
_FILLER = re.compile(r"(?<![\w.-])(?:please|can you|could you|hey|(?<!desktop )computer|the|my|now)(?![\w.-])")
# \s*, not \s+: real STT sometimes emits "OpenGithub.com". Safe because only known targets ever match.
# Tenses too: speech-to-text can produce "opened down notes" for "open the notes".
_OPEN = re.compile(r"^(?:opening|opened|opens|open|launching|launched|launch|starting|started|start)\s*(?P<what>.+)$")
_SWITCH = re.compile(
    r"^(?:(?:switch to|go to|take me to|bring up|pull up|jump to|focus)\s+(?P<what>.+?)(?P<tab>\s+tab)?"
    r"|show\s+(?P<shown>.+?)\s+tab)$"
)
_DOMAIN = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|ai|dev|app)(?:/\S*)?")
# Spellings speech-to-text produces for site names
_SITE_ALIASES = {"google mail": "gmail", "g mail": "gmail", "linked in": "linkedin", "git hub": "github",
                 "you tube": "youtube", "hackernews": "hacker news", "x": "twitter", "google calendar app": "calendar"}
_HESITATIONS = frozenset({"uh", "uhm", "um", "er", "erm", "ah", "hmm"})  # "um, desktop two": the comma made it a step
_SPLIT = re.compile(r",|;|\.\s+|\band then\b|\bthen\b|\band\b|\bplus\b|\balso\b", re.I)
_VERB = re.compile(
    r"^(opening|opened|opens|open|launching|launched|launch|starting|started|start)\b"
    r"|^(switch to|go to|take me to|bring up|pull up|jump to|focus)\b"
)
# Stray words the recogniser puts between the verb and the name ("opened DOWN notes" for "open the notes").
_STRAY = {"down", "up", "on", "in", "at", "to", "a", "an", "this", "that", "of", "for", "it"}
# Fuzzy matching may only land on these (plus sites, aliases and folders). Any other installed app opens by its exact
# name (or plural/singular) only, so a near-miss can never launch an IDE, a shell, a database tool, a password manager
# or anything else not listed here. Safer than trying to list every dangerous app.
FUZZY_SAFE_APPS = frozenset({
    "safari", "notes", "calendar", "contacts", "maps", "messages", "mail", "photos", "music", "podcasts", "tv", "news",
    "stocks", "weather", "clock", "calculator", "reminders", "preview", "pages", "numbers", "keynote", "facetime",
    "freeform", "books", "home", "voice memos", "textedit", "finder", "app store", "spotify", "slack", "telegram",
    "whatsapp", "zoom", "zoom.us", "discord", "notion", "figma", "obsidian", "vlc", "firefox", "brave browser",
    "microsoft word", "microsoft excel", "microsoft powerpoint", "microsoft outlook", "microsoft teams", "signal",
    "skype", "steam", "dropbox", "google chrome", "chrome", "google drive", "evernote", "bear", "things", "todoist",
})  # fmt: skip
FUZZY_CUTOFF = 0.85
FUZZY_MIN_LEN = 5  # shorter words are too easy to hit by accident; sensitive apps are banned from fuzzy matching anyway
# Apps that can run code, change security settings or expose secrets. They open only on an exact (or plural) name,
# never by near-miss, so a mis-heard or ambient word can never launch them.
SENSITIVE_APPS = frozenset({
    "terminal", "iterm", "iterm2", "script editor", "automator", "shortcuts", "passwords", "system settings",
    "system preferences", "activity monitor", "console", "disk utility", "keychain access", "terminal.app",
    "alacritty", "kitty", "warp", "wezterm", "ghostty", "hyper", "tabby", "docker", "docker desktop", "screen sharing",
    "remote desktop", "microsoft remote desktop", "vnc viewer", "teamviewer", "anydesk", "xcode", "instruments",
    "x11", "xquartz", "network utility", "wireless diagnostics", "boot camp assistant",
})  # fmt: skip
MAX_STEPS = 6
_APP_ALIASES = {"chrome": "Google Chrome", "browser": "Google Chrome", "safari": "Safari", "notes": "Notes",
                "terminal": "Terminal", "finder": "Finder", "mail": "Mail", "slack": "Slack",
                "calendar app": "Calendar", "messages": "Messages", "spotify": "Spotify"}


@dataclass(frozen=True)
class Route:
    tool: str
    args: dict[str, Any]
    fallback: Route | None = None  # tried if this call reports failure (e.g. tab not open -> open the site)


def normalize(text: str) -> str:
    t = re.sub(r"[^\w\s./-]", " ", text.lower())
    t = re.sub(r"(?<!\w)\.+|\.+(?!\w)", " ", t)  # sentence-final periods from STT; keep dots inside github.com
    t = re.sub(r"\s+", " ", t)
    t = _FILLER.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip()


# Built-in site names that are also the name of the SAME product's Mac app: when that app is installed, "open claude"
# opens it ("open claude.ai" stays the site; your own sites.json entry still wins). Not "calendar", "maps" or "docs":
# there the site is Google's and the app is Apple's, a different thing.
APP_BEATS_SITE = frozenset({"claude", "chatgpt"})
_APP_SUFFIX = re.compile(r"(?P<name>.+?) (?P<kind>desktop app|desktop application|desktop|app|application)")


def _resolve_open(what: str, sites: dict[str, str], apps: dict[str, str]) -> Route | None:
    """Turn the spoken target of "open ..." into a route, or None if it is not something we know."""
    what = what.strip()
    if what in _APP_ALIASES:  # exact alias first, so "calendar app" is the Calendar app
        return Route("open_app", {"name": _APP_ALIASES[what]})
    words = what.split()
    while len(words) > 1 and words[0] in _STRAY:
        words.pop(0)
    what = " ".join(words)
    if what in apps and what not in sites:  # an app whose own name ends in "app" or "desktop" ("github desktop")
        return Route("open_app", {"name": apps[what]})
    m = _APP_SUFFIX.fullmatch(what)
    if m:  # "claude app", "claude desktop": the installed app, never the site or the Desktop folder
        name = _SITE_ALIASES.get(m.group("name"), m.group("name"))
        if name in apps:
            return Route("open_app", {"name": apps[name]})
        if m.group("kind").startswith("desktop"):
            return None  # not installed: let the model say so instead of opening claude.ai and the Desktop folder
    for suffix in (" app", " application", " folder"):
        what = what.removesuffix(suffix).strip()
    what = _SITE_ALIASES.get(what, what)
    if what in APP_BEATS_SITE and what in apps and sites.get(what) == BUILTIN_SITES.get(what):
        return Route("open_app", {"name": apps[what]})  # the installed app beats the built-in site of the same name
    return _exact(what, sites, apps) or _fuzzy(what, sites, apps)


def _exact(what: str, sites: dict[str, str], apps: dict[str, str]) -> Route | None:
    if what in sites:
        return Route("open_url", {"url": sites[what]})
    if what in _APP_ALIASES:
        return Route("open_app", {"name": _APP_ALIASES[what]})
    folder = what[:-1] if what.endswith("s") and what[:-1] in FOLDERS else what  # "download" / "downloads"
    if folder in FOLDERS:
        return Route("open_folder", {"name": folder})
    if what in apps:
        return Route("open_app", {"name": apps[what]})
    if _DOMAIN.fullmatch(what):
        return Route("open_url", {"url": f"https://{what}"})
    return None


def _fuzzy(what: str, sites: dict[str, str], apps: dict[str, str]) -> Route | None:
    """Plurals and near-misses of KNOWN names only ("finders" -> Finder, "linkdin" -> LinkedIn). Never invents a
    target: the result is always one of the sites, apps or folders already listed."""
    if len(what.split()) > 3 or "." in what or len(what) < 4:
        return None
    if what.endswith("s") and (r := _exact(what[:-1], sites, apps)):
        return r  # a plural of an exact name ("finders"); fine even for sensitive apps
    if not what.endswith("s") and (r := _exact(what + "s", sites, apps)):
        # The singular of an exact name ("open note" -> Notes), but not for sensitive apps:
        # "open password" is a near-miss of Passwords, not a request for it.
        if not (r.tool == "open_app" and r.args["name"].lower() in SENSITIVE_APPS):
            return r
    if len(what) < FUZZY_MIN_LEN:
        return None
    pool = sorted(
        (set(sites) | set(_SITE_ALIASES.values()) | set(_APP_ALIASES) | (set(apps) & FUZZY_SAFE_APPS) | set(FOLDERS))
        - SENSITIVE_APPS
        - {a.lower() for a in _APP_ALIASES.values() if a.lower() in SENSITIVE_APPS}
    )
    pool = [n for n in pool if n[:1] == what[:1] and n not in SENSITIVE_APPS]  # same first letter: no wild guesses
    close = difflib.get_close_matches(what, pool, n=1, cutoff=FUZZY_CUTOFF)
    if not close:
        return None
    hit = _exact(close[0], sites, apps)
    if hit and hit.tool == "open_app" and hit.args["name"].lower() in SENSITIVE_APPS:
        return None
    return hit


def _custom_route(hit, **marks: str) -> Route:
    """run_custom for one of your phrases. "claude in jarvis" also carries the project's NAME (never a path): the tool
    looks the folder up in your file when it runs."""
    args = {"name": hit.phrase, **marks}
    if getattr(hit, "in_project", ""):
        args["project"] = hit.in_project
    return Route("run_custom", args)


def route(utterance: str, sites: dict[str, str] | None = None, apps: dict[str, str] | None = None,
          custom: dict | None = None) -> Route | None:
    sites = get_sites() if sites is None else sites
    apps = installed_apps() if apps is None else apps
    t = normalize(utterance)
    if not t:
        return None
    if _my_commands(utterance):
        return Route("list_my_commands", {})
    mine = load_custom() if custom is None else custom
    hit = find_custom(t, mine, normalize, exact_only=True) if mine else None  # your exact phrase wins over built-ins
    if hit is not None:
        return _custom_route(hit)
    got = _route_builtin(t, sites, apps)
    if got is None and mine:  # "open codex": your exact phrase after open/start/launch, when no app or site claimed it
        soft = find_soft(t, mine, normalize)
        if soft is not None:
            return _custom_route(soft, soft="yes")  # exact, but the open window refuses it
    if got is None and mine:  # "new claude", "fire up codex": a new-window run entry said another common way
        phrased = find_phrased(t, mine, normalize)
        if phrased is not None:
            return _custom_route(phrased, phrased="yes")  # exact once rewritten; the open window refuses it
    if got is None and mine:  # a near miss of your phrase counts only when nothing built in understood the sentence
        near = find_custom(t, mine, normalize)
        if near is not None:  # "loose": heard close to, not exactly, your phrase (the window and Return refuse those)
            return _custom_route(near, loose="yes")
    return got


def _route_builtin(t: str, sites: dict[str, str], apps: dict[str, str]) -> Route | None:
    quick = _quick(t, apps)  # before "open ...": "open new tab" is a tab command, not an app named "new tab"
    if quick is not None:
        return quick
    m = _OPEN.match(t)
    if m:
        what = m.group("what")
        if _DOMAIN.fullmatch(t):
            # "openai.com" is a site, but "OpenGithub.com" is speech-to-text gluing "open" to "github.com". Treat the
            # verb as glued only when the rest starts with a name we know.
            if re.match(r"^(?:open|opened|opens|opening|launch|launched|start|started)\S", t) and (
                what.split(".")[0] not in sites and what.split(".")[0] not in _SITE_ALIASES.values()
            ):
                return Route("open_url", {"url": f"https://{t}"})
        return _resolve_open(what, sites, apps)  # None = unknown target: let the LLM decide
    m = _SWITCH.match(t)
    if m:
        what = (m.group("what") or m.group("shown") or "").strip()
        said_tab = bool(m.group("tab")) or m.group("shown") is not None
        if not what or len(what.split()) > 4:
            return None
        what = _SITE_ALIASES.get(what, what)
        if not said_tab and what not in sites:  # "switch to finder": an app, not a tab
            app = _APP_ALIASES.get(what) or apps.get(what)
            if app:
                return Route("open_app", {"name": app})
        if what in _APP_ALIASES:  # "switch to the chrome tab" is not a tab called chrome
            return None
        if not said_tab and what not in sites and not _DOMAIN.fullmatch(what):
            return None  # "take me to church", "pull up a chair": not a tab request, so not ours to guess
        if what in sites:
            fb = Route("open_url", {"url": sites[what]})
        elif _DOMAIN.fullmatch(what):
            fb = Route("open_url", {"url": f"https://{what}"})
        else:
            fb = None
        return Route("switch_tab", {"query": what}, fallback=fb)
    return None


_NUM = r"\d{1,3}|zero|ten|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred"
_VOL_SET = re.compile(rf"^(?:set )?volume (?:to |at )?(?P<n>{_NUM})(?: percent)?$")
_VOL_STEP = re.compile(
    r"^(?:turn )?volume (?P<d>up|down)$|^turn (?:it |volume )?(?P<d2>up|down)$|^(?P<d3>louder|quieter)$"
)
_MUTE = re.compile(r"^(?P<m>mute|unmute)(?: sound| audio| volume)?$")
_TAB_ACTIONS = [  # "new tab" / "close tab" are tab_nav (terminals.parse_tab_command, checked first)
    (re.compile(r"^(?:reload|refresh)(?: this| that)?(?: page| tab)?$"), "reload"),
    (re.compile(r"^(?:go|navigate) back$"), "back"),
]
_HELP = re.compile(
    r"^(?:(?:what )?(?:can|do) (?:i|you)(?: say| do| help)?(?: with)?|what do(?: you do)?|help(?: me)?|"
    r"show commands|list commands|what commands(?: do you have)?|what are the commands|"
    r"how do (?:i|you) (?:use|work)(?: this| it)?)$"
)
# "what did you do": a read-only account of the last few commands (the activity log). Whole utterance only.
_WHAT_DID = re.compile(r"^what (?:did you(?: just)? do|was that)$")
_HELP_TOPIC = re.compile(
    r"^(?:help|how do i use|how do (?:i|you) work)(?: with| for| on)? (?P<a>desktops?|terminals?|tabs?|windows?|edits?"
    r"|editing)$|^(?P<b>desktops?|terminals?|tabs?|windows?|edits?|editing) help$"
)
_HELP_TOPICS = {"editing": "edit"}
# "list my commands": "my" is a filler word that normalize() drops ("list commands" is the general help), so this is
# matched on the words as said, before normalising.
_MY_COMMANDS = re.compile(
    r"^(?:(?:hey|ok|okay|please|can you|could you)\s+)*(?:(?:list|show|read|say|tell me|read out|what are|which are)"
    r"(?:\s+me)?(?:\s+all)?\s+)?(?:all\s+)?my\s+(?:own\s+|custom\s+|voice\s+)?(?:commands|phrases)(?:\s+please)?$"
)
# Terminal keys (tools.Toolbox.terminal_key / press_keys): whole utterance only, so "stop it, I said" or "cancel that
# meeting" stay ordinary speech. Ctrl-C: "interrupt", "cancel that", "stop it", "stop claude". Escape (Claude Code's
# interrupt): "escape", "press escape". Return and digits answer prompts, and only if the user turned them on.
_INTERRUPT = re.compile(
    r"^(?:interrupt(?: it| that| this| claude| codex| command| run| process)?"
    r"|(?:cancel|stop|abort|kill) (?:it|that|this|claude|codex|command|run|process"
    r"|(?:that|this|current|running) (?:command|run|job|process))"
    r"|(?:send|hit) (?:control|ctrl) c|(?:control|ctrl) c)$"
)
_ESCAPE = re.compile(r"^(?:(?:hit|tap|send) )?(?:escape|esc)(?: key)?$")
_ENTER = re.compile(r"^(?:hit|tap|send) (?:enter|return)(?: key)?$")
_DIGIT_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
                "eight": "8", "nine": "9"}  # fmt: skip
_PRESS_DIGIT = re.compile(r"^(?:press|hit) (?P<what>(?:number |option )?(?P<n>[1-9]|one|two|three|four|five|six|seven"
                          r"|eight|nine))$")
_YES = re.compile(r"^(?:yes|yeah|yep)$")
_NEW_TERMINAL = re.compile(
    r"^(?:(?:open|start|launch|make|create|give me)\s+)?(?:a\s+|another\s+)?new\s+(?:(?:terminal|shell)"
    r"|(?P<app>iterm ?2?|i term ?2?)(?:\s+terminal)?)(?:\s+window)?$"
)


def _terminal_key_route(t: str) -> Route | None:
    if _INTERRUPT.match(t):
        return Route("terminal_key", {"key": "ctrl+c"})
    if _ESCAPE.match(t):
        return Route("press_keys", {"chord": "escape"})  # escape elsewhere too; press_keys allows it in terminals
    if _ENTER.match(t):
        return Route("press_keys", {"chord": "return"})
    m = _PRESS_DIGIT.match(t)
    if m:  # in a terminal: the digit key (opt-in); anywhere else: the click "press one" always was
        n = m.group("n")
        return Route("terminal_key", {"key": _DIGIT_WORDS.get(n, n), "or_click": m.group("what")})
    if _YES.match(t):  # "1. Yes" in Claude Code's prompts; opt-in, terminals only
        return Route("terminal_key", {"key": "1"})
    return None


def _my_commands(utterance: str) -> bool:
    return bool(_MY_COMMANDS.match(" ".join(re.sub(r"[^a-z0-9 ]+", " ", utterance.lower()).split())))


_CLICK = re.compile(
    r"^(?:clicked|click|clicks|clicking|press|pressed|tap|tapped|hit|push|select|selected|choose)"
    r"(?: on)?\s+(?P<what>.+)$"
)
_KEYS = {"enter", "return", "escape", "esc", "space", "spacebar", "key", "keys", "tab key", "shift", "command",
         "control", "option key", "delete key", "backspace"}  # fmt: skip
VOLUME_STEP = 10
# Whole-utterance only: "scroll through the contract" is not a scroll command and goes to the model.
_SCROLL = re.compile(
    r"^(?:(?P<page>page) (?P<pd>up|down)|scroll (?P<d>up|down)(?: (?P<amt>a lot|lots|more|a bit|a little|a page))?"
    r"|scroll(?: all way)?(?: to)? (?P<end>top|bottom))$"
)
_READ_SCREEN = re.compile(
    r"^(?:what can i click(?: on)?|read screen|what s on screen|what is on screen|whats on screen"
    r"|what controls are there)$"
)
# Keyboard shortcuts, whole utterance only: "select all the files" and "copy the report to bob" are not shortcuts and
# go to the model. "press <words>" is a key chord only if EVERY word is a known modifier or key (keys.parse_chord), so
# "press play" and "press the save button" stay clicks.
_PRESS = re.compile(r"^press (?P<keys>[a-z0-9+-]+(?: [a-z0-9+-]+){0,5})$")
_SHORTCUTS = [
    (re.compile(r"^undo(?: that| this| it)?$"), "cmd+z"),
    (re.compile(r"^copy(?: that| this| it)?$"), "cmd+c"),
    (re.compile(r"^paste(?: that| this| it)?$"), "cmd+v"),
    (re.compile(r"^select all$"), "cmd+a"),
    (re.compile(r"^(?:open )?(?:a )?new window$"), "cmd+n"),
    (re.compile(r"^close (?:this |current |that )?window$"), "cmd+w"),  # the tool asks for a spoken confirm first
]
_REPEAT = re.compile(r"^(?:click (?:it |that )?again|click same (?:thing|one|button) again)$")

# --- everyday commands (parse_everyday): whole utterance only, each phrase exact --------------------------------------
# Counts: "three times", "twice", "3 times". Up to twenty is understood so that "press tab twenty times" is answered
# ("at most 10") instead of becoming a click; the tools refuse anything above MAX_REPEAT and press nothing.
_COUNT_WORDS = {"one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4, "five": 5, "six": 6,
                "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15,
                "twenty": 20}  # fmt: skip
_CNT = r"(?:[1-9]\d?|" + "|".join(_COUNT_WORDS) + ")"
_TIMES = rf"(?: (?:(?P<n>{_CNT}) times|(?P<twice>twice|thrice)))"
_SNAP = re.compile(
    r"^(?:(?:snap|move|put)(?: this| current)?(?: window| it)?(?: to| on| onto)? )?(?P<side>left|right) half"
    r"(?: of screen)?$|^snap(?: this)?(?: window)? (?P<side2>left|right)$"
)
_MAXIMIZE = re.compile(r"^(?:maximi[sz]e(?: this| current)?(?: window)?|fill(?: whole| entire)? screen)$")
_RESTORE = re.compile(r"^restore(?: this| current)? window(?: size)?$")
_MINIMIZE = re.compile(r"^minimi[sz]e(?: this| current)?(?: window)?$")
_HIDE = re.compile(r"^hide (?P<what>[a-z0-9][a-z0-9 .&+'-]{0,40})$")
_HIDE_FRONT = {"this app", "app", "this", "current app", "front app", "this application"}
_EDIT_SHORTCUTS = [
    (re.compile(r"^cut(?: that| this| it)?$"), "cmd+x"),
    (re.compile(r"^redo(?: that| this| it)?$"), "cmd+shift+z"),
    (re.compile(r"^paste (?:as plain text|as text|without formatting|and match style)$"), "cmd+opt+shift+v"),
]
_EDIT_WORDS = re.compile(
    rf"^(?P<verb>select|delete) (?P<dir>previous|last|next) (?:(?P<n>{_CNT}) )?words?$"
)
_EDIT_LINE = [
    (re.compile(r"^(?:go to |jump to |move to )?end of line$"), "line_end"),
    (re.compile(r"^(?:go to |jump to |move to )?(?:start|beginning) of line$"), "line_start"),
    (re.compile(r"^select(?: this| current| whole| entire)? line$"), "select_line"),
]
_AGAIN = re.compile(
    rf"^(?:do (?:that|it|this) again|repeat (?:that|it|this|last command)|again|one more time){_TIMES}?$"
)
_PRESS_TIMES = re.compile(rf"^press (?P<keys>[a-z0-9+-]+(?: [a-z0-9+-]+){{0,5}}?){_TIMES}$")
_SCROLL_TIMES = re.compile(rf"^(?:scroll (?P<d>up|down)|page (?P<pd>up|down)){_TIMES}$")
_TAB_TIMES = re.compile(rf"^(?P<what>next|previous) (?P<kind>tab|pane){_TIMES}$")


def _count(m: re.Match) -> str:
    if m.group("twice"):
        return "2" if m.group("twice") == "twice" else "3"
    n = m.group("n")
    return str(_COUNT_WORDS.get(n, n)) if n else "1"


def parse_everyday(t: str, apps: dict[str, str] | None = None) -> Route | None:
    """Window snapping, minimize and hide, edit shortcuts, text editing, counted presses and "do that again". `t` is a
    normalised utterance; the WHOLE of it must be one of these phrases. None for everything else. The tools judge the
    counts (at most MAX_REPEAT), the front app and the key policy; this only reads the words."""
    m = _SNAP.match(t)
    if m:
        return Route("snap_window", {"where": m.group("side") or m.group("side2")})
    if _MAXIMIZE.match(t):
        return Route("snap_window", {"where": "full"})
    if _RESTORE.match(t):
        return Route("snap_window", {"where": "restore"})
    if _MINIMIZE.match(t):
        return Route("minimize_window", {})
    m = _HIDE.match(t)
    if m:
        what = m.group("what").strip()
        if what in _HIDE_FRONT:
            return Route("hide_app", {"name": ""})
        what = what.removesuffix(" app").removesuffix(" application").strip()
        name = _APP_ALIASES.get(what) or (apps or {}).get(what)
        return Route("hide_app", {"name": name}) if name else None  # an app we know, never a guess
    for rx, spec in _EDIT_SHORTCUTS:
        if rx.match(t):
            return Route("press_keys", {"chord": spec})
    m = _EDIT_WORDS.match(t)
    if m:
        n = m.group("n")
        if m.group("verb") == "delete" and m.group("dir") == "next":
            return None  # not offered: deleting forward is not asked for and is easy to mishear
        action = f"{m.group('verb')}_{'next' if m.group('dir') == 'next' else 'prev'}_word"
        return Route("edit_text", {"action": action, "times": str(_COUNT_WORDS.get(n, n)) if n else "1"})
    for rx, action in _EDIT_LINE:
        if rx.match(t):
            return Route("edit_text", {"action": action, "times": "1"})
    m = _AGAIN.match(t)
    if m:
        return Route("repeat_last", {"times": _count(m)})
    m = _PRESS_TIMES.match(t)
    if m and (chord := parse_chord(m.group("keys"))) is not None:
        return Route("press_keys", {"chord": chord.spec, "times": _count(m)})
    m = _SCROLL_TIMES.match(t)
    if m:
        page = m.group("pd") is not None
        return Route("scroll", {"direction": m.group("pd") or m.group("d"), "amount": "page" if page else "small",
                                "times": _count(m)})  # fmt: skip
    m = _TAB_TIMES.match(t)
    if m:
        action = f"{'next' if m.group('what') == 'next' else 'prev'}_{m.group('kind')}"
        return Route("tab_nav", {"action": action, "times": _count(m)})
    return None


def _quick(t: str, apps: dict[str, str] | None = None) -> Route | None:
    """Volume and Chrome-tab commands. Matched on the whole utterance, so they cannot swallow longer sentences."""
    m = _VOL_SET.match(t)
    if m:
        return Route("set_volume", {"level": m.group("n")})
    m = _VOL_STEP.match(t)
    if m:
        up = (m.group("d") or m.group("d2") or m.group("d3")) in ("up", "louder")
        return Route("volume_step", {"delta": str(VOLUME_STEP if up else -VOLUME_STEP)})
    m = _MUTE.match(t)
    if m:
        return Route("mute", {"state": "on" if m.group("m") == "mute" else "off"})
    if _HELP.match(t):
        return Route("show_help", {})
    if _WHAT_DID.match(t):
        return Route("what_did_you_do", {})
    m = _HELP_TOPIC.match(t)
    if m:
        word = m.group("a") or m.group("b")
        return Route("show_help", {"topic": _HELP_TOPICS.get(word, word.rstrip("s"))})
    term = _terminal_key_route(t)  # "interrupt", "press escape", "press one", "yes": the tool checks the front app
    if term is not None:
        return term
    m = _NEW_TERMINAL.match(t)  # "new terminal window", "open a new iterm window": wake word only (not ambient)
    if m:
        return Route("new_terminal_window", {"app": "iterm" if m.group("app") else ""})
    tab = parse_tab_command(t)  # "next tab", "tab three", "new tab", "split", "close tab": tab_nav reads the front app
    if tab is not None:
        return Route("tab_nav", {"action": tab[0], **({"n": str(tab[1])} if tab[1] else {})})
    for rx, action in _TAB_ACTIONS:
        if rx.match(t):
            return Route("chrome_tab", {"action": action})
    m = _SCROLL.match(t)
    if m:
        if m.group("end"):
            return Route("scroll", {"direction": "up" if m.group("end") == "top" else "down", "amount": "end"})
        if m.group("page"):
            return Route("scroll", {"direction": m.group("pd"), "amount": "page"})
        amt = m.group("amt") or ""
        size = "large" if amt in ("a lot", "lots") else "page" if amt in ("more", "a page") else "small"
        return Route("scroll", {"direction": m.group("d"), "amount": size})
    if _READ_SCREEN.match(t):
        return Route("read_screen", {})
    if _REPEAT.match(t):
        return Route("repeat_click", {})
    every = parse_everyday(t, apps)  # "left half", "redo", "delete previous three words", "press tab twice", "again"
    if every is not None:
        return every
    for rx, spec in _SHORTCUTS:
        if rx.match(t):
            return Route("press_keys", {"chord": spec})
    sess = parse_session_command(t)  # "switch to the claude terminal", "next claude": before the title match below
    if sess is not None:
        return Route(sess[0], sess[1])
    desk = parse_desktop_command(t, apps)  # "desktop two", "next desktop", "put each terminal on its own desktop"
    if desk is not None:
        return Route(desk[0], desk[1])
    win = parse_window_command(t, apps)  # "arrange the terminals", "next terminal", "list terminals"
    if win is not None:
        return Route(win[0], win[1])
    m = _PRESS.match(t)
    if m and (chord := parse_chord(m.group("keys"))) is not None:
        return Route("press_keys", {"chord": chord.spec})
    m = _CLICK.match(t)
    if m:  # a control in the front window; key presses ("press enter") are not clicks and are left alone
        what = m.group("what").strip()
        if what not in _KEYS and len(what.split()) <= 6 and not re.fullmatch(r"(?:all|everything|up|down)", what):
            return Route("click", {"target": what})
    return None


_OPEN_VERBS = {"opening", "opened", "opens", "open", "launching", "launched", "launch", "starting", "started", "start"}


def _known_sequence(words: list[str], sites: dict[str, str], apps: dict[str, str]) -> list[str] | None:
    """Split "gmail linkedin google calendar" into known names, longest match first; None if any word is left over."""
    names = set(sites) | set(_SITE_ALIASES) | set(_APP_ALIASES) | set(apps) | set(FOLDERS)
    if len(words) > 1 and words[-1] in ("desktop", "app", "application"):
        return None  # "claude desktop" names one app, not claude.ai plus the Desktop folder
    out: list[str] = []
    i = 0
    while i < len(words):
        for j in range(min(len(words), i + 3), i, -1):
            cand = " ".join(words[i:j])
            if cand in names:
                out.append(cand)
                i = j
                break
        else:
            return None
    return out


def describe(routes: list[Route]) -> str:
    """A short, structured description of what a spoken command did, for the activity log: tool names and harmless
    arguments only. For a URL that is the host (never the path or query: they can hold names, ids or tokens); tab
    queries and anything else that could be private are left out."""
    from urllib.parse import urlparse

    parts = []
    for r in routes:
        if r.tool == "open_url":
            parts.append(f"open_url {urlparse(r.args['url']).hostname or ''}")
        elif r.tool in ("open_app", "open_folder", "set_volume", "mute", "chrome_tab", "snap_window", "edit_text"):
            parts.append(f"{r.tool} {next(iter(r.args.values()), '')}".strip())
        elif r.tool == "scroll":
            parts.append(f"scroll {r.args.get('direction', '')} {r.args.get('amount', '')}".strip())
        else:
            parts.append(r.tool)
    return "; ".join(parts)


def is_terminal_key_route(r: Route) -> bool:
    """A step that presses Ctrl-C, Escape, Return or a digit for the program in a terminal."""
    from .screen import keys

    spec = str(r.args.get("chord", ""))
    return r.tool == "terminal_key" or (r.tool == "press_keys"
                                         and (spec in keys.TERMINAL_KEYS_ALWAYS or spec in keys.TERMINAL_KEYS_OPTIONAL))


def route_all(utterance: str) -> list[Route] | None:
    """Split "open gmail, linkedin and github" into steps. Returns None unless EVERY step routes.

    A step with no verb of its own inherits the first step's ("open gmail and linkedin"), and a run of known names
    with no separators ("open gmail linkedin") is split, since speech-to-text often drops commas. All-or-nothing, so
    a sentence that is only partly understood goes to the LLM whole instead of being half-executed.
    """
    sites, apps = get_sites(), installed_apps()
    whole = normalize(utterance)
    if _my_commands(utterance):  # before splitting: "my" would be lost
        return [Route("list_my_commands", {})]
    mine = load_custom()
    hit = find_custom(whole, mine, normalize, exact_only=True) if mine else None
    if hit is not None:  # the whole sentence is one of the user's phrases, even if it holds "and" or "then"
        return [_custom_route(hit)]
    # "click plus", "click save and close": a control's name can hold a separator word. One click, unless a second
    # command clearly follows ("click save then open gmail", "click save, click close").
    follows = r"[,.;]|\bthen\b|\b(?:and|plus|also)\s+(?:click|press|tap|open|go|switch|select|choose)\b"
    if _CLICK.match(whole) and not re.search(follows, utterance.lower()):  # the comma only survives in the original
        single = route(whole, sites, apps)
        if single is not None and single.tool == "click":
            return [single]
    parts = [p for p in (normalize(s) for s in _SPLIT.split(utterance)) if p and p not in _HESITATIONS]
    if len(parts) > 1 and parts[0] in _OPEN_VERBS:  # "open, gmail": a pause after the verb, not two commands
        parts[:2] = [f"{parts[0]} {parts[1]}"]
    if not parts or len(parts) > MAX_STEPS:
        return None
    first = _VERB.match(parts[0])
    verb = first.group(0) if first else None
    routes: list[Route] = []
    for part in parts:
        own = _VERB.match(part)
        v = own.group(0) if own else verb
        r = route(part, sites, apps)
        if r is None and v and not own:
            r = route(f"{v} {part}", sites, apps)
        if r is not None:
            routes.append(r)
            continue
        if v in _OPEN_VERBS:
            body = part[own.end():].strip() if own else part
            seq = _known_sequence(body.split(), sites, apps)
            if seq and len(seq) > 1:
                for name in seq:
                    rr = route(f"open {name}", sites, apps)
                    if rr is None:
                        return None
                    routes.append(rr)
                continue
        return None
    if len(routes) > MAX_STEPS:
        return None
    if len(routes) > 1 and any(is_terminal_key_route(r) for r in routes):
        return None  # a key into a terminal stands alone: "yes, yes, yes" or "next terminal, yes" approves nothing
    if len(routes) > 1 and any(r.tool == "focus_waiting" for r in routes):
        return None  # "go to the waiting one" only ever focuses: nothing may follow it onto an agent's prompt
    if len(routes) > 1 and any(r.tool == "what_did_you_do" for r in routes):
        return None  # an answer about the past, said on its own: not mixed into a list of commands
    if len(routes) > 1 and any(r.tool == "repeat_last" for r in routes):
        return None  # "again and again", "scroll down, do that again": "again" means the last COMMAND, said on its own
    shells = [r for r in routes if r.tool == "run_custom" and getattr(mine.get(r.args["name"]), "kind", "") == "run"]
    if len(shells) > 1:
        return None  # "claude help and claude help": one shell command per sentence, never a burst of them
    return routes


ONE_AT_A_TIME = "One terminal command at a time: say your command on its own, then the rest. I did nothing."


def project_and_hint(utterance: str) -> str | None:
    """ "claude and jarvis" / "claude, and jarvis": speech-to-text often writes "and" (or a comma) for "in". When the
    sentence splits into exactly [your new-window run phrase that takes projects, a project's exact name], this is the
    hint to say instead of "one terminal command at a time". Nothing runs: it is a near miss, so no Return, no tool.
    Call it only when route_all returned None."""
    mine = load_custom()
    if not mine:
        return None
    parts = [p for p in (normalize(s) for s in _SPLIT.split(utterance)) if p and p not in _HESITATIONS]
    if len(parts) != 2:
        return None
    got = project_and(parts[0], parts[1], mine, normalize)
    if got is None:
        return None
    base, proj = got
    return f"Did you mean '{base.phrase} in {proj.phrase}'? Say it with 'in'."


def shell_command_mix(utterance: str) -> bool:
    """A sentence route_all refused that starts with one of your terminal (`run`) phrases or holds two of them:
    "claude help and git status", "codex and claude help". It is answered locally ("one at a time"), never sent to the
    model, and nothing in it runs: the one-run-per-sentence rule stays. Call it only when route_all returned None."""
    mine = load_custom()
    if not mine:
        return False
    parts = [p for p in (normalize(s) for s in _SPLIT.split(utterance)) if p and p not in _HESITATIONS]
    if len(parts) < 2 or len(parts) > MAX_STEPS * 2:
        return False
    sites, apps = get_sites(), installed_apps()
    runs = []
    for i, part in enumerate(parts):
        r = route(part, sites, apps, custom=mine)
        if r is None or r.tool != "run_custom" or r.args.get("loose"):  # a near miss is not your command
            continue
        c = find_custom(part, mine, normalize, exact_only=True) or find_soft(part, mine, normalize) \
            or find_phrased(part, mine, normalize)
        if c is not None and c.kind == "run":
            runs.append(i)
    return bool(runs) and (runs[0] == 0 or len(runs) > 1)
