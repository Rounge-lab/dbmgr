import hashlib
import json
import os
import shutil
import socket
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from dbmgr.external_verification import (
    load_external_manifest,
    verify_external_artifact,
)
from dbmgr.identity import artifact_id
from dbmgr.publication import publish_stage
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import FileInventoryEntry, VerificationError

_SOURCE_BYTES = b"external source fixture\n"
_INDEX_FILES = {
    "data/index.lookup": b"lookup fixture\n",
    "data/index.data": b"index data fixture\n",
}
_NESTED_METADATA = b'{"nested": true}\n'


@dataclass(frozen=True)
class ExternalFixture:
    root: Path
    manifest: Path
    artifact_id: str
    inventory: tuple[FileInventoryEntry, ...]
    digest: str


def _source_specification() -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "external-source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": hashlib.sha256(_SOURCE_BYTES).hexdigest(),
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


def _index_specification(source_id: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "index",
        "name": "external-index",
        "release": "1",
        "inputs": [{"name": "source", "artifact_id": source_id}],
        "builder": {
            "name": "fixture-builder",
            "version": "1",
            "parameters": {"mode": "fixture"},
        },
        "constraints": {},
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [
                {"path": "data/index.lookup", "type": "file"},
                {"path": "data/index.data", "type": "file"},
                {"path": "data/empty", "type": "directory"},
            ],
        },
    }


def _expected_inventory(
    files: dict[str, bytes],
) -> tuple[tuple[FileInventoryEntry, ...], str]:
    entries = tuple(
        FileInventoryEntry(
            path=path,
            size=len(contents),
            sha256=hashlib.sha256(contents).hexdigest(),
        )
        for path, contents in sorted(files.items())
    )
    payload = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in entries
    ]
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return entries, "sha256:" + hashlib.sha256(serialized).hexdigest()


def _create_external(tmp_path: Path, kind: str) -> ExternalFixture:
    base = tmp_path.resolve()
    source = _source_specification()
    source_id = artifact_id(source)
    index = _index_specification(source_id)
    index_id = artifact_id(index)
    selected_id = source_id if kind == "source" else index_id

    artifacts: dict[str, object] = {source_id: {"specification": source}}
    if kind == "index":
        artifacts[index_id] = {"specification": index}
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": artifacts,
        "requirements": {"selected": {"acceptable": [selected_id]}},
    }
    managed_root = base / "managed"
    stage = create_stage(lockfile, selected_id, managed_root).path
    (stage / "data" / "empty").mkdir(parents=True)

    files = (
        {"data/source.txt": _SOURCE_BYTES} if kind == "source" else dict(_INDEX_FILES)
    )
    files["data/receipt.json"] = _NESTED_METADATA
    for relative, contents in files.items():
        (stage / relative).write_bytes(contents)

    published = publish_stage(stage).path
    external = base / "external"
    shutil.copytree(published / "data", external / "data")
    manifest_parent = base / "manifests"
    manifest_parent.mkdir()
    manifest = manifest_parent / "artifact.json"
    shutil.copyfile(published / "manifest.json", manifest)
    inventory, digest = _expected_inventory(files)
    return ExternalFixture(external, manifest, selected_id, inventory, digest)


@pytest.fixture(params=["source", "index"])
def external(tmp_path: Path, request: pytest.FixtureRequest) -> ExternalFixture:
    return _create_external(tmp_path, cast(str, request.param))


@pytest.fixture
def source_external(tmp_path: Path) -> ExternalFixture:
    return _create_external(tmp_path, "source")


@pytest.fixture
def index_external(tmp_path: Path) -> ExternalFixture:
    return _create_external(tmp_path, "index")


def _verify(fixture: ExternalFixture) -> None:
    result = verify_external_artifact(
        fixture.root, fixture.manifest, fixture.artifact_id
    )
    assert result.artifact_id == fixture.artifact_id
    assert result.path == fixture.root
    assert result.path.is_absolute()
    assert result.manifest_path == fixture.manifest
    assert result.manifest_path.is_absolute()
    assert result.inventory == fixture.inventory
    assert result.content_digest == fixture.digest
    assert result.source_type == "external"
    assert result.verification_level == "full"


def test_full_verification(external: ExternalFixture) -> None:
    assert external.manifest.parent != external.root
    assert not (external.root / "manifest.json").exists()
    assert not (external.root / "stage.json").exists()
    assert not (external.root / "receipt.json").exists()
    assert any(entry.path == "data/receipt.json" for entry in external.inventory)
    _verify(external)


def test_index_prefix_and_uninstalled_input(index_external: ExternalFixture) -> None:
    assert not (index_external.root / "data/index").exists()
    manifest = json.loads(index_external.manifest.read_text(encoding="utf-8"))
    specification = cast(dict[str, object], manifest["specification"])
    inputs = cast(list[dict[str, object]], specification["inputs"])
    source_id = cast(str, inputs[0]["artifact_id"])
    source_hex = source_id.removeprefix("sha256:")
    managed_source = (
        index_external.root.parent
        / "managed"
        / "artifacts"
        / "sha256"
        / source_hex[:2]
        / source_hex
    )
    assert not managed_source.exists()
    _verify(index_external)


