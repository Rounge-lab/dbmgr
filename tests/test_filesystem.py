from pathlib import Path

import pytest

from dbmgr.filesystem import _create_directory_path, _require_directory


class DirectoryValidationError(ValueError):
    pass


def _make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def test_creates_nested_missing_directories(tmp_path: Path) -> None:
    destination = tmp_path / "first" / "second" / "third"

    _create_directory_path(destination, error_type=DirectoryValidationError)

    assert destination.is_dir()


def test_preserves_existing_directories_and_contents(tmp_path: Path) -> None:
    destination = tmp_path / "existing" / "nested"
    destination.mkdir(parents=True)
    existing = destination / "contents.txt"
    existing.write_text("preserved", encoding="utf-8")

    _create_directory_path(destination, error_type=DirectoryValidationError)

    assert destination.is_dir()
    assert existing.read_text(encoding="utf-8") == "preserved"
    assert list(destination.iterdir()) == [existing]


def test_rejects_regular_file_component(tmp_path: Path) -> None:
    component = tmp_path / "file"
    component.write_text("existing", encoding="utf-8")

    with pytest.raises(DirectoryValidationError, match="nonsymlink directory"):
        _create_directory_path(
            component / "nested", error_type=DirectoryValidationError
        )

    assert component.read_text(encoding="utf-8") == "existing"


def test_inspecting_missing_directory_does_not_create_it(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    with pytest.raises(FileNotFoundError):
        _require_directory(missing, error_type=DirectoryValidationError)

    assert not missing.exists()


def test_rejects_traversal_before_creating_directories(tmp_path: Path) -> None:
    destination = tmp_path / "not-created" / ".." / "destination"

    with pytest.raises(DirectoryValidationError, match="traversal"):
        _create_directory_path(destination, error_type=DirectoryValidationError)

    assert not (tmp_path / "not-created").exists()
    assert not (tmp_path / "destination").exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_rejects_directory_symlinks(tmp_path: Path, dangling: bool) -> None:
    target = tmp_path / "target"
    if not dangling:
        target.mkdir()
    link = tmp_path / "link"
    _make_symlink(link, target, directory=True)

    with pytest.raises(DirectoryValidationError, match="nonsymlink directory"):
        _create_directory_path(link / "nested", error_type=DirectoryValidationError)

    assert not (target / "nested").exists()


def test_reinspects_component_after_competing_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    component = tmp_path / "competing"
    destination = component / "nested"
    original_mkdir = Path.mkdir
    raced = False

    def competing_mkdir(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        nonlocal raced
        if path == component:
            original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)
            raced = True
            raise FileExistsError("simulated competing creation")
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", competing_mkdir)

    _create_directory_path(destination, error_type=DirectoryValidationError)

    assert raced
    assert destination.is_dir()


def test_directory_creation_permission_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    destination = tmp_path / "denied"
    failure = PermissionError("simulated permission failure")
    original_mkdir = Path.mkdir

    def denied_mkdir(
        path: Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        if path == destination:
            raise failure
        original_mkdir(path, mode=mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "mkdir", denied_mkdir)

    with pytest.raises(PermissionError) as caught:
        _create_directory_path(destination, error_type=DirectoryValidationError)

    assert caught.value is failure
    assert not destination.exists()
