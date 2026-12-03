import multiprocessing
import os
from pathlib import Path
from typing import Any

import pytest

from dbmgr.locking import artifact_publication_lock
from dbmgr.storage import StorageValidationError

ARTIFACT_ID = "sha256:" + "a" * 64


def _lock_worker(root: str, started: Any, acquired: Any) -> None:
    started.set()
    with artifact_publication_lock(Path(root), ARTIFACT_ID):
        acquired.set()


def _join_process(process: Any) -> None:
    process.join(timeout=5)
    if process.is_alive():
        process.terminate()
        process.join(timeout=5)


def _assert_other_process_can_acquire(root: Path) -> None:
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    acquired = context.Event()
    process = context.Process(
        target=_lock_worker,
        args=(str(root), started, acquired),
    )
    process.start()
    try:
        assert started.wait(5)
        assert acquired.wait(5)
    finally:
        _join_process(process)
    assert process.exitcode == 0


def test_lock_file_is_created_and_retained(tmp_path: Path) -> None:
    root = tmp_path / "root"
    lock_path = root / ".locks" / ("a" * 64 + ".lock")

    with artifact_publication_lock(root, ARTIFACT_ID):
        assert lock_path.is_file()

    assert lock_path.is_file()
    _assert_other_process_can_acquire(root)


def test_lock_is_released_after_exception(tmp_path: Path) -> None:
    root = tmp_path / "root"

    with pytest.raises(RuntimeError, match="simulated failure"):
        with artifact_publication_lock(root, ARTIFACT_ID):
            raise RuntimeError("simulated failure")

    _assert_other_process_can_acquire(root)
    assert (root / ".locks" / ("a" * 64 + ".lock")).is_file()


def test_separate_processes_cannot_hold_same_lock(tmp_path: Path) -> None:
    root = tmp_path / "root"
    context = multiprocessing.get_context("spawn")
    started = context.Event()
    acquired = context.Event()
    process = context.Process(
        target=_lock_worker,
        args=(str(root), started, acquired),
    )

    try:
        with artifact_publication_lock(root, ARTIFACT_ID):
            process.start()
            assert started.wait(5)
            assert not acquired.wait(0.5)

        assert acquired.wait(5)
    finally:
        if process.pid is not None:
            _join_process(process)

    assert process.exitcode == 0


def test_invalid_id_is_rejected_before_creating_directories(tmp_path: Path) -> None:
    root = tmp_path / "root"
    with pytest.raises(StorageValidationError):
        with artifact_publication_lock(root, "invalid"):
            pytest.fail("invalid ID must not acquire a lock")
    assert not root.exists()


def test_directory_at_lock_file_path_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    lock_path = root / ".locks" / ("a" * 64 + ".lock")
    lock_path.mkdir(parents=True)

    with pytest.raises(StorageValidationError):
        with artifact_publication_lock(root, ARTIFACT_ID):
            pytest.fail("directory must not be accepted as a lock file")


def test_nondirectory_lock_parent_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / ".locks").write_text("not a directory", encoding="utf-8")

    with pytest.raises(StorageValidationError):
        with artifact_publication_lock(root, ARTIFACT_ID):
            pytest.fail("nondirectory must not be accepted")


def _make_symlink(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def test_symlink_lock_file_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    lock_directory = root / ".locks"
    lock_directory.mkdir(parents=True)
    target = tmp_path / "target"
    target.write_bytes(b"existing")
    _make_symlink(lock_directory / ("a" * 64 + ".lock"), target)

    with pytest.raises(StorageValidationError):
        with artifact_publication_lock(root, ARTIFACT_ID):
            pytest.fail("symlink must not be accepted as a lock file")

    assert target.read_bytes() == b"existing"


def test_symlink_directory_component_is_rejected(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    _make_symlink(link, target, directory=True)

    with pytest.raises(StorageValidationError):
        with artifact_publication_lock(link / "root", ARTIFACT_ID):
            pytest.fail("symlink directory must not be accepted")


def test_open_error_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_open(*args: object, **kwargs: object) -> int:
        raise PermissionError("simulated open failure")

    monkeypatch.setattr("dbmgr.locking.os.open", fail_open)
    with pytest.raises(PermissionError, match="simulated open failure"):
        with artifact_publication_lock(tmp_path / "root", ARTIFACT_ID):
            pytest.fail("open failure must prevent acquisition")


def test_backend_error_propagates_and_descriptor_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[int] = []
    original_open = os.open

    def record_open(path: Any, flags: int, mode: int) -> int:
        descriptor = original_open(path, flags, mode)
        opened.append(descriptor)
        return descriptor

    def fail_backend() -> tuple[str, Any]:
        raise OSError("simulated backend failure")

    monkeypatch.setattr("dbmgr.locking.os.open", record_open)
    monkeypatch.setattr("dbmgr.locking._load_backend", fail_backend)
    with pytest.raises(OSError, match="simulated backend failure"):
        with artifact_publication_lock(tmp_path / "root", ARTIFACT_ID):
            pytest.fail("backend failure must prevent acquisition")

    assert len(opened) == 1
    with pytest.raises(OSError):
        os.fstat(opened[0])
