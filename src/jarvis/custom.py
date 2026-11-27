"""Validated, opt-in custom commands stored in ~/.config/jarvis/commands.json.

Each entry is one of four kinds: run (type a command line into a terminal), keys (press shortcuts), open (a URL, folder
or app) or project (a folder name that "<command> in <project>" starts in). Why the rules are strict:

- run_custom is router-only (see Toolbox.run_custom): the language model can neither see nor call it, so text from a web
  page or a model reply cannot make Jarvis type one of your commands.
- A run entry always needs the wake word: "ambient" is rejected for it. Only keys and open entries may opt in to
  working without the wake word, and only inside the open listening window.
- A run command is a single printable line of at most MAX_RUN_CHARS characters. Return is pressed only with "enter",
  and never when only a near miss of the phrase was heard.
- Keys use the screen key table: a chord it refuses is rejected here, and one that needs a spoken confirm code can only
  stand alone, not in a list.
- An entry with an unknown field is refused whole, never half-applied, because a lost "enter" or "ambient" would change
  when it runs. A broken entry is reported and not used until fixed.
- Project folders must exist and pass directory validation; aliases and project names match exactly, never loosely.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .screen import keys as keymod
from .tools import FOLDERS, check_url

COMMANDS_FILE = Path.home() / ".config" / "jarvis" / "commands.json"
MAX_COMMANDS = 100
MAX_PHRASE_WORDS = 8
MAX_RUN_CHARS = 400
MAX_KEYS = 6
FUZZY_WORD_RATIO = 0.84
FUZZY_MIN_LEN = 5  # shorter words must match exactly: "ten" and "tent" are different commands
TERMINAL_APPS = {
    "terminal": "com.apple.Terminal", "iterm": "com.googlecode.iterm2", "iterm2": "com.googlecode.iterm2",
    "ghostty": "com.mitchellh.ghostty", "alacritty": "org.alacritty", "kitty": "net.kovidgoyal.kitty",
    "wezterm": "com.github.wez.wezterm", "warp": "dev.warp.Warp-Stable", "hyper": "co.zeit.hyper",
    "tabby": "org.tabby",
}  # fmt: skip
APP_LABEL = {"terminal": "Terminal", "iterm": "iTerm", "iterm2": "iTerm", "ghostty": "Ghostty",
             "alacritty": "Alacritty", "kitty": "kitty", "wezterm": "WezTerm", "warp": "Warp", "hyper": "Hyper",
             "tabby": "Tabby"}  # fmt: skip
_RESERVED = re.compile(
    r"^(?:yes|no|ok|okay|cancel|confirm|stop|stop listening|go to sleep|goodnight|good night|that s all|that is all|"
    r"i m done|im done|sleep now|never mind|nevermind)(?: \d+)?$|^(?:confirm|cancel)\b|^\d+$|"
    r"^(?:one|two|three|four|five|six|seven|eight|nine|ten)$"
)
_LEAD_VERBS = re.compile(r"^(?:run|execute|do|use)\s+")  # never mean "open an app": stripped even in an exact match
_DISFLUENCY = re.compile(r"^(?:(?:uh|uhm|um|er|erm|ah|hmm)\s+)+")  # "uh claude help": a pause is no part of the phrase
# "open codex", "launch claude help": your exact phrase after a verb that also opens apps. It counts (as an exact match,
# see find_soft) only when no built-in command understood the sentence, so "open claude" with Claude.app installed
# opens the app, the same as "launch claude" and "start claude"; "claude" alone stays your command.
_SOFT_VERBS = re.compile(r"^(?:open|start|launch)\s+")
MIN_COMPACT = 6  # "stand up" = "standup" only for phrases at least this long once the spaces are gone
MAX_ALIASES = 8
AUTO = "auto"  # "app": "auto": the front terminal, else $JARVIS_TERMINAL, else iTerm2 if installed, else Terminal
ITERM_PATHS = (Path("/Applications/iTerm.app"), Path.home() / "Applications" / "iTerm.app")
# "claude help in iterm": a trailing app after a new-window run phrase (exact phrase or alias only, never a near miss)
_IN_APP = re.compile(r"^(.+?) in (?:(iterm|iterm ?2|i term ?2?)|(terminal|terminal app))$")
_APP_WORD = re.compile(r"(?:iterm|iterm ?2|i term ?2?|terminal|terminal app)")  # a project may not be called this
KINDS = ("run", "keys", "open", "project")
FIELDS = {"run": frozenset({"run", "in", "enter", "app", "aliases", "projects"}),
          "keys": frozenset({"keys", "ambient", "aliases"}),
          "open": frozenset({"open", "ambient", "aliases"}),
          "project": frozenset({"project", "aliases"})}  # fmt: skip
ALL_FIELDS = frozenset().union(*FIELDS.values())
MAX_PATH_CHARS = 1024


@dataclass(frozen=True)
class Custom:
    phrase: str  # as stored (lower case, single spaces)
    kind: str  # "run" | "keys" | "open"
    value: str = ""  # run: the command line; open: a URL, a folder name or an app name
    chords: tuple[str, ...] = ()  # keys: canonical chord specs, in order
    enter: bool = False  # run: press Return after typing
    where: str = "front"  # run: "front" (the terminal that is in front) or "new" (a new window of `app`)
    app: str = "terminal"  # run, where == "new": which terminal app (a key of TERMINAL_APPS, or "auto")
    ambient: bool = False  # keys/open: also works without the wake word inside the open window
    aliases: tuple[str, ...] = ()  # other exact phrases for this entry ("cloud help"); never matched loosely
    projects: bool = False  # run, where == "new": also answers "<phrase> in <project>"
    in_project: str = ""  # a match only: the project NAME that was said ("claude in jarvis"), never a path

    @property
    def bundle(self) -> str:
        return TERMINAL_APPS.get(self.app, "com.apple.Terminal")

    @property
    def summary(self) -> str:
        """One line for `jarvis command list`: what it does, never more than the entry says."""
        also = f" [also: {', '.join(self.aliases)}]" if self.aliases else ""
        proj = f" (also \"{self.phrase} in <project>\": starts in that project's folder)" if self.projects else ""
        return self._what() + proj + also

    def _what(self) -> str:
        if self.kind == "project":
            return f"project folder {self.value}"
        if self.kind == "run":
            label = ("terminal (the one in front, else $JARVIS_TERMINAL, else iTerm2 if installed, else Terminal)"
                     if self.app == AUTO else APP_LABEL.get(self.app, self.app))
            new = f"in a new {label} window"
            where = new if self.where == "new" else "in the terminal in front"
            ret = " and presses Return" + (" when the shell is idle" if self.where == "front" else "")
            return f"types `{self.value}` {where}" + (ret if self.enter else " (you press Return)")
        if self.kind == "keys":
            return "presses " + ", then ".join(self.chords) + (" (also without the wake word)" if self.ambient else "")
        return f"opens {self.value}" + (" (also without the wake word)" if self.ambient else "")


def plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", str(text).lower()).split())


def _printable(s: str) -> bool:
    return all(c.isprintable() for c in s)


def _check_phrase(phrase: Any) -> str:
    """The stored form of a phrase or alias: lower case, single spaces (`_phrase_problem` says if it is usable)."""
    return " ".join(str(phrase).lower().split())


def _phrase_problem(key: str) -> str | None:
    """Why this phrase (or alias) cannot be spoken as a command, or None."""
    words = plain(key).split()
    if not words or len(words) > MAX_PHRASE_WORDS or len(key) > 80:
        return f"the phrase must be 1 to {MAX_PHRASE_WORDS} words"
    from .router import normalize  # lazily: the router imports this module

    if _RESERVED.match(" ".join(words)) or _RESERVED.match(plain(normalize(key))):  # "the one", "please stop" ...
        return "that phrase is one of the answers or sleep words, so it cannot be a command"
    if not _printable(key):
        return "the phrase must be plain text"
    if "{" in key or "}" in key:  # "claude in {project}": a template is not a phrase (projects are matched for you)
        return ("the phrase cannot hold { or }: write the words you will say (\"<command> in <project>\" is "
                "understood for a run entry with \"projects\": true)")
    return None


def _unknown_field(name: Any) -> str:
    """A field the file does not know: the whole entry is refused, with the field it was probably meant to be."""
    shown = _safe_text(str(name)[:30])
    guess = difflib.get_close_matches(str(name).lower(), sorted(ALL_FIELDS), n=1, cutoff=0.6)
    hint = f"; did you mean '{guess[0]}'?" if guess else f" (known: {', '.join(sorted(ALL_FIELDS))})."
    return f"unknown field '{shown}'{hint} The entry is not used until it is fixed"


def project_dir(raw: Any) -> str:
    """The real, existing folder a "project" entry names, or raise ValueError with why not. `~` is expanded and
    symlinks resolved; the folder must be a directory that not everyone may write to, in printable characters only
    (no newline or control character can reach a shell line)."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_PATH_CHARS or not _printable(raw):
        raise ValueError("project must be the path of a folder, in plain text on one line")
    path = os.path.expanduser(raw.strip())
    if not os.path.isabs(path):
        raise ValueError("project must be a full path such as ~/projects/sample-app")
    real = os.path.realpath(path)
    if not _printable(real) or len(real) > MAX_PATH_CHARS:
        raise ValueError("the project folder's path must be plain text")
    try:
        st = os.stat(real)
    except OSError as e:
        raise ValueError(f"the project folder does not exist or cannot be read ({_safe_text(e.strerror or '')})") from e
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("project must be a folder, not a file")
    if st.st_mode & stat.S_IWOTH:
        raise ValueError("the project folder may be written by everyone, so it is not used")
    return real


