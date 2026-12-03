from copy import deepcopy
from pathlib import Path
from typing import cast

import pytest

from dbmgr.catalog import CatalogValidationError, validate_catalog


def catalog_fixture(tmp_path: Path) -> dict[str, object]:
    return {
        "schema_version": 1,
        "artifacts": [
            {
                "id": "sha256:" + "a" * 64,
                "root": str(tmp_path / "missing-data"),
                "manifest": str(tmp_path / "elsewhere" / "manifest"),
            }
        ],
    }


def test_empty_catalog() -> None:
    validate_catalog({"schema_version": 1, "artifacts": []})


def test_single_entry_with_nonexistent_locations_and_external_manifest(
    tmp_path: Path,
) -> None:
    catalog = catalog_fixture(tmp_path)

    validate_catalog(catalog)


def test_repeated_ids_and_entries_preserve_contents_and_order(tmp_path: Path) -> None:
    catalog = catalog_fixture(tmp_path)
    entries = cast(list[dict[str, object]], catalog["artifacts"])
    first = entries[0]
    second = {
        "id": first["id"],
        "root": str(tmp_path / "another-root"),
        "manifest": str(tmp_path / "another-manifest"),
    }
    entries.extend([second, deepcopy(first)])
    original = deepcopy(catalog)

    validate_catalog(catalog)

    assert catalog == original
    assert entries == [first, second, first]


def test_equivalent_mapping_key_order(tmp_path: Path) -> None:
    catalog = catalog_fixture(tmp_path)
    entry = cast(list[dict[str, object]], catalog["artifacts"])[0]
    reordered = {
        "artifacts": [
            {
                "manifest": entry["manifest"],
                "root": entry["root"],
                "id": entry["id"],
            }
        ],
        "schema_version": 1,
    }

    validate_catalog(catalog)
    validate_catalog(reordered)
    assert reordered == catalog


@pytest.mark.parametrize(
    ("case", "field_path"),
    [
        ("top-level", "$"),
        ("missing-top", "$.artifacts"),
        ("unknown-top", "$.extra"),
        ("boolean-version", "$.schema_version"),
        ("unsupported-version", "$.schema_version"),
        ("noninteger-version", "$.schema_version"),
        ("nonlist-artifacts", "$.artifacts"),
        ("nonobject-entry", "$.artifacts[0]"),
        ("missing-entry", "$.artifacts[0].root"),
        ("unknown-entry", "$.artifacts[0].extra"),
        ("id-type", "$.artifacts[0].id"),
        ("id-syntax", "$.artifacts[0].id"),
    ],
)
def test_rejects_invalid_structure(  # noqa: C901
    tmp_path: Path,
    case: str,
    field_path: str,
) -> None:
    catalog: object = catalog_fixture(tmp_path)
    mapping = cast(dict[str, object], catalog)
    entries = cast(list[dict[str, object]], mapping["artifacts"])
    entry = entries[0]

    if case == "top-level":
        catalog = []
    elif case == "missing-top":
        del mapping["artifacts"]
    elif case == "unknown-top":
        mapping["extra"] = 1
    elif case == "boolean-version":
        mapping["schema_version"] = True
    elif case == "unsupported-version":
        mapping["schema_version"] = 2
    elif case == "noninteger-version":
        mapping["schema_version"] = "1"
    elif case == "nonlist-artifacts":
        mapping["artifacts"] = {}
    elif case == "nonobject-entry":
        mapping["artifacts"] = [None]
    elif case == "missing-entry":
        del entry["root"]
    elif case == "unknown-entry":
        entry["extra"] = 1
    elif case == "id-type":
        entry["id"] = 1
    elif case == "id-syntax":
        entry["id"] = "sha256:" + "A" * 64
    else:
        raise AssertionError(f"unknown test case: {case}")

    with pytest.raises(CatalogValidationError) as error:
        validate_catalog(catalog)

    assert field_path in str(error.value)


@pytest.mark.parametrize("field", ["root", "manifest"])
@pytest.mark.parametrize("case", ["empty", "nonstring", "relative", "nul", "traversal"])
def test_rejects_invalid_paths(tmp_path: Path, field: str, case: str) -> None:
    catalog = catalog_fixture(tmp_path)
    entry = cast(list[dict[str, object]], catalog["artifacts"])[0]
    values: dict[str, object] = {
        "empty": "",
        "nonstring": 1,
        "relative": "relative/path",
        "nul": str(tmp_path / "data") + "\x00",
        "traversal": str(tmp_path / ".." / "outside"),
    }
    entry[field] = values[case]

    with pytest.raises(CatalogValidationError) as error:
        validate_catalog(catalog)

    assert f"$.artifacts[0].{field}" in str(error.value)


@pytest.mark.parametrize("case", ["float", "nonstring-key", "unicode", "cycle"])
def test_rejects_noncanonical_values(tmp_path: Path, case: str) -> None:
    catalog = catalog_fixture(tmp_path)
    if case == "float":
        catalog["extra"] = 1.5
    elif case == "nonstring-key":
        catalog["extra"] = {1: "value"}
    elif case == "unicode":
        catalog["extra"] = "\ud800"
    elif case == "cycle":
        catalog["extra"] = catalog
    else:
        raise AssertionError(f"unknown test case: {case}")

    with pytest.raises(CatalogValidationError):
        validate_catalog(catalog)


def test_validation_does_not_access_filesystem_or_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = catalog_fixture(tmp_path)

    def fail_on_io(*args: object, **kwargs: object) -> None:
        raise AssertionError("catalog validation must not access files or network")

    monkeypatch.setattr(Path, "stat", fail_on_io)
    monkeypatch.setattr(Path, "lstat", fail_on_io)
    monkeypatch.setattr("socket.create_connection", fail_on_io)
    monkeypatch.setattr("urllib.request.urlopen", fail_on_io)

    validate_catalog(catalog)
