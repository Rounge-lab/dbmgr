import hashlib
import json
from copy import deepcopy
from pathlib import Path
from typing import cast

import pytest

from dbmgr.identity import artifact_id
from dbmgr.manifest import ManifestValidationError, create_manifest, validate_manifest
from dbmgr.storage import create_stage
from dbmgr.verification import (
    FileInventoryEntry,
    StageVerificationResult,
    inventory_content_digest,
    verify_stage,
)

SOURCE_BYTES = b"source fixture\n"
SOURCE_HASH = hashlib.sha256(SOURCE_BYTES).hexdigest()


def source_specification(origin: str = "upstream") -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "source",
        "release": "1",
        "files": [
            {
                "path": "data/source.txt",
                "sha256": SOURCE_HASH,
                "checksum_origin": origin,
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [{"path": "data/source.txt", "type": "file"}],
        },
    }


def index_specification(source_id: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "kind": "index",
        "name": "index",
        "release": "1",
        "inputs": [{"name": "source", "artifact_id": source_id}],
        "builder": {"name": "builder", "version": "1", "parameters": {}},
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [{"path": "data/index.bin", "type": "file"}],
        },
    }


def stage_result(
    tmp_path: Path,
    specification: dict[str, object],
    contents: dict[str, bytes],
    source: dict[str, object] | None = None,
) -> StageVerificationResult:
    selected_id = artifact_id(specification)
    artifacts: dict[str, object] = {
        selected_id: {"specification": specification},
    }
    if source is not None:
        artifacts[artifact_id(source)] = {"specification": source}
    lockfile: dict[str, object] = {
        "schema_version": 1,
        "artifacts": artifacts,
        "requirements": {"selected": {"acceptable": [selected_id]}},
    }
    stage = create_stage(lockfile, selected_id, tmp_path.resolve() / "root").path
    for relative, data in contents.items():
        path = stage / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return verify_stage(stage)


def independent_digest(inventory: object) -> str:
    data = json.dumps(
        inventory,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(data).hexdigest()


def refresh_digest(manifest: dict[str, object]) -> None:
    manifest["content_digest"] = independent_digest(manifest["inventory"])


def inventory_entries(manifest: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], manifest["inventory"])


@pytest.fixture
def source_manifest(tmp_path: Path) -> dict[str, object]:
    specification = source_specification()
    result = stage_result(tmp_path, specification, {"data/source.txt": SOURCE_BYTES})
    return create_manifest(specification, result)


@pytest.fixture
def index_manifest(tmp_path: Path) -> dict[str, object]:
    source = source_specification()
    specification = index_specification(artifact_id(source))
    result = stage_result(
        tmp_path,
        specification,
        {"data/index.bin": b"index"},
        source,
    )
    return create_manifest(specification, result)


@pytest.mark.parametrize("origin", ["upstream", "local"])
def test_create_source_manifest(tmp_path: Path, origin: str) -> None:
    specification = source_specification(origin)
    result = stage_result(
        tmp_path,
        specification,
        {
            "data/source.txt": SOURCE_BYTES,
            "data/manifest.json": b"nested manifest",
            "data/receipt.json": b"nested receipt",
            "data/stage.json": b"nested stage",
            "data/\u00e9.txt": b"unicode",
        },
    )
    original_specification = deepcopy(specification)
    original_result = deepcopy(result)

    manifest = create_manifest(specification, result)
    original_manifest = deepcopy(manifest)
    validate_manifest(manifest)

    assert specification == original_specification
    assert result == original_result
    assert manifest == original_manifest
    assert set(manifest) == {
        "schema_version",
        "artifact_id",
        "specification",
        "inventory",
        "content_digest",
        "tool_path",
    }
    assert manifest["artifact_id"] == artifact_id(specification)
    assert manifest["specification"] == specification
    outputs = cast(dict[str, object], specification["outputs"])
    assert manifest["tool_path"] == outputs["tool_path"]
    entries = inventory_entries(manifest)
    assert all(set(entry) == {"path", "size", "sha256"} for entry in entries)
    assert [entry["path"] for entry in entries] == [
        "data/manifest.json",
        "data/receipt.json",
        "data/source.txt",
        "data/stage.json",
        "data/\u00e9.txt",
    ]
    assert manifest["content_digest"] == independent_digest(entries)

    outputs_tool = cast(dict[str, object], outputs["tool_path"])
    outputs_tool["path"] = "changed"
    assert manifest == original_manifest
    copied_specification = cast(dict[str, object], manifest["specification"])
    copied_outputs = cast(dict[str, object], copied_specification["outputs"])
    copied_tool = cast(dict[str, object], copied_outputs["tool_path"])
    copied_tool["path"] = "another"
    assert manifest["tool_path"] == original_manifest["tool_path"]