def _app_word(key: str) -> bool:
    from .router import normalize  # lazily: the router imports this module

    return any(_APP_WORD.fullmatch(n) or n in TERMINAL_APPS or _IN_APP.match(n)  # "x in iterm" picks an app
               for n in (plain(key), plain(normalize(key))))


def _parse_aliases(key: str, raw: Any) -> tuple[str, ...] | str:
    """The entry's "aliases": a list of other exact phrases, each checked like the phrase itself."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_ALIASES or not all(isinstance(a, str) for a in raw):
        return f"aliases must be a list of at most {MAX_ALIASES} phrases"
    out: list[str] = []
    for a in raw:
        ak = _check_phrase(a)
        why = _phrase_problem(ak)
        if why:
            return f"alias '{_safe_text(ak[:40])}': {why}"
        if ak != key and ak not in out:
            out.append(ak)
    return tuple(out)


def parse_entry(phrase: str, raw: Any) -> Custom | str:
    """One entry -> Custom, or the reason it is not allowed (a string). Never raises."""
    key = _check_phrase(phrase)
    why = _phrase_problem(key)
    if why:
        return why
    if not isinstance(raw, dict):
        return "the entry must be an object like {\"run\": \"...\"}"
    unknown = sorted(str(k) for k in raw if k not in ALL_FIELDS)
    if unknown:  # "enetr": refused whole, never half-applied (a lost "enter" or "ambient" changes when it runs)
        return _unknown_field(unknown[0])
    kinds = [k for k in KINDS if k in raw]
    if len(kinds) != 1:
        return "give exactly one of run, keys, open or project"
    ambient = raw.get("ambient", False)
    if not isinstance(ambient, bool) or not isinstance(raw.get("enter", False), bool):
        return "ambient and enter must be true or false"
    aliases = _parse_aliases(key, raw.get("aliases"))
    if isinstance(aliases, str):
        return aliases
    kind = kinds[0]
    if kind == "project":
        return _parse_project(key, raw, aliases)
    if kind == "run":
        cmd = raw["run"]
        if not isinstance(cmd, str) or not cmd.strip() or len(cmd) > MAX_RUN_CHARS or not _printable(cmd):
            return f"run must be one line of text, at most {MAX_RUN_CHARS} characters"
        if ambient:
            return "a run command always needs the wake word: ambient is not allowed"
        where = str(raw.get("in", "front")).lower()
        app = str(raw.get("app", "terminal")).lower()
        if where not in ("front", "new"):
            return "in must be front or new"
        if "app" in raw and where != "new":  # it used to be ignored silently: the terminal in front is typed into
            return "app only applies with \"in\": \"new\" (\"front\" types into whichever terminal is in front)"
        if app not in TERMINAL_APPS and app != AUTO:
            return f"app must be auto or one of: {', '.join(sorted(TERMINAL_APPS))}"
        projects = raw.get("projects", False)
        if not isinstance(projects, bool):
            return "projects must be true or false"
        if projects and where != "new":  # the terminal in front is already somewhere: a cd there would surprise you
            return "projects only applies with \"in\": \"new\" (a new window starts in the project's folder)"
        made = Custom(key, "run", cmd.strip(), (), bool(raw.get("enter", False)), where, app, False)
        return replace(made, aliases=aliases, projects=projects)
    if raw.get("enter") or "in" in raw or "app" in raw or "projects" in raw:
        return "enter, in, app and projects only apply to run"
    if kind == "keys":
        spec = raw["keys"]
        parts = [str(x) for x in spec] if isinstance(spec, list) else []
        if isinstance(spec, str):
            parts = spec.split(",")
        if not parts or len(parts) > MAX_KEYS:
            return f"keys needs 1 to {MAX_KEYS} shortcuts"
        chords: list[str] = []
        for p in parts:
            c = keymod.parse_chord(p.strip())
            if c is None:
                return f"I don't know the key combination '{p.strip()[:30]}'"
            if keymod.assess(c).kind == "refuse":
                return f"{c.spoken} is never pressed by voice: {keymod.assess(c).reason}"
            if len(parts) > 1 and keymod.assess(c).kind == "confirm":  # the confirm question would stop it half-way
                return f"{c.spoken} needs a spoken confirm code, so it can only be a shortcut on its own, not in a list"
            chords.append(c.spec)
        return Custom(key, "keys", "", tuple(chords), False, "front", "terminal", ambient, aliases)
    target = raw["open"]
    if not isinstance(target, str) or not target.strip() or len(target) > 300 or not _printable(target):
        return "open must be a web address, a folder name or an app name"
    target = target.strip()
    if re.match(r"(?i)^https?://", target):
        try:
            target = check_url(target)
        except ValueError as e:
            return str(e)
    elif target.lower() not in FOLDERS and not re.fullmatch(r"\w[\w .&+'-]{0,63}", target):
        return "open must be a web address, a folder name or an app name"
    return Custom(key, "open", target, (), False, "front", "terminal", ambient, aliases)


def _parse_project(key: str, raw: dict[str, Any], aliases: tuple[str, ...]) -> Custom | str:
    """{"project": "~/projects/sample-app", "aliases": [...]}: the phrase is the project's spoken name."""
    extra = sorted(set(raw) - FIELDS["project"])
    if extra:
        return f"a project entry takes only \"project\" and \"aliases\" (not '{_safe_text(extra[0][:20])}')"
    for name in (key, *aliases):
        if _app_word(name):
            return (f"'{_safe_text(name[:40])}' is a terminal app (\"in iterm\" picks the app), so it cannot name a "
                    "project")
    try:
        real = project_dir(raw["project"])
    except ValueError as e:
        return str(e)
    return Custom(key, "project", real, aliases=aliases)


