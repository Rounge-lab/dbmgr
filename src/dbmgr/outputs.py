"""Validate output selectors and inventory structure without filesystem access."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from dbmgr.validation import validate_relative_path

if TYPE_CHECKING:
    from dbmgr.verification import FileInventoryEntry

_RESERVED_ROOT_NAMES = frozenset({"manifest.json", "stage.json", "receipt.json"})


@dataclass(frozen=True)
class OutputSelector:
    path: str
    type: str


def _validate_output_path(
    value: object, field_path: str, error_type: type[ValueError]
) -> str:
    path = validate_relative_path(value, field_path, error_type)
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as error:
        raise error_type(
            f"{field_path}: path must be representable as UTF-8"
        ) from error

    if path.split("/", 1)[0] in _RESERVED_ROOT_NAMES:
        raise error_type(f"{field_path}: uses a reserved root metadata name")
    return path


def validate_output_selectors(
    value: object,
    *,
    field_path: str = "$.outputs",
    error_type: type[ValueError] = ValueError,
) -> tuple[OutputSelector, ...]:
    """Validate and sort selectors without modifying the supplied list."""

    if not isinstance(value, list) or not value:
        raise error_type(f"{field_path}: must be a nonempty list")

    selectors: list[OutputSelector] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        entry_path = f"{field_path}[{index}]"
        if not isinstance(item, dict):
            raise error_type(f"{entry_path}: must be an object")
        if any(not isinstance(key, str) for key in item):
            raise error_type(f"{entry_path}: keys must be strings")

        entry = cast(dict[str, object], item)
        required = {"path", "type"}
        for field in sorted(set(entry) - required):
            raise error_type(f"{entry_path}.{field}: unknown field")
        for field in sorted(required - set(entry)):
            raise error_type(f"{entry_path}.{field}: missing required field")

        path = _validate_output_path(entry["path"], f"{entry_path}.path", error_type)
        selector_type = entry["type"]
        if not isinstance(selector_type, str) or selector_type not in (
            "file",
            "directory",
        ):
            raise error_type(f'{entry_path}.type: must be "file" or "directory"')
        if path in seen:
            raise error_type(
                f"{entry_path}.path: duplicates a previous output selector"
            )

        seen.add(path)
        selectors.append(OutputSelector(path, selector_type))

    for index, selector in enumerate(selectors):
        components = selector.path.split("/")
        for end in range(1, len(components)):
            if "/".join(components[:end]) in seen:
                raise error_type(
                    f"{field_path}[{index}].path: overlaps an ancestor output selector"
                )

    return tuple(sorted(selectors, key=lambda selector: selector.path))


def validate_output_inventory(  # noqa: C901
    selectors: tuple[OutputSelector, ...],
    directories: tuple[str, ...],
    inventory: tuple[FileInventoryEntry, ...],
    *,
    error_type: type[ValueError] = ValueError,
) -> None:
    """Validate selector and inventory structure, not file sizes or checksums."""

    validated = validate_output_selectors(
        [{"path": selector.path, "type": selector.type} for selector in selectors],
        error_type=error_type,
    )
    if validated != selectors:
        raise error_type("$.outputs: selectors must be sorted by path")

    directory_paths: list[str] = []
    previous: str | None = None
    for index, value in enumerate(directories):
        field_path = f"$.directories[{index}]"
        path = _validate_output_path(value, field_path, error_type)
        if previous is not None and path <= previous:
            raise error_type(f"{field_path}: paths must be strictly increasing")
        directory_paths.append(path)
        previous = path

    file_paths: list[str] = []
    previous = None
    for index, entry in enumerate(inventory):
        field_path = f"$.inventory[{index}].path"
        path = _validate_output_path(entry.path, field_path, error_type)
        if previous is not None and path <= previous:
            raise error_type(f"{field_path}: paths must be strictly increasing")
        file_paths.append(path)
        previous = path

    directory_set = set(directory_paths)
    file_set = set(file_paths)
    for path in sorted(directory_set & file_set):
        raise error_type(f"{path}: appears as both a file and directory")

    for path in directory_paths + file_paths:
        components = path.split("/")
        for end in range(1, len(components)):
            prefix = "/".join(components[:end])
            if prefix in file_set:
                raise error_type(f"{path}: has a regular-file ancestor")
            if prefix not in directory_set:
                raise error_type(f"{path}: ancestor directory {prefix} is missing")

    selected_files: set[str] = set()
    selected_directories: set[str] = set()
    for selector in selectors:
        if selector.type == "file":
            expected, other = file_set, directory_set
            selected_files.add(selector.path)
        else:
            expected, other = directory_set, file_set
            selected_directories.add(selector.path)

        if selector.path in other:
            raise error_type(
                f"{selector.path}: output selector type does not match inventory"
            )
        if selector.path not in expected:
            raise error_type(
                f"{selector.path}: selected output is missing from inventory"
            )

    for path in file_paths:
        if path not in selected_files and not any(
            path.startswith(directory + "/") for directory in selected_directories
        ):
            raise error_type(f"{path}: file is outside selected outputs")

    for path in directory_paths:
        if (
            path not in selected_directories
            and not any(
                path.startswith(directory + "/") for directory in selected_directories
            )
            and not any(selector.path.startswith(path + "/") for selector in selectors)
        ):
            raise error_type(f"{path}: directory is outside selected outputs")
