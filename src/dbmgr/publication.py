"""Publish selected outputs under per-artifact advisory locks.

Staging contents must not change throughout publication; verification is not a
race-free snapshot. Advisory locks coordinate cooperating publishers only.
Administrators must prevent uncoordinated namespace changes: portable
``os.rename`` is not universally a no-replace operation.
"""

import errno
import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.assembly import assemble_selected_outputs, validate_selected_outputs
from dbmgr.filesystem import _create_directory_path
from dbmgr.locking import artifact_publication_lock
from dbmgr.managed_verification import (
    inspect_managed_location,
    verify_managed_artifact,
)
from dbmgr.manifest import create_manifest
from dbmgr.outputs import OutputSelector, validate_output_selectors
from dbmgr.storage import StorageValidationError, artifact_directory
from dbmgr.verification import (
    VerificationError,
    _validated_stage_path,
    load_stage_metadata,
)


class PublicationConflictError(ValueError):
    """Raised when an existing destination prevents immutable publication."""


@dataclass(frozen=True)
class PublicationResult:
    name: str
    version: str
    path: Path
    status: Literal["published", "already_exists"]


def _selectors(
    files: Sequence[str], directories: Sequence[str]
) -> tuple[OutputSelector, ...]:
    if isinstance(files, (str, bytes)) or isinstance(directories, (str, bytes)):
        raise StorageValidationError("file and directory selectors must be sequences")

    entries = [{"path": path, "type": "file"} for path in files]
    entries.extend({"path": path, "type": "directory"} for path in directories)
    return validate_output_selectors(entries, error_type=StorageValidationError)


def _write_manifest(path: Path, manifest: dict[str, object]) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(
            manifest,
            stream,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _compare_existing(
    root: Path,
    name: str,
    version: str,
    destination: Path,
    proposed: dict[str, object],
) -> None:
    try:
        existing = verify_managed_artifact(root, name, version)
    except FileNotFoundError as error:
        raise VerificationError(
            f"{destination}: published installation disappeared during verification"
        ) from error

    if existing.manifest != proposed:
        raise PublicationConflictError(
            f"{destination}: publication conflict: existing manifest differs"
        )


def _install(
    stage: Path,
    workspace: Path,
    root: Path,
    name: str,
    version: str,
    destination: Path,
    manifest: dict[str, object],
) -> Literal["published", "already_exists"]:
    with artifact_publication_lock(root, name, version):
        _create_directory_path(destination.parent, error_type=StorageValidationError)
        destination_device = destination.parent.lstat().st_dev
        if (
            stage.lstat().st_dev != destination_device
            or workspace.lstat().st_dev != destination_device
        ):
            raise OSError(
                errno.EXDEV,
                "staging and publication destination must share a filesystem",
            )

        if inspect_managed_location(root, name, version) is not None:
            _compare_existing(root, name, version, destination, manifest)
            return "already_exists"

        _write_manifest(workspace / "manifest.json", manifest)
        if inspect_managed_location(root, name, version) is not None:
            _compare_existing(root, name, version, destination, manifest)
            return "already_exists"

        os.rename(workspace, destination)
        return "published"


def _cleanup_success(
    stage: Path,
    workspace: Path,
    destination: Path,
    *,
    renamed: bool,
) -> None:
    failures: list[tuple[Path, OSError]] = []
    paths = [stage]
    if not renamed:
        paths.append(workspace)

    for path in paths:
        try:
            shutil.rmtree(path)
        except OSError as error:
            failures.append((path, error))

    if failures:
        details = "; ".join(f"{path}: {error}" for path, error in failures)
        raise OSError(
            f"publication succeeded at {destination}, but workspace cleanup failed; "
            f"retained workspace paths: {details}"
        ) from failures[0][1]


def publish_stage(
    stage: str | Path,
    *,
    files: Sequence[str] = (),
    directories: Sequence[str] = (),
) -> PublicationResult:
    """Assemble and publish selected outputs without accessing the network.

    The caller must prevent concurrent modifications to the stage throughout
    this operation. Failed stages and publication workspaces are retained.
    """

    stage_path = _validated_stage_path(stage)
    workspace: Path | None = None
    renamed = False
    stage_validated = False
    try:
        metadata = load_stage_metadata(stage_path)
        stage_validated = True
        declaration = cast(dict[str, object], metadata["declaration"])
        root = Path(cast(str, metadata["install_root"]))
        name = cast(str, declaration["name"])
        version = cast(str, declaration["version"])
        destination = artifact_directory(root, name, version)

        selectors = _selectors(files, directories)
        outputs = stage_path / "outputs"
        validate_selected_outputs(outputs, selectors)

        workspace = Path(
            tempfile.mkdtemp(
                prefix=f"publish-{name}-{version}-",
                dir=root / ".staging",
            )
        )
        inventory = assemble_selected_outputs(outputs, workspace, selectors)
        manifest = create_manifest(declaration, selectors, inventory)
        if load_stage_metadata(stage_path) != metadata:
            raise StorageValidationError(f"{stage_path}: staging metadata changed")

        status = _install(
            stage_path, workspace, root, name, version, destination, manifest
        )
        renamed = status == "published"
    except BaseException as error:
        if stage_validated:
            error.add_note(f"retained stage: {stage_path}")
        if workspace is not None and not renamed:
            error.add_note(f"retained publication workspace: {workspace}")
        raise

    _cleanup_success(stage_path, workspace, destination, renamed=renamed)
    return PublicationResult(
        name=name,
        version=version,
        path=destination,
        status=status,
    )


def publication_record(result: PublicationResult) -> dict[str, object]:
    """Return a machine-readable publication result."""

    return {
        "schema_version": 1,
        "status": result.status,
        "name": result.name,
        "version": result.version,
        "location": str(result.path),
    }