_cache: dict[str, tuple[float, dict[str, Custom]]] = {}
MAX_FILE_BYTES = 256 * 1024  # a commands file is a few kB; a huge file or a FIFO is not one


def _read_text(p: Path) -> str:
    """The file's text, but only for a regular file of sane size (a FIFO would hang the listener on read)."""
    st = p.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
        raise OSError("not a regular commands file of sane size")
    return p.read_text(encoding="utf-8")


def _safe_text(text: str) -> str:
    """For printing a phrase from the file: control characters (an ESC sequence) never reach the terminal."""
    return "".join(ch if ch.isprintable() else "?" for ch in str(text))


_good: dict[str, dict[str, Custom]] = {}  # per file: the last set that parsed, kept while a later edit is broken
_reported: dict[str, float] = {}  # per file: the modification time whose problems were already reported
on_problem: Callable[[list[str]], None] | None = None  # set by the listener: told once per bad version of the file


def _report(p: Path, mtime: float) -> None:
    if on_problem is None or _reported.get(str(p)) == mtime:
        return
    _reported[str(p)] = mtime
    try:
        bad = problems(p)
        if bad:
            on_problem(bad)
    except Exception:  # noqa: BLE001, S110  reporting must never break command matching
        pass


class Commands(dict):
    """The loaded entries, keyed by phrase. `get` also answers "<phrase> in iterm" / "<phrase> in terminal" for a
    new-window run entry: that is the name the router gives such a phrase said with a trailing app, so every caller
    that looks a name up (run_custom, the open window, the one-shell-command-per-sentence check) sees a run entry."""

    def get(self, key: Any, default: Any = None) -> Any:
        hit = super().get(key)
        if hit is not None:
            return hit
        got = _with_app(str(key), lambda k: dict.get(self, k))
        return got if got is not None else default


