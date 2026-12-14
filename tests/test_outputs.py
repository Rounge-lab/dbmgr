from copy import deepcopy

import pytest

from dbmgr.outputs import (
    OutputSelector,
    validate_output_inventory,
    validate_output_selectors,
)
from dbmgr.verification import FileInventoryEntry


class OutputValidationError(ValueError):
    pass


def file_entry(path: str) -> FileInventoryEntry:
    return FileInventoryEntry(path, 1, "a" * 64)


def valid_inventory() -> tuple[
    tuple[OutputSelector, ...], tuple[str, ...], tuple[FileInventoryEntry, ...]
]:
    return (
        (
            OutputSelector("data/result.txt", "file"),
            OutputSelector("index", "directory"),
        ),
        ("data", "index", "index/empty"),
        (file_entry("data/result.txt"), file_entry("index/table.bin")),
    )


def test_selectors_are_sorted_and_input_is_unchanged() -> None:
    value = [
        {"path": "index", "type": "directory"},
        {"path": "data/result.txt", "type": "file"},
    ]
    original = deepcopy(value)

    result = validate_output_selectors(value)

    assert result == (
        OutputSelector("data/result.txt", "file"),
        OutputSelector("index", "directory"),
    )
    assert value == original


@pytest.mark.parametrize("value", [[], None, {}, "file", 1])
def test_selectors_require_nonempty_list(value: object) -> None:
    with pytest.raises(ValueError, match=r"\$\.outputs: must be a nonempty list"):
        validate_output_selectors(value)


@pytest.mark.parametrize("entry", [None, "file", [], 1])
def test_selector_requires_object(entry: object) -> None:
    with pytest.raises(ValueError, match=r"\$\.outputs\[0\]: must be an object"):
        validate_output_selectors([entry])


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"path": "a", "type": "file", "extra": 1}, r"\.extra: unknown field"),
        ({"type": "file"}, r"\.path: missing required field"),
        ({"path": "a"}, r"\.type: missing required field"),
        ({1: "value", "path": "a", "type": "file"}, "keys must be strings"),
    ],
)
def test_selector_fields(entry: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        validate_output_selectors([entry])


def test_selector_unknown_and_missing_fields_are_reported_in_sorted_order() -> None:
    with pytest.raises(ValueError, match=r"\.alpha: unknown field"):
        validate_output_selectors([{"zeta": 1, "alpha": 2}])
    with pytest.raises(ValueError, match=r"\.path: missing required field"):
        validate_output_selectors([{}])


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
        "data/\ud800",
    ],
)
def test_selector_rejects_invalid_paths(path: str) -> None:
    with pytest.raises(ValueError, match=r"\$\.outputs\[0\]\.path"):
        validate_output_selectors([{"path": path, "type": "file"}])


@pytest.mark.parametrize("selector_type", ["prefix", "", 1, [], None])
def test_selector_rejects_invalid_types(selector_type: object) -> None:
    with pytest.raises(ValueError, match='must be "file" or "directory"'):
        validate_output_selectors([{"path": "data", "type": selector_type}])


@pytest.mark.parametrize("second_type", ["file", "directory"])
def test_selector_rejects_duplicate_paths(second_type: str) -> None:
    value = [
        {"path": "data", "type": "file"},
        {"path": "data", "type": second_type},
    ]
    with pytest.raises(ValueError, match=r"\[1\]\.path: duplicates"):
        validate_output_selectors(value)


@pytest.mark.parametrize("ancestor_type", ["file", "directory"])
@pytest.mark.parametrize("ancestor_first", [True, False])
def test_selector_rejects_overlaps_in_either_order(
    ancestor_type: str, ancestor_first: bool
) -> None:
    ancestor = {"path": "data", "type": ancestor_type}
    descendant = {"path": "data/file", "type": "file"}
    value = [ancestor, descendant] if ancestor_first else [descendant, ancestor]
    descendant_index = 1 if ancestor_first else 0

    with pytest.raises(
        ValueError, match=rf"\[{descendant_index}\]\.path: overlaps an ancestor"
    ):
        validate_output_selectors(value)


