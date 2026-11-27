"""Hands-free controller: wake phrase, commands, and dictation mode.

Everything is decided from the local transcript, so ambient speech is dropped without being stored. Rules that keep
an always-on microphone from acting on audio that is not yours:

* Every command needs the wake word. Saying just the wake word opens a window for exactly ONE following utterance.
* Nothing opens that window afterwards, so a podcast cannot keep the assistant awake, and speech after dictation ends
  (or is blocked) is ignored, not run and not logged.
* Dictation types whatever it hears, so it needs an explicit start, ends on a stop phrase, and also ends by itself on
  silence, a character limit, a total time limit, or a change of frontmost app. Return is neutralised in terminals.
"""

from __future__ import annotations

import difflib
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import router as _router
from .agent import Agent, is_stray_confirm
from .config import DEFAULT_WAKE
from .custom import find as find_custom
from .custom import find_phrased
from .custom import load as load_custom
from .desktops import parse_desktop_command
from .dictation import DictationSession, Typer, element_kind, is_secure_role, perform, start_request
from .feedback import ActivityLog, Feedback
from .router import (
    _APP_ALIASES,
    FUZZY_SAFE_APPS,
    SENSITIVE_APPS,
    describe,
    normalize,
    parse_everyday,
    route_all,
    shell_command_mix,
)
from .sessions import ANSWER_LIKE_SPOKEN, KIND_WORDS, TellRequest, parse_tell_command
from .terminals import AMBIENT_ACTIONS as TAB_AMBIENT_ACTIONS
from .terminals import parse_tab_command
from .tools import get_sites
from .typers import TERMINALS, frontmost_bundle


def terminal_chord_spec(spec: str) -> bool:
    """Is this chord one of the keys that reach the program in a terminal (keys.TERMINAL_KEYS_*)?"""
    from .screen import keys

    return spec in keys.TERMINAL_KEYS_ALWAYS or spec in keys.TERMINAL_KEYS_OPTIONAL

# The wake word must be followed by whitespace/punctuation or the end: "computer's" and "computer-science" don't count.
_WAKE_RE = r"^(?:(?:hey|okay|ok)[\s,]+)?{wake}(?:(?:[\s,:;!?…]|\.+(?=\s|$))+(?P<rest>.*)|$)"


def redact(command: str) -> str:
    """What the activity log may keep of a command: never the words themselves. A command the built-in router
    understands is logged as what it DID ("open_url mail.google.com", "open_app Notes"; host only for URLs, since paths
    can hold names or tokens). Anything else is free-form speech for the model and can contain anything, so only
    "[model command]" is kept. Decided from the words alone, with no keyword list to over- or under-match."""
    try:
        routes = route_all(command)
        return describe(routes)[:120] if routes else "[model command]"
    except Exception:  # noqa: BLE001  a logging helper must never raise: unknown shapes are simply not described
        return "[model command]"


@dataclass
class Outcome:
    # silence | ignored | rate_limited | awake | command | dictation_*  | typed | blocked | error
    kind: str
    detail: str = ""


# Words that can start a command. "Computer vision is hard" has no pause and no command verb after the wake word, so it
# is just talk about computers, not a command (and is never sent to the model).
COMMAND_STARTS = frozenset(
    "open opened launch start type dictate volume mute unmute louder quieter new close reload refresh go switch take "
    "bring pull jump focus show write draft send email mail compose search find look make turn set play pause what "
    "whats how can please list tell read create stop scroll copy paste undo help begin click press tap select choose "
    "hit push confirm cancel interrupt escape esc".split()
)
_WAKE_SEP = r"^(?:(?:hey|okay|ok)[\s,]+)?{wake}(?P<sep>[\s,:;!?.…]*)"
# Recogniser mishearings of "computer" (kept for anyone who sets it as their own wake word) seen or expected
# ("compute her" splits it in two). Anything else that is merely close is caught by the similarity check below,
# which needs a clear pause.
# fused non-words: act like the wake word
WAKE_MISHEARD = {"computer": ("computor", "compuer"), "jarvis": ("jarvas", "jervis", "jarvus", "jarviss", "jarvice")}
WAKE_SPLIT = {"computer": ("compute her", "compute er")}  # two words: "compute her new salary" must not wake
# real words: ordinary talk unless clearly paused after
WAKE_WORDLIKE = {"computer": ("computers", "commuter"),
                 "jarvis": ("travis", "service", "jarvi's")}
