"""Command vocabulary built from standard command words and explicit user configuration."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any

from .router import _APP_ALIASES
from .tools import get_sites

NAME_WEIGHT = 3.0
WORD_WEIGHT = 2.25
PHRASE_WEIGHT = 3.0  # your own phrases and project names
MAX_ENTRIES = 200
MAX_PHRASE_WORDS = 4
MAX_PHRASE_CHARS = 32
MAX_PROJECT_PHRASES = 24  # "<phrase> in <project>" entries (each in up to 3 forms), so they never crowd out the rest
MIN_NAME_LETTERS = 4  # a one-word phrase or project shorter than this is too easy to hear in ordinary speech
_BRANDS = {
    "gmail": "Gmail", "linkedin": "LinkedIn", "github": "GitHub", "youtube": "YouTube", "chatgpt": "ChatGPT",
    "whatsapp": "WhatsApp", "hacker news": "Hacker News", "stack overflow": "Stack Overflow",
}  # fmt: skip
_COMMAND_WORDS = ("Type", "type", "Volume", "volume", "tab", "Mute", "Unmute", "terminal", "terminals", "arrange",
                  "interrupt", "Interrupt", "escape", "Escape", "codex", "Codex")  # fmt: skip
# One-word phrases that are everyday words: boosting them would pull ordinary talk toward a command.
_COMMON_WORDS = frozenset(
    "continue notes note status test tests build deploy start stop open close resume run go next back home work done "
    "yes no okay ok help list show clear exit quit logs log diff push pull commit merge check update reset save new "
    "call mail music play pause today later again more less read write send review fix print search find copy paste "
    "undo redo cancel confirm escape interrupt cursor".split()
)
_PHRASE_OK = re.compile(r"[a-z0-9][a-z0-9' .+-]*")


def _phrase_ok(phrase: str) -> bool:
    """A phrase or project name worth boosting: short, plain, and not one everyday word."""
    if not isinstance(phrase, str) or len(phrase) > MAX_PHRASE_CHARS or not _PHRASE_OK.fullmatch(phrase):
        return False
    words = phrase.split()
    if not words or len(words) > MAX_PHRASE_WORDS or " ".join(words) != phrase:
        return False
    if len(words) == 1:
        letters = sum(ch.isalpha() for ch in phrase)
        return letters >= MIN_NAME_LETTERS and phrase not in _COMMON_WORDS
    return True


def _forms(phrase: str) -> list[str]:
    """lower case, first letter capital (a sentence start), and Title Case (a proper noun)."""
    return list(dict.fromkeys((phrase, phrase[:1].upper() + phrase[1:], phrase.title())))


def _load(commands: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if commands is not None:
        return commands
    from . import custom

    try:
        return custom.load()
    except Exception:  # noqa: BLE001  a broken commands file must never stop listening
        return {}


def own_phrases(commands: Mapping[str, Any] | None = None) -> list[str]:
    """Your commands' own phrases and project names (never their aliases), in file order, deduplicated."""
    commands = _load(commands)
    out: list[str] = []
    for key, c in list(commands.items())[:200]:
        phrase = str(getattr(c, "phrase", key) or key).strip().lower()
        if _phrase_ok(phrase) and phrase not in out:
            out.append(phrase)
    return out


def project_phrases(commands: Mapping[str, Any] | None = None) -> list[str]:
    """Combine explicit command and project names; never load project aliases implicitly."""
    entries = list(_load(commands).values())[:200]
    runs = [str(c.phrase) for c in entries if getattr(c, "kind", "") == "run" and getattr(c, "where", "") == "new"
            and getattr(c, "projects", False) is True]  # fmt: skip
    projects = [str(c.phrase) for c in entries if getattr(c, "kind", "") == "project"]
    out: list[str] = []
    for r in runs:
        for p in projects:
            combo = f"{r} in {p}"
            if _phrase_ok(r) and _phrase_ok(p) and _phrase_ok(combo) and combo not in out:
                out.append(combo)
    return out[:MAX_PROJECT_PHRASES]


def command_vocabulary(wake: str = "jarvis", sites: dict[str, str] | None = None,
                       commands: Mapping[str, Any] | None = None) -> dict[str, float]:
    """{phrase: weight}, in priority order: the wake word, your phrases and projects, command words, then sites and
    apps. Capped at MAX_ENTRIES, so a long list drops sites first and never the wake word. Both the lower-case and the
    capitalised forms are listed because the model capitalises at sentence starts and for proper nouns."""
    names = set(get_sites() if sites is None else sites) | set(_APP_ALIASES)
    vocab: dict[str, float] = {}
    for form in (wake, wake.title()) if wake.strip() else ():  # first: the cap below can never push the wake word out
        vocab[form] = NAME_WEIGHT
    for phrase in own_phrases(commands) + project_phrases(commands):
        for form in _forms(phrase):
            vocab.setdefault(form, PHRASE_WEIGHT)
    for w in _COMMAND_WORDS:
        vocab.setdefault(w, WORD_WEIGHT)
    for n in sorted(names):
        if not n or n in {"x", "docs", "maps", "drive", "sheets"}:  # too short / too common as ordinary words
            continue
        for form in sorted({n, n.title(), _BRANDS.get(n, n.title())}):
            vocab.setdefault(form, NAME_WEIGHT)
    return dict(list(vocab.items())[:MAX_ENTRIES])


def vocabulary_source(wake: str) -> Callable[[], dict[str, float]]:
    """For ParakeetTranscriber: the vocabulary as it is now, asked once per command utterance. custom.load() is cached
    by the file's modification time (one stat); get_sites() reads sites.json (a few hundred bytes) each time. The
    transcriber rebuilds its booster only when the resulting list changed (an edited commands.json or sites.json is
    boosted from the next utterance on)."""
    return lambda: command_vocabulary(wake)
