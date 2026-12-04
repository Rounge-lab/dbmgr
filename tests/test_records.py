import errno
import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

from dbmgr.records import write_record


def snapshot(directory: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            result[relative] = os.readlink(path).encode()
        elif path.is_file():
            result[relative] = path.read_bytes()
        else:
            result[relative] = None
    return result


def make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def test_complete_utf8_record_is_fsynced_before_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "record.json"
    payload = {"z": ["é", 1], "a": {"message": "雪"}}
    original = deepcopy(payload)
    expected = '{"a":{"message":"雪"},"z":["é",1]}\n'.encode()
    real_link = os.link
    real_fsync = os.fsync
    events: list[str] = []

    def fsync(descriptor: int) -> None:
        real_fsync(descriptor)
        events.append("fsync")

    def link(source: str | Path, destination: str | Path) -> None:
        assert events == ["fsync"]
        assert Path(source).read_bytes() == expected
        assert Path(destination) == target
        events.append("link")
        real_link(source, destination)

    monkeypatch.setattr("dbmgr.records.os.fsync", fsync)
    monkeypatch.setattr("dbmgr.records.os.link", link)

    write_record(target, payload)

    assert events == ["fsync", "link"]
    assert target.read_bytes() == expected
    assert payload == original
    assert not list(tmp_path.glob(".dbmgr-record-*"))


def test_existing_file_is_unchanged(tmp_path: Path) -> None:
    target = tmp_path / "record.json"
    target.write_bytes(b"original")
    before = snapshot(tmp_path)

    with pytest.raises(FileExistsError):
        write_record(target, {"new": True})

    assert snapshot(tmp_path) == before


def test_existing_directory_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "record"
    target.mkdir()

    with pytest.raises(FileExistsError):
        write_record(target, {})

    assert target.is_dir()
    assert not list(tmp_path.glob(".dbmgr-record-*"))


def test_dangling_symlink_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "record"
    make_symlink(target, tmp_path / "missing")

    with pytest.raises(FileExistsError):
        write_record(target, {})

    assert target.is_symlink()
    assert not list(tmp_path.glob(".dbmgr-record-*"))


def test_competing_record_is_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "record.json"
    real_link = os.link

    def competing_link(source: str | Path, destination: str | Path) -> None:
        target.write_bytes(b"competitor")
        real_link(source, destination)

    monkeypatch.setattr("dbmgr.records.os.link", competing_link)

    with pytest.raises(FileExistsError):
        write_record(target, {})

    assert target.read_bytes() == b"competitor"
    assert not list(tmp_path.glob(".dbmgr-record-*"))


@pytest.mark.parametrize("destination", ["", "bad\x00name", "a/../record"])
def test_invalid_destination(destination: str, tmp_path: Path) -> None:
    before = snapshot(tmp_path)

    with pytest.raises(OSError):
        write_record(destination, {})

    assert snapshot(tmp_path) == before


def test_missing_parent_is_not_created(tmp_path: Path) -> None:
    target = tmp_path / "missing" / "record.json"

    with pytest.raises(FileNotFoundError):
        write_record(target, {})

    assert not target.parent.exists()


@pytest.mark.parametrize("ancestor", [False, True])
def test_symlink_parent_or_ancestor_is_rejected(
    tmp_path: Path, ancestor: bool
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "child").mkdir()
    alias = tmp_path / "alias"
    make_symlink(alias, real, directory=True)
    target = alias / "child" / "record.json" if ancestor else alias / "record.json"

    with pytest.raises(OSError, match="real nonsymlink directories"):
        write_record(target, {})

    assert not (real / "record.json").exists()
    assert not (real / "child" / "record.json").exists()


def test_database_root_exclusions_are_component_aware(tmp_path: Path) -> None:
    root = tmp_path / "database"
    root.mkdir()
    neighbor = tmp_path / "database-other"
    neighbor.mkdir()

    for target in (root, root / "record.json", root / "missing" / "record.json"):
        with pytest.raises(OSError, match="inside a database root"):
            write_record(target, {}, database_roots=(root,))

    assert not (root / "missing").exists()
    write_record(neighbor / "record.json", {}, database_roots=(root,))
    assert json.loads((neighbor / "record.json").read_text(encoding="utf-8")) == {}


def test_forbidden_input_and_alias_are_rejected(tmp_path: Path) -> None:
    protected = tmp_path / "lock.json"
    protected.write_bytes(b"protected")
    alias = tmp_path / "alias.json"
    make_symlink(alias, protected)

    for target in (protected, alias):
        with pytest.raises(OSError, match="forbidden input path"):
            write_record(target, {}, forbidden_paths=(protected,))

    assert protected.read_bytes() == b"protected"


def test_database_root_alias_is_rejected_without_creating_directories(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    alias = tmp_path / "alias"
    make_symlink(alias, root, directory=True)
    before = snapshot(tmp_path)

    with pytest.raises(OSError, match="inside a database root"):
        write_record(alias / "missing" / "record.json", {}, database_roots=(root,))

    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("payload", [{"bad": {1}}, {"bad": float("nan")}, "\ud800"])
def test_serialization_failure_precedes_temporary_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    def forbidden(*args: object, **kwargs: object) -> str:
        raise AssertionError("temporary file creation must not be attempted")

    monkeypatch.setattr("dbmgr.records.tempfile.mkstemp", forbidden)

    with pytest.raises(OSError, match="record serialization failed"):
        write_record(tmp_path / "record.json", payload)

    assert snapshot(tmp_path) == {}


@pytest.mark.parametrize("operation", ["fsync", "link"])
def test_permission_failures_preserve_category_and_remove_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise PermissionError("simulated denial")

    monkeypatch.setattr(f"dbmgr.records.os.{operation}", fail)

    with pytest.raises(PermissionError, match="simulated denial"):
        write_record(tmp_path / "record.json", {})

    assert snapshot(tmp_path) == {}


@pytest.mark.parametrize("failure", ["errno", "not-implemented"])
def test_unsupported_link_has_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        if failure == "errno":
            raise OSError(errno.ENOSYS, "unsupported")
        raise NotImplementedError("unsupported")

    monkeypatch.setattr("dbmgr.records.os.link", fail)

    with pytest.raises(OSError, match="require filesystem hard-link support"):
        write_record(tmp_path / "record.json", {})

    assert snapshot(tmp_path) == {}


def test_cleanup_failure_before_publication_reports_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_link(*args: object, **kwargs: object) -> None:
        raise PermissionError("link denied")

    real_unlink = Path.unlink

    def fail_temporary_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path.name.startswith(".dbmgr-record-"):
            raise PermissionError("cleanup denied")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr("dbmgr.records.os.link", fail_link)
    monkeypatch.setattr(Path, "unlink", fail_temporary_unlink)

    with pytest.raises(OSError, match="retained temporary file") as caught:
        write_record(tmp_path / "record.json", {})

    temporary = list(tmp_path.glob(".dbmgr-record-*"))
    assert len(temporary) == 1
    assert str(temporary[0]) in str(caught.value)
    assert isinstance(caught.value.__cause__, PermissionError)
    assert not (tmp_path / "record.json").exists()


def test_cleanup_failure_after_publication_keeps_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_unlink = Path.unlink

    def fail_temporary_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path.name.startswith(".dbmgr-record-"):
            raise PermissionError("cleanup denied")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_temporary_unlink)
    target = tmp_path / "record.json"

    with pytest.raises(
        OSError,
        match="record was published successfully, but temporary-file cleanup failed",
    ) as caught:
        write_record(target, {"value": "ok"})

    temporary = list(tmp_path.glob(".dbmgr-record-*"))
    assert len(temporary) == 1
    assert str(target) in str(caught.value)
    assert str(temporary[0]) in str(caught.value)
    assert json.loads(target.read_text(encoding="utf-8")) == {"value": "ok"}