def test_selector_neighboring_names_do_not_overlap() -> None:
    result = validate_output_selectors(
        [
            {"path": "database/file", "type": "file"},
            {"path": "data", "type": "directory"},
        ]
    )
    assert result == (
        OutputSelector("data", "directory"),
        OutputSelector("database/file", "file"),
    )


@pytest.mark.parametrize("name", ["manifest.json", "stage.json", "receipt.json"])
@pytest.mark.parametrize("suffix", ["", "/child"])
def test_selector_rejects_reserved_root_names(name: str, suffix: str) -> None:
    with pytest.raises(ValueError, match="uses a reserved root metadata name"):
        validate_output_selectors([{"path": name + suffix, "type": "file"}])


@pytest.mark.parametrize("name", ["manifest.json", "stage.json", "receipt.json"])
def test_selector_accepts_nested_metadata_names(name: str) -> None:
    assert validate_output_selectors([{"path": f"data/{name}", "type": "file"}]) == (
        OutputSelector(f"data/{name}", "file"),
    )


def test_selector_custom_field_path_and_exception_class() -> None:
    with pytest.raises(OutputValidationError, match=r"custom\[0\]\.path") as error:
        validate_output_selectors(
            [{"path": "../bad", "type": "file"}],
            field_path="custom",
            error_type=OutputValidationError,
        )
    assert type(error.value) is OutputValidationError


def test_valid_output_inventory() -> None:
    selectors, directories, inventory = valid_inventory()
    validate_output_inventory(selectors, directories, inventory)


def test_selected_empty_directory() -> None:
    validate_output_inventory(
        (OutputSelector("empty", "directory"),),
        ("empty",),
        (),
    )


def test_nested_selected_empty_directory() -> None:
    validate_output_inventory(
        (OutputSelector("data/nested/empty", "directory"),),
        ("data", "data/nested", "data/nested/empty"),
        (),
    )


def test_inventory_requires_sorted_selectors() -> None:
    selectors, directories, inventory = valid_inventory()
    with pytest.raises(ValueError, match="selectors must be sorted by path"):
        validate_output_inventory(tuple(reversed(selectors)), directories, inventory)


@pytest.mark.parametrize(
    "directories",
    [
        ("data", "data", "index"),
        ("index", "data"),
    ],
)
def test_inventory_rejects_duplicate_or_unsorted_directories(
    directories: tuple[str, ...],
) -> None:
    selectors, _, inventory = valid_inventory()
    with pytest.raises(ValueError, match=r"\$\.directories\[1\]: paths must be"):
        validate_output_inventory(selectors, directories, inventory)


@pytest.mark.parametrize(
    "paths",
    [
        ("data/result.txt", "data/result.txt"),
        ("index/table.bin", "data/result.txt"),
    ],
)
def test_inventory_rejects_duplicate_or_unsorted_files(
    paths: tuple[str, ...],
) -> None:
    selectors, directories, _ = valid_inventory()
    inventory = tuple(file_entry(path) for path in paths)
    with pytest.raises(ValueError, match=r"\$\.inventory\[1\]\.path: paths must be"):
        validate_output_inventory(selectors, directories, inventory)


@pytest.mark.parametrize(
    "path",
    [
        "../escape",
        "data/../escape",
        "data//file",
        "data/\ud800",
        "manifest.json",
        "stage.json/child",
        "receipt.json",
    ],
)
@pytest.mark.parametrize("collection", ["directories", "inventory"])
def test_inventory_rejects_unsafe_and_reserved_paths(
    path: str, collection: str
) -> None:
    selectors = (OutputSelector("selected", "directory"),)
    directories = (path,) if collection == "directories" else ("selected",)
    inventory = (file_entry(path),) if collection == "inventory" else ()
    expected_field = (
        r"\$\.directories\[0\]"
        if collection == "directories"
        else r"\$\.inventory\[0\]\.path"
    )
    with pytest.raises(ValueError, match=expected_field):
        validate_output_inventory(selectors, directories, inventory)


def test_inventory_rejects_file_directory_collision() -> None:
    with pytest.raises(ValueError, match="appears as both a file and directory"):
        validate_output_inventory(
            (OutputSelector("data", "directory"),),
            ("data",),
            (file_entry("data"),),
        )


