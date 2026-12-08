"""Find the control a spoken command means. Deterministic first: it is instant, needs no model, and cannot be talked
into a different answer by text on the page. The model is only asked (controller.py) when this finds nothing clear."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .elements import CLICKABLE_ROLES, FOCUSABLE_ROLES, ROW_ONLY_ROLES, ROW_ROLES, Element, Snapshot

_NUMBERS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())}  # fmt: skip
_ORDINALS = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3, "fourth": 4, "4th": 4, "fifth": 5, "5th": 5,
    "sixth": 6, "6th": 6, "seventh": 7, "7th": 7, "eighth": 8, "8th": 8, "ninth": 9, "9th": 9, "tenth": 10,
    "10th": 10, "last": -1,
}  # fmt: skip
# What people say for a control whose label is a symbol or a different word (Calculator's "Add", "Multiply", ...).
_SYNONYMS: dict[str, str | tuple[str, ...]] = {
    "plus": "add", "minus": "subtract", "times": "multiply", "divided by": "divide", "equal": "equals",
    "clear": "all clear", "dismiss": "cancel", "okay": "ok", "exit": "close", "x": "close", "next": "continue",
    "go back": "back",
    "refresh": "reload", "reload": "refresh", "url": "address", "url bar": "address", "address bar": "address",
    "sign up": ("register", "create account"), "register": "sign up",
    # what people say when the label uses the other word (found by the golden set, tests/data/screen_cases.json)
    "discard": "dont save", "deny": "dont allow", "overwrite": "replace", "dot": "decimal", "point": "decimal",
    "trash": "delete", "hide sidebar": "close sidebar", "show sidebar": "open sidebar", "formatting": "format bar",
    "attachment": "attach", "attachments": "attach", "for": "4",
}  # fmt: skip
_FILLER = {"the", "a", "an", "on", "my", "please", "this", "that", "icon", "to"}
# Words that say what KIND of control is meant. "the send button" must not match a link called "send".
_ROLE_WORDS = {
    "button": {"Button", "MenuButton", "PopUpButton", "DisclosureTriangle"},
    "link": {"Link"},
    "checkbox": {"CheckBox"},
    "radio": {"RadioButton"},
    "tab": {"Tab", "RadioButton"},
    "menu": {"MenuItem", "MenuBarItem", "MenuButton", "PopUpButton"},
    "row": ROW_ONLY_ROLES,  # rows and cells are reachable by position only ("the third row"), never by name;
    "cell": frozenset({"Cell"}),  # a real table reports both, so "the second row" must not count the cells too
    "field": FOCUSABLE_ROLES,
    "box": FOCUSABLE_ROLES | {"CheckBox"},
    "bar": FOCUSABLE_ROLES,
}
# For "the second option": nouns that mean "one of a group of choices".
_CHOICE_NOUNS = {"option", "choice", "item", "entry", "one", "result", "answer"}
_LIST_NOUNS = {"item", "entry", "result"}  # "the third item" may also mean a row, when no group of choices is on screen
_CHOICE_ROLES = {"RadioButton", "CheckBox", "MenuItem", "Link", "Tab"}

MATCH_MIN = 0.8  # below this a label is not a match
FUZZY_MIN = 0.8  # similarity ratio for a misheard word ("cancle" for "cancel")
AMBIGUITY_MARGIN = 0.05  # candidates this close to the best are "equally good"
_SUBSET_FREE = 4  # a label this short may be said by any part of it ("send" for "Send now")
_SUBSET_COVER = 3  # a longer link/page label needs a third of it said: one word must not pick a sentence
_EXACT = 0.95  # a score at or above this is an exact label match
MIN_SIZE = 8  # points: a smaller control is a hairline or a hidden stub, not something a user can mean or hit


def normalise(text: str) -> str:
    """Lower-case words with punctuation gone and number words as digits ("seven" and "7" are the same control)."""
    text = re.sub(r"\b(\w+n) t\b", r"\1t", text.lower())  # "don t" (a router split the apostrophe) is "dont"
    text = re.sub(r"\b(do|does|did|is|are|was|were|can|could|would|should|have|has|had) not\b",
                  lambda m: m.group(1) + "nt", text)  # "do not save" is "dont save"
    words = re.findall(r"[a-z0-9]+", text.replace("'", "").replace("\u2019", "").replace("\u2018", ""))
    return " ".join(_NUMBERS.get(w, w) for w in words)


@dataclass(frozen=True)
class Request:
    target: str  # what is left after filler, kind and ordinal words are taken out
    kinds: frozenset[str] = frozenset()  # role names implied by "button", "link", ... (empty: any)
    ordinal: int | None = None  # 1-based; -1 is "last"
    choice: bool = False  # "second option": pick by position, not by name
    words: tuple[str, ...] = ()  # the target with kind words left in ("new tab"), in spoken order
    kind_words: tuple[str, ...] = ()  # the kind words that were taken out
    list_item: bool = False  # said "item", "entry" or "result": a row of a list or table can be the answer


_COMPOUND_KINDS = {("radio", "button"): "radio", ("check", "box"): "checkbox", ("text", "field"): "field",
                   ("search", "field"): "field", ("text", "box"): "box", ("input", "field"): "field"}  # fmt: skip


def _merge_compound_kinds(words: list[str]) -> list[str]:
    """"radio button" names ONE kind, not a radio plus any button ("the last radio button" is not the Done button)."""
    out: list[str] = []
    i = 0
    while i < len(words):
        pair = tuple(words[i:i + 2])
        if pair in _COMPOUND_KINDS and pair[0] != "search":  # "search field" keeps "search": it may be a label word
            out.append(_COMPOUND_KINDS[pair])
            i += 2
        else:
            out.append(words[i])
            i += 1
    return out


def parse_request(text: str) -> Request:
    words = _merge_compound_kinds([w for w in normalise(text).split() if w not in _FILLER])
    kinds: set[str] = set()
    ordinal = None
    choice = False
    rest: list[str] = []
    full: list[str] = []
    kind_words: list[str] = []
    list_item = False
    for w in words:
        if w in _ORDINALS and ordinal is None:
            ordinal = _ORDINALS[w]
        elif w in _ROLE_WORDS:
            kinds |= _ROLE_WORDS[w]
            kind_words.append(w)
            full.append(w)
        elif (w in _CHOICE_NOUNS or w == "1") and ordinal is not None:  # "the second one": normalise made "one" a 1
            choice = True
            list_item = list_item or w in _LIST_NOUNS
        else:
            rest.append(w)
            full.append(w)
    if ordinal is not None and not rest:
        choice = True  # "the second one", "the last button"
    return Request(" ".join(rest), frozenset(kinds), ordinal, choice, tuple(full), tuple(kind_words), list_item)


_NEGATIONS = {"dont", "not", "never", "no"}


def _stem(w: str) -> str:
    """A crude stem: "favorites" and "favorite" both give "favorit", "closing" and "close" both give "clos"."""
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 2 and w.endswith(suf):
            w = w[: -len(suf)]
            break
    return w[:-1] if len(w) > 4 and w.endswith("e") else w


def _score(target: str, e: Element) -> float:
    best = 0.0
    page_text = e.role == "Link" or e.in_web  # where a sentence-long label is someone else's text (a subject line)
    target_words = target.split()
    tw = [_stem(w) for w in target_words]
    target_stems = set(tw)
    target_has_negation = bool(_NEGATIONS.intersection(target_words))
    for rank, name in enumerate(e.names()):
        n = normalise(name)
        if not n:
            continue
        nw = [_stem(w) for w in n.split()]
        name_stems = set(nw)
        negated = n.startswith(("dont ", "do not ", "never ")) and not target_has_negation
        if target == n:
            s = 1.0
        elif tw == nw:
            s = 0.92  # same words but for an ending ("columns"); a label that says it exactly still wins
        elif tw and target_stems <= name_stems and (
                not page_text or len(nw) <= _SUBSET_FREE or len(target_stems) * _SUBSET_COVER >= len(nw)):  # fmt: skip
            s = 0.9 - 0.02 * min(5, len(nw) - len(tw))  # the label says more than the user did
        elif len(n) >= 3 and name_stems <= target_stems and len(tw) <= len(nw) + 2:
            s = MATCH_MIN  # the user said more than the label does ("send message" for "Send")
        elif len(n) >= 4 and target[:1] == n[:1]:
            ratio = SequenceMatcher(None, target, n).ratio()
            ok = ratio >= FUZZY_MIN  # a misheard word, not a guess
            s = MATCH_MIN + 0.1 * (ratio - FUZZY_MIN) / (1 - FUZZY_MIN) if ok else 0.0
        else:
            s = 0.0
        if negated:  # "allow" must never pick "Don't Allow"
            s = 0.0
        best = max(best, s * (0.95 if rank else 1.0))  # the primary label beats an alias
    return best


def _reading_order(elements: list[Element]) -> list[Element]:
    return sorted(elements, key=lambda e: (round(e.frame[1] / 12), e.frame[0]))


def _visible(e: Element, window: tuple[int, int, int, int]) -> bool:
    wx, wy, ww, wh = window
    cx, cy = e.center
    if e.role == "MenuBarItem":  # the menu bar sits above the window
        return e.enabled and e.frame[2] > 0 and e.frame[3] > 0
    return e.enabled and e.frame[2] > 0 and e.frame[3] > 0 and wx <= cx <= wx + ww and wy <= cy <= wy + wh


def candidates(snap: Snapshot, with_fields: bool = False, with_rows: bool = False) -> list[Element]:
    roles = CLICKABLE_ROLES
    if with_fields:
        roles = roles | FOCUSABLE_ROLES
    if with_rows:
        roles = roles | ROW_ROLES
    seen: set[tuple] = set()
    out = []
    for e in snap.elements:
        sig = (e.role, e.label, e.frame)
        if e.role not in roles or e.frame[2] < MIN_SIZE or e.frame[3] < MIN_SIZE:
            continue
        if _visible(e, snap.window_frame) and sig not in seen:  # a parent and child can repeat
            seen.add(sig)
            out.append(e)
    return out


@dataclass
class Match:
    kind: str  # "unique" | "ambiguous" | "none"
    best: list[Element]  # the unique hit, or the tied ones, or (for "none") the nearest few for the model to look at


def _says(e: Element, words: list[str]) -> bool:
    """Does one of the control's names contain all of these words?"""
    return any(set(words) <= set(normalise(n).split()) for n in e.names())