WAKE_SIMILARITY = 0.86
# Tools a wake-less utterance (inside the open window) may run. Everything not listed needs the wake word: closing
# tabs and windows, keyboard shortcuts (undo, paste ...), drafting mail, and anything the model plans.
WINDOW_TOOLS = frozenset({
    "open_app", "open_folder", "open_url", "switch_tab", "set_volume", "volume_step", "mute", "chrome_tab", "scroll",
    "read_screen", "show_help", "list_windows", "focus_window", "arrange_windows", "goto_desktop", "list_desktops",
    "terminal_sessions", "list_waiting",  # only read the terminals / the alerts
})  # fmt: skip
# Not focus_session either: an ambient "next claude" could move your typing onto an agent's permission prompt, so
# switching to a claude/codex terminal needs the wake word. The same for focus_waiting ("go to the waiting one").
# Not here, so they need the wake word: add_desktop, spread_to_desktops, move_to_desktop. They take the mouse for a few
# seconds and rearrange windows; switching and listing desktops only look.
# No "click" or "repeat_click": "press the download button" is a sentence in every tutorial and podcast.
WINDOW_APPS = frozenset(FUZZY_SAFE_APPS | {n.lower() for n in _APP_ALIASES.values()}) - SENSITIVE_APPS
SLEEP_WORDS = re.compile(
    r"^(?:stop listening|go to sleep|goodnight|good night|that s all|that is all|i m done|im done|sleep now)$"
)
SLEEP_NO_WAKE = re.compile(r"^(?:stop listening|go to sleep)$")  # ambient "that's all" must not close it


_NUMS = "one|two|to|too|three|four|for|five|six|seven|eight|nine|ten"
_ORDS = "first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|next|previous|last"
# "in terminal two, type git status" / "in the codex terminal, type yes": pick a window, then type there (never presses
# Return in a terminal). The title form takes one or two words before "terminal".
_TITLE = r"[a-z0-9][a-z0-9.+-]*(?:\s+[a-z0-9][a-z0-9.+-]*)?"
_WIN_TYPE = re.compile(
    rf"^(?:in|into|on)\s+(?:the\s+|my\s+)?(?:(?P<ord>{_ORDS})\s+|(?P<title>{_TITLE})\s+)?(?P<noun>terminal|window)"
    rf"(?:\s+(?:number\s+)?(?P<num>\d{{1,2}}|{_NUMS}))?[\s,:;.-]+(?:type|write|enter)\s+(?P<text>.+)$",
    re.I | re.S,
)
# "type into terminal two yes" / "type into the codex terminal yes": the same, with "type" first.
_TYPE_INTO = re.compile(
    rf"^(?:type|write)\s+(?:into|in|on)\s+(?:the\s+|my\s+)?(?:(?P<ord>{_ORDS})\s+|(?P<title>{_TITLE})\s+)?"
    rf"(?P<noun>terminal|window)(?:\s+(?:number\s+)?(?P<num>\d{{1,2}}|{_NUMS}))?[\s,:;.-]+(?P<text>.+)$",
    re.I | re.S,
)
# "type into the terminal with codex yes": a "type into ... terminal/window ..." that names no window we can pick.
# It is refused rather than typed as text, so "into the ... terminal" never lands at a shell prompt.
_TYPE_INTO_SHAPE = re.compile(r"^(?:type|write)\s+(?:into|in|on)\s+(?:\S+\s+){0,3}(?:terminal|window)s?\b", re.I)
_NOT_TITLE = frozenset(
    "this that current front same other another new a an it its".split()
)
_WORD_NUM = {"one": 1, "two": 2, "to": 2, "too": 2, "three": 3, "four": 4, "for": 4, "five": 5, "six": 6, "seven": 7,
             "eight": 8, "nine": 9, "ten": 10}  # fmt: skip
_WORD_ORD = {
    "first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5", "sixth": "6", "seventh": "7",
    "eighth": "8", "ninth": "9", "tenth": "10", "next": "next", "previous": "previous", "last": "last",
}  # fmt: skip


@dataclass(frozen=True)
class WindowType:
    """Where to type ("terminals" or "" for the front app's windows), which window (a number, next ...) or the words
    of its title, and the text."""

    app: str
    which: str
    text: str
    title: str = ""

    def __iter__(self):  # (app, which, text), as before the title form existed
        return iter((self.app, self.which, self.text))


# "type into the codex terminal": these titles name a program, so the tab is found by what runs in it (sessions.py)
SESSION_TITLES = {"claude": "claude", "claude code": "claude", "codex": "codex"}


def window_type_request(text: str) -> WindowType | None:
    """"in terminal two, type ls" -> ("terminals", "2", "ls"); "type into the codex terminal yes" -> title "codex",
    text "yes"; None when it is not that shape or names no window."""
    t = text.strip()
    m = _WIN_TYPE.match(t) or _TYPE_INTO.match(t)
    if not m:
        return None
    which = _WORD_ORD.get((m.group("ord") or "").lower())
    num = (m.group("num") or "").lower()
    if num:
        which = num if num.isdigit() else str(_WORD_NUM[num])
    title = " ".join((m.group("title") or "").lower().split())
    if title and (which or m.group("noun").lower() != "terminal" or set(title.split()) & _NOT_TITLE
                  or title.split()[-1] in _WORD_NUM or title.split()[-1] in _WORD_ORD):  # fmt: skip
        return None  # "in this terminal", "in the terminal two": not a title
    if title:
        which = "next"
    if not which or not m.group("text").strip():
        return None
    return WindowType("terminals" if m.group("noun").lower() == "terminal" else "", which, m.group("text").strip(),
                      title)


