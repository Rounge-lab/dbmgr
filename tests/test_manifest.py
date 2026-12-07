import hashlib
from copy import deepcopy
from typing import cast

import pytest

from dbmgr.manifest import ManifestValidationError, create_manifest, validate_manifest
from dbmgr.outputs import OutputSelector
from dbmgr.verification import DirectoryInventoryResult, FileInventoryEntry

SOURCE_BYTES = b"source fixture\n"
SOURCE_HASH = hashlib.sha256(SOURCE_BYTES).hexdigest()


def declaration() -> dict[str, object]:
    return {
        "name": "source",
        "version": "1",
        "downloads": [
            {
                "path": "input.txt",
                "url": "https://example.org/input.txt",
                "sha256": SOURCE_HASH,
            }
        ],
    }


def data_inventory() -> DirectoryInventoryResult:
    contents = {
        "data/manifest.json": b"nested manifest",
        "data/receipt.json": b"nested receipt",
        "data/result.txt": b"transformed output",
        "data/stage.json": b"nested stage",
        "data/\u00e9.txt": b"unicode",
    }
    entries = tuple(
        FileInventoryEntry(path, len(data), hashlib.sha256(data).hexdigest())
        for path, data in sorted(contents.items())
    )
    return DirectoryInventoryResult(
        directories=("data", "data/empty"),
        inventory=entries,
    )


def inventory_entries(manifest: dict[str, object]) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], manifest["inventory"])


def two_file_manifest() -> dict[str, object]:
    return create_manifest(
        declaration(),
        (
            OutputSelector("z/result", "file"),
            OutputSelector("a/result", "file"),
        ),
        DirectoryInventoryResult(
            directories=("z", "a"),
            inventory=(
                FileInventoryEntry("z/result", 1, hashlib.sha256(b"z").hexdigest()),
                FileInventoryEntry("a/result", 1, hashlib.sha256(b"a").hexdigest()),
            ),
        ),
    )


@pytest.fixture
def source_manifest() -> dict[str, object]:
    return create_manifest(
        declaration(),
        (OutputSelector("data", "directory"),),
        data_inventory(),
    )


def test_create_source_manifest() -> None:
    source = declaration()
    selectors = (OutputSelector("data", "directory"),)
    inventory = data_inventory()
    original_source = deepcopy(source)
    original_selectors = deepcopy(selectors)
    original_inventory = deepcopy(inventory)

    manifest = create_manifest(source, selectors, inventory)
    original_manifest = deepcopy(manifest)
    validate_manifest(manifest)

    assert source == original_source
    assert selectors == original_selectors
    assert inventory == original_inventory
    assert manifest == original_manifest
    assert set(manifest) == {
        "schema_version",
        "declaration",
        "outputs",
        "directories",
        "inventory",
    }
    assert manifest["schema_version"] == 2
    assert manifest["declaration"] == original_source
    assert manifest["outputs"] == [{"path": "data", "type": "directory"}]
    assert manifest["directories"] == ["data", "data/empty"]
    entries = inventory_entries(manifest)
    assert all(set(entry) == {"path", "size", "sha256"} for entry in entries)
    assert [entry["path"] for entry in entries] == [
        "data/manifest.json",
        "data/receipt.json",
        "data/result.txt",
        "data/stage.json",
        "data/\u00e9.txt",
    ]

    downloads = cast(list[dict[str, object]], source["downloads"])
    downloads[0]["url"] = "https://example.org/changed.txt"
    assert manifest == original_manifest

    manifest_declaration = cast(dict[str, object], manifest["declaration"])
    manifest_downloads = cast(
        list[dict[str, object]], manifest_declaration["downloads"]
    )
    manifest_downloads[0]["path"] = "changed.txt"
    assert downloads[0]["path"] == "input.txt"