@pytest.mark.parametrize(
    ("directories", "inventory"),
    [
        (("data/nested",), ()),
        (("data",), (file_entry("data/nested/file"),)),
    ],
)
def test_inventory_requires_ancestor_directories(
    directories: tuple[str, ...], inventory: tuple[FileInventoryEntry, ...]
) -> None:
    with pytest.raises(ValueError, match="ancestor directory .* is missing"):
        validate_output_inventory(
            (OutputSelector("data", "directory"),),
            directories,
            inventory,
        )


@pytest.mark.parametrize("descendant_kind", ["file", "directory"])
def test_inventory_rejects_regular_file_ancestors(descendant_kind: str) -> None:
    directories = ("data/child",) if descendant_kind == "directory" else ()
    inventory = (
        (file_entry("data"),)
        if descendant_kind == "directory"
        else (file_entry("data"), file_entry("data/child"))
    )
    with pytest.raises(ValueError, match="has a regular-file ancestor"):
        validate_output_inventory(
            (OutputSelector("data", "file"),),
            directories,
            inventory,
        )


@pytest.mark.parametrize("selector_type", ["file", "directory"])
def test_inventory_rejects_missing_selected_output(selector_type: str) -> None:
    with pytest.raises(ValueError, match="selected output is missing from inventory"):
        validate_output_inventory(
            (OutputSelector("missing", selector_type),),
            (),
            (),
        )


@pytest.mark.parametrize("selector_type", ["file", "directory"])
def test_inventory_rejects_wrong_selected_type(selector_type: str) -> None:
    directories = ("output",) if selector_type == "file" else ()
    inventory = () if selector_type == "file" else (file_entry("output"),)
    with pytest.raises(
        ValueError, match="output selector type does not match inventory"
    ):
        validate_output_inventory(
            (OutputSelector("output", selector_type),),
            directories,
            inventory,
        )


def test_inventory_rejects_unselected_file() -> None:
    selectors, directories, inventory = valid_inventory()
    inventory = (file_entry("data/extra.txt"), *inventory)
    with pytest.raises(ValueError, match="data/extra.txt: file is outside"):
        validate_output_inventory(selectors, directories, inventory)


def test_inventory_rejects_unselected_empty_directory() -> None:
    selectors, directories, inventory = valid_inventory()
    directories = (*directories, "unselected")
    with pytest.raises(ValueError, match="unselected: directory is outside"):
        validate_output_inventory(selectors, directories, inventory)


def test_inventory_rejects_sibling_directory_under_ancestor() -> None:
    selectors, directories, inventory = valid_inventory()
    directories = ("data", "data/extra", *directories[1:])
    with pytest.raises(ValueError, match="data/extra: directory is outside"):
        validate_output_inventory(selectors, directories, inventory)


def test_inventory_coverage_is_component_aware() -> None:
    with pytest.raises(ValueError, match="index-other/file: file is outside"):
        validate_output_inventory(
            (OutputSelector("index", "directory"),),
            ("index", "index-other"),
            (file_entry("index-other/file"),),
        )


def test_inventory_accepts_nested_metadata_names() -> None:
    validate_output_inventory(
        (OutputSelector("data", "directory"),),
        ("data",),
        (
            file_entry("data/manifest.json"),
            file_entry("data/receipt.json"),
            file_entry("data/stage.json"),
        ),
    )


@pytest.mark.parametrize("failure", [False, True])
def test_inventory_does_not_modify_inputs(failure: bool) -> None:
    selectors, directories, inventory = valid_inventory()
    if failure:
        inventory = (file_entry("data/extra.txt"), *inventory)
    original = deepcopy((selectors, directories, inventory))

    if failure:
        with pytest.raises(ValueError):
            validate_output_inventory(selectors, directories, inventory)
    else:
        validate_output_inventory(selectors, directories, inventory)

    assert (selectors, directories, inventory) == original


def test_inventory_preserves_supplied_exception_class() -> None:
    with pytest.raises(OutputValidationError) as error:
        validate_output_inventory(
            (OutputSelector("missing", "file"),),
            (),
            (),
            error_type=OutputValidationError,
        )
    assert type(error.value) is OutputValidationError


def test_inventory_does_not_validate_size_or_checksum() -> None:
    validate_output_inventory(
        (OutputSelector("file", "file"),),
        (),
        (FileInventoryEntry("file", -1, "not a checksum"),),
    )