def test_create_index_manifest(index_manifest: dict[str, object]) -> None:
    validate_manifest(index_manifest)
    specification = cast(dict[str, object], index_manifest["specification"])
    assert specification["kind"] == "index"
    assert index_manifest["artifact_id"] == artifact_id(specification)
    outputs = cast(dict[str, object], specification["outputs"])
    assert index_manifest["tool_path"] == outputs["tool_path"]
    assert index_manifest["content_digest"] == independent_digest(
        index_manifest["inventory"]
    )


def test_empty_index_inventory() -> None:
    specification = index_specification(artifact_id(source_specification()))
    specification["outputs"] = {
        "tool_path": {"path": "data", "type": "directory"},
        "required": [{"path": "data", "type": "directory"}],
    }
    inventory: tuple[FileInventoryEntry, ...] = ()
    result = StageVerificationResult(
        artifact_id(specification),
        Path("unused"),
        inventory,
        inventory_content_digest(inventory),
    )
    manifest = create_manifest(specification, result)
    assert manifest["inventory"] == []
    validate_manifest(manifest)


def test_mapping_key_order_is_irrelevant(source_manifest: dict[str, object]) -> None:
    reordered = dict(reversed(list(source_manifest.items())))
    specification = cast(dict[str, object], reordered["specification"])
    reordered["specification"] = dict(reversed(list(specification.items())))
    entries = inventory_entries(reordered)
    reordered["inventory"] = [dict(reversed(list(entry.items()))) for entry in entries]
    validate_manifest(reordered)


@pytest.mark.parametrize(
    "field",
    [
        "schema_version",
        "artifact_id",
        "specification",
        "inventory",
        "content_digest",
        "tool_path",
    ],
)
def test_missing_manifest_field(source_manifest: dict[str, object], field: str) -> None:
    del source_manifest[field]
    with pytest.raises(ManifestValidationError, match="missing required field"):
        validate_manifest(source_manifest)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("extra", "value"),
        ("schema_version", True),
        ("schema_version", 2),
        ("artifact_id", "invalid"),
        ("artifact_id", "sha256:" + "0" * 64),
        ("specification", {}),
        ("specification", {"kind": "other"}),
        ("tool_path", {"path": "data", "type": "file"}),
        ("inventory", {}),
        ("content_digest", "invalid"),
        ("content_digest", "sha256:" + "0" * 64),
    ],
)
def test_invalid_manifest_field(
    source_manifest: dict[str, object], field: str, value: object
) -> None:
    source_manifest[field] = value
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("field", ["path", "size", "sha256"])
def test_missing_inventory_field(index_manifest: dict[str, object], field: str) -> None:
    del inventory_entries(index_manifest)[0][field]
    refresh_digest(index_manifest)
    with pytest.raises(ManifestValidationError, match="missing required field"):
        validate_manifest(index_manifest)


def test_unknown_inventory_field(index_manifest: dict[str, object]) -> None:
    inventory_entries(index_manifest)[0]["extra"] = "value"
    refresh_digest(index_manifest)
    with pytest.raises(ManifestValidationError, match="unknown field"):
        validate_manifest(index_manifest)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/absolute",
        "../escape",
        "data/../escape",
        "data/./file",
        "data//file",
        "data/",
        "data\\file",
        "C:/file",
        "data/\x00file",
        "stage.json",
        "stage.json/child",
        "manifest.json",
        "manifest.json/child",
        "receipt.json",
        "receipt.json/child",
    ],
)
def test_invalid_inventory_path(index_manifest: dict[str, object], path: str) -> None:
    inventory_entries(index_manifest)[0]["path"] = path
    refresh_digest(index_manifest)
    with pytest.raises(ManifestValidationError, match=r"\$\.inventory\[0\]\.path"):
        validate_manifest(index_manifest)


