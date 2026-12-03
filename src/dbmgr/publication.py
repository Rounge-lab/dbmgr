"""Publish verified stages under per-artifact advisory locks.

Staging contents must not change throughout publication; verification is not a
race-free snapshot. Advisory locks coordinate cooperating publishers only.
Administrators must prevent uncoordinated namespace changes: portable
``os.rename`` is not universally a no-replace operation.
"""

import errno
import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

from dbmgr import __version__
from dbmgr.loading import _parse_document
from dbmgr.locking import _create_directory_path, artifact_publication_lock
from dbmgr.manifest import ManifestValidationError, create_manifest, validate_manifest
from dbmgr.storage import StorageValidationError, artifact_directory
from dbmgr.verification import (
    FileInventoryEntry,
    VerificationError,
    _verify_output_directory,
    load_stage_metadata,
    verify_stage,
)


class PublicationConflictError(ValueError):
    """Raised when an existing destination prevents immutable publication."""


@dataclass(frozen=True)
class PublicationResult:
    artifact_id: str
    path: Path
    content_digest: str
    status: Literal["published", "already_published"]


def _reject_string_traversal(path: str) -> None:
    normalized = path
    if os.altsep:
        normalized = normalized.replace(os.altsep, os.sep)
    if any(component in (".", "..") for component in normalized.split(os.sep)):
        raise StorageValidationError(f"{path}: traversal components are not allowed")


def _publication_location(
    stage: str | Path,
) -> tuple[Path, Path, Path, dict[str, object]]:
    if isinstance(stage, str):
        _reject_string_traversal(stage)
    elif ".." in stage.parts:
        raise StorageValidationError(f"{stage}: traversal components are not allowed")

    stage_path = Path(stage).absolute()
    metadata = load_stage_metadata(stage_path)
    root_string = cast(str, metadata["install_root"])
    _reject_string_traversal(root_string)
    root = Path(root_string).absolute()
    if stage_path.parent != root / ".staging":
        raise StorageValidationError(
            f"{stage_path}: stage must be directly beneath {root / '.staging'}"
        )

    selected_id = cast(str, metadata["artifact_id"])
    return stage_path, root, artifact_directory(root, selected_id), metadata


def _conflict(destination: Path, stage: Path, reason: str) -> PublicationConflictError:
    return PublicationConflictError(
        f"{destination}: publication conflict: {reason}; retained stage: {stage}"
    )


def _require_regular_metadata(path: Path, *, optional: bool) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if optional:
            return
        raise
    if not stat.S_ISREG(mode):
        raise VerificationError(f"{path}: metadata must be a regular nonsymlink file")


def _inventory_payload(
    inventory: tuple[FileInventoryEntry, ...],
) -> list[dict[str, object]]:
    return [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in inventory
    ]


def _check_existing_destination(
    destination: Path,
    stage: Path,
    proposed: dict[str, object],
    specification: dict[str, object],
) -> None:
    try:
        if not stat.S_ISDIR(destination.lstat().st_mode):
            raise VerificationError("destination must be a nonsymlink directory")

        manifest_path = destination / "manifest.json"
        _require_regular_metadata(manifest_path, optional=False)
        parsed = _parse_document(manifest_path, ManifestValidationError)
        validate_manifest(parsed)
        existing = cast(dict[str, object], parsed)

        for field in ("artifact_id", "specification", "inventory"):
            if existing[field] != proposed[field]:
                raise VerificationError(f"existing manifest {field} differs")

        for name in ("receipt.json", "stage.json"):
            _require_regular_metadata(destination / name, optional=True)

        inventory = _verify_output_directory(
            destination,
            specification,
            frozenset({"stage.json", "manifest.json", "receipt.json"}),
        )
        if _inventory_payload(inventory) != existing["inventory"]:
            raise VerificationError("existing output inventory differs from manifest")
    except (FileNotFoundError, ManifestValidationError, VerificationError) as error:
        raise _conflict(destination, stage, str(error)) from error


def _write_metadata(
    path: Path,
    payload: dict[str, object],
    created: list[Path],
) -> None:
    stream = path.open("x", encoding="utf-8")
    created.append(path)
    with stream:
        json.dump(
            payload,
            stream,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _rollback_metadata(created: list[Path]) -> None:
    first_error: BaseException | None = None
    for path in reversed(created):
        try:
            path.unlink()
        except BaseException as error:
            if first_error is None:
                first_error = error
    if first_error is not None:
        raise first_error


def _write_and_rename(
    stage: Path,
    destination: Path,
    manifest: dict[str, object],
    content_digest: str,
) -> None:
    receipt: dict[str, object] = {
        "schema_version": 1,
        "operation": "published",
        "timestamp": datetime.now(UTC).isoformat(),
        "package_version": __version__,
        "verification": {"level": "full", "content_digest": content_digest},
    }
    created: list[Path] = []
    try:
        _write_metadata(stage / "manifest.json", manifest, created)
        _write_metadata(stage / "receipt.json", receipt, created)
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            raise _conflict(destination, stage, "destination appeared before rename")
        os.rename(stage, destination)
    except BaseException as error:
        try:
            _rollback_metadata(created)
        except BaseException as cleanup_error:
            raise cleanup_error from error
        raise


def publish_stage(stage: str | Path) -> PublicationResult:
    """Fully verify and publish a stage without accessing the network.

    The caller must prevent concurrent modifications to the stage throughout
    this operation. Failed and competing stages are retained.
    """

    stage_path, root, destination, initial_metadata = _publication_location(stage)
    verification = verify_stage(stage_path)
    metadata = load_stage_metadata(stage_path)
    if metadata != initial_metadata:
        raise StorageValidationError(f"{stage_path}: staging metadata changed")

    specification = cast(dict[str, object], metadata["specification"])
    manifest = create_manifest(specification, verification)
    _create_directory_path(destination.parent)

    with artifact_publication_lock(root, verification.artifact_id):
        if stage_path.lstat().st_dev != destination.parent.lstat().st_dev:
            raise OSError(
                errno.EXDEV,
                "staging and publication destination must share a filesystem",
            )

        try:
            destination.lstat()
        except FileNotFoundError:
            _write_and_rename(
                stage_path, destination, manifest, verification.content_digest
            )
            status: Literal["published", "already_published"] = "published"
        else:
            _check_existing_destination(
                destination, stage_path, manifest, specification
            )
            status = "already_published"

    return PublicationResult(
        artifact_id=verification.artifact_id,
        path=destination,
        content_digest=verification.content_digest,
        status=status,
    )