def find(snap: Snapshot, req: Request, _alias: bool = False) -> Match:
    if req.choice and req.ordinal is not None:
        return _by_position(snap, req)
    target = req.target
    if req.kind_words:  # "new tab", "copy link": the kind word is part of a label on screen, so keep it as a word
        words = {w for e in candidates(snap, True) for n in e.names() for w in normalise(n).split()}
        kept = [w for w in req.kind_words if w in words]
        if kept and req.target:
            kinds: set[str] = set()
            for w in req.kind_words:
                if w not in kept:
                    kinds |= _ROLE_WORDS[w]
            words_ = [w for w in req.words if w in req.target.split() or w in kept]
            m = find(snap, Request(" ".join(words_), frozenset(kinds), req.ordinal, req.choice))
            # The kind word only counts as part of the label if the control it found really says it ("New Tab"). A hit
            # on another label ("Archive" for "archive tab") means the user's kind word was ignored: keep the filter.
            if m.kind != "none" and all(_says(e, kept) for e in m.best):
                return m
    if not target:
        if req.kinds and req.ordinal is None:  # "the checkbox": the only one, or ask which
            pool = [e for e in candidates(snap, True) if e.role in req.kinds]
            if len(pool) == 1:
                return Match("unique", pool)
            return Match("ambiguous", _reading_order(pool)[:6]) if pool else Match("none", [])
        return Match("none", [])
    for with_fields in (False, True):  # text fields only when nothing clickable fits ("click search")
        pool = [e for e in candidates(snap, with_fields) if not req.kinds or e.role in req.kinds]
        scored = sorted(((_score(target, e), e) for e in pool), key=lambda p: -p[0])
        scored = [(s, e) for s, e in scored if s >= MATCH_MIN]
        if scored:
            top = scored[0][0]
            tied = [e for s, e in scored if s >= top - AMBIGUITY_MARGIN]
            if not with_fields and top < _EXACT:  # "password": a link that merely mentions it must not hide the field
                tied += _exact_fields(snap, req, target, tied)
            if any(e.in_web for e in tied) and not all(e.in_web for e in tied):
                tied = [e for e in tied if e.in_web]  # "search" means the page's field, not the browser's tab search
            if req.ordinal is None:
                tied = _prefer_primary(tied, target)
            if req.ordinal is not None:  # "the second send button"
                ordered = _reading_order(tied)
                i = req.ordinal - 1 if req.ordinal > 0 else len(ordered) - 1
                return Match("unique", [ordered[i]]) if 0 <= i < len(ordered) else Match("none", [])
            return Match("unique", tied) if len(tied) == 1 else Match("ambiguous", tied[:6])
    alts = _SYNONYMS.get(target)
    if alts and not _alias:
        for alt in ((alts,) if isinstance(alts, str) else alts):
            if alt != target:
                m = find(snap, Request(alt, req.kinds, req.ordinal, req.choice), _alias=True)
                if m.kind != "none":
                    return m
        if isinstance(alts, str) and alts != target:  # a single alias keeps its old answer, "none" included
            return find(snap, Request(alts, req.kinds, req.ordinal, req.choice), _alias=True)
    return Match("none", _nearest(snap, target, req))


