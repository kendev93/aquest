from __future__ import annotations

from pathlib import Path

import pytest

from aquest.market_data.paths import ensure_local_path
from aquest.web.routers._deps import require_universe_file


def _only_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    monkeypatch.setenv("AQUEST_LOCAL_DATA_ROOTS", str(root))


def test_path_inside_allowed_root_is_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "vipdoc"
    allowed.mkdir()
    _only_root(monkeypatch, tmp_path)

    assert ensure_local_path(allowed) == allowed.resolve()


def test_path_outside_allowed_root_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "vipdoc"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    _only_root(monkeypatch, allowed)

    with pytest.raises(ValueError, match="只能位于允许的数据目录内"):
        ensure_local_path(outside)


def test_symlink_cannot_escape_the_allowed_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allowed = tmp_path / "vipdoc"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    _only_root(monkeypatch, allowed)
    link = allowed / "link"
    link.symlink_to(outside, target_is_directory=True)

    with pytest.raises(ValueError, match="只能位于允许的数据目录内"):
        ensure_local_path(link)


def test_universe_file_requires_an_existing_file_inside_the_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _only_root(monkeypatch, tmp_path)
    inside = tmp_path / "universe.txt"
    inside.write_text("600000\n", encoding="utf-8")

    require_universe_file(str(inside))

    with pytest.raises(ValueError, match="不存在"):
        require_universe_file(str(tmp_path / "missing.txt"))
    with pytest.raises(ValueError, match="只能位于允许的数据目录内"):
        require_universe_file("/etc/hosts")
