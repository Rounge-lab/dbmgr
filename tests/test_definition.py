import re
from copy import deepcopy
from typing import Any

import pytest

from dbmgr.definition import DefinitionValidationError, validate_definition


def declaration() -> dict[str, Any]:
    return {
        "name": "example-source",
        "version": "1.8.0",
        "downloads": [
            {
                "path": "data/sequences.fasta.gz",
                "url": "https://example.org/sequences.fasta.gz",
                "sha256": "a" * 64,
            }
        ],
    }


def test_valid_single_download() -> None:
    assert validate_definition(declaration()) is None


def test_valid_multiple_downloads_preserve_input() -> None:
    definition = declaration()
    definition["downloads"].append(
        {
            "path": "data/other/file",
            "url": "https://example.org/other",
            "sha256": "b" * 64,
        }
    )
    original = deepcopy(definition)

    assert validate_definition(definition) is None
    assert definition == original


@pytest.mark.parametrize("field", ["name", "version", "downloads"])
def test_missing_top_level_field(field: str) -> None:
    definition = declaration()
    del definition[field]

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == f"$.{field}: missing required field"


@pytest.mark.parametrize("field", ["path", "url", "sha256"])
def test_missing_download_field(field: str) -> None:
    definition = declaration()
    del definition["downloads"][0][field]

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == f"$.downloads[0].{field}: missing required field"


@pytest.mark.parametrize("nested", [False, True])
def test_unknown_field(nested: bool) -> None:
    definition = declaration()
    target = definition["downloads"][0] if nested else definition
    target["unknown"] = "value"
    field_path = "$.downloads[0].unknown" if nested else "$.unknown"

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == f"{field_path}: unknown field"


@pytest.mark.parametrize("value", [None, [], "declaration", 1, True])
def test_nonobject_declaration(value: object) -> None:
    with pytest.raises(DefinitionValidationError, match=r"^\$:"):
        validate_definition(value)


@pytest.mark.parametrize("value", [None, [], "download", 1, True])
def test_nonobject_download(value: object) -> None:
    definition = declaration()
    definition["downloads"] = [value]

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == "$.downloads[0]: must be an object"


@pytest.mark.parametrize("field", ["name", "version"])
@pytest.mark.parametrize("value", ["", ".hidden", "../x", "a/b", 1, True, None])
def test_invalid_name_or_version(field: str, value: object) -> None:
    definition = declaration()
    definition[field] = value

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value).startswith(f"$.{field}:")


@pytest.mark.parametrize("value", [None, {}, "download", 1, True, []])
def test_invalid_downloads(value: object) -> None:
    definition = declaration()
    definition["downloads"] = value

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == "$.downloads: must be a nonempty list"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "../file",
        "data/../file",
        "/absolute/file",
        r"data\file",
        "data/\x00file",
        "data/\ud800file",
        "data//file",
        "C:/file",
    ],
)
def test_invalid_download_path(path: str) -> None:
    definition = declaration()
    definition["downloads"][0]["path"] = path

    with pytest.raises(
        DefinitionValidationError, match=r"^\$:|^\$\.downloads\[0\]\.path:"
    ):
        validate_definition(definition)


@pytest.mark.parametrize("checksum", [None, 1, "a" * 63, "A" * 64, "g" * 64])
def test_invalid_checksum(checksum: object) -> None:
    definition = declaration()
    definition["downloads"][0]["sha256"] = checksum

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value).startswith("$.downloads[0].sha256:")


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.org/file",
        "https:///file",
        "https://example.org:invalid/file",
        "https://user:password@example.org/file",
        "https://example.org/file\n",
        "https://example.org/\x00file",
    ],
)
def test_invalid_url_is_redacted(url: str) -> None:
    definition = declaration()
    definition["downloads"][0]["url"] = url

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    message = str(error.value)
    assert message.startswith("$.downloads[0].url:")
    assert url not in message
    assert "user" not in message
    assert "password" not in message


def test_duplicate_paths() -> None:
    definition = declaration()
    definition["downloads"].append(deepcopy(definition["downloads"][0]))

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == (
        "$.downloads[1].path: duplicates a previous download path"
    )


@pytest.mark.parametrize(
    ("paths", "descendant_index"),
    [(["data", "data/file"], 1), (["data/file", "data"], 0)],
)
def test_file_ancestor_conflict(paths: list[str], descendant_index: int) -> None:
    definition = declaration()
    entry = definition["downloads"][0]
    definition["downloads"] = [{**entry, "path": path} for path in paths]

    with pytest.raises(DefinitionValidationError) as error:
        validate_definition(definition)

    assert str(error.value) == (
        f"$.downloads[{descendant_index}].path: has a declared download file ancestor"
    )


def test_neighboring_names_are_not_ancestors() -> None:
    definition = declaration()
    entry = definition["downloads"][0]
    definition["downloads"] = [
        {**entry, "path": "data"},
        {**entry, "path": "database/file"},
    ]

    assert validate_definition(definition) is None


@pytest.mark.parametrize("kind", ["source", "index"])
def test_legacy_definitions_are_rejected(kind: str) -> None:
    definition: dict[str, object] = {
        "schema_version": 1,
        "kind": kind,
        "name": "example",
        "release": "1",
    }

    with pytest.raises(DefinitionValidationError, match=re.escape("$.kind")):
        validate_definition(definition)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda definition: definition.update({"unknown": 1.5}),
        lambda definition: definition.update({1: "invalid-key"}),
        lambda definition: definition.update({"invalid": "\ud800"}),
        lambda definition: definition.update({"cycle": definition}),
    ],
    ids=["float", "non-string-key", "invalid-unicode", "cyclic-container"],
)
def test_rejects_canonical_domain_errors(mutate) -> None:
    definition = declaration()
    mutate(definition)

    with pytest.raises(DefinitionValidationError, match=r"^\$:"):
        validate_definition(definition)