_VARIANT_WORDS = {"options", "option", "more", "menu", "settings", "arrow", "chevron", "dropdown"}


def _prefer_primary(tied: list[Element], target: str) -> list[Element]:
    """"Send now" and its "Send options" chevron both begin with what the user said. Exactly two buttons, one of
    which is the first plus only menu words ("options", "more", ...), and the user said no more than their shared
    start: the plain action is meant. This only chooses between controls that already tied; policy still confirms."""
    if len(tied) != 2 or {e.role for e in tied} != {"Button"}:
        return tied
    tw = target.split()
    tails = []
    for e in tied:
        words = normalise(e.label).split()
        if not tw or words[: len(tw)] != tw:
            return tied
        tails.append(words[len(tw):])
    for i in (0, 1):
        plain, menu = tails[i], tails[1 - i]
        if menu and all(w in _VARIANT_WORDS for w in menu) and not any(w in _VARIANT_WORDS for w in plain):
            return [tied[i]]
    return tied


def _exact_fields(snap: Snapshot, req: Request, target: str, have: list[Element]) -> list[Element]:
    """Text fields whose own name is exactly what the user said. Clicking one only focuses it, so offering it next to a
    looser clickable hit costs a question at worst."""
    return [e for e in candidates(snap, True) if e.role in FOCUSABLE_ROLES and e not in have
            and (not req.kinds or e.role in req.kinds) and any(normalise(n) == target for n in e.names())]  # fmt: skip