def test_explicit_root_manifest_is_excluded(external: ExternalFixture) -> None:
    root_manifest = external.root / "manifest.json"
    shutil.copyfile(external.manifest, root_manifest)
    result = verify_external_artifact(
        external.root, root_manifest, external.artifact_id
    )
    assert result.manifest_path == root_manifest
    assert result.inventory == external.inventory
    assert result.content_digest == external.digest


def test_optional_root_metadata_contents_are_ignored(
    external: ExternalFixture,
) -> None:
    for name in ("stage.json", "receipt.json", "manifest.json"):
        (external.root / name).write_text("{ malformed", encoding="utf-8")
    _verify(external)


@pytest.mark.parametrize("value", ["", "relative/path", "bad\x00path", 42, None])
@pytest.mark.parametrize("field", ["root", "manifest"])
def test_invalid_path_arguments(
    source_external: ExternalFixture, field: str, value: object
) -> None:
    root: object = source_external.root
    manifest: object = source_external.manifest
    if field == "root":
        root = value
    else:
        manifest = value
    with pytest.raises(StorageValidationError):
        verify_external_artifact(
            cast(str | Path, root),
            cast(str | Path, manifest),
            source_external.artifact_id,
        )


@pytest.mark.parametrize("field", ["root", "manifest"])
def test_traversal_path_arguments(source_external: ExternalFixture, field: str) -> None:
    traversal = source_external.root.parent / "unused" / ".." / "target"
    root = traversal if field == "root" else source_external.root
    manifest = traversal if field == "manifest" else source_external.manifest
    with pytest.raises(StorageValidationError):
        verify_external_artifact(root, manifest, source_external.artifact_id)


@pytest.mark.parametrize("value", ["", "sha256:ABC", "sha256:" + "A" * 64, 42, None])
def test_invalid_artifact_id(source_external: ExternalFixture, value: object) -> None:
    with pytest.raises(StorageValidationError):
        verify_external_artifact(
            source_external.root,
            source_external.manifest,
            cast(str, value),
        )


def test_missing_data_root(source_external: ExternalFixture) -> None:
    shutil.rmtree(source_external.root)
    with pytest.raises(FileNotFoundError):
        _verify(source_external)


def test_missing_manifest_parent(source_external: ExternalFixture) -> None:
    missing = source_external.manifest.parent / "missing" / "artifact.json"
    with pytest.raises(FileNotFoundError):
        verify_external_artifact(
            source_external.root, missing, source_external.artifact_id
        )


def test_missing_manifest(source_external: ExternalFixture) -> None:
    source_external.manifest.unlink()
    with pytest.raises(VerificationError):
        _verify(source_external)


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        '{"schema_version":1,"schema_version":1}',
        '{"schema_version":2}',
    ],
)
def test_invalid_manifest(source_external: ExternalFixture, contents: str) -> None:
    source_external.manifest.write_text(contents, encoding="utf-8")
    with pytest.raises(VerificationError):
        _verify(source_external)


def test_invalid_manifest_digest(source_external: ExternalFixture) -> None:
    payload = json.loads(source_external.manifest.read_text(encoding="utf-8"))
    payload["content_digest"] = "sha256:" + "0" * 64
    source_external.manifest.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(VerificationError):
        _verify(source_external)


def test_manifest_for_different_requested_id(source_external: ExternalFixture) -> None:
    other = "sha256:" + "0" * 64
    assert other != source_external.artifact_id
    with pytest.raises(VerificationError):
        verify_external_artifact(source_external.root, source_external.manifest, other)


def test_changed_source_bytes(source_external: ExternalFixture) -> None:
    (source_external.root / "data/source.txt").write_bytes(b"changed")
    with pytest.raises(VerificationError):
        _verify(source_external)


def test_same_size_changed_index_bytes(index_external: ExternalFixture) -> None:
    path = index_external.root / "data/index.data"
    original = path.read_bytes()
    replacement = bytes([original[0] ^ 1]) + original[1:]
    assert len(replacement) == len(original)
    path.write_bytes(replacement)
    with pytest.raises(VerificationError):
        _verify(index_external)


def test_missing_output(source_external: ExternalFixture) -> None:
    (source_external.root / "data/source.txt").unlink()
    with pytest.raises(VerificationError):
        _verify(source_external)


def test_unexpected_output(source_external: ExternalFixture) -> None:
    (source_external.root / "data/unexpected.txt").write_bytes(b"unexpected")
    with pytest.raises(VerificationError):
        _verify(source_external)


