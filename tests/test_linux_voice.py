"""Linux voice: explicit engine configuration, pinned model resolution, transcript hygiene, capture via
arecord/pw-record, and spoken feedback through fixed argv. Every engine and tool is faked: nothing real is touched."""

import io
import struct
import sys
import threading
import types
import wave
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from jarvis import audio  # noqa: E402
from jarvis import linux_voice as lv  # noqa: E402
from jarvis.feedback import Feedback, speakable_text  # noqa: E402


class Clock:
    t = 100.0

    def __call__(self):
        return self.t


def seg(text, lp=-0.2, ns=0.01, cr=1.2):
    return types.SimpleNamespace(text=text, avg_logprob=lp, no_speech_prob=ns, compression_ratio=cr)


# ------------------------------------------------------------------------------------------------ configuration
def test_linux_without_an_engine_is_an_error_naming_the_key(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(lv.VoiceConfigError, match="JARVIS_STT_ENGINE"):
        lv.stt_settings({}, ())


def test_mac_default_is_unchanged_parakeet(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    assert lv.stt_settings({}, ()).engine == "parakeet"
    from jarvis.stt import ParakeetTranscriber

    assert isinstance(lv.make_transcriber(env={}, files=()), ParakeetTranscriber)


def test_engine_and_options_are_validated(monkeypatch):
    s = lv.stt_settings({"JARVIS_STT_ENGINE": "faster-whisper", "JARVIS_STT_MODEL": "tiny.en",
                         "JARVIS_STT_THREADS": "4", "JARVIS_STT_HOTWORDS": "on"}, ())  # fmt: skip
    assert (s.engine, s.model, s.threads, s.hotwords, s.compute, s.device) == (
        "faster-whisper", "tiny.en", 4, True, "int8", "cpu")
    for bad in ({"JARVIS_STT_ENGINE": "whisper"}, {"JARVIS_STT_ENGINE": "vosk"},
                {"JARVIS_STT_ENGINE": "faster-whisper", "JARVIS_STT_THREADS": "-1"},
                {"JARVIS_STT_ENGINE": "faster-whisper", "JARVIS_STT_COMPUTE": "float16"},
                {"JARVIS_STT_ENGINE": "faster-whisper", "JARVIS_STT_LANGUAGE": "e n"}):  # fmt: skip
        with pytest.raises(lv.VoiceConfigError):
            lv.stt_settings(bad, ())


def test_vosk_needs_an_existing_absolute_folder(tmp_path):
    with pytest.raises(lv.VoiceConfigError, match="absolute"):
        lv.stt_settings({"JARVIS_STT_ENGINE": "vosk", "JARVIS_VOSK_MODEL_PATH": "model"}, ())
    s = lv.stt_settings({"JARVIS_STT_ENGINE": "vosk", "JARVIS_VOSK_MODEL_PATH": str(tmp_path)}, ())
    assert s.vosk_path == str(tmp_path)


def test_environment_wins_over_model_env_and_symlinked_files_are_ignored(tmp_path):
    f = tmp_path / "model.env"
    f.write_text("JARVIS_STT_ENGINE=vosk\nJARVIS_STT_MODEL=small.en # comment\n")
    assert lv.pick("JARVIS_STT_MODEL", {}, (f,)) == "small.en"
    assert lv.pick("JARVIS_STT_ENGINE", {"JARVIS_STT_ENGINE": "faster-whisper"}, (f,)) == "faster-whisper"
    link = tmp_path / "link.env"
    link.symlink_to(f)
    assert lv.pick("JARVIS_STT_MODEL", {}, (link,)) == ""


def test_factory_builds_the_named_engine():
    t = lv.make_transcriber(env={"JARVIS_STT_ENGINE": "faster-whisper"}, files=())
    assert isinstance(t, lv.FasterWhisperTranscriber)


# --------------------------------------------------------------------------------------------- pinned models
@pytest.fixture
def hub(monkeypatch, tmp_path):
    mod = types.ModuleType("huggingface_hub")
    mod.calls = []
    monkeypatch.setitem(sys.modules, "huggingface_hub", mod)
    monkeypatch.delenv("HF_HUB_DISABLE_TELEMETRY", raising=False)
    return mod


def _folder(tmp_path, content=b"weights"):
    for f in lv.ALLOWED_FILES:
        (tmp_path / f).write_bytes(content if f == "model.bin" else b"{}")
    return str(tmp_path)


def test_cached_pinned_model_loads_without_network(hub, tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    import hashlib

    repo, rev, _ = lv.FASTER_WHISPER_PINS["base.en"]
    monkeypatch.setitem(lv.FASTER_WHISPER_PINS, "base.en", (repo, rev, hashlib.sha256(b"weights").hexdigest()))

    def fake(r, revision=None, local_files_only=False, allow_patterns=None):
        assert allow_patterns == lv.ALLOWED_FILES and "model.bin" in allow_patterns
        hub.calls.append((r, revision, local_files_only))
        return folder

    hub.snapshot_download = fake
    assert lv.resolve_faster_whisper("base.en") == folder
    assert hub.calls == [(repo, rev, True)]  # one offline lookup, no download
    assert sys.modules["os"].environ["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_download_is_pinned_and_a_bad_hash_is_refused(hub, tmp_path):
    folder = _folder(tmp_path, b"tampered")

    def fake(r, revision=None, local_files_only=False, allow_patterns=None):
        hub.calls.append((revision, local_files_only))
        if local_files_only:
            raise FileNotFoundError
        return folder

    hub.snapshot_download = fake
    with pytest.raises(lv.VoiceConfigError, match="integrity"):
        lv.resolve_faster_whisper("tiny.en")
    assert hub.calls == [(lv.FASTER_WHISPER_PINS["tiny.en"][1], True), (lv.FASTER_WHISPER_PINS["tiny.en"][1], False)]


def test_allowlist_has_no_pickle_or_code_and_pins_are_full_hashes():
    assert not [f for f in lv.ALLOWED_FILES if f.endswith((".pt", ".pth", ".pkl", ".pickle", ".py", ".bin.index"))]
    for repo, rev, sha in lv.FASTER_WHISPER_PINS.values():
        assert repo.startswith("Systran/") and len(rev) == 40 and len(sha) == 64


def test_local_model_folder_must_be_absolute_and_hold_the_weights(tmp_path):
    with pytest.raises(lv.VoiceConfigError):
        lv.resolve_faster_whisper("relative/dir")
    with pytest.raises(lv.VoiceConfigError, match="lacks"):
        lv.resolve_faster_whisper(str(tmp_path))
    assert lv.resolve_faster_whisper(_folder(tmp_path)) == str(tmp_path)


# ------------------------------------------------------------------------------------------- transcript hygiene
@pytest.mark.parametrize("segs, want", [
    ([seg(" Jarvis, open notes.")], "Jarvis, open notes."),
    ([seg("Jarvis,"), seg("volume down")], "Jarvis, volume down"),
    ([seg("Thank you.", lp=-1.4, ns=0.8)], ""),  # the model doubts it is speech
    ([seg("Thank you.", lp=-0.9, ns=0.05)], ""),  # stock phrase and unsure
    ([seg("Thank you.", lp=-0.1, ns=0.01)], ""),  # a lone stock phrase is dropped even when the model is sure
    ([seg("[BLANK_AUDIO]")], ""),
    ([seg("(music) *sigh*")], ""),
    ([seg("♪ ♪")], ""),
    ([seg("you you you you you you")], ""),
    ([seg("abc", cr=3.5)], ""),
    ([seg("confirm 4 7", lp=float("nan"))], ""),
    ([seg("confirm 4 7", ns=float("nan"))], ""),
    ([], ""),
])  # fmt: skip
def test_accept_segments(segs, want):
    assert lv.accept_segments(segs) == want


@pytest.mark.parametrize("said, want", [
    ("Confirm four.", "Confirm 4"), ("Jarvis, confirm three", "Jarvis, confirm 3"),
    ("confirm click seven!", "confirm click 7"),
    ("confirm four seven", "confirm four seven"),  # only a lone digit word that ends the utterance
    ("confirm for", "confirm for"), ("I confirm one thing", "I confirm one thing"), ("open notes", "open notes"),
    ("confirm", "confirm"),
])  # fmt: skip
def test_digit_words_after_confirm_become_digits(said, want):
    assert lv.digitize_confirm(said) == want
    assert lv.accept_segments([seg(said)]) == want


class FakeWhisper:
    def __init__(self, segs):
        self.segs, self.calls = segs, []

    def transcribe(self, audio_in, **kw):
        self.calls.append((audio_in, kw))
        return iter(self.segs), types.SimpleNamespace()


def test_faster_whisper_transcriber_uses_safe_decode_options():
    m = FakeWhisper([seg("open notes")])
    t = lv.FasterWhisperTranscriber(lv.SttSettings("faster-whisper"), model=m)
    assert t.transcribe_samples(np.zeros(16000, "float32")) == "open notes"
    kw = m.calls[0][1]
    assert kw["condition_on_previous_text"] is False and kw["vad_filter"] is True and kw["language"] == "en"
    assert "hotwords" not in kw


def test_hotwords_are_off_by_default_and_bounded_when_on():
    vocab = {"Gmail": 3.0, "bad;word$": 9.0, **{f"w{i}": 1.0 for i in range(500)}}
    m = FakeWhisper([seg("x")])
    off = lv.FasterWhisperTranscriber(lv.SttSettings("faster-whisper"), model=m, vocabulary=vocab)
    off.transcribe_command(np.zeros(16000, "float32"))
    assert "hotwords" not in m.calls[0][1]
    on = lv.FasterWhisperTranscriber(lv.SttSettings("faster-whisper", hotwords=True), model=m, vocabulary=lambda: vocab)
    on.transcribe_command(np.zeros(16000, "float32"))
    hw = m.calls[1][1]["hotwords"]
    assert hw.startswith("Gmail") and "$" not in hw and len(hw) <= 400


def test_a_failing_vocabulary_source_means_plain_decoding():
    def boom():
        raise RuntimeError("x")

    m = FakeWhisper([seg("x")])
    t = lv.FasterWhisperTranscriber(lv.SttSettings("faster-whisper", hotwords=True), model=m, vocabulary=boom)
    assert t.transcribe_command(np.zeros(16000, "float32")) == "x" and "hotwords" not in m.calls[0][1]


def _wav(path, data, rate=16000, ch=1):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.asarray(data) * 32767).astype("<i2").tobytes())


def test_read_wav_resamples_and_downmixes(tmp_path):
    _wav(tmp_path / "a.wav", np.full(22050, 0.5), rate=22050)
    x = lv.read_wav_samples(tmp_path / "a.wav")
    assert abs(len(x) - 16000) <= 1 and abs(float(x.mean()) - 0.5) < 0.01
    _wav(tmp_path / "s.wav", np.tile([0.5, -0.5], 1600), ch=2)
    assert float(np.abs(lv.read_wav_samples(tmp_path / "s.wav")).max()) < 0.01
    (tmp_path / "x.bin").write_bytes(b"not a wav")
    assert lv.read_wav_samples(tmp_path / "x.bin") is None


def test_transcribe_file_passes_samples_not_a_path(tmp_path):
    _wav(tmp_path / "a.wav", np.zeros(8000))
    m = FakeWhisper([seg("hello")])
    assert lv.FasterWhisperTranscriber(model=m).transcribe_file(tmp_path / "a.wav") == "hello"
    assert not isinstance(m.calls[0][0], str)


class FakeVoskRec:
    def __init__(self, model, rate):
        self.fed = 0

    def SetWords(self, v):  # noqa: N802
        pass

    def AcceptWaveform(self, b):  # noqa: N802
        self.fed += len(b)

    def FinalResult(self):  # noqa: N802
        return '{"text": "open notes", "result": [{"conf": 1.0}]}'


def test_vosk_transcriber(monkeypatch):
    mod = types.ModuleType("vosk")
    mod.KaldiRecognizer = FakeVoskRec
    monkeypatch.setitem(sys.modules, "vosk", mod)
    t = lv.VoskTranscriber(lv.SttSettings("vosk"), model=object())
    assert t.transcribe_samples(np.zeros(16000, "float32")) == "open notes"


# ------------------------------------------------------------------------------------------------ audio capture
def test_recorder_argv_is_fixed_and_devices_are_validated():
    assert lv.recorder_argv("arecord", "plughw:1,0")[-2:] == ["-D", "plughw:1,0"]
    assert lv.recorder_argv("arecord")[:2] == ["arecord", "-q"]
    pw = lv.recorder_argv("pw-record", "alsa_input.usb")
    assert pw[-3:] == ["--target", "alsa_input.usb", "-"]
    for bad in ("-D", "a b", "x;y", "$(id)", "a\nb", "x" * 80):
        with pytest.raises(lv.VoiceConfigError):
            lv.audio_device({"JARVIS_AUDIO_DEVICE": bad}, ())
    with pytest.raises(lv.VoiceConfigError):
        lv.audio_backend({"JARVIS_AUDIO_BACKEND": "pulse"}, ())
    assert lv.audio_backend({}, ()) == "sounddevice"


class FakeProc:
    def __init__(self, data):
        self.stdout = io.BytesIO(data)
        self.terminated = self.killed = False

    def poll(self):
        return 0 if self.stdout.tell() >= len(self.stdout.getvalue()) else None

    def terminate(self):
        self.terminated = True

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


def _pcm(n, v=0.25):
    return (np.full(n, v) * 32767).astype("<i2").tobytes()


def test_subprocess_stream_delivers_float_blocks_like_sounddevice():
    got, proc = [], FakeProc(_pcm(960))
    done = threading.Event()

    def cb(indata, frames, ti, status):
        got.append(indata)
        done.set()

    s = lv.SubprocessStream(["arecord"], cb, 480, popen=lambda argv, **k: proc)
    with s:
        done.wait(2)
        s._thread.join(2)
    assert proc.terminated and sum(len(b) for b in got) == 960
    assert got[0].ndim == 2 and got[0].dtype == np.float32 and abs(float(got[0][0, 0]) - 0.25) < 1e-3


def test_pw_record_wav_header_is_skipped():
    hdr = b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
    hdr += b"data" + struct.pack("<I", 0xFFFFFFFF)
    got = []
    s = lv.SubprocessStream(["pw-record"], lambda i, f, t, st: got.append(i), 480,
                            popen=lambda argv, **k: FakeProc(hdr + _pcm(480)), wav_header=True)  # fmt: skip
    with s:
        s._thread.join(2)
    assert len(got) == 1 and abs(float(got[0][0, 0]) - 0.25) < 1e-3


def test_open_input_dispatch(monkeypatch):
    monkeypatch.setattr(lv.shutil, "which", lambda n: "/usr/bin/" + n if n == "arecord" else None)
    sentinel = object()
    assert lv.open_input(lambda *a: None, 480, lambda: sentinel, {}, ()) is sentinel  # unset: sounddevice, as before
    s = lv.open_input(lambda *a: None, 480, lambda: sentinel, {"JARVIS_AUDIO_BACKEND": "arecord",
                                                               "JARVIS_AUDIO_DEVICE": "plughw:1,0"}, ())  # fmt: skip
    assert s.argv[0] == "arecord" and s.argv[-2:] == ["-D", "plughw:1,0"]
    with pytest.raises(lv.VoiceConfigError, match="not installed"):
        lv.open_input(lambda *a: None, 480, lambda: sentinel, {"JARVIS_AUDIO_BACKEND": "pw-record"}, ())

    def broken():
        raise OSError("no portaudio")

    auto = lv.open_input(lambda *a: None, 480, broken, {"JARVIS_AUDIO_BACKEND": "auto"}, ())
    assert auto.argv[0] == "arecord"  # auto falls back to the capture tool that exists
    monkeypatch.setattr(lv.shutil, "which", lambda n: None)
    with pytest.raises(lv.VoiceConfigError, match="No audio input"):
        lv.open_input(lambda *a: None, 480, broken, {"JARVIS_AUDIO_BACKEND": "auto"}, ())


def test_blockstream_and_recorder_read_through_the_arecord_backend(monkeypatch):
    monkeypatch.setenv("JARVIS_AUDIO_BACKEND", "arecord")
    monkeypatch.setattr(lv.shutil, "which", lambda n: "/usr/bin/" + n)
    made = []

    def fake_popen(argv, **k):
        made.append(argv)
        return FakeProc(_pcm(4800))

    monkeypatch.setattr(lv.subprocess, "Popen", fake_popen)
    stop = threading.Event()
    blocks = []
    bs = audio.BlockStream(stall_s=0.3, zero_stall_s=5.0)
    for b in bs.blocks(stop):
        if b is not None:
            blocks.append(b)
        if len(blocks) >= 10:
            stop.set()
    assert made and made[0][0] == "arecord" and len(blocks) >= 10
    rec = audio.Recorder().record(_Stopper(0.3))
    assert len(rec) > 0


class _Stopper(threading.Event):
    def __init__(self, after):
        super().__init__()
        threading.Timer(after, self.set).start()


def test_default_sounddevice_path_is_untouched_when_backend_unset(monkeypatch):
    monkeypatch.delenv("JARVIS_AUDIO_BACKEND", raising=False)
    monkeypatch.delenv("JARVIS_AUDIO_DEVICE", raising=False)
    opened = {}

    class SD:
        @staticmethod
        def InputStream(**kw):  # noqa: N802
            opened.update(kw)
            return object()

        @staticmethod
        def query_devices(kind=None):
            return {"index": 2}

    monkeypatch.setitem(sys.modules, "sounddevice", SD)
    audio.BlockStream()._open()
    assert opened["device"] == 2 and opened["samplerate"] == 16000


# ------------------------------------------------------------------------------------------ spoken feedback
def backend(tts="espeak-ng", cue="none", **kw):
    return lv.LinuxFeedbackBackend(tts, cue, which=lambda n: "/usr/bin/" + n, **kw)


def test_espeak_argv_is_fixed_and_text_follows_double_dash():
    fb = Feedback(speak=True, popen=lambda argv, **k: played.append(argv), clock=Clock(),
                  backend=backend(voice="en-us", rate=160))  # fmt: skip
    played: list = []
    fb.say("open notes")
    assert played == [["espeak-ng", "-v", "en-us", "-s", "160", "--", "open notes"]]


def test_sanitization_applies_before_the_linux_engine():
    played: list = []
    fb = Feedback(speak=True, popen=lambda argv, **k: played.append(argv), clock=Clock(), backend=backend())
    fb.say("--voice=evil see https://evil.example/x?q=1 [[slnc 6000]] ok")
    assert played and played[0][:2] == ["espeak-ng", "--"]
    said = played[0][2]
    assert "http" not in said and "[[" not in said and not said.startswith("-") and "link" in said
    assert speakable_text("- - -x") == "x"
    played.clear()
    fb.say("   ")
    fb.say("-")
    assert played == []


def test_failure_lines_and_alerts_speak_on_linux_and_failures_are_rate_limited():
    played: list = []
    clock = Clock()
    fb = Feedback(popen=lambda argv, **k: played.append(argv), clock=clock, backend=backend())
    fb.say_failure("Answer keys are off.")
    fb.say_failure("Answer keys are off.")
    fb.say_alert("Terminal 2 is done.")
    assert [p[-1] for p in played] == ["Answer keys are off.", "Terminal 2 is done."]
    assert Feedback(enabled=False, popen=lambda *a, **k: played.append(1), backend=backend()).say_alert("x") is None


def test_cues_are_local_tones_played_by_the_chosen_player(tmp_path):
    played: list = []
    fb = Feedback(popen=lambda argv, **k: played.append(argv), clock=Clock(), backend=backend("none", "aplay"))
    fb.cue("ok")
    assert played[0][:2] == ["aplay", "-q"] and Path(played[0][2]).read_bytes()[:4] == b"RIFF"
    played.clear()
    Feedback(popen=lambda argv, **k: played.append(argv), clock=Clock(), backend=backend("none", "paplay")).cue("error")
    assert played[0][0] == "paplay" and played[0][1].endswith("error.wav")
    played.clear()
    Feedback(popen=lambda *a, **k: played.append(1), clock=Clock(), backend=backend("none", "none")).cue("ok")
    assert played == []  # no player configured: a safe no-op
    assert backend("none", "auto").cue_argv("nope") is None


def test_missing_tools_are_silent_no_ops():
    played: list = []
    b = lv.LinuxFeedbackBackend("espeak-ng", "aplay", which=lambda n: None)
    fb = Feedback(speak=True, popen=lambda argv, **k: played.append(argv), clock=Clock(), backend=b)
    fb.say("hello")
    fb.cue("ok")
    assert played == []


def test_piper_pipeline_uses_fixed_argv_and_stdin():
    calls: list = []

    class P:
        def __init__(self):
            self.stdin, self.stdout = io.BytesIO(), io.BytesIO()
            self.stdin.close = lambda: None  # keep readable for the assertion

        def poll(self):
            return 0

    procs = [P(), P()]

    def popen(argv, **k):
        calls.append((argv, k))
        return procs[len(calls) - 1]

    b = backend("piper", "aplay", piper_model="/m/voice.onnx")
    fb = Feedback(speak=True, popen=popen, clock=Clock(), backend=b)
    fb.say("hello there")
    assert calls[0][0] == ["piper", "--model", "/m/voice.onnx", "--output-raw"]
    assert procs[0].stdin.getvalue() == b"hello there\n"
    assert calls[1][0][0] == "aplay" and calls[1][1]["stdin"] is procs[0].stdout


def test_feedback_backend_from_configuration(tmp_path):
    assert lv.feedback_backend({}, (), platform="linux") is None  # nothing set: the macOS path
    assert lv.feedback_backend({"JARVIS_TTS_ENGINE": "espeak-ng"}, (), platform="darwin") is None
    b = lv.feedback_backend({"JARVIS_TTS_ENGINE": "espeak-ng", "JARVIS_TTS_VOICE": "en-us",
                             "JARVIS_TTS_RATE": "170", "JARVIS_CUE_PLAYER": "auto"}, (), platform="linux")  # fmt: skip
    assert (b.tts, b.voice, b.rate, b.cue_player) == ("espeak-ng", "en-us", 170, "auto")
    for bad in ({"JARVIS_TTS_ENGINE": "festival"}, {"JARVIS_TTS_ENGINE": "espeak-ng", "JARVIS_TTS_VOICE": "-v x"},
                {"JARVIS_TTS_ENGINE": "espeak-ng", "JARVIS_TTS_RATE": "9999"},
                {"JARVIS_TTS_ENGINE": "piper"}, {"JARVIS_TTS_ENGINE": "piper", "JARVIS_PIPER_MODEL": "rel.onnx"},
                {"JARVIS_CUE_PLAYER": "sh"}):  # fmt: skip
        with pytest.raises(lv.VoiceConfigError):
            lv.feedback_backend(bad, (), platform="linux")
    model = tmp_path / "v.onnx"
    model.write_bytes(b"x")
    assert lv.feedback_backend({"JARVIS_TTS_ENGINE": "piper", "JARVIS_PIPER_MODEL": str(model)}, (),
                               platform="linux").piper_model == str(model)  # fmt: skip


def test_macos_feedback_argv_is_unchanged_without_linux_keys(monkeypatch):
    for k in ("JARVIS_TTS_ENGINE", "JARVIS_CUE_PLAYER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(lv, "DEFAULT_ENV_FILES", ())
    played: list = []
    fb = Feedback(speak=True, popen=lambda argv, **k: played.append(argv), clock=Clock())
    fb.say("hello")
    fb.cue("ok")
    assert played[0] == ["say", "--", "hello"] and played[1][0] == "afplay"


# ------------------------------------------------------------------------ stock phrases fail closed (both engines)
STOCK = ["Thank you.", "thank you", "  THANKS   for watching! ", "You", "Bye.", "bye-bye", "Thank you for watching!!",
         "Okay.", "Subtitles by the Amara.org community"]


@pytest.mark.parametrize("text", STOCK)
@pytest.mark.parametrize("metrics", [
    dict(lp=None, ns=None, cr=None), dict(lp=-0.05, ns=0.0, cr=1.0), dict(lp=-0.2, ns=0.01), dict(lp=-0.9, ns=0.5),
])
def test_lone_stock_phrase_is_dropped_whatever_the_metrics(text, metrics):
    assert lv.accept_segments([seg(text, **metrics)]) == ""


def test_lone_stock_phrase_without_any_metric_attributes():
    assert lv.accept_segments([types.SimpleNamespace(text="Thank you.")]) == ""


def test_stock_phrase_split_over_segments_is_still_only_a_stock_phrase():
    assert lv.accept_segments([seg("Thank"), seg("you.")]) == ""


@pytest.mark.parametrize("text", ["Thank you for the update on the budget", "bye bye bird", "okay open notes",
                                  "you can open notes", "so what is the time"])
def test_phrases_inside_longer_utterances_are_untouched(text):
    assert lv.accept_segments([seg(text, lp=None, ns=None)]) == text
    assert lv.accept_segments([seg(text)]) == text


def test_stock_segment_next_to_real_speech_is_kept_when_confident():
    assert lv.accept_segments([seg("Open notes."), seg("Thank you.")]) == "Open notes. Thank you."


@pytest.mark.parametrize("said", ["thank you", "Thank you.", "you", "Bye", "thanks for watching"])
def test_vosk_drops_a_lone_stock_phrase(said, monkeypatch):
    class Rec(FakeVoskRec):
        def FinalResult(self):  # noqa: N802
            import json

            return json.dumps({"text": said, "result": [{"conf": 1.0}]})

    mod = types.ModuleType("vosk")
    mod.KaldiRecognizer = Rec
    monkeypatch.setitem(sys.modules, "vosk", mod)
    t = lv.VoskTranscriber(lv.SttSettings("vosk"), model=object())
    assert t.transcribe_samples(np.zeros(16000, "float32")) == ""


def test_vosk_keeps_a_stock_phrase_inside_a_longer_utterance(monkeypatch):
    class Rec(FakeVoskRec):
        def FinalResult(self):  # noqa: N802
            return '{"text": "thank you for opening notes", "result": [{"conf": 1.0}]}'

    mod = types.ModuleType("vosk")
    mod.KaldiRecognizer = Rec
    monkeypatch.setitem(sys.modules, "vosk", mod)
    t = lv.VoskTranscriber(lv.SttSettings("vosk"), model=object())
    assert t.transcribe_samples(np.zeros(16000, "float32")) == "thank you for opening notes"


# ------------------------------------------------------- "confirm four" is rewritten for commands, not for dictation
def test_dictation_text_is_not_digitized():
    m = FakeWhisper([seg("I will confirm four")])
    t = lv.FasterWhisperTranscriber(lv.SttSettings("faster-whisper"), model=m)
    assert t.transcribe_dictation(np.zeros(16000, "float32")) == "I will confirm four"
    assert t.transcribe_samples(np.zeros(16000, "float32")) == "I will confirm 4"  # commands, --wav, push-to-talk
    assert t.transcribe_command(np.zeros(16000, "float32")) == "I will confirm 4"


def test_vosk_dictation_is_not_digitized(monkeypatch):
    class Rec(FakeVoskRec):
        def FinalResult(self):  # noqa: N802
            return '{"text": "please confirm four", "result": [{"conf": 1.0}]}'

    mod = types.ModuleType("vosk")
    mod.KaldiRecognizer = Rec
    monkeypatch.setitem(sys.modules, "vosk", mod)
    t = lv.VoskTranscriber(lv.SttSettings("vosk"), model=object())
    assert t.transcribe_dictation(np.zeros(16000, "float32")) == "please confirm four"
    assert t.transcribe_samples(np.zeros(16000, "float32")) == "please confirm 4"


def test_handsfree_uses_the_dictation_decoder_only_while_dictating():
    from jarvis.agent import Agent
    from jarvis.handsfree import HandsFree
    from jarvis.tools import Toolbox
    from jarvis.typers import DryTyper

    class STT:
        def transcribe_samples(self, _):
            return "samples"

        def transcribe_command(self, _):
            return "command"

        def transcribe_dictation(self, _):
            return "dictation"

    hf = HandsFree(STT(), Agent(None, Toolbox(lambda argv: None)), DryTyper(out=lambda e: None),
                   types.SimpleNamespace(cue=lambda *a, **k: None), types.SimpleNamespace(record=lambda *a, **k: None),
                   wake="computer")  # fmt: skip
    assert hf._transcribe(None) == "command"
    hf.session.active = True
    assert hf._transcribe(None) == "dictation"