def test_empty_directory_inventory() -> None:
    manifest = create_manifest(
        declaration(),
        (OutputSelector("empty", "directory"),),
        DirectoryInventoryResult(directories=("empty",), inventory=()),
    )

    assert manifest["inventory"] == []
    assert manifest["directories"] == ["empty"]
    validate_manifest(manifest)


def test_constructor_sorts_selectors_and_inventory() -> None:
    manifest = two_file_manifest()

    assert manifest["outputs"] == [
        {"path": "a/result", "type": "file"},
        {"path": "z/result", "type": "file"},
    ]
    assert manifest["directories"] == ["a", "z"]
    assert [entry["path"] for entry in inventory_entries(manifest)] == [
        "a/result",
        "z/result",
    ]
    validate_manifest(manifest)


def test_mapping_key_order_is_irrelevant(source_manifest: dict[str, object]) -> None:
    reordered = dict(reversed(list(source_manifest.items())))
    source = cast(dict[str, object], reordered["declaration"])
    reordered_source = dict(reversed(list(source.items())))
    downloads = cast(list[dict[str, object]], reordered_source["downloads"])
    reordered_source["downloads"] = [
        dict(reversed(list(download.items()))) for download in downloads
    ]
    reordered["declaration"] = reordered_source
    entries = inventory_entries(reordered)
    reordered["inventory"] = [dict(reversed(list(entry.items()))) for entry in entries]
    validate_manifest(reordered)


@pytest.mark.parametrize(
    "field",
    ["schema_version", "declaration", "outputs", "directories", "inventory"],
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
        ("schema_version", "2"),
        ("declaration", {}),
        ("declaration", {"name": "source"}),
        ("outputs", {}),
        ("outputs", []),
        ("directories", {}),
        ("inventory", {}),
    ],
)
def test_invalid_manifest_field(
    source_manifest: dict[str, object], field: str, value: object
) -> None:
    source_manifest[field] = value
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("version", [1, 3])
def test_unsupported_manifest_schema(
    source_manifest: dict[str, object], version: int
) -> None:
    source_manifest["schema_version"] = version
    with pytest.raises(
        ManifestValidationError,
        match=f"unsupported manifest format {version}; expected 2",
    ):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("field", ["path", "size", "sha256"])
def test_missing_inventory_field(
    source_manifest: dict[str, object], field: str
) -> None:
    del inventory_entries(source_manifest)[0][field]
    with pytest.raises(ManifestValidationError, match="missing required field"):
        validate_manifest(source_manifest)


def test_unknown_inventory_field(source_manifest: dict[str, object]) -> None:
    inventory_entries(source_manifest)[0]["extra"] = "value"
    with pytest.raises(ManifestValidationError, match="unknown field"):
        validate_manifest(source_manifest)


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
def test_invalid_inventory_path(
    source_manifest: dict[str, object], path: str
) -> None:
    inventory_entries(source_manifest)[0]["path"] = path
    with pytest.raises(ManifestValidationError, match=r"\$\.inventory\[0\]\.path"):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("size", [-1, True, "1", None, 1.5])
def test_invalid_inventory_size(
    source_manifest: dict[str, object], size: object
) -> None:
    inventory_entries(source_manifest)[0]["size"] = size
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


@pytest.mark.parametrize("checksum", ["", "A" * 64, "a" * 63, "g" * 64, None])
def test_invalid_inventory_checksum(
    source_manifest: dict[str, object], checksum: object
) -> None:
    inventory_entries(source_manifest)[0]["sha256"] = checksum
    with pytest.raises(ManifestValidationError, match=r"\$\.inventory\[0\]\.sha256"):
        validate_manifest(source_manifest)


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
    source_manifest: dict[str, object], paths: list[str]
) -> None:
    source_manifest["inventory"] = [
        {"path": path, "size": 0, "sha256": "a" * 64} for path in paths
    ]
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


