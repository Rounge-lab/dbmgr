"""Canonical artifact specification serialization and identity utilities.

These utilities validate only the canonical JSON value domain. They do not
validate schema fields, paths, or ``schema_version``. JSON and YAML loaders
must reject duplicate input keys before constructing a dictionary.
"""

import hashlib
import json


def _validate_utf8(value: str) -> None:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("Strings must be valid UTF-8") from error


def _normalize_mapping(
    value: dict[object, object],
    active_containers: set[int],
) -> dict[str, object]:
    container_id = id(value)
    if container_id in active_containers:
        raise ValueError("Cyclic containers are not supported")

    active_containers.add(container_id)
    try:
        normalized: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Dictionary keys must be strings")
            _validate_utf8(key)
            normalized[key] = _normalize_value(item, active_containers)
        return normalized
    finally:
        active_containers.remove(container_id)


def _normalize_list(value: list[object], active_containers: set[int]) -> list[object]:
    container_id = id(value)
    if container_id in active_containers:
        raise ValueError("Cyclic containers are not supported")

    active_containers.add(container_id)
    try:
        return [_normalize_value(item, active_containers) for item in value]
    finally:
        active_containers.remove(container_id)


def _normalize_value(value: object, active_containers: set[int]) -> object:
    if value is None or type(value) in (str, int, bool):
        if isinstance(value, str):
            _validate_utf8(value)
        return value

    if isinstance(value, dict):
        return _normalize_mapping(value, active_containers)

    if isinstance(value, list):
        return _normalize_list(value, active_containers)

    raise TypeError(f"Unsupported specification value type: {type(value).__name__}")


def canonical_specification_bytes(specification: object) -> bytes:
    """Validate and serialize a specification using canonical JSON bytes.

    The top-level value must be a dictionary. Supported values are dictionaries
    with string keys, lists, strings, integers, booleans, and ``None``.
    Floating-point values and other types are rejected. Cycles are rejected,
    while shared non-cyclic containers are allowed.

    This validates only the canonical JSON value domain; it does not validate
    schema fields, paths, or ``schema_version``. Duplicate input keys must be
    rejected by JSON or YAML loaders before a dictionary is constructed.
    """

    if not isinstance(specification, dict):
        raise TypeError("The top-level specification must be a dictionary")

    normalized_specification = _normalize_value(specification, set())
    serialized = json.dumps(
        normalized_specification,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    try:
        return serialized.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("Strings must be valid UTF-8") from error


def artifact_id(specification: object) -> str:
    """Return the SHA-256 identity of a canonical artifact specification."""

    digest = hashlib.sha256(canonical_specification_bytes(specification)).hexdigest()
    return f"sha256:{digest}"
