import pytest

np = pytest.importorskip("numpy")

from jarvis.segmenter import SAMPLE_RATE, Segmenter  # noqa: E402

RNG = np.random.default_rng(0)


def noise(seconds, level=0.002):
    return (RNG.standard_normal(int(SAMPLE_RATE * seconds)) * level).astype("float32")


def speech(seconds, level=0.1):
    t = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    return (level * np.sin(2 * np.pi * 180 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 4 * t))).astype("float32")


def run(seg, *parts, block=480):
    audio = np.concatenate(parts)
    out = []
    for i in range(0, len(audio), block):  # feed in small arbitrary blocks, like a mic callback
        out += seg.feed(audio[i : i + block])
    return out


def secs(x):
    return len(x) / SAMPLE_RATE


def test_one_utterance_with_silence_around_it():
    out = run(Segmenter(), noise(1.0), speech(1.5), noise(1.5))
    assert len(out) == 1
    assert 1.5 <= secs(out[0]) <= 3.0  # speech plus pre-roll plus the closing silence


def test_two_utterances_separated_by_a_pause():
    out = run(Segmenter(), noise(0.5), speech(1.0), noise(1.2), speech(1.0), noise(1.2))
    assert len(out) == 2


def test_short_pause_inside_a_sentence_does_not_split_it():
    out = run(Segmenter(), noise(0.5), speech(1.0), noise(0.3), speech(1.0), noise(1.5))
    assert len(out) == 1


def test_pre_roll_keeps_the_onset():
    seg = Segmenter(pre_roll_s=0.5)
    out = run(seg, noise(1.0), speech(1.0), noise(1.5))
    assert secs(out[0]) >= 1.0 + 0.3  # at least some quiet lead-in was kept


@pytest.mark.parametrize("burst", [0.05, 0.1, 0.2])
def test_clicks_and_coughs_are_ignored(burst):
    assert run(Segmenter(), noise(1.0), speech(burst, 0.3), noise(2.0)) == []


def test_silence_and_quiet_noise_produce_nothing():
    assert run(Segmenter(), noise(5.0, level=0.003)) == []


def test_threshold_adapts_to_a_noisy_room():
    seg = Segmenter()
    run(seg, noise(3.0, level=0.01))  # constant background noise
    assert seg.threshold > 0.02  # rose above the quiet-room minimum
    assert run(seg, noise(1.0, 0.01), speech(1.0, 0.2), noise(1.5, 0.01))  # speech still detected


def test_long_speech_is_cut_at_the_maximum():
    out = run(Segmenter(max_s=5.0), noise(0.5), speech(12.0), noise(1.5))
    assert len(out) >= 2 and all(secs(u) <= 5.3 for u in out)


def test_reset_discards_a_partial_utterance():
    seg = Segmenter()
    run(seg, noise(0.5), speech(0.8))
    assert seg.in_speech
    seg.reset()
    assert not seg.in_speech and run(seg, noise(2.0)) == []


def test_feed_handles_odd_block_sizes_and_empty_input():
    seg = Segmenter()
    assert seg.feed(np.zeros(0, dtype="float32")) == []
    out = []
    audio = np.concatenate([noise(0.5), speech(1.0), noise(1.5)])
    for i in range(0, len(audio), 777):  # block size is not a multiple of the frame size
        out += seg.feed(audio[i : i + 777])
    assert len(out) == 1
