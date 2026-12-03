"""Regression tests for artifact path confinement."""
import pytest

from backend.services import result_guard


def test_artifact_path_confinement(tmp_path, monkeypatch):
    root = tmp_path / "output"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside")
    inside = root / "inside.png"
    inside.write_bytes(b"inside")
    monkeypatch.setitem(result_guard._OUTPUT_DIRS, "output", str(root))
    assert result_guard.resolve_artifact_path("output/inside.png") == str(inside)
    assert result_guard.resolve_artifact_path("output/../outside.png") is None
    try:
        (root / "escape.png").symlink_to(outside)
        (root / "123_alias.png").symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks unavailable on this platform")
    assert result_guard.resolve_artifact_path("output/escape.png") is None
    assert result_guard.resolve_artifact_path("output/alias.png") == str(root / "alias.png")
    assert not result_guard.verify_result("output/alias.png")["ok"]