def unparsed_type_into(text: str) -> bool:
    """A "type into ... terminal ..." that window_type_request could not read: refused, never typed as text."""
    return bool(_TYPE_INTO_SHAPE.match(text.strip())) and window_type_request(text) is None


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", text.lower()).split())


_PROMPT_WAKE = re.compile(rf"(?<=ay ){DEFAULT_WAKE}(?=,)|(?<=ay '){DEFAULT_WAKE}(?=,)|(?<='){DEFAULT_WAKE}(?=,)")
_PROMPT_WAKE_COMMA = re.compile(rf"(?:(?<=ay )|(?<=ay ')|(?<='))(?:{DEFAULT_WAKE}), ")


UNPARSED_TYPE_INTO = f"Which window? Say {DEFAULT_WAKE}, type into terminal two, then the text."


def with_wake(text: str, wake: str) -> str:
    """Our fixed prompts say "Say jarvis, confirm 4." Say the configured wake word instead. Only the command phrase
    ("say jarvis," / "'jarvis, ...'") changes: the word elsewhere in a sentence is left alone."""
    if not wake:  # --no-wake: "Say 'computer, confirm 4'" -> "Say 'confirm 4'": saying the old word would not answer
        return _PROMPT_WAKE_COMMA.sub("", text)
    return text if wake == DEFAULT_WAKE else _PROMPT_WAKE.sub(wake, text)


def wake_form(text: str, wake: str) -> tuple[str, bool | str]:
    """(text with a near-miss of the wake word rewritten to the wake word, whether the rewrite needs a pause).

    "compute her open gmail" (a mishearing that is not a word) is accepted like the exact wake word. "computers" and
    "commuter" are real words and anything merely similar is a guess, so those count only with a clear pause after
    them. Only plain letters are rewritten: "computer's" and "computer-science" are left alone."""
    stripped = text.strip()
    low = stripped.lower()
    for v in WAKE_MISHEARD.get(wake, ()):
        if re.match(rf"^(?:(?:hey|okay|ok)[\s,]+)?{re.escape(v)}(?![\w'-])", low):
            return re.sub(rf"(?i){re.escape(v)}", wake, stripped, count=1), False
    for v in WAKE_SPLIT.get(wake, ()):
        if re.match(rf"^(?:(?:hey|okay|ok)[\s,]+)?{re.escape(v)}(?![\w'-])", low):
            return re.sub(rf"(?i){re.escape(v)}", wake, stripped, count=1), "split"
    for v in WAKE_WORDLIKE.get(wake, ()):
        if re.match(rf"^(?:(?:hey|okay|ok)[\s,]+)?{re.escape(v)}(?![\w'-])", low):
            return re.sub(rf"(?i){re.escape(v)}", wake, stripped, count=1), True
    m = re.match(r"^((?:(?:hey|okay|ok)[\s,]+)?)([A-Za-z]{5,})(?=[\s,.:;!?]|$)", stripped)
    if m and m.group(2).lower() != wake:
        if difflib.SequenceMatcher(None, m.group(2).lower(), wake).ratio() >= WAKE_SIMILARITY:
            return m.group(1) + wake + stripped[m.end():], True
    return stripped, False


_GLUED = re.compile(r"^(?:open|opened|launch|launched|start|started)[a-z0-9]{3,}\.?$", re.I)


def _glued_command(rest: str) -> bool:
    """"OpenGmail": the recogniser glued the verb to the name. It counts as a command only if the router understands the
    whole thing, so "openness" and "startup" stay ordinary talk."""
    return bool(_GLUED.match(rest.strip())) and route_all(rest) is not None


def _custom_phrase(rest: str) -> bool:
    """Is what follows the wake word exactly one of the user's own phrases? "jarvis claude help" with no pause is then a
    command (a custom phrase rarely starts with a command verb, and speech-to-text does not always write the comma)."""
    mine = load_custom()
    t = normalize(rest)
    return bool(mine) and (find_custom(t, mine, normalize, exact_only=True) is not None
                           or find_phrased(t, mine, normalize) is not None)  # "jarvis claude in a new terminal"


def _desktop_phrase(rest: str) -> bool:
    """"jarvis next desktop" / "jarvis desktop two" with no pause: the whole rest is one desktop command (a number or
    next/previous/first/last is needed, so "jarvis desktop is slow" and "jarvis desktop" stay ordinary talk). The
    same for a whole tab or pane command: "jarvis next tab", "jarvis tab three", "jarvis split" ("jarvis split the
    bill" stays talk)."""
    return parse_desktop_command(normalize(rest)) is not None or parse_tab_command(normalize(rest)) is not None


def _everyday_phrase(rest: str) -> bool:
    """"jarvis left half", "jarvis redo", "jarvis do that again" with no pause: the whole rest is one everyday command
    (router.parse_everyday, exact phrases only), so "jarvis left the room" and "jarvis maximize profits" stay talk."""
    return parse_everyday(normalize(rest), _router.installed_apps()) is not None


def _tell_phrase(rest: str) -> bool:
    """"jarvis ask codex why is it slow" with no pause: "ask" is not a command verb, the whole shape is."""
    return parse_tell_command(rest) is not None


