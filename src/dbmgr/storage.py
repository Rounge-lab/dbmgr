"""Managed artifact paths and creation of declaration-based staging workspaces.

Staging is created beneath the installation root's ``.staging`` directory to
establish the intended layout. Publication checks that staging and the final
destination reside on the same filesystem.
"""

import json
import re
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dbmgr.definition import validate_definition
from dbmgr.filesystem import _create_directory_path, _validated_absolute_path
from dbmgr.validation import validate_name_or_version


class StorageValidationError(ValueError):
    """Raised for invalid storage requests or staging metadata."""


@dataclass(frozen=True)
class StageResult:
    name: str
    version: str
    path: Path


_ARTIFACT_ID_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")


def _artifact_hex(artifact_id: str) -> str:
    if not isinstance(artifact_id, str) or not _ARTIFACT_ID_PATTERN.fullmatch(
        artifact_id
    ):
        raise StorageValidationError(
            "artifact ID must be sha256: followed by 64 lowercase hexadecimal "
            "characters"
        )
    return artifact_id.removeprefix("sha256:")


def artifact_directory(root: str | Path, name: object, version: object) -> Path:
    """Return the absolute managed path without accessing the filesystem."""

    validated_name = validate_name_or_version(name, "name", StorageValidationError)
    validated_version = validate_name_or_version(
        version, "version", StorageValidationError
    )
    root_path = _validated_absolute_path(
        root,
        label="root",
        error_type=StorageValidationError,
    )
    return root_path / validated_name / validated_version


def create_stage(definition: object, root: str | Path) -> StageResult:
    """Create a unique staging workspace for a validated declaration.

    The workspace is retained if metadata writing or directory creation fails.
    No publication or same-filesystem guarantee is provided by this operation.
    """

    validate_definition(definition)
    declaration = deepcopy(cast(dict[str, object], definition))
    name = cast(str, declaration["name"])
    version = cast(str, declaration["version"])

    install_root = _validated_absolute_path(
        root,
        label="root",
        error_type=StorageValidationError,
    )
    staging_root = install_root / ".staging"
    _create_directory_path(staging_root, error_type=StorageValidationError)

    stage_path = Path(
        tempfile.mkdtemp(prefix=f"stage-{name}-{version}-", dir=staging_root)
    )
    metadata: dict[str, object] = {
        "schema_version": 2,
        "declaration": declaration,
        "install_root": str(install_root),
    }

    try:
        with (stage_path / "stage.json").open("x", encoding="utf-8") as metadata_file:
            json.dump(
                metadata,
                metadata_file,
                sort_keys=True,
                ensure_ascii=False,
                allow_nan=False,
            )
            metadata_file.write("\n")

        for directory in ("inputs", "outputs", "scratch"):
            _create_directory_path(
                stage_path / directory,
                error_type=StorageValidationError,
            )
    except OSError as error:
        error.add_note(f"retained stage: {stage_path}")
        raise

    return StageResult(name=name, version=version, path=stage_path)
