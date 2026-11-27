"""A decode with NaN token confidences is junk ("<unk><unk>...", "ΨΨΨ..."): decode once more, else treat as silence."""

import math
import types

import pytest

np = pytest.importorskip("numpy")

from jarvis.stt import ParakeetTranscriber, _is_garbage  # noqa: E402

NAN = math.nan


def result(text, confidences=None):
    """Like parakeet_mlx.AlignedResult: .text and .tokens with .confidence. None: no token data at all."""
    r = types.SimpleNamespace(text=text)
    if confidences is not None:
        r.tokens = [types.SimpleNamespace(confidence=c) for c in confidences]
    return r


class Model:
    vocabulary = ["a", "b"]

    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def transcribe(self, path, **kw):
        self.calls.append(kw.get("decoding_config"))
        return self.results.pop(0)


def audio():
    return np.zeros(1600, dtype="float32")


def test_nan_confidence_is_garbage_and_normal_results_are_not():
    assert _is_garbage(result("<unk><unk>", [NAN, NAN]))
    assert _is_garbage(result("Mac, codex.", [0.9, NAN, 0.8]))  # one NaN: the logits were NaN, the text is noise
    assert not _is_garbage(result("Mac, codex.", [0.9, 0.001, 0.0]))  # low confidence is not garbage
    assert not _is_garbage(result("", []))


@pytest.mark.parametrize("r", [
    result("hello"),  # no .tokens (older parakeet-mlx, other fakes)
    result("hello", ["x"]),  # a confidence that is not a number
    types.SimpleNamespace(text="hello", tokens=None),
    types.SimpleNamespace(text="hello", tokens=[object()]),  # a token without .confidence
])  # fmt: skip
def test_results_without_usable_confidences_are_never_garbage(r):
    assert not _is_garbage(r)
    assert ParakeetTranscriber(model=Model(r)).transcribe_samples(audio()) == "hello"


def test_a_garbage_decode_is_run_once_more_and_the_clean_one_is_used():
    m = Model(result("<unk>" * 150, [NAN] * 150), result(" Mac, git diff. ", [0.9, 0.5]))
    assert ParakeetTranscriber(model=m).transcribe_samples(audio()) == "Mac, git diff."
    assert m.calls == [None, None]


def test_two_garbage_decodes_are_silence_never_junk_text():
    m = Model(result("Ψ" * 72, [NAN] * 72), result("Ψ" * 72, [NAN] * 72))
    assert ParakeetTranscriber(model=m).transcribe_samples(audio()) == ""
    assert len(m.calls) == 2  # at most one retry: a stuck model costs one extra decode, not a loop


def test_a_clean_decode_is_decoded_once():
    m = Model(result("hello", [0.9]))
    assert ParakeetTranscriber(model=m).transcribe_samples(audio()) == "hello" and len(m.calls) == 1


def test_the_boosted_retry_uses_the_same_boosted_config(monkeypatch):
    import sys

    mod = types.ModuleType("parakeet_mlx")
    mod.boost = types.SimpleNamespace(words=lambda v: ("words", tuple(v)), lift=lambda w, vocab: ("booster", w))
    mod.Beam = lambda beam_size, booster: ("beam", booster)
    mod.DecodingConfig = lambda decoding: ("config", decoding)
    monkeypatch.setitem(sys.modules, "parakeet_mlx", mod)
    m = Model(result("Ψ", [NAN]), result("Mac, codex.", [0.7]))
    stt = ParakeetTranscriber(model=m, vocabulary={"codex": 2.0})
    assert stt.transcribe_command(audio()) == "Mac, codex."
    assert m.calls[0] is not None and m.calls[0] == m.calls[1]


def test_transcribe_file_is_guarded_too(tmp_path):
    m = Model(result("<unk>", [NAN]), result("<unk>", [NAN]))
    assert ParakeetTranscriber(model=m).transcribe_file(tmp_path / "x.wav") == ""


def test_while_dictating_a_garbage_decode_is_silence_and_nothing_is_typed(tmp_path, runner):
    """Without the guard "<unk><unk>..." and "ΨΨΨ" pass the segmenter's `\\w` check and are typed into the app."""
    from functools import partial as _partial

    from jarvis.agent import Agent
    from jarvis.feedback import ActivityLog, Feedback
    from jarvis.handsfree import HandsFree
    HandsFree = _partial(HandsFree, wake="computer")  # scripts say "Computer, ..."
    from jarvis.tools import Toolbox
    from jarvis.typers import DryTyper

    junk = [result("<unk>" * 150, [NAN] * 150), result("Ψ" * 72, [NAN] * 72)]
    m = Model(result("Computer, type.", [0.9]), *junk, *junk, result("Hello there.", [0.9]))
    typed = []
    ctl = HandsFree(ParakeetTranscriber(model=m), Agent(None, Toolbox(runner)), DryTyper(out=typed.append),
                    Feedback(enabled=False), ActivityLog(tmp_path / "l.jsonl"), frontmost=lambda: "com.apple.TextEdit")
    outs = [ctl.on_utterance(audio()).kind for _ in range(4)]
    assert outs[0] == "dictation_started" and outs[1:3] == ["silence", "silence"] and ctl.session.active
    text = "".join(typed)
    assert "Hello there" in text and "unk" not in text and "Ψ" not in text
