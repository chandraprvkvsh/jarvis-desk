"""The boosted vocabulary includes your own phrases and projects (never aliases), keeps its order and
cap, and the transcriber rebuilds its booster when commands.json changes. No speech model: fakes only."""

from __future__ import annotations

import json
import os
import sys
import types
from dataclasses import dataclass

import pytest

from jarvis import custom
from jarvis.stt import ParakeetTranscriber
from jarvis.vocab import (
    MAX_ENTRIES,
    NAME_WEIGHT,
    PHRASE_WEIGHT,
    WORD_WEIGHT,
    command_vocabulary,
    own_phrases,
    vocabulary_source,
)

np = pytest.importorskip("numpy")


def write_commands(data):
    custom.COMMANDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    custom.COMMANDS_FILE.write_text(json.dumps(data))
    custom._cache.clear()


@pytest.fixture
def presets(tmp_path):
    for name in ("dev", "shell"):
        assert not custom.install_preset(name).error
    proj = tmp_path / "proj"
    for n in ("sampleapp", "sampletools", "web"):
        (proj / n).mkdir(parents=True)
    data = json.loads(custom.COMMANDS_FILE.read_text())
    data["sampleapp"] = {"project": str(proj / "sampleapp"), "aliases": ["sample app"]}
    data["sampletools"] = {"project": str(proj / "sampletools")}
    data["web"] = {"project": str(proj / "web")}  # under 4 letters: not boosted
    write_commands(data)
    return proj


def test_own_phrases_and_projects_are_boosted_but_never_aliases(presets):
    v = command_vocabulary("mac", sites={})
    for p in ("claude help", "Claude help", "Claude Help", "codex help", "resume claude", "continue claude",
              "git status", "git diff", "Git diff", "git log", "git branch", "clear screen", "where am i",
              "sampleapp", "Sampleapp", "sampletools", "Sampletools", "claude app", "claude"):
        assert v.get(p) == PHRASE_WEIGHT, p
    aliases = [a for c in custom.load().values() for a in c.aliases]
    assert aliases and not {f for a in aliases for f in (a, a.title(), a.capitalize())} & set(v)
    for gone in ("sample app", "cloud help", "kodex", "get status", "claude assist", "web", "Web", "cursor"):
        assert gone not in v, gone


def test_order_is_wake_then_phrases_then_command_words_then_sites(presets):
    keys = list(command_vocabulary("mac", sites={"jira": "https://j/"}))
    assert keys[:2] == ["mac", "Mac"]
    first_word, first_site = keys.index("Type"), keys.index("jira")
    assert max(keys.index(p) for p in ("claude help", "git diff", "sampletools")) < first_word < first_site
    assert {"interrupt", "Interrupt", "escape", "Escape", "codex"} <= set(keys)
    assert command_vocabulary("mac", sites={})["interrupt"] == WORD_WEIGHT


def test_cap_drops_sites_first_and_never_the_wake_word_or_your_phrases(presets):
    v = command_vocabulary("mac", sites={f"site{i:03d}": "https://x/" for i in range(400)})
    assert len(v) == MAX_ENTRIES == 200
    assert {"mac", "Mac", "claude help", "sampletools", "git diff", "Type", "interrupt"} <= set(v)
    assert "site399" not in v and "Site399" not in v


def test_many_phrases_are_capped_too():
    write_commands({f"say thing {i}": {"keys": "cmd+f"} for i in range(100)})
    v = command_vocabulary("mac", sites={})
    assert len(v) <= MAX_ENTRIES and list(v)[:2] == ["mac", "Mac"]


def test_dedupe_keeps_one_entry_at_the_first_place_and_weight():
    write_commands({"github": {"open": "https://github.com/"}})
    v = command_vocabulary("mac", sites={"github": "https://github.com/"})
    keys = list(v)
    assert keys.count("github") == 1 and keys.count("GitHub") == 1 and keys.index("github") < keys.index("Type")
    assert len(keys) == len(set(keys))


def test_the_site_spellings_that_broke_git_diff_are_not_boosted():
    v = command_vocabulary("mac", sites={"github": "https://github.com/", "youtube": "https://youtube.com/"})
    assert "github" in v and "GitHub" in v
    assert not {"git hub", "Git Hub", "you tube", "g mail", "linked in", "google mail"} & set(v)


@dataclass
class Fake:
    phrase: str
    aliases: tuple = ()


