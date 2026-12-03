"""Read-only full verification of managed artifacts.

Verification establishes integrity relative to the recorded manifest, not
publisher authenticity. It does not check runtime platform compatibility or
prove that a builder was executed. Artifacts must remain unchanged during
verification; this operation is not a race-free snapshot.
"""

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.loading import _parse_document
from dbmgr.manifest import ManifestValidationError, validate_manifest
from dbmgr.storage import StorageValidationError, artifact_directory
from dbmgr.verification import (
    FileInventoryEntry,
    VerificationError,
    _verify_output_directory,
    inventory_content_digest,
)


@dataclass(frozen=True)
class ManagedVerificationResult:
    artifact_id: str
    path: Path
    content_digest: str
    inventory: tuple[FileInventoryEntry, ...]
    verification_level: Literal["full"] = "full"


def _check_directory_path(path: Path) -> None:
    current = Path(path.anchor)
    for component in (None, *path.parts[1:]):
        if component is not None:
            current = current / component
        mode = current.lstat().st_mode
        if not stat.S_ISDIR(mode):
            raise VerificationError(f"{current}: expected a nonsymlink directory")


def _check_metadata(path: Path, *, required: bool) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError as error:
        if required:
            raise VerificationError(f"{path}: manifest is missing") from error
        return

    if not stat.S_ISREG(mode):
        raise VerificationError(f"{path}: metadata must be a regular nonsymlink file")


def _check_inventory(
    artifact_path: Path,
    actual: tuple[FileInventoryEntry, ...],
    expected: list[dict[str, object]],
) -> None:
    actual_payload = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in actual
    ]
    if actual_payload == expected:
        return

    actual_by_path: dict[str, dict[str, object]] = {
        cast(str, entry["path"]): entry for entry in actual_payload
    }
    expected_by_path: dict[str, dict[str, object]] = {
        cast(str, entry["path"]): entry for entry in expected
    }
    actual_paths = set(actual_by_path)
    expected_paths = set(expected_by_path)
    missing = sorted(expected_paths - actual_paths)
    unexpected = sorted(actual_paths - expected_paths)
    changed = sorted(
        path
        for path in actual_paths & expected_paths
        if actual_by_path[path] != expected_by_path[path]
    )
    raise VerificationError(
        f"{artifact_path}: output inventory differs from manifest; "
        f"missing: {missing}; unexpected: {unexpected}; changed: {changed}"
    )


def load_managed_manifest(
    root: str | Path,
    artifact_id: str,
) -> tuple[Path, dict[str, object]]:
    """Load a managed manifest without inspecting or hashing output data."""

    artifact_directory(root, artifact_id)
    root_path = Path(root)
    if ".." in root_path.parts:
        raise StorageValidationError(f"{root}: traversal components are not allowed")

    root_path = root_path.absolute()
    artifact_path = artifact_directory(root_path, artifact_id)
    _check_directory_path(artifact_path)

    manifest_path = artifact_path / "manifest.json"
    _check_metadata(manifest_path, required=True)
    try:
        parsed = _parse_document(manifest_path, ManifestValidationError)
        validate_manifest(parsed)
    except ManifestValidationError as error:
        raise VerificationError(f"{manifest_path}: {error}") from error

    manifest = cast(dict[str, object], parsed)
    if manifest["artifact_id"] != artifact_id:
        raise VerificationError(
            f"{manifest_path}: artifact ID does not match requested ID {artifact_id}"
        )

    for name in ("stage.json", "receipt.json"):
        _check_metadata(artifact_path / name, required=False)

    return artifact_path, manifest


def verify_manifest_outputs(
    artifact_path: Path,
    manifest: dict[str, object],
) -> tuple[tuple[FileInventoryEntry, ...], str]:
    """Verify output data against an already validated manifest."""

    specification = cast(dict[str, object], manifest["specification"])
    inventory = _verify_output_directory(
        artifact_path,
        specification,
        frozenset({"stage.json", "manifest.json", "receipt.json"}),
    )
    expected_inventory = cast(list[dict[str, object]], manifest["inventory"])
    _check_inventory(artifact_path, inventory, expected_inventory)

    content_digest = inventory_content_digest(inventory)
    if content_digest != manifest["content_digest"]:
        raise VerificationError(
            f"{artifact_path}: content digest differs from manifest"
        )

    return inventory, content_digest


def verify_managed_artifact(
    root: str | Path,
    artifact_id: str,
) -> ManagedVerificationResult:
    """Fully verify a managed artifact without modifying files or using the network.

    Integrity is checked against the recorded manifest, not against an
    authenticated publisher. Runtime compatibility and builder execution are
    not established. The caller must prevent concurrent modifications.
    """

    artifact_path, manifest = load_managed_manifest(root, artifact_id)
    inventory, content_digest = verify_manifest_outputs(artifact_path, manifest)

    return ManagedVerificationResult(
        artifact_id=artifact_id,
        path=artifact_path,
        content_digest=content_digest,
        inventory=inventory,
    )