def _dominant_group(choices: list[Element]) -> list[Element]:
    """"The last option" on a page that mixes radios, checkboxes and links: the options are the biggest group of one
    kind (the three plans), not every checkable thing. A tie keeps them all, as before."""
    by_role: dict[str, list[Element]] = {}
    for e in choices:
        by_role.setdefault(e.role, []).append(e)
    sizes = sorted((len(v) for v in by_role.values()), reverse=True)
    if len(sizes) < 2 or sizes[0] == sizes[1]:
        return choices
    return max(by_role.values(), key=len)


def _by_position(snap: Snapshot, req: Request) -> Match:
    pool = candidates(snap, with_rows=bool(req.kinds & ROW_ROLES) or req.list_item)  # rows: "row", "cell", "item"
    if req.kinds:
        pool = [e for e in pool if e.role in req.kinds]
    else:  # "the second option": the choices, not the OK and Cancel buttons beside them
        choices = _dominant_group([e for e in pool if e.role in _CHOICE_ROLES and e.names()])
        rows = [e for e in pool if e.role in ROW_ONLY_ROLES] if req.list_item else []  # only "item"/"entry"/"result"
        pool = choices if len(choices) >= 2 else rows if len(rows) >= 2 else []  # else do not pick some other control
    ordered = _reading_order(pool)
    i = req.ordinal - 1 if req.ordinal and req.ordinal > 0 else len(ordered) - 1
    return Match("unique", [ordered[i]]) if 0 <= i < len(ordered) else Match("none", [])


def _nearest(snap: Snapshot, target: str, req: Request, limit: int = 40) -> list[Element]:
    """What the model gets to choose from when nothing matched by name: every clickable control, best guesses first."""
    pool = [e for e in candidates(snap, with_fields=True) if not req.kinds or e.role in req.kinds]
    pool.sort(key=lambda e: -max((SequenceMatcher(None, target, normalise(n)).ratio() for n in e.names()), default=0))
    return pool[:limit]