@pytest.mark.parametrize("size", [-1, True, "1", None, 1.5])
def test_invalid_inventory_size(
    index_manifest: dict[str, object], size: object
) -> None:
    inventory_entries(index_manifest)[0]["size"] = size
    refresh_digest(index_manifest)
    with pytest.raises(ManifestValidationError):
        validate_manifest(index_manifest)


@pytest.mark.parametrize("checksum", ["", "A" * 64, "a" * 63, "g" * 64, None])
def test_invalid_inventory_checksum(
    index_manifest: dict[str, object], checksum: object
) -> None:
    inventory_entries(index_manifest)[0]["sha256"] = checksum
    refresh_digest(index_manifest)
    with pytest.raises(ManifestValidationError, match=r"\$\.inventory\[0\]\.sha256"):
        validate_manifest(index_manifest)


@pytest.mark.parametrize(
    "paths",
    [
        ["data/a", "data/a"],
        ["data/b", "data/a"],
        ["data/file", "data/file/child"],
        ["data/file", "data/file-other", "data/file/child"],
    ],
)
def test_inventory_order_and_file_ancestors(
    index_manifest: dict[str, object], paths: list[str]
) -> None:
    index_manifest["inventory"] = [
        {"path": path, "size": 0, "sha256": "a" * 64} for path in paths
    ]
    refresh_digest(index_manifest)
    with pytest.raises(ManifestValidationError, match=r"\$\.inventory"):
        validate_manifest(index_manifest)


@pytest.mark.parametrize("failure", ["missing", "checksum"])
def test_source_inventory_must_match(
    source_manifest: dict[str, object], failure: str
) -> None:
    if failure == "missing":
        source_manifest["inventory"] = []
    else:
        inventory_entries(source_manifest)[0]["sha256"] = "0" * 64
    refresh_digest(source_manifest)
    with pytest.raises(ManifestValidationError, match=r"\$\.specification\.files"):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("field", ["source", "required", "tool"])
def test_reserved_specification_path(
    source_manifest: dict[str, object], field: str
) -> None:
    specification = cast(dict[str, object], source_manifest["specification"])
    outputs = cast(dict[str, object], specification["outputs"])
    if field == "source":
        files = cast(list[dict[str, object]], specification["files"])
        files[0]["path"] = "stage.json/file"
    elif field == "required":
        required = cast(list[dict[str, object]], outputs["required"])
        required[0]["path"] = "manifest.json/file"
    else:
        tool = cast(dict[str, object], outputs["tool_path"])
        tool["path"] = "receipt.json/file"
        source_manifest["tool_path"] = deepcopy(tool)
    source_manifest["artifact_id"] = artifact_id(specification)
    with pytest.raises(ManifestValidationError, match="reserved"):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("failure", ["float", "key", "unicode", "cycle"])
def test_invalid_canonical_domain(
    index_manifest: dict[str, object], failure: str
) -> None:
    if failure == "float":
        index_manifest["extra"] = 1.5
    elif failure == "key":
        cast(dict[object, object], index_manifest)[1] = "value"
    elif failure == "unicode":
        index_manifest["extra"] = "\ud800"
    else:
        index_manifest["extra"] = index_manifest
    with pytest.raises(ManifestValidationError):
        validate_manifest(index_manifest)


@pytest.mark.parametrize("failure", ["artifact_id", "order", "digest"])
def test_create_rejects_untrusted_verification(
    index_manifest: dict[str, object], failure: str
) -> None:
    specification = cast(dict[str, object], index_manifest["specification"])
    entries = (
        FileInventoryEntry("data/a", 0, "a" * 64),
        FileInventoryEntry("data/b", 0, "b" * 64),
    )
    recorded_id = artifact_id(specification)
    if failure == "artifact_id":
        recorded_id = "sha256:" + "0" * 64
    elif failure == "order":
        entries = tuple(reversed(entries))
    digest = inventory_content_digest(entries)
    if failure == "digest":
        digest = "sha256:" + "0" * 64
    result = StageVerificationResult(recorded_id, Path("unused"), entries, digest)

    with pytest.raises(ManifestValidationError):
        create_manifest(specification, result)