def _with_app(text: str, lookup: Callable[[str], Custom | None]) -> Custom | None:
    """ "claude help in iterm" -> the entry for "claude help", in a new iTerm2 window this time. Only a run entry
    that opens a new window takes a trailing app; `lookup` is given the text before " in "."""
    m = _IN_APP.match(text)
    if not m:
        return None
    base = lookup(m.group(1))
    if base is None or base.kind != "run" or base.where != "new":
        return None
    app = "iterm" if m.group(2) else "terminal"
    return replace(base, phrase=f"{base.phrase} in {app}", app=app)


def load(path: Path | None = None) -> dict[str, Custom]:
    """Every valid entry, keyed by phrase. A bad entry is skipped, never fatal. Cached by modification time.
    A file that cannot be read or parsed as a whole (a trailing comma while you edit it) does NOT wipe your commands:
    the last set that parsed stays in use, and `on_problem` hears about it once per version of the file."""
    p = path or COMMANDS_FILE
    try:
        mtime = p.stat().st_mtime
    except FileNotFoundError:
        _good.pop(str(p), None)  # removed on purpose: no commands
        return Commands()
    except OSError:
        return _good.get(str(p), Commands())
    hit = _cache.get(str(p))
    if hit and hit[0] == mtime:
        return hit[1]
    out: dict[str, Custom] = Commands()
    try:
        data = json.loads(_read_text(p))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        for phrase, raw in list(data.items())[:MAX_COMMANDS]:
            got = parse_entry(phrase, raw) if isinstance(phrase, str) else "bad phrase"
            if isinstance(got, Custom):
                out[got.phrase] = got
        _good[str(p)] = out
    else:
        out = _good.get(str(p), Commands())  # broken as a whole: keep the last good set
    _cache[str(p)] = (mtime, out)
    _report(p, mtime)
    return out


