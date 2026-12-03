import hashlib
import json
from pathlib import Path
from typing import cast

import pytest

from dbmgr import Resolver
from dbmgr.catalog import validate_catalog
from dbmgr.external_verification import verify_external_artifact
from dbmgr.identity import artifact_id
from dbmgr.lockfile import LockfileValidationError
from dbmgr.manifest import validate_manifest
from dbmgr.registration import register_external_artifact, registration_record
from dbmgr.storage import StorageValidationError
from dbmgr.verification import VerificationError


@pytest.fixture
def source(
    tmp_path: Path,
) -> tuple[dict[str, object], str, Path, Path]:
    base = tmp_path.resolve()
    directory = base / "external"
    (directory / "data" / "empty").mkdir(parents=True)
    contents = b"source data\n"
    (directory / "data" / "source.txt").write_bytes(contents)
    (directory / "data" / "receipt.json").write_bytes(b"nested metadata\n")
    (directory / "receipt.json").write_bytes(b"not authoritative")

    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(contents).hexdigest(),
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [
                {"path": "data/source.txt", "type": "file"},
                {"path": "data/empty", "type": "directory"},
            ],
        },
    }
    source_id = artifact_id(specification)
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": specification}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }
    return lockfile, source_id, directory, base / "external-manifest.json"


def test_register_and_resolve(
    source: tuple[dict[str, object], str, Path, Path],
    tmp_path: Path,
) -> None:
    lockfile, source_id, directory, manifest_path = source
    before = {
        path.relative_to(directory).as_posix(): (
            path.read_bytes() if path.is_file() else None
        )
        for path in directory.rglob("*")
    }

    result = register_external_artifact(lockfile, source_id, directory, manifest_path)

    assert result.artifact_id == source_id
    assert result.directory == directory
    assert result.manifest_path == manifest_path
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_manifest(manifest)
    assert [entry["path"] for entry in manifest["inventory"]] == [
        "data/receipt.json",
        "data/source.txt",
    ]
    assert result.content_digest == manifest["content_digest"]
    verified = verify_external_artifact(directory, manifest_path, source_id)
    assert verified.content_digest == result.content_digest

    record = registration_record(result)
    entry = {
        "id": source_id,
        "root": str(directory),
        "manifest": str(manifest_path),
    }
    assert record == {
        "schema_version": 1,
        "artifact_id": source_id,
        "directory": str(directory),
        "manifest_path": str(manifest_path),
        "content_digest": result.content_digest,
        "source_type": "external",
        "verification_level": "full",
        "catalog_entry": entry,
    }
    catalog: dict[str, object] = {"schema_version": 1, "artifacts": [entry]}
    validate_catalog(catalog)
    lock_path = tmp_path / "lock.json"
    catalog_path = tmp_path / "catalog.json"
    lock_path.write_text(json.dumps(lockfile), encoding="utf-8")
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    resolved = Resolver(lock_path, [], [catalog_path]).resolve("source")
    assert resolved.artifact_id == source_id
    assert resolved.source_type == "external"
    assert resolved.path == directory / "data"

    after = {
        path.relative_to(directory).as_posix(): (
            path.read_bytes() if path.is_file() else None
        )
        for path in directory.rglob("*")
    }
    assert after == before


def test_existing_manifest_is_not_overwritten(
    source: tuple[dict[str, object], str, Path, Path],
) -> None:
    lockfile, source_id, directory, manifest_path = source
    original = b"existing malformed manifest\n"
    manifest_path.write_bytes(original)

    with pytest.raises(FileExistsError):
        register_external_artifact(lockfile, source_id, directory, manifest_path)

    assert manifest_path.read_bytes() == original


def _snapshot(directory: Path) -> dict[str, bytes | None]:
    return {
        path.relative_to(directory).as_posix(): (
            path.read_bytes() if path.is_file() else None
        )
        for path in directory.rglob("*")
    }


def test_invalid_lockfile(
    source: tuple[dict[str, object], str, Path, Path],
) -> None:
    _, source_id, directory, manifest = source
    with pytest.raises(LockfileValidationError):
        register_external_artifact({}, source_id, directory, manifest)
    assert not manifest.exists()


def test_absent_artifact(
    source: tuple[dict[str, object], str, Path, Path],
) -> None:
    lockfile, source_id, directory, manifest = source
    absent = "sha256:" + "0" * 64
    assert absent != source_id
    with pytest.raises(StorageValidationError):
        register_external_artifact(lockfile, absent, directory, manifest)
    assert not manifest.exists()


def test_non_json_destination(
    source: tuple[dict[str, object], str, Path, Path],
) -> None:
    lockfile, source_id, directory, manifest = source
    destination = manifest.with_suffix(".yaml")
    with pytest.raises(StorageValidationError):
        register_external_artifact(lockfile, source_id, directory, destination)
    assert not destination.exists()


def test_destination_inside_data_root(
    source: tuple[dict[str, object], str, Path, Path],
) -> None:
    lockfile, source_id, directory, _ = source
    before = _snapshot(directory)
    with pytest.raises(StorageValidationError):
        register_external_artifact(
            lockfile, source_id, directory, directory / "out.json"
        )
    assert _snapshot(directory) == before


@pytest.mark.parametrize("missing", ["root", "parent"])
def test_missing_directory(
    source: tuple[dict[str, object], str, Path, Path],
    missing: str,
) -> None:
    lockfile, source_id, directory, manifest = source
    missing_path = manifest.parent / "missing"
    if missing == "root":
        directory = missing_path
    else:
        manifest = missing_path / "out.json"
    with pytest.raises(FileNotFoundError):
        register_external_artifact(lockfile, source_id, directory, manifest)
    assert not missing_path.exists()
    assert not manifest.exists()


