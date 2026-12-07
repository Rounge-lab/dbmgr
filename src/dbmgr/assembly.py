"""Assemble selected outputs into a caller-owned publication workspace.

Callers own workspace creation and cleanup. Failures retain the workspace.
Workflows must not modify source outputs during assembly; this operation is
not a race-free snapshot.
"""

import os
import shutil
import stat
from pathlib import Path

from dbmgr.filesystem import (
    _create_directory_path,
    _require_directory_path,
    _validated_absolute_path,
)
from dbmgr.outputs import (
    OutputSelector,
    validate_output_inventory,
    validate_output_selectors,
)
from dbmgr.storage import StorageValidationError
from dbmgr.verification import (
    DirectoryInventoryResult,
    VerificationError,
    inventory_directory,
)

_COPY_BUFFER_SIZE = 1024 * 1024


def _checked_directory(path: str | Path, label: str) -> Path:
    absolute = _validated_absolute_path(
        path, label=label, error_type=StorageValidationError
    )
    _require_directory_path(absolute, error_type=VerificationError)
    return absolute


def _copy_regular_file(source: Path, destination: Path, relative: str) -> None:
    if not stat.S_ISREG(source.lstat().st_mode):
        raise VerificationError(f"{relative}: source is not a regular file")

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(source, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise VerificationError(f"{relative}: source is not a regular file")

        stream = os.fdopen(descriptor, "rb")
        descriptor = -1
        with stream, destination.open("xb") as target:
            shutil.copyfileobj(stream, target, length=_COPY_BUFFER_SIZE)
    finally:
        if descriptor != -1:
            os.close(descriptor)


def _selected_path(outputs: Path, selector: OutputSelector) -> Path:
    current = outputs
    components = selector.path.split("/")
    for index, component in enumerate(components):
        current = current / component
        mode = current.lstat().st_mode
        if index < len(components) - 1:
            if not stat.S_ISDIR(mode):
                raise VerificationError(
                    f"{selector.path}: parent is not a real directory"
                )
        elif selector.type == "file":
            if not stat.S_ISREG(mode):
                raise VerificationError(f"{selector.path}: expected a regular file")
        elif not stat.S_ISDIR(mode):
            raise VerificationError(f"{selector.path}: expected a real directory")
    return current


def validate_selected_outputs(
    outputs: str | Path,
    selectors: tuple[OutputSelector, ...],
) -> None:
    """Inspect selected outputs and reject unsafe directory descendants."""

    validated_selectors = validate_output_selectors(
        [{"path": selector.path, "type": selector.type} for selector in selectors],
        error_type=StorageValidationError,
    )
    outputs_path = _checked_directory(outputs, "outputs")
    for selector in validated_selectors:
        selected = _selected_path(outputs_path, selector)
        if selector.type == "directory":
            inventory_directory(selected)


def _copy_selector(outputs: Path, workspace: Path, selector: OutputSelector) -> None:
    source = _selected_path(outputs, selector)
    destination = workspace.joinpath(*selector.path.split("/"))
    if selector.type == "file":
        _create_directory_path(destination.parent, error_type=VerificationError)
        _copy_regular_file(source, destination, selector.path)
        return

    inventory = inventory_directory(source)
    _create_directory_path(destination, error_type=VerificationError)
    for relative in inventory.directories:
        directory = destination.joinpath(*relative.split("/"))
        _create_directory_path(directory, error_type=VerificationError)

    for entry in inventory.inventory:
        source_file = source.joinpath(*entry.path.split("/"))
        destination_file = destination.joinpath(*entry.path.split("/"))
        _copy_regular_file(
            source_file, destination_file, f"{selector.path}/{entry.path}"
        )


def assemble_selected_outputs(
    outputs: str | Path,
    workspace: str | Path,
    selectors: tuple[OutputSelector, ...],
) -> DirectoryInventoryResult:
    """Copy selected outputs and inventory the completed private workspace.

    Both roots must already exist, and the workspace must be empty. Callers
    own workspace creation and cleanup; failures retain any partial copies.
    Source outputs must not be modified during assembly. This operation is not
    a race-free snapshot.
    """

    validated_selectors = validate_output_selectors(
        [{"path": selector.path, "type": selector.type} for selector in selectors],
        error_type=StorageValidationError,
    )
    validate_selected_outputs(outputs, validated_selectors)
    outputs_path = _checked_directory(outputs, "outputs")
    workspace_path = _checked_directory(workspace, "workspace")
    if outputs_path.is_relative_to(workspace_path) or workspace_path.is_relative_to(
        outputs_path
    ):
        raise StorageValidationError("outputs and workspace must not overlap")
    if next(workspace_path.iterdir(), None) is not None:
        raise StorageValidationError("workspace must be empty")

    for selector in validated_selectors:
        _copy_selector(outputs_path, workspace_path, selector)

    result = inventory_directory(workspace_path)
    validate_output_inventory(
        validated_selectors,
        result.directories,
        result.inventory,
        error_type=VerificationError,
    )
    return result