def test_nested_manifest_is_unexpected_output(source_external: ExternalFixture) -> None:
    nested = source_external.root / "data/copied-manifest.json"
    shutil.copyfile(source_external.manifest, nested)
    with pytest.raises(VerificationError):
        verify_external_artifact(
            source_external.root, nested, source_external.artifact_id
        )


def test_missing_required_empty_directory(external: ExternalFixture) -> None:
    (external.root / "data/empty").rmdir()
    with pytest.raises(VerificationError):
        _verify(external)


def test_wrong_declared_output_type(source_external: ExternalFixture) -> None:
    path = source_external.root / "data/source.txt"
    path.unlink()
    path.mkdir()
    with pytest.raises(VerificationError):
        _verify(source_external)


@pytest.mark.parametrize("name", ["stage.json", "receipt.json", "manifest.json"])
def test_optional_root_metadata_directory(external: ExternalFixture, name: str) -> None:
    (external.root / name).mkdir()
    with pytest.raises(VerificationError):
        _verify(external)


def _symlink(target: Path, link: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"symlink creation unavailable: {error}")


def test_symlink_data_root(source_external: ExternalFixture) -> None:
    link = source_external.root.parent / "root-link"
    _symlink(source_external.root, link, directory=True)
    with pytest.raises((VerificationError, StorageValidationError)):
        verify_external_artifact(
            link, source_external.manifest, source_external.artifact_id
        )


def test_symlink_ancestor(source_external: ExternalFixture) -> None:
    link = source_external.root.parent / "ancestor-link"
    _symlink(source_external.root.parent, link, directory=True)
    with pytest.raises((VerificationError, StorageValidationError)):
        verify_external_artifact(
            link / source_external.root.name,
            source_external.manifest,
            source_external.artifact_id,
        )


def test_symlink_explicit_manifest(source_external: ExternalFixture) -> None:
    link = source_external.manifest.parent / "manifest-link.json"
    _symlink(source_external.manifest, link)
    with pytest.raises((VerificationError, StorageValidationError)):
        verify_external_artifact(
            source_external.root, link, source_external.artifact_id
        )


@pytest.mark.parametrize("kind", ["file", "directory", "dangling"])
def test_output_symlinks(source_external: ExternalFixture, kind: str) -> None:
    if kind == "directory":
        link = source_external.root / "data/empty"
        link.rmdir()
        target = source_external.root / "data"
    else:
        link = source_external.root / "data/source.txt"
        link.unlink()
        target = (
            source_external.root / "data/receipt.json"
            if kind == "file"
            else source_external.root / "data/missing"
        )
    _symlink(target, link, directory=kind == "directory")
    with pytest.raises((VerificationError, StorageValidationError)):
        _verify(source_external)


@pytest.mark.parametrize("name", ["stage.json", "receipt.json", "manifest.json"])
def test_symlink_root_metadata(source_external: ExternalFixture, name: str) -> None:
    _symlink(source_external.manifest, source_external.root / name)
    with pytest.raises((VerificationError, StorageValidationError)):
        _verify(source_external)


def test_fifo_output(source_external: ExternalFixture) -> None:
    mkfifo = getattr(os, "mkfifo", None)
    if not callable(mkfifo):
        pytest.skip("FIFO creation is unavailable")
    path = source_external.root / "data/fifo"
    try:
        mkfifo(path)
    except (OSError, NotImplementedError) as error:
        pytest.skip(f"FIFO creation unavailable: {error}")
    with pytest.raises(VerificationError):
        _verify(source_external)


def test_permission_error_propagates(
    source_external: ExternalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = PermissionError("simulated permission failure")

    def fail_open(*args: object, **kwargs: object) -> int:
        raise error

    monkeypatch.setattr("dbmgr.verification.os.open", fail_open)
    with pytest.raises(PermissionError) as caught:
        _verify(source_external)
    assert caught.value is error


def _snapshot(root: Path) -> dict[str, bytes | None]:
    result: dict[str, bytes | None] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        result[relative] = path.read_bytes() if path.is_file() else None
    return result


def test_verification_is_offline_and_read_only(
    external: ExternalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    before_root = _snapshot(external.root)
    before_manifests = _snapshot(external.manifest.parent)

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected network access")

    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    _verify(external)

    assert _snapshot(external.root) == before_root
    assert _snapshot(external.manifest.parent) == before_manifests
    for directory in (external.root, external.manifest.parent):
        for name in (
            ".locks",
            ".staging",
            "receipt.json",
            "catalog.json",
            "catalog.yaml",
        ):
            assert not (directory / name).exists()


def test_manifest_loader_does_not_hash(
    external: ExternalFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("unexpected data hashing")

    monkeypatch.setattr("dbmgr.verification._hash_file", forbidden)
    manifest = load_external_manifest(
        external.root, external.manifest, external.artifact_id
    )
    assert manifest["artifact_id"] == external.artifact_id
    assert manifest["content_digest"] == external.digest