def split_wake(text: str, wake: str) -> tuple[bool, str]:
    """("Hey computer, open gmail") -> (True, "open gmail"). An empty `wake` means no wake word is required."""
    if not wake:
        return True, text.strip()
    original = text.strip()
    text, needs_pause = wake_form(text, wake)
    m = re.match(_WAKE_RE.format(wake=re.escape(wake)), text.strip(), re.I | re.S)
    if not m:
        return False, original
    rest = (m.group("rest") or "").strip()
    sep = re.match(_WAKE_SEP.format(wake=re.escape(wake)), text.strip(), re.I)
    paused = bool(sep and any(c in ",:;!?.…" for c in sep.group("sep")))
    first = re.sub(r"\W", "", rest.split()[0].lower()) if rest else ""
    if rest and not paused and first not in COMMAND_STARTS and not _glued_command(rest) and not _custom_phrase(rest) \
            and not _desktop_phrase(rest) and not _tell_phrase(rest) and not _everyday_phrase(rest):
        return False, original
    if needs_pause == "split" and rest and not paused:
        # "compute her ..." is a mishearing only if what follows is a command we understand ("compute her open gmail"),
        # not talk about someone ("compute her new salary").
        needs_pause = route_all(rest) is None and not start_request(rest)[0]
    if needs_pause and rest and not paused:
        # A near-miss ("computers", "commuter", "computed") counts only with a clear pause after it. Without one it is
        # ordinary talk: "Computers can do many things" must not reach the model.
        return False, original
    return True, rest