def test_transformed_outputs_are_independent_of_downloads(
    source_manifest: dict[str, object],
) -> None:
    validate_manifest(source_manifest)
    entries = inventory_entries(source_manifest)
    assert "input.txt" not in [entry["path"] for entry in entries]
    result = next(entry for entry in entries if entry["path"] == "data/result.txt")
    assert result["sha256"] != SOURCE_HASH


@pytest.mark.parametrize("path", ["manifest.json", "stage.json", "receipt.json"])
def test_reserved_names_are_allowed_for_inputs(path: str) -> None:
    source = declaration()
    downloads = cast(list[dict[str, object]], source["downloads"])
    downloads[0]["path"] = path

    manifest = create_manifest(
        source,
        (OutputSelector("data", "directory"),),
        data_inventory(),
    )

    validate_manifest(manifest)


@pytest.mark.parametrize(
    "directories",
    [
        ["data/empty", "data"],
        ["data", "data", "data/empty"],
        ["data/empty"],
        ["data", "data/empty", "outside"],
    ],
)
def test_invalid_directory_inventory(
    source_manifest: dict[str, object], directories: list[str]
) -> None:
    source_manifest["directories"] = directories
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


@pytest.mark.parametrize(
    "outputs",
    [
        [
            {"path": "data", "type": "directory"},
            {"path": "data", "type": "directory"},
        ],
        [
            {"path": "data", "type": "directory"},
            {"path": "data/result.txt", "type": "file"},
        ],
        [{"path": "data", "type": "unknown"}],
        [{"path": "missing", "type": "file"}],
        [{"path": "data", "type": "file"}],
    ],
)
def test_invalid_selectors(
    source_manifest: dict[str, object], outputs: list[dict[str, str]]
) -> None:
    source_manifest["outputs"] = outputs
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


def test_unsorted_loaded_selectors_are_rejected() -> None:
    manifest = two_file_manifest()
    validate_manifest(manifest)
    outputs = cast(list[dict[str, object]], manifest["outputs"])
    manifest["outputs"] = list(reversed(outputs))

    with pytest.raises(ManifestValidationError):
        validate_manifest(manifest)


def test_unselected_data_is_rejected(source_manifest: dict[str, object]) -> None:
    source_manifest["outputs"] = [{"path": "data/result.txt", "type": "file"}]

    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)


@pytest.mark.parametrize(
    "inventory",
    [
        DirectoryInventoryResult(
            directories=("data",),
            inventory=(FileInventoryEntry("data/result", -1, "a" * 64),),
        ),
        DirectoryInventoryResult(
            directories=("data",),
            inventory=(FileInventoryEntry("data/result", 0, "invalid"),),
        ),
        DirectoryInventoryResult(
            directories=("data",),
            inventory=(
                FileInventoryEntry("data/result", 0, "a" * 64),
                FileInventoryEntry("data/result", 0, "a" * 64),
            ),
        ),
        DirectoryInventoryResult(
            directories=("data",),
            inventory=(FileInventoryEntry("data", 0, "a" * 64),),
        ),
        DirectoryInventoryResult(
            directories=("data",),
            inventory=(FileInventoryEntry("outside.txt", 0, "a" * 64),),
        ),
    ],
)
def test_invalid_constructor_inventories(inventory: DirectoryInventoryResult) -> None:
    with pytest.raises(ManifestValidationError):
        create_manifest(
            declaration(),
            (OutputSelector("data", "directory"),),
            inventory,
        )


@pytest.mark.parametrize("failure", ["float", "key", "unicode", "cycle"])
def test_invalid_canonical_domain(
    source_manifest: dict[str, object], failure: str
) -> None:
    if failure == "float":
        source_manifest["extra"] = 1.5
    elif failure == "key":
        cast(dict[object, object], source_manifest)[1] = "value"
    elif failure == "unicode":
        source_manifest["extra"] = "\ud800"
    else:
        source_manifest["extra"] = source_manifest
    with pytest.raises(ManifestValidationError):
        validate_manifest(source_manifest)