def problems(path: Path | None = None) -> list[str]:
    """The entries in the file that are NOT usable and why: for `jarvis command list` and doctor."""
    p = path or COMMANDS_FILE
    try:
        data = json.loads(_read_text(p))
    except FileNotFoundError:
        return []
    except OSError as e:
        return [f"the file cannot be read ({_safe_text(e.strerror or str(e))[:80]})"]
    except ValueError as e:
        where = f" (line {e.lineno}, column {e.colno})" if isinstance(e, json.JSONDecodeError) else ""
        return [f"the file is not valid JSON{where}"]
    if not isinstance(data, dict):
        return ["the file must be a JSON object of phrase: entry"]
    out = []
    good: list[Custom] = []
    for phrase, raw in data.items():
        got = parse_entry(phrase, raw) if isinstance(phrase, str) else "bad phrase"
        if isinstance(got, str):
            out.append(f"'{_safe_text(str(phrase)[:40])}': {got}")
        else:
            good.append(got)
    return out + clashes(good)


def _norm() -> Callable[[str], str]:
    from .router import normalize  # lazily: the router imports this module

    return normalize


def clashes(entries: list[Custom]) -> list[str]:
    """Aliases that are already another entry's phrase or alias: such an alias is ignored when matching."""
    norm, out = _norm(), []
    owners: dict[str, set[str]] = {}
    for c in entries:
        for n in (c.phrase, *c.aliases):
            owners.setdefault(norm(n), set()).add(c.phrase)
    for c in entries:
        for a in c.aliases:
            others = sorted(owners[norm(a)] - {c.phrase})
            if others:
                out.append(f"'{_safe_text(c.phrase[:40])}': alias '{_safe_text(a[:40])}' is also said for "
                           f"'{_safe_text(others[0][:40])}', so it is ignored")
    return out


def _write(data: dict[str, Any], path: Path) -> None:
    path = Path(os.path.realpath(path))  # a symlinked file (dotfiles) stays a symlink: its target is replaced
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".commands-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class CorruptFile(ValueError):
    """The commands file exists but is not a JSON object: nothing is written over it (it may be a hand edit)."""


def _raw(path: Path) -> dict[str, Any]:
    try:
        text = _read_text(path)
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise CorruptFile(f"I cannot read {path}: {e.strerror or e}") from e
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise CorruptFile(f"{path} is not valid JSON ({e}); fix it by hand first, nothing was changed") from e
    if not isinstance(data, dict):
        raise CorruptFile(f"{path} must be a JSON object of phrase: entry; fix it by hand first, nothing was changed")
    return data


@dataclass
class Merged:
    """What `merge` did: the phrases added, the ones skipped (phrase, why), notes, or an error (nothing written)."""

    added: list[str]
    skipped: list[tuple[str, str]]
    notes: list[str]
    error: str | None = None


def merge(items: list[tuple[str, dict[str, Any]]], path: Path | None = None, replace_existing: bool = False,
          drop_clashing_aliases: bool = False) -> Merged:
    """Add several entries in ONE write (all or nothing on disk). An entry is skipped when it is not allowed, when its
    phrase is already in the file and `replace_existing` is off, or when it would be said like another entry. An alias
    that another entry already uses is dropped (with a note) when `drop_clashing_aliases`, else the entry is skipped."""
    p = path or COMMANDS_FILE
    res = Merged([], [], [])
    try:
        data = _raw(p)
    except CorruptFile as e:
        res.error = str(e)
        return res
    norm = _norm()
    current: dict[str, Custom] = {}
    for k, v in data.items():
        got = parse_entry(k, v) if isinstance(k, str) else None
        if isinstance(got, Custom):
            current[got.phrase] = got
    for phrase, entry in items:
        got = parse_entry(phrase, entry)
        if isinstance(got, str):
            res.skipped.append((_check_phrase(phrase), got))
            continue
        stored = {" ".join(str(k).lower().split()) for k in data}
        if got.phrase in stored and not replace_existing:
            res.skipped.append((got.phrase, "you already have this phrase; it was left as it is"))
            continue
        taken: dict[str, str] = {}
        for other in current.values():
            if other.phrase != got.phrase:
                for n in (other.phrase, *other.aliases):
                    taken.setdefault(norm(n), other.phrase)
        if norm(got.phrase) in taken:
            res.skipped.append((got.phrase, f"it would be heard as your command '{taken[norm(got.phrase)]}'"))
            continue
        bad = [a for a in got.aliases if norm(a) in taken or norm(a) == norm(got.phrase)]
        if bad and not drop_clashing_aliases:
            owner = taken.get(norm(bad[0]), got.phrase)
            res.skipped.append((got.phrase, f"the alias '{bad[0]}' is already said for '{owner}'"))
            continue
        if bad:
            keep = [a for a in got.aliases if a not in bad]
            entry = {k: v for k, v in entry.items() if k != "aliases"} | ({"aliases": keep} if keep else {})
            got = replace(got, aliases=tuple(keep))
            res.notes.append(f"'{got.phrase}': left out the alias{'es' if len(bad) > 1 else ''} "
                             f"{', '.join(repr(a) for a in bad)} (already one of your phrases)")
        if got.phrase not in stored and len(data) >= MAX_COMMANDS:
            res.skipped.append((got.phrase, f"at most {MAX_COMMANDS} custom commands"))
            continue
        data = {k: v for k, v in data.items() if " ".join(str(k).lower().split()) != got.phrase}
        data[got.phrase] = entry
        current[got.phrase] = got
        res.added.append(got.phrase)
    if res.added:
        _write(data, p)
        _cache.pop(str(p), None)
    return res


