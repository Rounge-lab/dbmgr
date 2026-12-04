"""Managed artifact paths and creation of staging workspaces.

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

from dbmgr.filesystem import _create_directory_path
from dbmgr.lockfile import validate_lockfile


class StorageValidationError(ValueError):
    """Raised for invalid storage requests or staging metadata."""


@dataclass(frozen=True)
class StageResult:
    artifact_id: str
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


def artifact_directory(root: str | Path, artifact_id: str) -> Path:
    """Return the deterministic managed path without accessing the filesystem."""

    digest = _artifact_hex(artifact_id)
    return Path(root) / "artifacts" / "sha256" / digest[:2] / digest


def create_stage(
    lockfile: object,
    artifact_id: str,
    root: str | Path,
) -> StageResult:
    """Create a unique staging workspace for a locked artifact.

    The workspace is retained if metadata writing fails. No publication or
    same-filesystem guarantee is provided by this operation.
    """

    validate_lockfile(lockfile)
    digest = _artifact_hex(artifact_id)

    validated_lockfile = cast(dict[str, object], lockfile)
    artifacts = cast(dict[str, object], validated_lockfile["artifacts"])
    if artifact_id not in artifacts:
        raise StorageValidationError(
            f"artifact {artifact_id} is missing from the lockfile"
        )

    root_text = str(root)
    if not root_text or "\0" in root_text:
        raise StorageValidationError("root must not be empty or contain NUL")

    entry = cast(dict[str, object], artifacts[artifact_id])
    install_root = Path(root).absolute()
    staging_root = install_root / ".staging"
    _create_directory_path(staging_root, error_type=StorageValidationError)

    stage_path = Path(tempfile.mkdtemp(prefix=f"sha256-{digest}-", dir=staging_root))
    metadata: dict[str, object] = {
        "schema_version": 1,
        "artifact_id": artifact_id,
        "specification": deepcopy(entry["specification"]),
        "install_root": str(install_root),
    }
    if "acquisition" in entry:
        metadata["acquisition"] = deepcopy(entry["acquisition"])

    with (stage_path / "stage.json").open("x", encoding="utf-8") as metadata_file:
        json.dump(
            metadata,
            metadata_file,
            sort_keys=True,
            ensure_ascii=False,
            allow_nan=False,
        )
        metadata_file.write("\n")

    return StageResult(artifact_id=artifact_id, path=stage_path)
