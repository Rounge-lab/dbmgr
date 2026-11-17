from copy import deepcopy
from typing import Any

import pytest

from dbmgr.identity import artifact_id
from dbmgr.lockfile import LockfileValidationError, validate_lockfile


def source_specification() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": "source",
        "name": "example-source",
        "release": "1.8.0",
        "files": [
            {
                "path": "data/sequences.fasta.gz",
                "sha256": "a" * 64,
                "checksum_origin": "upstream",
            }
        ],
        "outputs": {
            "tool_path": {"path": "data", "type": "directory"},
            "required": [
                {"path": "data/sequences.fasta.gz", "type": "file"},
            ],
        },
    }


def index_specification(input_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "kind": "index",
        "name": "example-index",
        "release": "1.8.0",
        "inputs": [{"name": "source", "artifact_id": input_id}],
        "builder": {
            "name": "tool-x",
            "version": "2.4",
            "parameters": {"mode": "sensitive"},
        },
        "outputs": {
            "tool_path": {"path": "data/index", "type": "prefix"},
            "required": [{"path": "data/index.data", "type": "file"}],
        },
    }


def lockfile_with_source() -> dict[str, Any]:
    source = source_specification()
    source_id = artifact_id(source)
    return {
        "schema_version": 1,
        "artifacts": {
            source_id: {
                "specification": source,
                "acquisition": {
                    "files": [
                        {
                            "path": "data/sequences.fasta.gz",
                            "urls": ["https://example.org/sequences.fasta.gz"],
                        }
                    ]
                },
            }
        },
        "requirements": {
            "example-source": {"acceptable": [source_id]},
        },
    }


def test_validates_source_and_strict_acquisition_metadata() -> None:
    validate_lockfile(lockfile_with_source())


def test_acquisition_metadata_does_not_affect_artifact_id() -> None:
    lockfile = lockfile_with_source()
    source_id = next(iter(lockfile["artifacts"]))
    original_id = artifact_id(lockfile["artifacts"][source_id]["specification"])

    lockfile["artifacts"][source_id]["acquisition"]["files"][0]["urls"] = [
        "https://mirror.example.org/alternate-location"
    ]

    validate_lockfile(lockfile)
    assert artifact_id(lockfile["artifacts"][source_id]["specification"]) == original_id


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ].update({"extra": "unexpected"}),
            "unknown field",
        ),
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ]["files"][0].update({"unknown": True}),
            "unknown field",
        ),
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ]["files"][0].update({"path": "../outside"}),
            "must not contain '.' or '..'",
        ),
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ]["files"][0].update({"path": "other/file"}),
            "must match a path declared",
        ),
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ]["files"][0].update({"urls": []}),
            "nonempty list",
        ),
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ]["files"][0].update({"urls": ["https://user:password@example.org/file"]}),
            "embedded credentials",
        ),
        (
            lambda lock: lock["artifacts"][next(iter(lock["artifacts"]))][
                "acquisition"
            ]["files"][0].update({"urls": ["file:///tmp/data"]}),
            r"absolute HTTP\(S\) URL",
        ),
    ],
)
def test_rejects_invalid_acquisition_metadata(mutate, message: str) -> None:
    lockfile = lockfile_with_source()
    mutate(lockfile)

    with pytest.raises(LockfileValidationError, match=message):
        validate_lockfile(lockfile)


def test_rejects_acquisition_on_index_artifact() -> None:
    source = source_specification()
    source_id = artifact_id(source)
    index = index_specification(source_id)
    index_id = artifact_id(index)
    lockfile = {
        "schema_version": 1,
        "artifacts": {
            source_id: {"specification": source},
            index_id: {
                "specification": index,
                "acquisition": {"files": []},
            },
        },
        "requirements": {"index": {"acceptable": [index_id]}},
    }

    with pytest.raises(LockfileValidationError, match="only valid for source"):
        validate_lockfile(lockfile)


def test_validates_index_inputs_and_requirements() -> None:
    source = source_specification()
    source_id = artifact_id(source)
    index = index_specification(source_id)
    index_id = artifact_id(index)
    lockfile = {
        "schema_version": 1,
        "artifacts": {
            source_id: {"specification": source},
            index_id: {"specification": index},
        },
        "requirements": {
            "example-index": {"acceptable": [index_id, source_id]},
        },
    }

    validate_lockfile(lockfile)


def test_rejects_artifact_id_mismatch() -> None:
    source = source_specification()
    source_id = "sha256:" + "b" * 64
    lockfile = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": source}},
        "requirements": {"source": {"acceptable": [source_id]}},
    }

    with pytest.raises(LockfileValidationError, match="ID mismatch"):
        validate_lockfile(lockfile)


def test_rejects_missing_input_artifact() -> None:
    missing_id = "sha256:" + "b" * 64
    index = index_specification(missing_id)
    index_id = artifact_id(index)
    lockfile = {
        "schema_version": 1,
        "artifacts": {index_id: {"specification": index}},
        "requirements": {"index": {"acceptable": [index_id]}},
    }

    with pytest.raises(LockfileValidationError, match="missing from the lockfile"):
        validate_lockfile(lockfile)


def test_rejects_missing_acceptable_artifact() -> None:
    source = source_specification()
    source_id = artifact_id(source)
    absent_id = "sha256:" + "b" * 64
    lockfile = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": source}},
        "requirements": {"source": {"acceptable": [absent_id]}},
    }

    with pytest.raises(LockfileValidationError, match="missing from the lockfile"):
        validate_lockfile(lockfile)


def test_rejects_input_cycles(monkeypatch: pytest.MonkeyPatch) -> None:
    first_id = "sha256:" + "1" * 64
    second_id = "sha256:" + "2" * 64

    first = index_specification(second_id)
    first["name"] = "first-index"
    second = index_specification(first_id)
    second["name"] = "second-index"

    ids_by_name = {
        "first-index": first_id,
        "second-index": second_id,
    }
    monkeypatch.setattr(
        "dbmgr.lockfile.artifact_id",
        lambda specification: ids_by_name[specification["name"]],
    )

    lockfile = {
        "schema_version": 1,
        "artifacts": {
            first_id: {"specification": first},
            second_id: {"specification": second},
        },
        "requirements": {"first": {"acceptable": [first_id]}},
    }

    with pytest.raises(LockfileValidationError, match="input cycle detected"):
        validate_lockfile(lockfile)


def test_rejects_duplicate_acceptable_ids() -> None:
    source = source_specification()
    source_id = artifact_id(source)
    lockfile = {
        "schema_version": 1,
        "artifacts": {source_id: {"specification": source}},
        "requirements": {"source": {"acceptable": [source_id, source_id]}},
    }

    with pytest.raises(LockfileValidationError, match="duplicates"):
        validate_lockfile(lockfile)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda lock: lock.update({1: "non-string key"}),
        lambda lock: lock["requirements"].update({"\ud800": {"acceptable": []}}),
        lambda lock: lock.update({"extra": 1.5}),
        lambda lock: lock.update({"cycle": lock}),
    ],
    ids=[
        "non-string-mapping-key",
        "invalid-unicode-outside-specification",
        "float-outside-specification",
        "cyclic-container",
    ],
)
def test_rejects_malformed_canonical_lockfile_values(mutate) -> None:
    lockfile = lockfile_with_source()
    mutate(lockfile)

    with pytest.raises(LockfileValidationError):
        validate_lockfile(lockfile)


def test_does_not_modify_lockfile() -> None:
    lockfile = lockfile_with_source()
    original = deepcopy(lockfile)

    validate_lockfile(lockfile)

    assert lockfile == original