def test_existing_destination_directory(
    source: tuple[dict[str, object], str, Path, Path],
) -> None:
    lockfile, source_id, directory, manifest = source
    manifest.mkdir()
    marker = manifest / "marker"
    marker.write_bytes(b"unchanged")
    with pytest.raises(FileExistsError):
        register_external_artifact(lockfile, source_id, directory, manifest)
    assert manifest.is_dir()
    assert marker.read_bytes() == b"unchanged"


@pytest.mark.parametrize("damage", ["missing", "checksum", "directory"])
def test_invalid_outputs(
    source: tuple[dict[str, object], str, Path, Path],
    damage: str,
) -> None:
    lockfile, source_id, directory, manifest = source
    output = directory / "data/source.txt"
    if damage == "missing":
        output.unlink()
    elif damage == "checksum":
        output.write_bytes(b"incorrect")
    else:
        empty = directory / "data/empty"
        empty.rmdir()
        empty.write_bytes(b"not a directory")
    with pytest.raises(VerificationError):
        register_external_artifact(lockfile, source_id, directory, manifest)
    assert not manifest.exists()


@pytest.fixture
def index(
    source: tuple[dict[str, object], str, Path, Path],
    tmp_path: Path,
) -> tuple[dict[str, object], str, Path, Path]:
    lockfile, source_id, _, _ = source
    specification: dict[str, object] = {
        "schema_version": 1,
        "kind": "index",
        "name": "index",
        "release": "1",
        "inputs": [{"name": "source", "artifact_id": source_id}],
        "builder": {"name": "tool", "version": "1", "parameters": {}},
        "constraints": {},
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [
                {"path": "data/index.lookup", "type": "file"},
                {"path": "data/index.data", "type": "file"},
            ],
        },
    }
    index_id = artifact_id(specification)
    artifacts = cast(dict[str, object], lockfile["artifacts"])
    artifacts[index_id] = {"specification": specification}
    directory = tmp_path.resolve() / "index"
    (directory / "data").mkdir(parents=True)
    (directory / "data/index.lookup").write_bytes(b"lookup")
    (directory / "data/index.data").write_bytes(b"data")
    return lockfile, index_id, directory, tmp_path.resolve() / "index-manifest.json"


def test_register_index_prefix(
    index: tuple[dict[str, object], str, Path, Path],
) -> None:
    lockfile, index_id, directory, manifest = index
    assert not (directory / "data/index").exists()
    result = register_external_artifact(lockfile, index_id, directory, manifest)
    verified = verify_external_artifact(directory, manifest, index_id)
    assert verified.content_digest == result.content_digest
    assert not (directory / "data/index").exists()


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlinks unavailable: {error}")


def test_symlink_output_rejected(
    source: tuple[dict[str, object], str, Path, Path],
    tmp_path: Path,
) -> None:
    lockfile, source_id, directory, manifest = source
    target = tmp_path / "target"
    target.write_bytes(b"target")
    _symlink(directory / "data/link", target)
    with pytest.raises(VerificationError):
        register_external_artifact(lockfile, source_id, directory, manifest)
    assert target.read_bytes() == b"target"
    assert not manifest.exists()


@pytest.mark.parametrize("dangling", [False, True])
def test_symlink_destination_rejected(
    source: tuple[dict[str, object], str, Path, Path],
    tmp_path: Path,
    dangling: bool,
) -> None:
    lockfile, source_id, directory, manifest = source
    target = tmp_path / "target"
    if not dangling:
        target.write_bytes(b"target")
    _symlink(manifest, target)
    with pytest.raises(FileExistsError):
        register_external_artifact(lockfile, source_id, directory, manifest)
    assert manifest.is_symlink()
    if dangling:
        assert not target.exists()
    else:
        assert target.read_bytes() == b"target"


def test_write_failure_rolls_back(
    source: tuple[dict[str, object], str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lockfile, source_id, directory, manifest = source
    before = _snapshot(directory)

    def fail_fsync(fd: int) -> None:
        raise OSError("simulated write failure")

    with monkeypatch.context() as patch:
        patch.setattr("dbmgr.registration.os.fsync", fail_fsync)
        with pytest.raises(OSError, match="simulated write failure"):
            register_external_artifact(lockfile, source_id, directory, manifest)

    assert not manifest.exists()
    assert _snapshot(directory) == before
    register_external_artifact(lockfile, source_id, directory, manifest)
    validate_manifest(json.loads(manifest.read_text(encoding="utf-8")))


def test_rollback_failure_preserves_original_error(
    source: tuple[dict[str, object], str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lockfile, source_id, directory, manifest = source
    before = _snapshot(directory)
    original_unlink = Path.unlink

    def fail_fsync(fd: int) -> None:
        raise OSError("simulated write failure")

    def fail_unlink(path: Path, *args: object, **kwargs: object) -> None:
        if path == manifest:
            raise OSError("simulated cleanup failure")
        original_unlink(path)

    with monkeypatch.context() as patch:
        patch.setattr("dbmgr.registration.os.fsync", fail_fsync)
        patch.setattr(Path, "unlink", fail_unlink)
        with pytest.raises(OSError, match="simulated cleanup failure") as error:
            register_external_artifact(lockfile, source_id, directory, manifest)

    assert isinstance(error.value.__cause__, OSError)
    assert str(error.value.__cause__) == "simulated write failure"
    assert manifest.exists()
    assert _snapshot(directory) == before
    manifest.unlink()