def add(phrase: str, entry: dict[str, Any], path: Path | None = None) -> str | None:
    """Validate and save one entry (replacing the same phrase). None on success, otherwise why it was refused (nothing
    is written)."""
    got = parse_entry(phrase, entry)
    if isinstance(got, str):
        return got
    res = merge([(phrase, entry)], path, replace_existing=True)
    if res.error:
        return res.error
    return res.skipped[0][1] if res.skipped else None


def _new_run(cmd: str, *aliases: str, projects: bool = False) -> dict[str, Any]:
    return {"run": cmd, "in": "new", "enter": True, "app": AUTO, "aliases": list(aliases)} \
        | ({"projects": True} if projects else {})


def _front_run(cmd: str, *aliases: str) -> dict[str, Any]:
    return {"run": cmd, "in": "front", "enter": True, "aliases": list(aliases)}


# Starter packs: `jarvis command preset install <name>`. Never ambient (every one needs the wake word); a phrase you
# already have is never replaced. Aliases: what speech-to-text was seen to write for "claude" and "codex".
PRESETS: dict[str, tuple[str, dict[str, dict[str, Any]]]] = {
    "dev": ("Claude Code and Codex in a new terminal window, the Claude and Cursor apps", {
        "claude": _new_run("claude", "cloud", "clawed", "claud", "clod", "claude code", "cloud code", projects=True),
        # 8 aliases: the most a phrase may have (MAX_ALIASES)
        "claude help": _new_run("claude --help", "cloud help", "clawed help", "claud help",
                                "clod help", "help claude", "claude help mode",
                                projects=True),
        "resume claude": _new_run("claude --resume", "resume cloud", "claude resume", "cloud resume",
                                  "resume clawed", projects=True),
        "continue claude": _new_run("claude --continue", "continue cloud", "claude continue", "cloud continue",
                                    "continue clawed", projects=True),
        "codex": _new_run("codex", "kodex", "code x", "codecs", "co dex", projects=True),
        # Help commands display usage; they do not bypass approvals or sandbox controls.
        "codex help": _new_run("codex --help", "kodex help", "code x help",
                               "codecs help", "help codex", "codex help mode", projects=True),
        "claude app": {"open": "Claude", "aliases": ["claude desktop", "cloud app", "clawed app"]},
        "cursor": {"open": "Cursor", "aliases": ["cursor app"]},
    }),
    # Read-only lines typed into the terminal in front. Return is pressed only when that terminal says its shell is
    # idle, so inside a running Claude Code or codex session the line is typed and you press Return yourself.
    "shell": ("Read-only shell lines in the terminal in front: git status/diff/log/branch, clear, where am i", {
        "git status": _front_run("git status", "get status"),
        "git diff": _front_run("git diff --stat", "get diff"),
        "git log": _front_run("git log --oneline -n 15", "get log"),
        "git branch": _front_run("git branch --show-current", "get branch"),
        "clear screen": _front_run("clear"),
        "where am i": _front_run("pwd", "print working directory"),
    }),
}  # fmt: skip


def install_preset(name: str, path: Path | None = None) -> Merged:
    """Merge a starter pack into your commands file in one write; nothing you already have is changed."""
    pack = PRESETS.get(str(name).strip().lower())
    if pack is None:
        return Merged([], [], [], f"no preset called '{_safe_text(str(name)[:30])}'; there is: {', '.join(PRESETS)}")
    return merge(list(pack[1].items()), path, replace_existing=False, drop_clashing_aliases=True)


