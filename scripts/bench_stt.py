"""Time Parakeet on a folder of c*.wav clips, each with a sibling .txt reference.

Usage: .venv/bin/python scripts/bench_stt.py DIR
Reports cold load, warm per-clip latency, rough word errors and peak memory. Make clips with `say` + ffmpeg.
The model is loaded through jarvis.stt.resolve_model: the same pinned revision and file allow-list as production.
"""

import difflib
import re
import resource
import sys
import time
from pathlib import Path

from parakeet_mlx import from_pretrained

from jarvis.stt import DEFAULT_MODEL, resolve_model


def words(s: str) -> list[str]:
    return re.sub(r"[^a-z0-9 ]", "", s.lower().replace(".", "")).split()


def main(folder: str) -> None:
    t0 = time.time()
    model = from_pretrained(resolve_model(DEFAULT_MODEL))
    print(f"load: {time.time() - t0:.1f}s")
    clips = sorted(Path(folder).glob("c*.wav"), key=lambda p: int(re.findall(r"\d+", p.name)[0]))
    errors = total = 0
    for round_no in range(2):  # round 0 warms the model; round 1 is measured
        for clip in clips:
            ref = clip.with_suffix(".txt").read_text().strip()
            start = time.time()
            hyp = model.transcribe(str(clip)).text
            ms = (time.time() - start) * 1000
            if round_no == 0:
                continue
            a, b = words(ref), words(hyp)
            matched = sum(m.size for m in difflib.SequenceMatcher(None, a, b).get_matching_blocks())
            errors, total = errors + len(a) - matched, total + len(a)
            print(f"{ms:6.0f} ms | {ref!r:64} -> {hyp!r}")
    print(f"approx word errors: {errors}/{total}")
    print(f"peak RSS: {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e9:.2f} GB")  # macOS reports bytes


if __name__ == "__main__":
    main(sys.argv[1])
