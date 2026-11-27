import sys
import types

import pytest

pytest.importorskip("numpy")

from jarvis import stt  # noqa: E402


@pytest.fixture(autouse=True)
def optional_voice_modules(monkeypatch):
    hub = types.ModuleType("huggingface_hub")
    engine = types.ModuleType("parakeet_mlx")

    def unexpected(*args, **kwargs):
        raise AssertionError("unit test must explicitly mock model loading")

    hub.snapshot_download = unexpected
    engine.from_pretrained = unexpected
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    monkeypatch.setitem(sys.modules, "parakeet_mlx", engine)


def test_local_paths_are_returned_unchanged_without_touching_the_hub(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not call the Hub for a local path")

    monkeypatch.setattr("huggingface_hub.snapshot_download", boom)
    assert stt.resolve_model("/models/parakeet") == "/models/parakeet"
    assert stt.resolve_model("./local-dir") == "./local-dir"


def test_cached_pinned_snapshot_is_used_offline(monkeypatch, tmp_path):
    calls = []
    for f in stt.ALLOWED_FILES:
        (tmp_path / f).write_text("x")

    def fake(repo, revision=None, local_files_only=False, allow_patterns=None):
        assert allow_patterns == stt.ALLOWED_FILES  # only config + safetensors weights, ever
        calls.append((repo, revision, local_files_only))
        return str(tmp_path)

    monkeypatch.setattr("huggingface_hub.snapshot_download", fake)
    assert stt.resolve_model("mlx-community/parakeet-tdt-0.6b-v2") == str(tmp_path)
    assert calls == [("mlx-community/parakeet-tdt-0.6b-v2", stt.PINNED_REVISION, True)]  # one offline lookup only


def test_first_run_downloads_exactly_the_pinned_revision(monkeypatch):
    calls = []

    def fake(repo, revision=None, local_files_only=False, allow_patterns=None):
        assert allow_patterns == stt.ALLOWED_FILES
        calls.append((revision, local_files_only))
        if local_files_only:
            raise FileNotFoundError("not cached")
        return "/cache/snapshots/new"

    monkeypatch.setattr("huggingface_hub.snapshot_download", fake)
    assert stt.resolve_model("mlx-community/parakeet-tdt-0.6b-v2") == "/cache/snapshots/new"
    assert calls == [(stt.PINNED_REVISION, True), (stt.PINNED_REVISION, False)]  # never "main"


def test_the_pin_is_a_full_commit_hash_not_a_branch_name():
    assert len(stt.PINNED_REVISION) == 40 and all(c in "0123456789abcdef" for c in stt.PINNED_REVISION)


def test_transcriber_loads_from_the_resolved_local_folder(monkeypatch):
    seen = []
    monkeypatch.setattr(stt, "resolve_model", lambda model_id: "/cache/snapshots/pinned")
    import parakeet_mlx

    monkeypatch.setattr(parakeet_mlx, "from_pretrained", lambda path, **k: seen.append(path) or object())
    stt.ParakeetTranscriber()._load()
    assert seen == ["/cache/snapshots/pinned"]  # not the Hub id: no update check, no moving target


def test_only_safe_file_types_are_allowed_from_the_model_repo():
    assert stt.ALLOWED_FILES == ["config.json", "model.safetensors"]
    assert not any(f.endswith((".bin", ".pt", ".pth", ".pkl", ".py")) for f in stt.ALLOWED_FILES)