def remove(phrase: str, path: Path | None = None) -> bool:
    p = path or COMMANDS_FILE
    key = " ".join(phrase.lower().split())
    data = _raw(p)
    keep = {k: v for k, v in data.items() if " ".join(str(k).lower().split()) != key}
    if len(keep) == len(data):
        return False
    _write(keep, p)
    _cache.pop(str(p), None)
    return True


def _inflection(a: str, b: str) -> bool:
    """Is one word the other plus a plain ending (open/opens, skip/skipped, run/running)? Words of four letters or
    more only, so tab and tag, or ten and tent, stay different words."""
    short, long = sorted((a, b), key=len)
    if len(short) < 4 or short == long:
        return False
    last = short[-1]
    return long in {short + e for e in ("s", "es", "d", "ed", "ing", last + "ed", last + "ing")}


def _compact(text: str) -> str:
    return re.sub(r"[\s-]+", "", text)


def _indexes(all_entries: dict[str, Custom], norm) -> tuple[dict[str, Custom], dict[str, Custom]]:
    """(phrase -> entry, phrase-or-alias -> entry), both normalised. An alias counts only if no other entry uses it.
    Project entries are names of folders, not commands: they are left out (see `_projects`)."""
    commands = {k: c for k, c in all_entries.items() if c.kind != "project"}
    index: dict[str, Custom] = {}
    for c in commands.values():
        index.setdefault(norm(c.phrase), c)
    said: dict[str, list[Custom]] = {}  # aliases: exact only, and only one that no other entry also uses
    for c in commands.values():
        for a in c.aliases:
            if (n := norm(a)) not in index and c not in said.setdefault(n, []):
                said[n].append(c)
    return index, dict(index) | {n: cs[0] for n, cs in said.items() if len(cs) == 1}


def _projects(commands: dict[str, Custom], norm) -> dict[str, Custom]:
    """Spoken project name or alias (normalised) -> the project entry. Exact names only; a name two entries share
    belongs to neither."""
    said: dict[str, list[Custom]] = {}
    for c in commands.values():
        if c.kind == "project":
            for n in (c.phrase, *c.aliases):
                if c not in said.setdefault(norm(n), []):
                    said[norm(n)].append(c)
    return {n: cs[0] for n, cs in said.items() if not cs[1:]}  # a name two projects share belongs to neither


def _with_project(text: str, lookup: Callable[[str], Custom | None], projects: dict[str, Custom]) -> Custom | None:
    """ "claude help in jarvis": an exact phrase or alias of a new-window run entry with "projects": true, " in ",
    then a project's exact name or alias. Every split at " in " is tried; anything but exactly one reading is none."""
    words = text.split()
    found: list[Custom] = []
    for i, w in enumerate(words):
        if w != "in" or i == 0 or i == len(words) - 1:
            continue
        base = lookup(" ".join(words[:i]))
        proj = projects.get(" ".join(words[i + 1:]))  # exact only: a near miss never names a folder
        if base is not None and proj is not None and base.kind == "run" and base.where == "new" and base.projects:
            found.append(replace(base, in_project=proj.phrase))
    return found[0] if len(found) == 1 else None


def project_and(command: str, project: str, commands: dict[str, Custom], norm=plain) -> tuple[Custom, Custom] | None:
    """ "claude and jarvis" (speech-to-text wrote "and" for "in"): (the run entry, the project entry) when `command` is
    the exact phrase or alias of a new-window run entry with "projects": true and `project` a project's exact name or
    alias, else None. Only ever used for a hint: nothing is run from it."""
    if not commands or not command or not project:
        return None
    exact = _indexes(commands, norm)[1]
    if project in exact:  # "claude and deploy it" where "deploy it" is also your command: two commands, not a hint
        return None
    base = exact.get(command)
    proj = _projects(commands, norm).get(project)
    if base is None or proj is None or base.kind != "run" or base.where != "new" or not base.projects:
        return None
    return base, proj


def _exact_in(spoken: list[str], exact: dict[str, Custom], projects: dict[str, Custom] | None = None) -> Custom | None:
    for s in spoken:
        if s in exact:
            return exact[s]

    def base(s: str) -> Custom | None:
        hit = exact.get(s)
        return hit if hit is not None or not projects else _with_project(s, exact.get, projects)

    for s in spoken:  # "claude help in iterm", "claude in jarvis", "claude in jarvis in iterm"
        if projects and (in_project := _with_project(s, exact.get, projects)) is not None:
            return in_project
        if (with_app := _with_app(s, base)) is not None:
            return with_app
    return None