@pytest.mark.parametrize("phrase,ok", [
    ("claude help", True), ("git diff", True), ("where am i", True), ("standup", True),
    ("one two three four", True), ("one two three four five", False),  # at most 4 words
    ("a" * 33, False), ("abcd efgh ijkl mnop qrstu vwxyz", False),  # at most 32 characters
    ("continue", False), ("notes", False), ("status", False),  # one everyday word
    ("abc", False), ("x1", False),  # one name under 4 letters
    ("ok\x1b[31m go", False), ("bad\nline", False), ("tab\there", False), ("zero​width", False),
    ("rtl‮evil", False), ("", False), ("  ", False), ("dash-ok", True),
])  # fmt: skip
def test_phrase_limits_and_hostile_phrases(phrase, ok):
    assert (own_phrases({phrase: Fake(phrase)}) == [phrase]) is ok


def test_a_huge_or_garbled_commands_file_adds_nothing_and_never_raises():
    write_commands({("x" * 5000): {"keys": "cmd+f"}, "ok\x07bell": {"keys": "cmd+f"}})
    v = command_vocabulary("mac", sites={})
    assert all(len(k) <= 32 and k.isprintable() for k in v)
    custom.COMMANDS_FILE.write_text("{not json")
    custom._cache.clear()
    assert "mac" in command_vocabulary("mac", sites={})


