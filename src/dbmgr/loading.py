"""Load and validate artifact definitions, lockfiles, and site catalogs from YAML or JSON.

YAML scalar interpretation follows PyYAML's safe loader. Quote version-like
strings such as ``"1.8.0"`` to ensure they are interpreted as strings.
"""

import json
from collections.abc import Hashable
from pathlib import Path
from typing import Any, cast

import yaml
from yaml.constructor import ConstructorError
from yaml.nodes import MappingNode

from dbmgr.catalog import CatalogValidationError, validate_catalog
from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.lockfile import LockfileValidationError, validate_lockfile


class LockfileLoadError(ValueError):
    """Raised when a lockfile cannot be parsed or fails schema validation."""


class DefinitionLoadError(ValueError):
    """Raised when a definition cannot be parsed or fails schema validation."""


class CatalogLoadError(ValueError):
    """Raised when a site catalog cannot be parsed or fails schema validation."""


class _DuplicateJSONKeyError(ValueError):
    """Raised by the JSON object-pairs hook when a mapping key repeats."""


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate, non-string, and merge keys."""

    def construct_mapping(
        self,
        node: MappingNode,
        deep: bool = False,
    ) -> dict[Hashable, Any]:
        if not isinstance(node, MappingNode):
            raise ConstructorError(
                None,
                None,
                "expected a mapping node",
                node.start_mark,
            )

        mapping: dict[Hashable, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise ConstructorError(
                    None,
                    None,
                    "YAML merge keys are not supported",
                    key_node.start_mark,
                )

            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise ConstructorError(
                    None,
                    None,
                    "mapping keys must be strings",
                    key_node.start_mark,
                )
            if key in mapping:
                raise ConstructorError(
                    None,
                    None,
                    f"duplicate mapping key {key!r}",
                    key_node.start_mark,
                )

            mapping[key] = self.construct_object(value_node, deep=deep)

        return mapping


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateJSONKeyError(f"duplicate mapping key {key!r}")
        result[key] = value
    return result


def _parser_location(error: Exception) -> str:
    """Return a one-based parser location where the parser provides one."""

    if isinstance(error, json.JSONDecodeError):
        return f"line {error.lineno}, column {error.colno}"

    problem_mark = getattr(error, "problem_mark", None)
    if problem_mark is not None:
        return f"line {problem_mark.line + 1}, column {problem_mark.column + 1}"

    return ""


def _parse_document(path: str | Path, error_type: type[ValueError]) -> object:
    """Read and parse a YAML or JSON document using the shared safe rules."""

    filename = Path(path)
    extension = filename.suffix.lower()
    if extension not in {".yaml", ".yml", ".json"}:
        raise error_type(
            f"{filename}: unsupported document extension {filename.suffix!r}; "
            "expected .yaml, .yml, or .json"
        )

    try:
        text = filename.read_bytes().decode("utf-8")
    except UnicodeDecodeError as error:
        raise error_type(f"{filename}: input is not valid UTF-8") from error

    try:
        if extension == ".json":
            return json.loads(
                text,
                object_pairs_hook=_reject_duplicate_json_keys,
            )

        loader = _UniqueKeySafeLoader(text)
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except (json.JSONDecodeError, _DuplicateJSONKeyError, yaml.YAMLError) as error:
        location = _parser_location(error)
        location_suffix = f" ({location})" if location else ""
        raise error_type(f"{filename}{location_suffix}: {error}") from error


def load_lockfile(path: str | Path) -> dict[str, object]:
    """Read, parse, and validate a YAML or JSON lockfile.

    File extensions are selected case-insensitively: ``.yaml`` and ``.yml``
    use PyYAML's safe loader, while ``.json`` uses the standard JSON parser.
    Acquisition metadata is validated as part of the lockfile but remains
    separate from artifact identity.

    Filesystem ``OSError`` exceptions are allowed to propagate.
    """

    filename = Path(path)
    parsed = _parse_document(filename, LockfileLoadError)

    try:
        validate_lockfile(parsed)
    except LockfileValidationError as error:
        raise LockfileLoadError(f"{filename}: {error}") from error

    return cast(dict[str, object], parsed)


def load_definition(path: str | Path) -> dict[str, object]:
    """Load an artifact declaration containing name, version, and downloads.

    YAML versions must be quoted to preserve their string type. Filesystem
    ``OSError`` exceptions are allowed to propagate.
    """

    filename = Path(path)
    parsed = _parse_document(filename, DefinitionLoadError)

    try:
        validate_definition(parsed)
    except DefinitionValidationError as error:
        raise DefinitionLoadError(f"{filename}: {error}") from error

    return cast(dict[str, object], parsed)


def load_catalog(path: str | Path) -> dict[str, object]:
    """Read, parse, and validate a YAML or JSON site catalog.

    Filesystem ``OSError`` exceptions are allowed to propagate.
    """

    filename = Path(path)
    parsed = _parse_document(filename, CatalogLoadError)

    try:
        validate_catalog(parsed)
    except CatalogValidationError as error:
        raise CatalogLoadError(f"{filename}: {error}") from error

    return cast(dict[str, object], parsed)
