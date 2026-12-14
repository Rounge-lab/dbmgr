"""Read-only full verification of managed artifacts.

Verification establishes integrity relative to the recorded manifest, not
publisher authenticity. Artifacts must remain unchanged during verification;
this operation is not a race-free snapshot.
"""

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.filesystem import _require_directory
from dbmgr.loading import _parse_document
from dbmgr.manifest import ManifestValidationError, validate_manifest
from dbmgr.storage import artifact_directory
from dbmgr.verification import (
    DirectoryInventoryResult,
    FileInventoryEntry,
    VerificationError,
    inventory_directory,
)


@dataclass(frozen=True)
class ManagedVerificationResult:
    name: str
    version: str
    path: Path
    manifest: dict[str, object]
    directories: tuple[str, ...]
    inventory: tuple[FileInventoryEntry, ...]
    verification_level: Literal["full"] = "full"


def inspect_managed_location(
    root: str | Path,
    name: str,
    version: str,
) -> Path | None:
    """Return an existing safe artifact directory, or None if it is absent."""

    artifact_path = artifact_directory(root, name, version)
    current = Path(artifact_path.anchor)
    try:
        _require_directory(current, error_type=VerificationError)
        for component in artifact_path.parts[1:]:
            current = current / component
            _require_directory(current, error_type=VerificationError)
    except FileNotFoundError:
        return None

    return artifact_path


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
    name: str,
    version: str,
) -> tuple[Path, dict[str, object]]:
    """Load a managed manifest without inspecting or hashing output data."""

    artifact_path = inspect_managed_location(root, name, version)
    if artifact_path is None:
        requested = artifact_directory(root, name, version)
        raise FileNotFoundError(f"{requested}: managed artifact is absent")

    manifest_path = artifact_path / "manifest.json"
    try:
        mode = manifest_path.lstat().st_mode
        if not stat.S_ISREG(mode):
            raise VerificationError(
                f"{manifest_path}: manifest must be a regular nonsymlink file"
            )
        parsed = _parse_document(manifest_path, ManifestValidationError)
        validate_manifest(parsed)
    except FileNotFoundError as error:
        raise VerificationError(f"{manifest_path}: manifest is missing") from error
    except ManifestValidationError as error:
        raise VerificationError(f"{manifest_path}: {error}") from error

    manifest = cast(dict[str, object], parsed)
    declaration = cast(dict[str, object], manifest["declaration"])
    if declaration["name"] != name or declaration["version"] != version:
        raise VerificationError(
            f"{manifest_path}: declaration name/version does not match its location"
        )

    return artifact_path, manifest


def verify_manifest_outputs(
    artifact_path: Path,
    manifest: dict[str, object],
) -> DirectoryInventoryResult:
    """Verify output data against an already validated manifest."""

    try:
        result = inventory_directory(
            artifact_path,
            excluded_root_names=frozenset({"manifest.json"}),
            reserved_root_names=frozenset({"stage.json", "receipt.json"}),
        )
    except FileNotFoundError as error:
        raise VerificationError(
            f"{artifact_path}: published data is incomplete or disappeared"
        ) from error

    expected_directories = cast(list[str], manifest["directories"])
    if list(result.directories) != expected_directories:
        actual = set(result.directories)
        expected = set(expected_directories)
        raise VerificationError(
            f"{artifact_path}: directory inventory differs from manifest; "
            f"missing: {sorted(expected - actual)}; "
            f"unexpected: {sorted(actual - expected)}"
        )

    expected_inventory = cast(list[dict[str, object]], manifest["inventory"])
    _check_inventory(artifact_path, result.inventory, expected_inventory)
    return result


def verify_managed_artifact(
    root: str | Path,
    name: str,
    version: str,
) -> ManagedVerificationResult:
    """Fully verify a managed artifact without modifying files or using the network.

    Integrity is checked against the recorded manifest, not against an
    authenticated publisher. The caller must prevent concurrent modifications.
    """

    artifact_path, manifest = load_managed_manifest(root, name, version)
    result = verify_manifest_outputs(artifact_path, manifest)

    return ManagedVerificationResult(
        name=name,
        version=version,
        path=artifact_path,
        manifest=manifest,
        directories=result.directories,
        inventory=result.inventory,
    )
