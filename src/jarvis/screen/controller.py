"""Click what the user said. The order of the steps is the safety design:

read the window -> app allowed? -> find the control (names first, the model only as a guess) -> policy: confirm or
refuse -> read the window AGAIN and check the control is still there and nothing is on top of it -> press."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from ..config import DEFAULT_WAKE
from . import policy
from .ax import AXScreen
from .elements import CLICKABLE_ROLES, FOCUSABLE_ROLES, ROW_ROLES, SECURE_SUBROLES, Element, Snapshot, safe_words
from .rank import rank
from .resolve import Match, Request, candidates, find, normalise, parse_request
from .som import color_words, strip_colors

MAX_TARGET = 120  # characters of a spoken or model-supplied target
PENDING_S = 12.0  # how long "say confirm" / "say the number" stays open
FRAME_SLACK = 6  # points a control may move between the two reads before it counts as a different control
_CANCEL = {"cancel", "no", "stop", "never mind", "nevermind", "forget it"}
_CONFIRM_CODE = re.compile(r"^(?:yes |i )?confirm(?: click)?(?: (\d))?$")
_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "first": 1, "second": 2, "third": 3, "fourth": 4,
          "fifth": 5, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5}  # fmt: skip


WRONG_CODES = 3  # this many wrong or bare confirm codes within a minute lock the click feature
LOCKOUT_S = 30.0
RATE_PER_MIN = 20  # real clicks allowed in any 60 seconds: a runaway loop or replayed audio cannot click forever
MAX_SPOKEN_WORDS = 12
MAX_ACK_WORDS = 4  # the spoken line after a successful click: "Clicked Compose."
HINT_ORDINAL = "Try: click the second one."  # fixed next-step hints: never screen text
HINT_LIST = "Say what can I click."
_NEVER_ECHO = {"computer", DEFAULT_WAKE, "confirm", "cancel"}  # "computer": the older wake word


# What a recogniser writes when it hears a digit word in "jarvis, confirm four". Only read after "confirm", and the
# digit still has to equal the code that was asked for: it raises the chance of a right match, not of a wrong one.
_HOMOPHONES = {"won": "1", "to": "2", "too": "2", "for": "4", "fore": "4", "ate": "8"}
_CONFIRM_HOMOPHONE = re.compile(r"^((?:yes |i )?confirm(?: click)?) (" + "|".join(_HOMOPHONES) + r")$")


def code_form(text: str) -> str:
    """normalise(), with a misheard digit word after "confirm" turned back into its digit."""
    t = normalise(text)
    m = _CONFIRM_HOMOPHONE.match(t)
    return f"{m.group(1)} {_HOMOPHONES[m.group(2)]}" if m else t


def _cap(spoken: str) -> str:
    words = spoken.split()
    return spoken if len(words) <= MAX_SPOKEN_WORDS else " ".join(words[:MAX_SPOKEN_WORDS])


_LEAD = {"number", "option", "item", "choice", "the"}


def _choice_number(t: str) -> int | None:
    """The 1-5 a spoken reply means, but only if the reply is JUST that ("two", "number two", "the second one")."""
    words = t.split()
    while words and words[0] in _LEAD:
        words = words[1:]
    if len(words) == 2 and words[1] in ("one", "1") and words[0] in _WORDS:
        words = words[:1]
    return _WORDS.get(words[0]) if len(words) == 1 else None


def is_answer_shape(text: str) -> bool:
    """Does this utterance look like a reply to a click question (confirm, cancel, a bare number)? A question that is
    not pending must not turn such a word into a model call, and a pending one must not swallow other commands."""
    t = code_form(text)
    return _CONFIRM_CODE.match(t) is not None or t in _CANCEL or _choice_number(t) is not None


@dataclass
class ScreenResult:
    ok: bool
    text: str  # shown on screen; contains screen text, so it is never spoken
    spoken: str = ""  # a fixed line built from sanitised words, safe to speak
    private: bool = False  # the window is sensitive: `text` (labels, a live code) must not be sent to the model


@dataclass
class Pending:
    kind: str  # "confirm" | "choose" | "trust"
    items: list[Element]
    snap: Snapshot
    inferred: bool
    expires: float
    code: str = ""  # a digit the user must say with "confirm": audio from a web page or call cannot know it
    pid: int | None = None  # the app the question was asked in; another app in front drops it
    title: str = ""  # the window title when the question was armed; a different title refuses the answer


def _ack(verb: str, e: Element) -> str:
    """The short spoken line after a click: the verb and at most the first words of the label, as plain ASCII words
    (letters and digits only, so screen text cannot add anything else). The role stands in for a missing label."""
    label = safe_words(e.label, 20)
    if len(safe_words(e.label, 200)) > 20 and " " in label:
        label = label.rsplit(" ", 1)[0]  # do not say half a word
    said = [w for w in label.split() if w.lower() not in _NEVER_ECHO]  # a label must not say the wake word or an answer
    words = (said or safe_words(e.role, 20).lower().split() or ["it"])[: MAX_ACK_WORDS - 1]
    return f"{verb} {' '.join(words)}."


def _next_step(snap: Snapshot) -> str:
    """What to try after a miss: pick by position when the screen has a list to pick from, else ask what is there."""
    return HINT_ORDINAL if find(snap, Request("", frozenset(), 2, True, list_item=True)).kind == "unique" else HINT_LIST


def _describe(e: Element) -> str:
    return f"{e.role.lower()} '{e.label or (e.aliases[0] if e.aliases else 'unnamed')}'"


def _near(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return all(abs(x - y) <= FRAME_SLACK for x, y in zip(a, b, strict=True))


def _window_flags(snap: Snapshot) -> dict[str, bool]:
    """Facts about the whole window that make every click in it need a confirmation (see policy.confirm_reason).
    `has_password_field` is read with getattr so an older Snapshot works; a secure field in the tree counts too."""
    secure = bool(getattr(snap, "has_password_field", False))
    secure = secure or any(e.subrole in SECURE_SUBROLES for e in snap.elements)
    return {"secure_window": secure, "truncated": bool(getattr(snap, "truncated", False)),
            "dialog_window": bool(getattr(snap, "dialog", False))}


def _which_spoken(spots: list[str]) -> str:
    """The spoken "which one?": each option's number and position, in fixed plain words (no screen text, no hyphens),
    as many as fit the spoken word cap; the rest are on screen. The how-to-answer tail is added only if it fits."""
    parts, left = ["Which one?"], MAX_SPOKEN_WORDS - 2
    for i, w in enumerate(spots, 1):
        more = 0 if i == len(spots) else 3  # room for "More on screen." when this is not the last option
        need = len(f"{i} {w}".split())
        if need + more > left:
            parts.append("More on screen.")
            return " ".join(parts)
        parts.append(f"{i} {w}" + ("." if i == len(spots) else ","))
        left -= need
    tail = f"Say {DEFAULT_WAKE}, number."
    return " ".join(parts + ([tail] if len(tail.split()) <= left else []))


def _where(e: Element, win: tuple[int, int, int, int]) -> str:
    """Where a control sits in its window, in fixed words (never screen text): "top left", "bottom", "center"."""
    x, y, w, h = win
    if w <= 0 or h <= 0:
        return "somewhere"
    cx, cy = e.center
    row = "top" if cy < y + h / 3 else "bottom" if cy >= y + 2 * h / 3 else "middle"
    col = "left" if cx < x + w / 3 else "right" if cx >= x + 2 * w / 3 else "center"
    if row == "middle":
        return "center" if col == "center" else f"middle {col}"
    return row if col == "center" else f"{row} {col}"


class ScreenController:
    def __init__(self, backend: Any = None, llm: Any = None, dry_run: bool = False, ask_model: bool = True,
                 clock: Any = time.monotonic, vision: bool = False, capture: Any = None,
                 highlight: Any = None, max_clicks_per_min: int = RATE_PER_MIN,
                 audit: Any = None, trust: Any = None, colour_of: Any = None):  # fmt: skip
        self.backend = backend or AXScreen()
        self.llm, self.dry_run, self.ask_model, self.clock = llm, dry_run, ask_model, clock
        self.highlight = highlight  # callable(frame): shows the user which control is about to be clicked
        self.audit = audit  # callable(dict) after each real action: {app, role, action, confirmed}; never a label
        self.trust = trust  # a TrustStore: clicking is opt-in per app. None (tests, library use): no such gate
        self.colour_of = colour_of  # callable(png, frame, size, window_frame) -> colour name; default: screen/som.py
        self.vision, self.capture = vision, capture  # screenshot fallback: opt-in, it sends an image of the window
        self.pending: Pending | None = None
        self.max_clicks_per_min = max_clicks_per_min
        self._acts: deque[float] = deque()  # times of real clicks, for the per-minute limit
        self._wrong: deque[float] = deque()  # times of wrong confirm codes
        self._locked_until = 0.0
        self._private = False  # was the window of the current command sensitive (see policy.model_refusal)?
        self.last_clicked: tuple[Element, int, str] | None = None  # (control, pid, window) of the last plain click

    # --- the spoken command ---------------------------------------------------------------------------------
    def click(self, target: str) -> ScreenResult:
        target = " ".join(str(target).split())[:MAX_TARGET]  # the matcher's cost grows with it; a label is never longer
        self._private = False
        return self._safely(lambda: self._click(target))

    def repeat(self) -> ScreenResult:
        """'Again': press the last plain click once more. Never a control that needed (or now needs) a confirm."""
        return self._safely(self._repeat)

    def _safely(self, fn: Any) -> ScreenResult:
        try:
            r = fn()
        except Exception:  # noqa: BLE001 - a failing backend must never crash the voice loop
            self.pending = None
            return ScreenResult(False, "Something went wrong, so I did not click.", "Something went wrong.")
        if r is not None:
            r.spoken = _cap(r.spoken)
            r.private = self._private
        return r

    def _front_pid(self) -> int | None:
        front = getattr(self.backend, "frontmost", lambda: None)()
        return front[2] if isinstance(front, tuple) and len(front) >= 3 else None

    def _repeat(self) -> ScreenResult:
        self.pending = None
        last = self.last_clicked
        if last is None:
            return ScreenResult(False, "Nothing to repeat.", "Nothing to repeat.")
        if self.locked():
            return self._locked_result()
        e, pid, window = last
        front = getattr(self.backend, "frontmost", lambda: None)()
        if front is not None and (policy.app_refusal(front[0], front[1]) or self._untrusted(front[0], front[1])):
            return ScreenResult(False, "The window changed, so I did not repeat.", "The window changed.")
        snap = self.backend.snapshot()
        if (snap is None or snap.pid != pid or snap.window != window or policy.app_refusal(snap.app, snap.bundle)
                or self._untrusted(snap.app, snap.bundle)):  # fmt: skip
            return ScreenResult(False, "The window changed, so I did not repeat.", "The window changed.")
        e2 = next((x for x in candidates(snap, True, with_rows=e.role in ROW_ROLES)
                   if x.key == e.key and _near(x.frame, e.frame)), None)  # fmt: skip
        if e2 is None or e2.names() != e.names():
            return ScreenResult(False, "That control moved or went away.", "That control moved.")
        if policy.element_refusal(e2) or policy.confirm_reason(e2, snap.window, False, bundle=snap.bundle,
                                                               **_window_flags(snap)):  # fmt: skip
            return ScreenResult(False, "I won't repeat that without asking.", "I won't repeat that.")
        return self._execute(snap, e2)

    def _untrusted(self, app: str, bundle: str) -> bool:
        """Has the user NOT allowed this app (or taken it back)? Always False when no gate applies."""
        if self.trust is None or self.dry_run or "JARVIS_SCREEN_APPS" in os.environ:
            return False
        return not self.trust.is_trusted(app, bundle)

    def require_trust(self, app: str, bundle: str) -> ScreenResult | None:
        """None when the user has allowed clicking in this app (or no gate is set). Otherwise asks, once: say the
        code and the app joins the trust list. JARVIS_SCREEN_APPS, when set, is the allow-list and replaces it."""
        if (self.trust is None or self.dry_run or "JARVIS_SCREEN_APPS" in os.environ
                or policy.app_refusal(app, bundle)):  # fmt: skip
            return None  # a denied app is refused by the caller's own check and can never be trusted
        if self.trust.is_trusted(app, bundle):
            return None
        if self.locked():  # a locked controller asks nothing: a replayed voice gets no fresh code to guess
            return self._locked_result()
        code = str(secrets.randbelow(9) + 1)
        here = Snapshot(app, bundle, "", (0, 0, 0, 0), [])
        name = " ".join(safe_words(app, 24).split()[:2]) or "this app"  # at most two plain words of the app's name
        self.pending = Pending("trust", [], here, False, self.clock() + PENDING_S, code, self._front_pid(), "")
        return ScreenResult(False, f"I haven't been allowed to click in {safe_words(app, 40) or 'this app'} yet. "
                                   f"Say '{DEFAULT_WAKE}, confirm {code}' to allow it.",
                            f"Allow clicking in {name}? Say {DEFAULT_WAKE}, confirm {code}.")

    def locked(self) -> bool:
        """True while repeated wrong codes have paused every question and click."""
        return self.clock() < self._locked_until

    @staticmethod
    def _locked_result() -> ScreenResult:
        return ScreenResult(False, "Too many wrong codes, so clicking is paused for a moment.",
                            "Too many wrong codes. Wait a moment.")  # fmt: skip

    def _click(self, target: str) -> ScreenResult:
        self.pending = None
        if self.locked():
            return self._locked_result()
        front = getattr(self.backend, "frontmost", lambda: None)()
        if front is not None:  # refuse BEFORE reading: a denied app's controls are not even looked at
            why = policy.app_refusal(front[0], front[1])
            if why:
                return ScreenResult(False, why + ".", "Not in this app.")
            ask = self.require_trust(front[0], front[1])
            if ask is not None:  # asked BEFORE reading: an app the user has not allowed is not even looked at
                return ask
        snap = self.backend.snapshot()
        if snap is None:
            return ScreenResult(False, "I can't read the screen: allow Accessibility for this terminal.",
                                "I can't read the screen.")  # fmt: skip
        why = policy.app_refusal(snap.app, snap.bundle)
        if why:
            return ScreenResult(False, why + ".", "Not in this app.")
        ask = self.require_trust(snap.app, snap.bundle)
        if ask is not None:
            return ask
        if not snap.elements:
            return ScreenResult(False, f"I can't see any controls in {snap.app}.", "I can't see any controls.")
        req = parse_request(target)
        match = find(snap, req)
        inferred, seen_label = False, ""
        colours = color_words(target)
        if colours and match.kind != "unique":  # "the blue button": answered from the pixels, on this Mac only
            narrowed, failed = self._by_colour(snap, target, colours)
            if failed is not None:
                return failed
            if narrowed is not None:
                match = narrowed
        flags = _window_flags(snap)
        private = policy.model_refusal(snap.window, snap.bundle, flags["secure_window"], flags["truncated"])
        self._private = bool(private)
        if match.kind == "none" and private:  # decided before any model call: the window stays on this Mac
            said = " ".join(safe_words(target).split()[:2]) or "that"
            return ScreenResult(False, f"I can't find '{safe_words(target, 60)}' by name, and I won't send this "
                                       f"window to the model ({private}).",
                                f"I can't find {said}. I won't ask the model about this window.")  # fmt: skip
        if match.kind == "none" and self.ask_model and match.best:
            i = rank(self.llm, target, snap.app, match.best)
            if i is not None:
                match, inferred = Match("unique", [match.best[i]]), True
        if match.kind == "none" and self.vision:
            seen = self._by_sight(snap, target)
            if seen is not None:
                match, inferred, seen_label = Match("unique", [seen[0]]), True, seen[1]
        if match.kind == "none":
            said = " ".join(safe_words(target).split()[:2]) or "that"  # two words leave room for the hint (12 words)
            return ScreenResult(False, f"I can't find '{safe_words(target, 60)}' on screen.",
                                f"I can't find {said} on screen. {_next_step(snap)}")  # fmt: skip
        if match.kind == "ambiguous":
            return self._ask_which(snap, match.best)
        return self._act(snap, match.best[0], inferred, seen_label=seen_label)

    def _by_colour(self, snap: Snapshot, target: str, colours: list[str]) -> tuple[Match | None, ScreenResult | None]:
        """Narrow "the blue button" to the controls whose pixels are blue. The screenshot is sampled here and dropped:
        it never goes to a model. (None, None) means "not decided": the normal flow carries on."""
        req = parse_request(strip_colors(target))
        named = find(snap, req) if req.target else Match("none", [])
        if named.kind in ("unique", "ambiguous"):
            pool = list(named.best)
        elif not req.target:  # "the blue one", "the blue button": every control of that kind
            pool = [e for e in candidates(snap) if not req.kinds or e.role in req.kinds][:40]
        else:
            return None, None
        if not pool:
            return None, None
        from .vision import capture_window_png

        shot = (self.capture or capture_window_png)(snap.pid)
        if shot is None:
            return None, ScreenResult(False, "I can't tell colours apart: allow Screen Recording for this terminal.",
                                      "I can't tell colours here.")  # fmt: skip
        png, size = shot
        if self.colour_of is None:
            from .som import dominant_color

            self.colour_of = dominant_color
        kept = [e for e in pool if self.colour_of(png, e.frame, size, snap.window_frame) in colours]
        if not kept:
            return None, None
        return (Match("unique", kept) if len(kept) == 1 else Match("ambiguous", kept[:5])), None

    def _by_sight(self, snap: Snapshot, target: str) -> tuple[Element, str] | None:
        """Ask the vision model where the control is, then find the real control at that spot. The point is only used
        to pick an element the Accessibility tree already offers: nothing is ever clicked at a raw coordinate. Returns
        the element and the model's own label for it, which the policy also checks (see _act)."""
        from .vision import capture_window_png, ground

        shot = (self.capture or capture_window_png)(snap.pid)
        if shot is None or self.llm is None:
            return None
        png, size = shot
        g = ground(self.llm, png, size, target, snap.window_frame)
        if g is None:
            return None
        under = self.backend.element_at(g.x, g.y, snap.pid)
        if under is None:
            return None
        for e in sorted(candidates(snap, True), key=lambda c: c.frame[2] * c.frame[3]):  # smallest holder first
            x, y, w, h = e.frame
            if x <= g.x <= x + w and y <= g.y <= y + h and (e.handle == under.handle or _near(e.frame, under.frame)
                                                            or self._same(under, e)):
                return e, g.label
        return None

    def _ask_which(self, snap: Snapshot, items: list[Element]) -> ScreenResult:
        items = items[:5]
        self.pending = Pending("choose", items, snap, False, self.clock() + PENDING_S, pid=snap.pid, title=snap.window)
        spots = [_where(e, snap.window_frame) for e in items]  # fixed words: identical labels stay distinguishable
        shown = ", ".join(f"{i}: {_describe(e)} ({w})" for i, (e, w) in enumerate(zip(items, spots, strict=True), 1))
        said = _which_spoken(spots)
        return ScreenResult(False, f"More than one match: {shown}. Say '{DEFAULT_WAKE}, <number>'.", said)

    def _act(self, snap: Snapshot, e: Element, inferred: bool, confirmed: bool = False,
             title: str | None = None, seen_label: str = "") -> ScreenResult:  # fmt: skip
        why = policy.element_refusal(e)
        if why:
            return ScreenResult(False, f"I won't click that: {why}.", "I won't click that.")
        reason = None
        if not confirmed:
            flags = _window_flags(snap)
            reason = policy.confirm_reason(e, snap.window, False, bundle=snap.bundle, unnamed_ok=inferred, **flags)
            if not reason and seen_label:  # the vision model's own words for the control are checked like a real label
                ghost = Element(e.role, seen_label, full_text=seen_label)
                reason = policy.confirm_reason(ghost, snap.window, False, bundle=snap.bundle, **flags)
            if not reason and inferred:
                reason = policy.confirm_reason(e, snap.window, True, bundle=snap.bundle, unnamed_ok=True, **flags)
        if reason:
            code = str(secrets.randbelow(9) + 1)
            self.pending = Pending("confirm", [e], snap, inferred, self.clock() + PENDING_S, code, snap.pid,
                                   snap.window)  # fmt: skip
            what = " ".join(safe_words(e.label or "it", 30).split()[:4]) or "it"
            said = f"Click {what}? Say {DEFAULT_WAKE}, confirm {code}."
            shown = f"Click {_describe(e)} in {snap.app}? ({reason}). Say '{DEFAULT_WAKE}, confirm {code}'."
            return ScreenResult(False, shown, said)
        return self._execute(snap, e, confirmed, title)

    # --- the spoken follow-up ("jarvis, confirm" / "jarvis, two" / "jarvis, cancel") ------------------
    def answer(self, text: str) -> ScreenResult | None:
        """Handle a reply to a pending question. None means "that was not an answer": the caller treats it as a new
        command (and the question is dropped, so a stray word can never confirm something later)."""
        self._private = False
        return self._safely(lambda: self._answer(text))

    def _answer(self, text: str) -> ScreenResult | None:
        p, self.pending = self.pending, None
        if p is None or self.clock() > p.expires:
            return None
        if self.locked():  # a question that was open when the lock engaged is dead
            return self._locked_result()
        f = _window_flags(p.snap)
        self._private = bool(policy.model_refusal(p.snap.window, p.snap.bundle, f["secure_window"], f["truncated"]))
        t = code_form(text)
        if t not in _CANCEL and p.pid is not None:
            now = self._front_pid()
            if now is not None and now != p.pid:  # another app came to the front: the question no longer applies
                if is_answer_shape(text):
                    return ScreenResult(False, "Another app is in front, so I dropped the question.",
                                        "The app changed, so I did nothing.")  # fmt: skip
                return None
        if t in _CANCEL:
            return ScreenResult(True, "Cancelled.", "Cancelled.")
        m = _CONFIRM_CODE.match(t)
        if p.kind == "trust" and m:
            if m.group(1) != p.code:
                self._note_wrong_code()
                return ScreenResult(False, "Cancelled: wrong code.", "Cancelled: wrong code.")
            if not self.trust.add(p.snap.app, p.snap.bundle):
                return ScreenResult(False, "I can't remember that app, so I will ask again each time.",
                                    "I can't remember that app.")  # fmt: skip
            return ScreenResult(True, f"OK, I can click in {safe_words(p.snap.app, 40) or 'this app'} now. "
                                      "Say your command again.", "OK. Say your command again.")  # fmt: skip
        if p.kind == "confirm" and m:
            if m.group(1) == p.code:
                return self._act(p.snap, p.items[0], p.inferred, confirmed=True, title=p.title)
            # a bare or wrong "confirm" cancels: the question is already cleared, and the code is never repeated
            # (replayed audio could otherwise keep probing until it hears the digit)
            self._note_wrong_code()
            return ScreenResult(False, "Cancelled: wrong code.", "Cancelled: wrong code.")
        if p.kind == "choose":
            n = _choice_number(t)
            if n is not None and 1 <= n <= len(p.items):
                return self._act(p.snap, p.items[n - 1], False)
        return None

    def _note_wrong_code(self) -> None:
        now = self.clock()
        self._wrong.append(now)
        while self._wrong and now - self._wrong[0] >= 60.0:
            self._wrong.popleft()
        if len(self._wrong) >= WRONG_CODES:
            self._locked_until = now + LOCKOUT_S
            self._wrong.clear()

    # --- doing it -------------------------------------------------------------------------------------------
    def _execute(self, snap: Snapshot, e: Element, confirmed: bool = False, title: str | None = None) -> ScreenResult:
        if self.dry_run:
            return ScreenResult(True, f"Would click {_describe(e)} in {snap.app}.")
        now = self.clock()
        while self._acts and now - self._acts[0] >= 60.0:
            self._acts.popleft()
        if len(self._acts) >= self.max_clicks_per_min:
            return ScreenResult(False, f"Too many clicks: the limit is {self.max_clicks_per_min} a minute.",
                                "Too many clicks. Wait a minute.")  # fmt: skip
        if self.highlight is not None:  # show the user the target FIRST; everything is re-checked after the pause
            self.highlight(e.frame)
            time.sleep(0.35)
        fresh = self.backend.snapshot()  # the screen may have changed since it was read (time of check, time of use)
        if title is not None and fresh is not None and fresh.window != title:
            return ScreenResult(False, "The window title changed since I asked, so I did not click.",
                                "The window changed.")  # fmt: skip
        if fresh is None or fresh.pid != snap.pid or fresh.window != snap.window:
            return ScreenResult(False, "The window changed, so I did not click.", "The window changed.")
        e2 = next((x for x in candidates(fresh, True, with_rows=e.role in ROW_ROLES)
                   if x.key == e.key and _near(x.frame, e.frame)), None)  # fmt: skip
        if e2 is None:
            return ScreenResult(False, "That control moved or went away, so I did not click.",
                                f"That control moved. {HINT_LIST}")  # fmt: skip
        why = policy.element_refusal(e2)
        if why:
            return ScreenResult(False, f"I won't click that: {why}.", "I won't click that.")
        if e2.names() != e.names() or (
                not confirmed
                and policy.confirm_reason(e2, fresh.window, bundle=fresh.bundle, **_window_flags(fresh))):
            return ScreenResult(False, "That control changed its name, so I did not click.",
                                "That control changed, so I did not click.")  # fmt: skip
        under = self.backend.element_at(*e2.center, fresh.pid)
        owner = getattr(self.backend, "owner_pid", None)
        if under is not None and owner is not None:  # a pixel-identical twin owned by another process is a cover
            theirs, mine = owner(under), owner(e2) or fresh.pid  # a sandboxed panel is wholly another process: fine
            if theirs is not None and theirs != mine:
                return ScreenResult(False, "Something is on top of that control, so I did not click.",
                                    "Something is covering it, so I did not click.")  # fmt: skip
        pressable = "Press" in e2.actions and e2.role not in FOCUSABLE_ROLES
        if (under is None and not pressable) or (under is not None and not self._same(under, e2)):
            return ScreenResult(False, "Something is on top of that control, so I did not click.",
                                "Something is covering it, so I did not click.")  # fmt: skip
        if e2.role in FOCUSABLE_ROLES:
            done, how = self.backend.focus(e2), "focus"
        elif e2.role in ROW_ROLES:  # a row is selected, not pressed; a backend that cannot select gets the click
            select = getattr(self.backend, "select", None)
            chosen = bool(select(e2)) if select is not None else False
            done = chosen or (under is not None and self.backend.click_at(*e2.center))  # never click blind
            how = "select" if chosen else "click"
        else:
            pressed = "Press" in e2.actions and self.backend.press(e2)
            done = pressed or (under is not None and self.backend.click_at(*e2.center))  # never click blind
            how = "press" if pressed else "click"
        if not done:
            return ScreenResult(False, f"I could not click {_describe(e2)}.", f"I could not click it. {HINT_LIST}")
        self._acts.append(now)
        self._record(fresh.app, e2.role, how, confirmed)
        # remember only plain clicks for "again": a control that needed a confirm is never repeated without one
        self.last_clicked = None if confirmed else (e2, fresh.pid, fresh.window)
        verb = "Focused" if e2.role in FOCUSABLE_ROLES else "Selected" if how == "select" else "Clicked"
        said = "" if policy.app_refusal(fresh.app, fresh.bundle) else _ack(verb, e2)  # nothing said about a denied app
        return ScreenResult(True, f"{verb} {_describe(e2)} in {fresh.app}.", said)  # what was clicked, not what it did

    def _record(self, app: str, role: str, action: str, confirmed: bool) -> None:
        """Tell the activity hook what was done: the app, the role and the kind of action. Never the label (it is
        screen text) and never an error out of the hook: the click has happened, and a broken log is not a failure."""
        if self.audit is None:
            return
        with contextlib.suppress(Exception):
            self.audit({"app": app, "role": role, "action": action, "confirmed": bool(confirmed)})

    @staticmethod
    def _same(under: Element, target: Element) -> bool:
        """Is what the system reports under the click point the target (or a harmless part of it)?"""
        if under.handle is not None and under.handle == target.handle:
            return True
        if under.role in CLICKABLE_ROLES | FOCUSABLE_ROLES:  # a different control sits there
            return under.key == target.key and _near(under.frame, target.frame)
        if target.role in ROW_ROLES:  # a row's own cells and their text are part of it
            if under.role not in ROW_ROLES | {"StaticText", "Image", "Text"}:
                return False
        elif under.role not in ("StaticText", "Image", "Text"):  # only a label or icon is a harmless part of a button
            return False
        x, y, w, h = target.frame
        ux, uy, uw, uh = under.frame
        return ux >= x - FRAME_SLACK and uy >= y - FRAME_SLACK and ux + uw <= x + w + FRAME_SLACK \
            and uy + uh <= y + h + FRAME_SLACK  # a label or icon inside the button  # fmt: skip