def test_own_phrases_never_raises_when_the_commands_file_cannot_be_loaded(monkeypatch):
    monkeypatch.setattr(custom, "load", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert own_phrases() == [] and "mac" in command_vocabulary("mac", sites={})


# --- rebuild on file change -----------------------------------------------------------------------------------------
class Model:
    vocabulary = ["a", "b"]

    def __init__(self):
        self.configs = []

    def transcribe(self, path, **kw):
        self.configs.append(kw.get("decoding_config"))
        return types.SimpleNamespace(text="ok")


@pytest.fixture
def fake_parakeet(monkeypatch):
    built = []

    def words(v):
        built.append(dict(v))
        return ("words", tuple(v))

    mod = types.ModuleType("parakeet_mlx")
    mod.boost = types.SimpleNamespace(words=words, lift=lambda w, vocab: ("booster", w))
    mod.Beam = lambda beam_size, booster: ("beam", booster)
    mod.DecodingConfig = lambda decoding: ("config", decoding)
    monkeypatch.setitem(sys.modules, "parakeet_mlx", mod)
    return built


def bump(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


def test_booster_is_rebuilt_when_commands_json_changes_and_only_then(fake_parakeet):
    write_commands({"claude help": {"run": "claude", "in": "new", "enter": True}})
    m = Model()
    stt = ParakeetTranscriber(model=m, vocabulary=vocabulary_source("mac"))
    audio = np.zeros(1600, dtype="float32")
    stt.transcribe_command(audio)
    stt.transcribe_command(audio)
    assert len(fake_parakeet) == 1 and "claude help" in fake_parakeet[0]
    first = m.configs[-1]
    data = json.loads(custom.COMMANDS_FILE.read_text())
    data["sampletools deploy"] = {"keys": "cmd+f"}
    custom.COMMANDS_FILE.write_text(json.dumps(data))
    bump(custom.COMMANDS_FILE)
    stt.transcribe_command(audio)
    assert len(fake_parakeet) == 2 and "sampletools deploy" in fake_parakeet[1] and m.configs[-1] != first
    stt.transcribe_command(audio)
    assert len(fake_parakeet) == 2  # unchanged file: the same booster, no rebuild
    stt.transcribe_samples(audio)
    assert m.configs[-1] is None  # dictation never boosts


def test_a_failed_rebuild_keeps_the_booster_in_use(fake_parakeet, monkeypatch):
    vocab = {"v": {"mac": NAME_WEIGHT}}
    m = Model()
    stt = ParakeetTranscriber(model=m, vocabulary=lambda: dict(vocab["v"]))
    audio = np.zeros(1600, dtype="float32")
    stt.transcribe_command(audio)
    good = m.configs[-1]
    mod = sys.modules["parakeet_mlx"]
    monkeypatch.setattr(mod.boost, "lift", lambda w, v: (_ for _ in ()).throw(ValueError("bad")))
    vocab["v"] = {"mac": NAME_WEIGHT, "sampletools": PHRASE_WEIGHT}
    stt.transcribe_command(audio)
    assert m.configs[-1] == good and not stt._boost_failed


def test_a_vocabulary_source_that_raises_keeps_the_last_booster(fake_parakeet):
    state = {"boom": False}

    def src():
        if state["boom"]:
            raise OSError("gone")
        return {"mac": NAME_WEIGHT}

    m = Model()
    stt = ParakeetTranscriber(model=m, vocabulary=src)
    audio = np.zeros(1600, dtype="float32")
    stt.transcribe_command(audio)
    state["boom"] = True
    stt.transcribe_command(audio)
    assert m.configs[-1] == m.configs[0] is not None


def test_cli_builds_the_rebuilding_source_not_a_fixed_list(monkeypatch):
    from jarvis import cli

    seen = {}

    class Stop(Exception):
        pass

    def fake(**kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr(cli, "make_transcriber", fake)
    with pytest.raises(Stop):
        cli.main(["--listen", "--offline", "--wake", "mac"])
    assert callable(seen["vocabulary"]) and "mac" in seen["vocabulary"]()


def test_a_failed_first_build_is_retried_when_the_vocabulary_changes(fake_parakeet, monkeypatch):
    mod = sys.modules["parakeet_mlx"]
    good_lift = mod.boost.lift
    monkeypatch.setattr(mod.boost, "lift", lambda w, v: (_ for _ in ()).throw(ValueError("bad entry")))
    vocab = {"v": {"mac": NAME_WEIGHT}}
    clock = {"t": 0.0}
    m = Model()
    stt = ParakeetTranscriber(model=m, vocabulary=lambda: dict(vocab["v"]))
    stt._clock = lambda: clock["t"]
    audio = np.zeros(1600, dtype="float32")
    stt.transcribe_command(audio)
    assert m.configs[-1] is None and stt._boost_failed
    monkeypatch.setattr(mod.boost, "lift", good_lift)
    stt.transcribe_command(audio)
    assert m.configs[-1] is None  # same list: not retried
    vocab["v"] = {"mac": NAME_WEIGHT, "sampletools": PHRASE_WEIGHT}
    stt.transcribe_command(audio)
    assert m.configs[-1] is None  # changed, but within the retry pause
    clock["t"] += 61
    stt.transcribe_command(audio)
    assert m.configs[-1] is not None and not stt._boost_failed  # you fixed commands.json: boosting is back


# --- "<phrase> in <project>": speech-to-text heard "claude and sampleapp" -----------------------------------
def test_command_in_project_is_boosted_after_your_phrases_and_before_command_words(presets):
    from jarvis.vocab import MAX_PROJECT_PHRASES, project_phrases

    got = project_phrases()
    assert {"claude in sampleapp", "codex help in sampletools", "claude help in sampleapp"} <= set(got)
    assert not [p for p in got if "web" in p.split() or "sample app" in p] 
    assert all(len(p) <= 32 and len(p.split()) <= 4 for p in got) and len(got) <= MAX_PROJECT_PHRASES
    assert "continue claude in sampletools" in got  # 4 words, 26 characters: within the limits
    v = command_vocabulary("mac", sites={})
    keys = list(v)
    assert v["claude in sampleapp"] == PHRASE_WEIGHT and "Claude in sampleapp" in v
    assert keys.index("sampletools") < keys.index("claude in sampleapp") < keys.index("Type")
    assert len(v) <= MAX_ENTRIES


def test_only_new_window_run_entries_with_projects_make_project_phrases(tmp_path):
    from jarvis.vocab import project_phrases

    (tmp_path / "sampleapp").mkdir()
    write_commands({"claude": {"run": "claude", "in": "new", "projects": True},
                    "start claude help": {"run": "claude", "in": "new", "projects": True},  # 5 words with the project
                    "git status": {"run": "git status"}, "codex": {"run": "codex", "in": "new"},
                    "find": {"keys": "cmd+f"}, "sampleapp": {"project": str(tmp_path / "sampleapp")}})  # fmt: skip
    assert project_phrases() == ["claude in sampleapp"]


def test_project_phrases_are_capped(tmp_path):
    from jarvis.vocab import MAX_PROJECT_PHRASES, project_phrases

    data = {f"agent{i}": {"run": "claude", "in": "new", "projects": True} for i in range(10)}
    for i in range(10):
        (tmp_path / f"proj{i}").mkdir()
        data[f"proj{i}"] = {"project": str(tmp_path / f"proj{i}")}
    write_commands(data)
    assert len(project_phrases()) == MAX_PROJECT_PHRASES
    assert len(command_vocabulary("mac", sites={})) <= MAX_ENTRIES