def _spoken_forms(t: str) -> list[str]:
    t = _DISFLUENCY.sub("", t)
    if not t:
        return []
    spoken = [t]
    stripped = _LEAD_VERBS.sub("", t)
    if stripped != t and stripped:
        spoken.append(stripped)
    return spoken


# Ways of saying "start this in a new terminal": "new claude", "fire up codex", "launch a claude session", "claude in a
# new terminal". Rewritten in this order, then matched EXACTLY against new-window `run` entries
# only (never `open`/`keys`: "new cursor" must not open Cursor). See find_phrased.
_PH_UP = re.compile(r"^(?:fire|spin|open|boot) up\s+")  # "fire up claude" -> "start claude"
_PH_VERB = re.compile(r"^(?:start|launch|open)\s+")
_PH_LEAD = re.compile(r"^(?:(?:a|an|new)\s+)+")  # "a new claude session" ("the" is gone already: router filler)
_PH_WHERE = re.compile(r"\s+in (?:a )?new (?:terminal window|terminal|window)$")
_PH_TAIL = re.compile(r"\s+session$")


def _phrasing(s: str) -> str:
    """ "fire up a new claude session in a new terminal" -> "claude"; anything else comes back unchanged."""
    v = _PH_LEAD.sub("", _PH_VERB.sub("", _PH_UP.sub("start ", s)))
    return _PH_TAIL.sub("", _PH_WHERE.sub("", v)).strip()


def find_phrased(t: str, commands: dict[str, Custom], norm=plain) -> Custom | None:
    """A natural way of asking for one of your NEW-WINDOW `run` entries ("new claude", "spin up codex in iterm", "fire
    up claude in jarvis"): the rewritten words must be that entry's exact phrase or alias (with the usual "in
    <project>" / "in iterm"). Other kinds are never reached this way. The router asks only after no built-in command
    understood the sentence, so "start claude" with Claude.app installed still opens the app."""
    if not commands or not t:
        return None
    _, exact = _indexes(commands, norm)
    starters = {k: c for k, c in exact.items() if c.kind == "run" and c.where == "new"}
    forms = [f for s in _spoken_forms(t) if (f := _phrasing(s)) and f != s]
    return _exact_in(forms, starters, _projects(commands, norm)) if starters and forms else None


def find_soft(t: str, commands: dict[str, Custom], norm=plain) -> Custom | None:
    """Your exact phrase (or alias) after "open" / "start" / "launch": "open codex", "launch claude help". It is an
    exact match, but the router asks only after no built-in command understood the sentence: "open claude" with
    Claude.app installed opens the app."""
    if not commands or not t:
        return None
    _, exact = _indexes(commands, norm)
    rest = [_SOFT_VERBS.sub("", s) for s in _spoken_forms(t) if _SOFT_VERBS.match(s)]
    return _exact_in([r for r in rest if r], exact, _projects(commands, norm))


def find(t: str, commands: dict[str, Custom], norm=plain, exact_only: bool = False) -> Custom | None:
    """The custom command a normalised utterance means, or None. `norm` is the router's normaliser, applied to the
    stored phrases too, so both sides are reduced the same way ("the", "my", "please" never decide a match).
    `exact_only`: the whole phrase and nothing looser (the router asks this first, so a near miss of a custom phrase
    can never beat a built-in command that was said exactly)."""
    if not commands or not t:
        return None
    index, exact = _indexes(commands, norm)
    spoken = _spoken_forms(t)
    if not spoken:
        return None
    if (hit := _exact_in(spoken, exact, _projects(commands, norm))) is not None:
        return hit
    if exact_only:
        return None
    if (soft := find_soft(t, commands, norm)) is not None:
        return soft  # "open standup": your phrase after a verb that nothing built in claimed
    joined: dict[str, list[Custom]] = {}
    for phrase, c in index.items():
        joined.setdefault(_compact(phrase), []).append(c)
    for s in spoken:  # "stand up" for "standup": the same letters, split differently
        same = joined.get(_compact(s), [])
        if len(_compact(s)) >= MIN_COMPACT and len(same) == 1:
            return same[0]
    close: list[Custom] = []
    for s in spoken:
        words = s.split()
        for phrase, c in index.items():
            target = phrase.split()
            if len(target) != len(words) or len(words) < 2:
                continue
            if all(a == b or _inflection(a, b) or (len(a) >= FUZZY_MIN_LEN and len(b) >= FUZZY_MIN_LEN
                                                    and difflib.SequenceMatcher(None, a, b).ratio() >= FUZZY_WORD_RATIO)
                   for a, b in zip(words, target, strict=True)):  # fmt: skip
                if c not in close:
                    close.append(c)
    return close[0] if len(close) == 1 else None