class HandsFree:
    def __init__(
        self,
        stt: Any,
        agent: Agent,
        typer: Typer,
        feedback: Feedback,
        log: ActivityLog,
        wake: str = "jarvis",
        attention_s: float = 10.0,
        session_s: float = 0.0,
        dictation_idle_s: float = 15.0,
        dictation_max_chars: int = 3000,
        dictation_max_s: float = 120.0,
        max_returns: int = 40,
        max_model_commands_per_min: int = 8,
        max_commands_per_min: int = 40,
        show_heard: bool = False,
        clock: Callable[[], float] = time.monotonic,
        frontmost: Callable[[], str | None] | None = None,
        focus_role: Callable[[], str | None] | None = None,
    ):
        self.stt, self.agent, self.typer, self.fb, self.log = stt, agent, typer, feedback, log
        self.wake, self.attention_s = wake.strip().lower(), attention_s
        self.idle_s, self.max_chars, self.max_s = dictation_idle_s, dictation_max_chars, dictation_max_s
        self.max_returns, self.max_model_cmds = max_returns, max_model_commands_per_min
        self.max_cmds = max_commands_per_min  # every acting command: replayed audio cannot close 50 tabs a minute
        self.show_heard = show_heard  # put ignored speech on the screen (never in the log) to debug the wake word
        self._model_cmds: deque[float] = deque()
        self._all_cmds: deque[float] = deque()
        self._returns = 0
        self._last_focus_check = 0.0
        self.clock = clock
        self.frontmost = frontmost if frontmost is not None else (lambda: frontmost_bundle())  # looked up per call
        # Role of the focused UI element ("AXTextField", "AXTextField/AXSecureTextField"), or None when unknown.
        # Default: the typer's own `focused_element_role`, if it has one. Unknown never blocks (as before); a secure
        # field does.
        self.focus_role = focus_role or getattr(typer, "focused_element_role", None) or (lambda: None)
        self.session = DictationSession()
        self._attention_until = 0.0
        # A "session" (the open window): after the wake word, plain commands from a safe subset need no wake word
        # until this time. 0 disables the feature. It is renewed only by the wake word, never by a window command.
        self.session_s = max(0.0, session_s)
        self._open_until = 0.0
        self._last_typed = self._started = 0.0
        self._typed_chars = 0
        if hasattr(agent, "toolbox") and hasattr(agent.toolbox, "wake"):  # "" (--no-wake) too: "say confirm 4"
            agent.toolbox.wake = self.wake  # its prompts ("say jarvis, confirm 4") name the word you actually use
        self._app: str | None = None
        self._role: str | None = None  # element role when dictation started (None: unknown, no check)

    # ---------------------------------------------------------------------------------------------------
    def on_utterance(self, samples: Any) -> Outcome:
        text = self._transcribe(samples).strip()
        if not re.search(r"\w", text):  # empty, or punctuation only (a typical hallucination on noise)
            return Outcome("silence")
        now = self.clock()
        if self.session.active:
            return self._dictate(text, now)
        woke, rest = split_wake(text, self.wake)
        awaiting = now <= self._attention_until
        said = _plain(rest if woke else text)
        if (woke and SLEEP_WORDS.match(said)) or (not woke and (self._window_open(now) or awaiting)
                                                  and SLEEP_NO_WAKE.match(said)):  # fmt: skip
            return self._close_window("spoken")
        if not woke and not awaiting and self._window_open(now) and self._window_accepts(text):
            return self._command(text, now, via_window=True)
        if not woke and not awaiting:
            self.log.record("ignored", chars=len(text))  # the words themselves are not kept
            if self._window_open(now) and self._needs_wake(text):  # a command we know, just not without the wake word
                self.fb.cue("nothing")
                return Outcome("ignored", f"that needs the wake word: say '{self.wake}, ...' first")
            detail = ""
            if self.show_heard:
                try:  # length tells "clipped" (very short) from "said without the wake word" (normal)
                    detail = f"{text}  ({len(samples) / 16_000:.1f}s)"
                except TypeError:
                    detail = text
            return Outcome("ignored", detail)
        opened = False
        if woke and self.session_s:  # a heard wake word opens (or renews) the window
            opened = not self._window_open(now)
            self._open_until = now + self.session_s
        if woke and not rest:
            self._attention_until = now + self.attention_s
            self.fb.cue("awake")
            self.log.record("awake")
            return Outcome("awake", self._opened_note(opened))
        self._attention_until = 0.0  # the window serves exactly one utterance
        out = self._command(rest if woke else text, now)
        if opened and out.kind == "command":
            out.detail = f"{out.detail}  {self._opened_note(True)}".strip()
        return out

    # --- the open window: no wake word for a while --------------------------------------------------------
    def _window_open(self, now: float) -> bool:
        return self.session_s > 0 and now <= self._open_until

    def _opened_note(self, opened: bool) -> str:
        if not opened:
            return ""
        mins = f"{self.session_s / 60:g}"
        return f"(I'm listening without '{self.wake}' for {mins} min; say '{self.wake}, stop listening' to end)"

    def _close_window(self, why: str) -> Outcome:
        self._open_until = self._attention_until = 0.0
        self.fb.cue("stop_typing")
        self.log.record("session_ended", why=why)
        return Outcome("session_ended", f"say '{self.wake}' to wake me")

    # Commands that are everyday words ("yes", "stop it", "press one") get no cue when said without the wake word in the
    # open window: people say them all the time. Everything else the router understood gets the "nothing" cue.
    _SILENT_REFUSALS = frozenset({"terminal_key", "click", "repeat_click", "repeat_last"})  # "again"

    def _needs_wake(self, text: str) -> bool:
        """Did the open window refuse this only because the wake word was missing (a command the grammar knows)?"""
        try:
            if parse_tell_command(text) is not None:  # "tell claude ...": typing into an agent, wake word every time
                return True
            routes = route_all(text)
        except Exception:  # noqa: BLE001  a cue is a nicety: never let it break listening
            return False
        return bool(routes) and not any(r.tool in self._SILENT_REFUSALS for r in routes)

    def _window_accepts(self, text: str) -> bool:
        """May this wake-less utterance run? Only commands the fixed grammar understands, from a safe subset, and a
        bare "type". Never: answers to a question (confirm, a number), free-form speech for the model (a podcast could
        steer it), or anything that closes, shortcuts, opens a shell or drafts mail. Those still need the wake word."""
        would = getattr(self.agent.toolbox, "would_answer", None)
        if (would and would(text)) or is_stray_confirm(text):
            return False
        if parse_tell_command(text) is not None:  # types into claude/codex: never without the wake word
            return False
        starts, first = start_request(text)
        if starts:  # "type" begins dictation; "type of file is ..." is talk, not an instruction. Never into a terminal:
            return not first and self.frontmost() not in TERMINALS  # ambient words would land at a shell prompt
        routes = route_all(text)
        if not routes:
            return False
        sites = {u.rstrip("/") for u in get_sites().values()}
        for r in routes:
            for step in (r, r.fallback):
                if step is None:
                    continue
                if step.tool == "run_custom":  # the user's own phrase: only a shortcut or an open they marked ambient
                    if step.args.get("loose") or step.args.get("soft") or step.args.get("phrased"):  # only your
                        return False  # exact phrase on its own counts here: "stand up", "open standup", "new claude"
                    mine = load_custom().get(str(step.args.get("name", "")))
                    if mine is None or not mine.ambient or mine.kind not in ("keys", "open"):
                        return False
                    if mine.kind == "keys" and (self.frontmost() in TERMINALS or len(routes) > 1) and any(
                            terminal_chord_spec(c) for c in mine.chords):  # fmt: skip
                        # ctrl+c, escape, return or a digit reach the shell: the wake word every time. In a sentence
                        # with other steps an earlier one ("next terminal, ...") may bring a terminal to the front.
                        return False
                    continue
                if step.tool == "tab_nav":  # only switching tabs: new, split and close need the wake word
                    if str(step.args.get("action", "")) not in TAB_AMBIENT_ACTIONS:
                        return False
                    continue
                if step.tool not in WINDOW_TOOLS:
                    return False
                # a site only if you configured it: "open evil.com/payload" is a sentence somebody else can say
                if step.tool == "open_url" and str(step.args.get("url", "")).rstrip("/") not in sites:
                    return False
                # an app only from the everyday list: not Cursor (it has a terminal), Photo Booth (the camera) ...
                if step.tool == "open_app" and str(step.args.get("name", "")).strip().lower() not in WINDOW_APPS:
                    return False
        return True

    def _transcribe(self, samples: Any) -> str:
        """Command mode may use vocabulary boosting; dictation never does, so your prose is not nudged."""
        if self.session.active:  # dictation: the Linux engines skip the "confirm four" -> "confirm 4" rewrite
            plain = getattr(self.stt, "transcribe_dictation", None)
            if plain is not None:
                return plain(samples)
        boosted = getattr(self.stt, "transcribe_command", None)
        if boosted is not None and not self.session.active:
            return boosted(samples)
        return self.stt.transcribe_samples(samples)

    def _within_limits(self, actions: list) -> tuple[list, bool]:
        """Cut the actions at the character and line-break limits, so one long utterance cannot type past them.
        Returns (actions to perform, whether anything was cut). Counts what WILL have been typed."""
        out: list = []
        for a in actions:
            if a.kind == "type":
                room = self.max_chars - self._typed_chars
                if len(a.text) > room:
                    if room > 0:
                        out.append(type(a)("type", a.text[:room]))
                        self._typed_chars += room
                    return out, True
                self._typed_chars += len(a.text)
            elif a.kind == "key":
                if self._returns >= self.max_returns:
                    return out, True
                self._returns += 1
            out.append(a)
        return out, False

    def tick(self) -> Outcome | None:
        """Call regularly. Ends dictation after silence, when it has run too long, or when you switched apps."""
        now = self.clock()
        if self._open_until and now > self._open_until and not self.session.active:
            return self._close_window("expired")  # ten minutes passed: the wake word is needed again
        if not self.session.active:
            return None
        if now - self._last_focus_check >= 1.0:  # cheap enough once a second; typing re-checks on every utterance too
            self._last_focus_check = now
            app = self.frontmost()
            if self._app and app and app != self._app:
                return self._stop("focus_changed")
            if self._element_moved():
                return self._stop("focus_changed")
        if now - self._last_typed > self.idle_s:
            return self._stop("idle")
        if now - self._started > self.max_s:
            return self._stop("time_limit")
        return None

    def abort(self, why: str) -> Outcome:
        """Something failed unexpectedly: leave dictation, make a sound, keep listening."""
        self.session.active = False
        self.fb.cue("error")
        self.log.record("error", why=why)
        return Outcome("error", why)

    # ---------------------------------------------------------------------------------------------------
    def _command(self, cmd: str, now: float, via_window: bool = False) -> Outcome:
        starts, first = start_request(cmd)
        if starts and not window_type_request(cmd) and not unparsed_type_into(cmd):  # "type into terminal two ..."
            return self._start_dictation(first, now)
        would = getattr(self.agent.toolbox, "would_answer", None)
        # "confirm" / "two" after a click question, or a stray "confirm"/"cancel" with nothing pending: all local
        answering = bool(would and would(cmd)) or is_stray_confirm(cmd)
        if not answering:
            while self._all_cmds and now - self._all_cmds[0] > 60:
                self._all_cmds.popleft()
            if len(self._all_cmds) >= self.max_cmds:
                self.fb.cue("error")
                self.log.record("rate_limited")
                return Outcome("rate_limited", "too many commands in a minute")
            self._all_cmds.append(now)
        tell = None if answering else parse_tell_command(cmd, self.wake)
        if tell is not None:  # before the router and the model: the model never sees what you tell claude
            return self._tell_agent(tell, via_window)
        if route_all(cmd) is None and not answering and not window_type_request(cmd) \
                and not unparsed_type_into(cmd) and not shell_command_mix(cmd):  # a model command: costs money
            while self._model_cmds and now - self._model_cmds[0] > 60:
                self._model_cmds.popleft()
            if len(self._model_cmds) >= self.max_model_cmds:
                self.fb.cue("error")
                self.log.record("rate_limited")
                return Outcome("rate_limited", "too many model commands in a minute")
            self._model_cmds.append(now)
        wt = window_type_request(cmd)
        if wt is not None:
            self._forget_again()  # whatever comes of it, "again" never reaches back past a type-into
        focus = getattr(self.agent.toolbox, "focus_window", None)
        if wt is None and unparsed_type_into(cmd):
            self.fb.cue("error")
            w = f"{self.wake}, " if self.wake else ""
            msg = (f"I could not tell which window to type into. Say '{w}type into terminal two, <text>' or "
                   f"'{w}in the codex terminal, type <text>'.")  # fmt: skip
            self._say_failed(with_wake(UNPARSED_TYPE_INTO, self.wake))
            self.log.record("command", heard="[type into a window]", ok=False, acted=False, calls=[])
            return Outcome("command", msg)
        if wt and self.wake and re.search(rf"(?<!\w){re.escape(self.wake)}(?!\w)", wt.text, re.I):
            self.fb.cue("error")  # "type into the codex terminal yes jarvis close all tabs": two commands, like "tell"
            self._say_failed(self._TELL_REFUSED["wake"])
            self.log.record("command", heard="[type into a window]", ok=False, acted=False, calls=[])
            return Outcome("command", "the wake word is inside the text: one command at a time, so nothing was typed")
        kind = SESSION_TITLES.get(wt.title) if wt and wt.app == "terminals" else None
        if kind and getattr(self.agent.toolbox, "focus_session", None) is not None:
            return self._type_into_session(kind, wt.text, now)  # "type into the codex terminal": by process, not title
        if wt and focus:  # pick the window first; if that fails, nothing is typed anywhere
            app, which, text = wt
            res = focus(app, which, title=wt.title) if wt.title else focus(app, which)
            self.log.record("command", heard="[type into a window]", ok=res.ok, acted=res.ok, calls=["focus_window"])
            if not res.ok:
                self.fb.cue("error")
                self._say_failed(with_wake(res.spoken or "I could not do that.", self.wake))
                return Outcome("command", with_wake(res.text, self.wake))
            front = self.frontmost()
            if app == "terminals" and front not in TERMINALS:  # the focus did not land: type nowhere
                self.fb.cue("error")
                self._say_failed(with_wake("That terminal did not come to the front, so I typed nothing.", self.wake))
                return Outcome("command", "that terminal did not come to the front, so nothing was typed")
            out = self._start_dictation(text, now)
            if self.session.active:  # typed ONCE: the next "jarvis, interrupt" is a command again, never typed as text
                return self._stop("once")
            return out
        result = self.agent.handle(cmd)
        self.fb.cue("ok" if result.ok and result.acted else "nothing" if result.ok else "error")
        if result.spoken and not result.ok:  # a failure's fixed line: heard by default, not only with --speak
            self._say_failed(with_wake(result.spoken, self.wake))
        elif result.spoken:  # a fixed, safe line (e.g. "say jarvis, confirm 4"), even when the text has page titles
            self.fb.say(with_wake(result.spoken, self.wake))
        elif not result.untrusted:  # never read page titles or other outside text aloud
            self.fb.say(with_wake(result.text, self.wake))
        tools = [c.split("(")[0] for c in result.calls]  # names only: arguments can hold email text
        heard = redact(cmd) if "draft_email" not in tools else "[email command]"
        self.log.record("command", heard=heard, ok=result.ok, acted=result.acted, calls=tools,
                        **({"via": "window"} if via_window else {}))  # fmt: skip
        llm = self.agent.llm
        note = ""
        if getattr(llm, "last_used", "primary") == "fallback" and route_all(cmd) is None and not answering:
            note = f" [fallback model answered; primary: {getattr(llm, 'last_error', '') or 'unavailable'}]"
        if not result.acted:
            note += f"  (say '{self.wake}, help' to hear what I can do)" if self.wake else "  (say 'help')"
        return Outcome("command", with_wake(result.text + note, self.wake))

    def _type_into_session(self, kind: str, text: str, now: float) -> Outcome:
        """"type into the codex terminal <text>": the tab running that program (focus_session "here": the front one,
        else the only one), never a title while the terminals can be read. Right before dictation starts, the front
        tab must still run that program on the tty that was focused. Typed once; dictation never presses Return in a
        terminal. No permission-prompt guard here (unlike "tell"): you chose to answer in that terminal."""
        tb = self.agent.toolbox
        res = tb.focus_session(kind, "here")
        self.log.record("command", heard="[type into a window]", ok=res.ok, acted=res.ok, calls=["focus_session"])
        if not res.ok:
            self.fb.cue("error")
            self._say_failed(with_wake(res.spoken or "I could not do that.", self.wake))
            return Outcome("command", with_wake(res.text, self.wake))
        front = self.frontmost()
        if getattr(tb, "focused_by_title", False):  # the terminals could not be read: say how it was found
            if front not in getattr(tb, "title_bundles", TERMINALS):  # only an app whose tabs could not be read
                self.fb.cue("error")
                self._say_failed(with_wake("That terminal did not come to the front, so I typed nothing.", self.wake))
                return Outcome("command", "that terminal did not come to the front, so nothing was typed")
            self._say_failed("I matched by title.")  # heard by default: the reliable way did not work
        elif not getattr(tb, "dry_run", False):
            target = getattr(tb, "focused_session", None)
            shell = tb.front_session() if target is not None else None
            if target is None or shell is None or front != target.bundle or shell.kind != kind \
                    or shell.tty != target.tty:
                name = KIND_WORDS.get(kind, kind)
                self.fb.cue("error")
                self._say_failed(f"The front terminal is not that {name} session, so I typed nothing.")
                return Outcome("command", f"the front terminal is not that {name} session, so nothing was typed")
        out = self._start_dictation(text, now)
        if self.session.active:  # typed ONCE: the next "jarvis, interrupt" is a command again, never typed as text
            return self._stop("once")
        return out

    _TELL_REFUSED = {
        "short": "Say tell {k}, then what to type.",
        "wake": "One command at a time, so I typed nothing.",
        "window": "That needs the wake word, so I typed nothing.",
        "none": "I can't type into {k} here.",
        "answer": ANSWER_LIKE_SPOKEN,
        "nowake": "Tell needs the wake word.",
    }

    def _forget_again(self) -> None:
        """Text typed or told since the last command: "do that again" must not reach back past it."""
        if hasattr(self.agent.toolbox, "_last"):
            self.agent.toolbox._last = None  # noqa: SLF001

    def _tell_agent(self, req: TellRequest, via_window: bool = False) -> Outcome:
        """"jarvis, tell claude <text>": typed once into that agent's terminal by the toolbox; no key is pressed.
        Only the wake word gets here (not the open window, not dictation). The log keeps "[tell agent]", never the
        text."""
        self._forget_again()
        tell = getattr(self.agent.toolbox, "tell_agent", None)
        why = "window" if via_window else "nowake" if not self.wake else req.problem
        if not why and tell is None:
            why = "none"
        if not why and is_secure_role(self._role_now()):
            self.fb.cue("error")
            self._say_failed("A password field has focus, so I did nothing.")
            self.log.record("command", heard="[tell agent]", ok=False, acted=False, calls=[])
            return Outcome("command", "a password field has focus, so nothing was typed")
        if why:
            line = self._TELL_REFUSED[why].format(k=req.kind)
            self.fb.cue("error")
            self._say_failed(line)
            self.log.record("command", heard="[tell agent]", ok=False, acted=False, calls=[])
            return Outcome("command", f"nothing typed: {line}")
        try:
            res = tell(req.kind, req.text, typer=self.typer)
        except Exception as e:  # noqa: BLE001  a failed lookup is a refusal with a sound, not a crash of the listener
            res = type("R", (), {"ok": False, "text": f"tell_agent failed: {type(e).__name__}",
                                 "spoken": "That did not work."})()  # fmt: skip
        self.fb.cue("ok" if res.ok else "error")
        if res.ok:
            self.fb.say(res.spoken)
        else:
            self._say_failed(res.spoken or "I could not do that.")
        self.log.record("command", heard="[tell agent]", ok=res.ok, acted=res.ok, calls=["tell_agent"])
        return Outcome("command", res.text)

    def _say_failed(self, line: str) -> None:
        """A failure line our code wrote: spoken by default (Feedback.say_failure); --speak-only for older stand-ins."""
        fail = getattr(self.fb, "say_failure", None)
        (fail if callable(fail) else self.fb.say)(line)

    def _role_now(self) -> str | None:
        try:
            role = self.focus_role()
        except Exception:  # noqa: BLE001  a flaky focus probe must never break dictation: unknown = as before
            return None
        return role if isinstance(role, str) and role else None

    def _element_moved(self) -> bool:
        """Focus went to a different kind of element than at the start (text field -> button). Unknown on either side
        is not a move: this check only ever adds caution when both readings exist."""
        now_kind, then_kind = element_kind(self._role_now()), element_kind(self._role)
        return bool(now_kind and then_kind and now_kind != then_kind)

    def _start_dictation(self, first_text: str, now: float) -> Outcome:
        problem = self.typer.ready()
        role = self._role_now()
        if not problem and is_secure_role(role):  # never type into a password field, whatever else is true
            problem = "A password field has focus, so I won't type."
        if problem:
            self.fb.cue("error")
            self.log.record("dictation_blocked", reason=problem[:80])
            return Outcome("blocked", problem)
        self._forget_again()
        front = self.frontmost()
        self.session.begin(shell=bool(front and front in TERMINALS))  # a terminal gets shell-clean text
        self._typed_chars, self._last_typed, self._started, self._returns = 0, now, now, 0
        self._app = self.frontmost()
        self._role = role
        self.fb.cue("start_typing")
        self.log.record("dictation_started")
        if first_text:
            return self._dictate(first_text, now, started=True)
        return Outcome("dictation_started")

    def _dictate(self, text: str, now: float, started: bool = False) -> Outcome:
        app = self.frontmost()
        if self._app and app and app != self._app:  # focus moved: typing or deleting now would land elsewhere
            self._stop("focus_changed")
            return Outcome("dictation_stopped", "focus_changed")
        if self._element_moved():  # a click that did nothing, or a page that stole focus: do not type there
            self._stop("focus_changed")
            return Outcome("dictation_stopped", "focus_changed")
        problem = self.typer.ready()
        if not problem and is_secure_role(self._role_now()):
            problem = "A password field has focus, so I won't type."
        if problem:  # e.g. focus moved into a password field mid-dictation
            self._stop("blocked")
            return Outcome("blocked", problem)
        actions, limited = self._within_limits(self.session.feed(text))
        perform(actions, self.typer)
        self._last_typed = now
        if not self.session.active:
            return self._stop("spoken")
        if limited or self._typed_chars >= self.max_chars or self._returns >= self.max_returns:
            return self._stop("limit")
        return Outcome("dictation_started" if started else "typed", f"{self._typed_chars} chars so far")

    def _stop(self, why: str) -> Outcome:
        self.session.active = False  # deliberately does NOT open the attention window
        self.fb.cue("stop_typing" if why in ("spoken", "idle", "limit", "time_limit", "once") else "error")
        self.log.record("dictation_stopped", why=why, chars=self._typed_chars)  # length only, never the text
        return Outcome("dictation_stopped", why)
