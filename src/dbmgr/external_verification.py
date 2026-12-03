"""Read-only verification of site-managed external artifacts.

Verification establishes integrity relative to recorded checksums, not
publisher authenticity, runtime compatibility, or builder execution. External
data must remain unchanged during verification; this is not a race-free
snapshot.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.loading import _parse_document
from dbmgr.managed_verification import (
    _check_directory_path,
    _check_metadata,
    verify_manifest_outputs,
)
from dbmgr.manifest import ManifestValidationError, validate_manifest
from dbmgr.storage import StorageValidationError, _artifact_hex
from dbmgr.verification import FileInventoryEntry, VerificationError


@dataclass(frozen=True)
class ExternalVerificationResult:
    artifact_id: str
    path: Path
    manifest_path: Path
    content_digest: str
    inventory: tuple[FileInventoryEntry, ...]
    source_type: Literal["external"] = "external"
    verification_level: Literal["full"] = "full"


def _validate_path(value: str | Path, label: str) -> Path:
    if not isinstance(value, (str, Path)):
        raise StorageValidationError(f"{label}: must be a string or Path")
    if isinstance(value, str) and not value:
        raise StorageValidationError(f"{label}: must not be empty")

    path = Path(value)
    if "\x00" in str(path):
        raise StorageValidationError(f"{label}: must not contain NUL")
    if ".." in path.parts:
        raise StorageValidationError(f"{label}: traversal components are not allowed")
    if not path.is_absolute():
        raise StorageValidationError(f"{label}: must be an absolute path")
    return path


def _validate_arguments(
    root: str | Path,
    manifest_path: str | Path,
    artifact_id: str,
) -> tuple[Path, Path]:
    root_path = _validate_path(root, "root")
    manifest = _validate_path(manifest_path, "manifest_path")
    if not isinstance(artifact_id, str):
        raise StorageValidationError("artifact_id: must be a string")
    _artifact_hex(artifact_id)
    return root_path, manifest


def load_external_manifest(
    root: str | Path,
    manifest_path: str | Path,
    artifact_id: str,
) -> dict[str, object]:
    """Load an external manifest without hashing data or inspecting metadata."""

    root_path, manifest_file = _validate_arguments(root, manifest_path, artifact_id)
    _check_directory_path(root_path)
    _check_directory_path(manifest_file.parent)
    _check_metadata(manifest_file, required=True)
    try:
        parsed = _parse_document(manifest_file, ManifestValidationError)
        validate_manifest(parsed)
    except ManifestValidationError as error:
        raise VerificationError(f"{manifest_file}: {error}") from error

    manifest = cast(dict[str, object], parsed)
    if manifest["artifact_id"] != artifact_id:
        raise VerificationError(
            f"{manifest_file}: artifact ID does not match requested ID {artifact_id}"
        )
    return manifest


def verify_external_artifact(
    root: str | Path,
    manifest_path: str | Path,
    artifact_id: str,
) -> ExternalVerificationResult:
    """Fully verify external data without modifying it or accessing the network.

    The caller must prevent concurrent changes. Checksums establish integrity
    relative to the manifest, not authenticity or how the artifact was built.
    """

    root_path, manifest_file = _validate_arguments(root, manifest_path, artifact_id)
    manifest = load_external_manifest(root_path, manifest_file, artifact_id)

    for name in ("stage.json", "receipt.json", "manifest.json"):
        _check_metadata(root_path / name, required=False)

    inventory, content_digest = verify_manifest_outputs(root_path, manifest)
    return ExternalVerificationResult(
        artifact_id=artifact_id,
        path=root_path,
        manifest_path=manifest_file,
        content_digest=content_digest,
        inventory=inventory,
    )
