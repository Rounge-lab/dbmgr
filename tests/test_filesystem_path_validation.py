"""Tests for shared lexical path validation and read-only inspection."""

import os
from pathlib import Path

import pytest

from dbmgr.filesystem import _require_directory_path, _validated_absolute_path
from dbmgr.verification import VerificationError, inventory_directory


class PathValidationError(ValueError):
    """Test-specific error type."""


def _make_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def test_relative_path_becomes_absolute_without_creating_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    result = _validated_absolute_path(
        "relative", label="test", error_type=PathValidationError
    )

    assert result == tmp_path / "relative"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "invalid\0path",
        ".",
        f"parent{os.sep}.{os.sep}child",
        "..",
        f"parent{os.sep}..{os.sep}child",
        Path("parent") / ".." / "child",
    ],
)
def test_invalid_lexical_paths_preserve_error_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: str | Path,
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(PathValidationError, match="test:"):
        _validated_absolute_path(value, label="test", error_type=PathValidationError)

    assert list(tmp_path.iterdir()) == []


def test_validation_does_not_follow_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    _make_symlink(link, target)

    result = _validated_absolute_path(
        link, label="test", error_type=PathValidationError
    )

    assert result == link.absolute()
    assert result != target
    with pytest.raises(PathValidationError, match="nonsymlink directory"):
        _require_directory_path(result, error_type=PathValidationError)


def test_inspection_succeeds_without_creating_anything(tmp_path: Path) -> None:
    directory = tmp_path / "parent" / "child"
    directory.mkdir(parents=True)
    before = sorted(tmp_path.rglob("*"))

    _require_directory_path(directory, error_type=PathValidationError)

    assert sorted(tmp_path.rglob("*")) == before


def test_inspection_missing_component_propagates_file_not_found(tmp_path: Path) -> None:
    missing = tmp_path / "missing" / "child"

    with pytest.raises(FileNotFoundError):
        _require_directory_path(missing, error_type=PathValidationError)

    assert not (tmp_path / "missing").exists()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("dangling", [False, True])
def test_inspection_rejects_symlink_components(
    tmp_path: Path, dangling: bool
) -> None:
    target = tmp_path / "target"
    if not dangling:
        target.mkdir()
    link = tmp_path / "link"
    _make_symlink(link, target)

    with pytest.raises(PathValidationError, match="nonsymlink directory"):
        _require_directory_path(link / "child", error_type=PathValidationError)

    if dangling:
        assert not target.exists()
    else:
        assert list(target.iterdir()) == []


def test_inspection_rejects_regular_file_component(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_text("preserved", encoding="utf-8")

    with pytest.raises(PathValidationError, match="nonsymlink directory"):
        _require_directory_path(file / "child", error_type=PathValidationError)

    assert file.read_text(encoding="utf-8") == "preserved"


def test_inspection_rejects_path_parent_traversal(tmp_path: Path) -> None:
    path = tmp_path / "unused" / ".." / "destination"

    with pytest.raises(PathValidationError, match="traversal"):
        _require_directory_path(path, error_type=PathValidationError)

    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "directory",
    [
        "",
        "invalid\0path",
        f".{os.sep}destination",
        f"unused{os.sep}..{os.sep}destination",
        Path("unused") / ".." / "destination",
    ],
)
def test_inventory_rejects_invalid_paths_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    directory: str | Path,
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(VerificationError):
        inventory_directory(directory)

    assert list(tmp_path.iterdir()) == []
