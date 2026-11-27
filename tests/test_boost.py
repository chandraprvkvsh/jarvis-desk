import json

import pytest

np = pytest.importorskip("numpy")

from functools import partial as _partial  # noqa: E402

from jarvis import tools  # noqa: E402
from jarvis.agent import Agent  # noqa: E402
from jarvis.feedback import ActivityLog, Feedback  # noqa: E402
from jarvis.handsfree import HandsFree  # noqa: E402

HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
from jarvis.stt import ParakeetTranscriber  # noqa: E402
from jarvis.tools import Toolbox  # noqa: E402
from jarvis.typers import DryTyper  # noqa: E402
from jarvis.vocab import MAX_ENTRIES, NAME_WEIGHT, WORD_WEIGHT, command_vocabulary  # noqa: E402


def test_vocabulary_has_wake_word_sites_apps_and_both_capitalisations():
    v = command_vocabulary("computer", {"gmail": "https://x/", "jira": "https://j/"})
    for k in ("computer", "Computer", "Gmail", "gmail", "Jira", "jira", "Chrome", "Slack"):
        assert k in v
    assert v["Gmail"] == NAME_WEIGHT and v["Type"] == WORD_WEIGHT


def test_brand_capitalisation_is_right():
    v = command_vocabulary("computer", {"linkedin": "https://x/", "github": "https://x/", "youtube": "https://x/"})
    assert {"LinkedIn", "GitHub", "YouTube"} <= set(v)


def test_users_own_sites_are_boosted(tmp_path, monkeypatch):
    f = tmp_path / "sites.json"
    f.write_text(json.dumps({"acme crm": "https://crm.example.com"}))
    monkeypatch.setattr(tools, "SITES_FILE", f)
    assert "Acme Crm" in command_vocabulary() and "acme crm" in command_vocabulary()


def test_vocabulary_is_bounded_and_skips_ordinary_words():
    v = command_vocabulary("computer", {f"site{i}": "https://x/" for i in range(500)})
    assert len(v) <= MAX_ENTRIES
    v2 = command_vocabulary("computer", {"docs": "https://x/", "maps": "https://x/", "x": "https://x/"})
    assert not {"docs", "maps", "Docs", "Maps", "x", "X"} & set(v2)  # too common as ordinary words to bias


class RecordingModel:
    """Fake parakeet model: records whether a decoding_config was passed."""

    def __init__(self):
        self.configs = []

    def transcribe(self, path, **kw):
        self.configs.append(kw.get("decoding_config"))
        return type("R", (), {"text": " hello "})()


def audio():
    return np.zeros(16000, dtype="float32")


def test_without_a_vocabulary_command_decoding_is_plain():
    m = RecordingModel()
    assert ParakeetTranscriber(model=m).transcribe_command(audio()) == "hello" and m.configs == [None]


def test_if_boosting_cannot_be_built_it_falls_back_to_plain_decoding_once():
    m = RecordingModel()  # has no .vocabulary, so building the booster raises
    stt = ParakeetTranscriber(model=m, vocabulary={"Gmail": 3.0})
    assert stt.transcribe_command(audio()) == "hello" and stt.transcribe_command(audio()) == "hello"
    assert m.configs == [None, None] and stt._boost_failed  # never retried, never raised


def test_plain_transcription_never_uses_boosting_even_with_a_vocabulary():
    m = RecordingModel()
    assert ParakeetTranscriber(model=m, vocabulary={"Gmail": 3.0}).transcribe_samples(audio()) == "hello"
    assert m.configs == [None]


class TwoModeSTT:
    def __init__(self):
        self.calls = []

    def transcribe_samples(self, _):
        self.calls.append("plain")
        return "Hello there."

    def transcribe_command(self, _):
        self.calls.append("boosted")
        return "Computer, type."


def test_command_mode_is_boosted_and_dictation_is_plain(tmp_path, runner):
    stt = TwoModeSTT()
    ctl = HandsFree(stt, Agent(None, Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"), frontmost=lambda: "com.apple.TextEdit")  # fmt: skip
    ctl.on_utterance(audio())  # command mode: "Computer, type." starts dictation
    assert ctl.session.active
    ctl.on_utterance(audio())  # dictation: faithful decoding
    assert stt.calls == ["boosted", "plain"]


def test_an_stt_without_command_mode_still_works(tmp_path, runner):
    class Plain:
        def transcribe_samples(self, _):
            return "Computer, open chrome."

    ctl = HandsFree(Plain(), Agent(None, Toolbox(runner)), DryTyper(out=lambda s: None), Feedback(enabled=False),
                    ActivityLog(tmp_path / "l.jsonl"))  # fmt: skip
    assert ctl.on_utterance(audio()).kind == "command"


def test_warm_up_covers_both_decoding_paths():
    m = RecordingModel()
    ParakeetTranscriber(model=m).warm_up((1.0, 2.0))
    assert len(m.configs) == 4  # plain + command for each length
