"""Register existing external artifacts without modifying their data.

The data must remain unchanged throughout registration. Recorded checksums
establish integrity relative to the observed data, not publisher authenticity
or proof of builder execution.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from dbmgr.catalog import validate_catalog
from dbmgr.external_verification import _validate_arguments
from dbmgr.lockfile import validate_lockfile
from dbmgr.managed_verification import _check_directory_path, _check_metadata
from dbmgr.manifest import create_manifest
from dbmgr.storage import StorageValidationError
from dbmgr.verification import (
    StageVerificationResult,
    _verify_output_directory,
    inventory_content_digest,
    validate_storage_specification_paths,
)


@dataclass(frozen=True)
class RegistrationResult:
    artifact_id: str
    directory: Path
    manifest_path: Path
    content_digest: str


def registration_record(result: RegistrationResult) -> dict[str, object]:
    """Return a registration record with an entry suitable for a site catalog."""

    return {
        "schema_version": 1,
        "artifact_id": result.artifact_id,
        "directory": str(result.directory),
        "manifest_path": str(result.manifest_path),
        "content_digest": result.content_digest,
        "source_type": "external",
        "verification_level": "full",
        "catalog_entry": {
            "id": result.artifact_id,
            "root": str(result.directory),
            "manifest": str(result.manifest_path),
        },
    }


def register_external_artifact(
    lockfile: object,
    artifact_id: str,
    directory: str | Path,
    manifest_out: str | Path,
) -> RegistrationResult:
    """Verify existing data and exclusively create an external manifest.

    This operation does not create or update a catalog. The caller must prevent
    concurrent modification of the data during registration.
    """

    validate_lockfile(lockfile)
    directory_path, manifest_path = _validate_arguments(
        directory, manifest_out, artifact_id
    )

    locked = cast(dict[str, object], lockfile)
    artifacts = cast(dict[str, object], locked["artifacts"])
    if artifact_id not in artifacts:
        raise StorageValidationError(f"{artifact_id}: missing from the lockfile")

    artifact = cast(dict[str, object], artifacts[artifact_id])
    specification = cast(dict[str, object], artifact["specification"])
    validate_storage_specification_paths(specification)

    if manifest_path.suffix.lower() != ".json":
        raise StorageValidationError("manifest_out: must have a .json extension")
    if manifest_path.is_relative_to(directory_path):
        raise StorageValidationError(
            "manifest_out: must be outside the data root; "
            "registration must not modify database contents"
        )

    _check_directory_path(directory_path)
    _check_directory_path(manifest_path.parent)
    try:
        manifest_path.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError(f"{manifest_path}: manifest already exists")

    entry: dict[str, object] = {
        "id": artifact_id,
        "root": str(directory_path),
        "manifest": str(manifest_path),
    }
    validate_catalog({"schema_version": 1, "artifacts": [entry]})

    for name in ("stage.json", "manifest.json", "receipt.json"):
        _check_metadata(directory_path / name, required=False)

    inventory = _verify_output_directory(
        directory_path,
        specification,
        frozenset({"stage.json", "manifest.json", "receipt.json"}),
    )
    content_digest = inventory_content_digest(inventory)
    verification = StageVerificationResult(
        artifact_id=artifact_id,
        path=directory_path,
        inventory=inventory,
        content_digest=content_digest,
    )
    manifest = create_manifest(specification, verification)
    serialized = (
        json.dumps(
            manifest,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        + "\n"
    )

    stream = manifest_path.open("x", encoding="utf-8", newline="\n")
    try:
        with stream:
            stream.write(serialized)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException as original:
        try:
            manifest_path.unlink()
        except BaseException as cleanup_error:
            raise cleanup_error from original
        raise

    return RegistrationResult(
        artifact_id=artifact_id,
        directory=directory_path,
        manifest_path=manifest_path,
        content_digest=content_digest,
    )
