import hashlib

import pytest

from dbmgr.identity import artifact_id, canonical_specification_bytes


def test_canonical_bytes_and_id_for_nested_object() -> None:
    specification = {
        "z": {"text": "café"},
        "a": [True, None, 3],
    }
    expected_bytes = b'{"a":[true,null,3],"z":{"text":"caf\xc3\xa9"}}'

    assert canonical_specification_bytes(specification) == expected_bytes
    assert artifact_id(specification) == (
        "sha256:" + hashlib.sha256(expected_bytes).hexdigest()
    )


def test_mapping_order_does_not_change_id() -> None:
    first = {"outer": {"a": 1, "b": 2}, "value": "same"}
    second = {"value": "same", "outer": {"b": 2, "a": 1}}

    assert artifact_id(first) == artifact_id(second)


def test_array_order_and_value_changes_change_id() -> None:
    original = {"items": [1, 2, 3], "value": "first"}

    assert artifact_id(original) != artifact_id({"items": [3, 2, 1], "value": "first"})
    assert artifact_id(original) != artifact_id({"items": [1, 2, 3], "value": "other"})


def test_accepts_integers_booleans_and_null() -> None:
    assert (
        canonical_specification_bytes(
            {"integer": 42, "true": True, "false": False, "null": None}
        )
        == b'{"false":false,"integer":42,"null":null,"true":true}'
    )


@pytest.mark.parametrize(
    "specification",
    [
        {"value": 1.5},
        {"nested": [None, {"value": float("inf")}]},
    ],
)
def test_rejects_floats_at_any_depth(specification: object) -> None:
    with pytest.raises(TypeError):
        canonical_specification_bytes(specification)


@pytest.mark.parametrize(
    "specification",
    [
        {"value": (1, 2)},
        {"value": b"bytes"},
        {"value": object()},
    ],
)
def test_rejects_unsupported_values(specification: object) -> None:
    with pytest.raises(TypeError):
        canonical_specification_bytes(specification)


def test_rejects_non_string_dictionary_keys() -> None:
    with pytest.raises(TypeError):
        canonical_specification_bytes({1: "value"})


def test_rejects_non_object_root() -> None:
    with pytest.raises(TypeError):
        canonical_specification_bytes(["not", "an", "object"])


def test_rejects_cyclic_dictionary() -> None:
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic

    with pytest.raises(ValueError, match="Cyclic"):
        canonical_specification_bytes(cyclic)


def test_rejects_cyclic_list() -> None:
    cyclic: list[object] = []
    cyclic.append(cyclic)

    with pytest.raises(ValueError, match="Cyclic"):
        canonical_specification_bytes({"cycle": cyclic})


def test_rejects_invalid_unicode() -> None:
    with pytest.raises(ValueError, match="UTF-8"):
        canonical_specification_bytes({"value": "\ud800"})


def test_accepts_shared_non_cyclic_container() -> None:
    shared = {"value": [1, 2]}
    specification = {"first": shared, "second": shared}

    assert canonical_specification_bytes(specification) == (
        b'{"first":{"value":[1,2]},"second":{"value":[1,2]}}'
    )
