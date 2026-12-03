import hashlib
import json
from pathlib import Path

import pytest

from dbmgr import Resolver
from dbmgr.catalog import validate_catalog
from dbmgr.external_verification import verify_external_artifact
from dbmgr.identity import artifact_id
from dbmgr.manifest import validate_manifest
from dbmgr.registration import register_external_artifact, registration_record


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
