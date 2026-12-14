"""Prepare caller-acquired builds without downloading or executing commands.

Every absent-build request creates a fresh private stage. No resume or adoption
is performed. Published installations must not be modified outside dbmgr.
"""

import hashlib
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.filesystem import _validated_absolute_path
from dbmgr.identity import canonical_specification_bytes
from dbmgr.managed_verification import (
    inspect_managed_location,
    verify_managed_artifact,
)
from dbmgr.publication import PublicationConflictError
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import VerificationError


@dataclass(frozen=True)
class PreparationResult:
    name: str
    version: str
    declaration_id: str
    status: Literal["staged", "already_exists"]
    stage: Path | None
    outputs: Path | None
    location: Path | None


def prepare(definition: object, root: str | Path) -> PreparationResult:
    """Reuse a fully verified compatible build or allocate a fresh stage.

    No acquisition or usability verification is performed. Callers must prevent
    uncoordinated mutation during verification and subsequent publication.
    Failed caller builds retain their stages.
    """

    validate_definition(definition)
    declaration = deepcopy(cast(dict[str, object], definition))
    if "acquisition" not in declaration:
        raise DefinitionValidationError(
            "prepare requires external acquisition; use dbmgr fetch for downloads"
        )

    if not isinstance(root, (str, Path)):
        raise StorageValidationError("root: must be an absolute string or Path")

    root_path = _validated_absolute_path(
        root, label="root", error_type=StorageValidationError
    )
    if not Path(root).is_absolute():
        raise StorageValidationError("root: must be an absolute string or Path")

    name = cast(str, declaration["name"])
    version = cast(str, declaration["version"])
    canonical = canonical_specification_bytes(declaration)
    declaration_id = hashlib.sha256(canonical).hexdigest()

    location = inspect_managed_location(root_path, name, version)
    if location is not None:
        try:
            verified = verify_managed_artifact(root_path, name, version)
        except FileNotFoundError as error:
            raise VerificationError(
                f"{location}: installed artifact disappeared during verification"
            ) from error

        installed_canonical = canonical_specification_bytes(
            verified.manifest["declaration"]
        )
        if installed_canonical != canonical:
            raise PublicationConflictError(
                f"{location}: installed declaration differs for this immutable "
                "name/version pair"
            )

        return PreparationResult(
            name=name,
            version=version,
            declaration_id=declaration_id,
            status="already_exists",
            stage=None,
            outputs=None,
            location=verified.path,
        )

    stage = create_stage(declaration, root_path)
    return PreparationResult(
        name=name,
        version=version,
        declaration_id=declaration_id,
        status="staged",
        stage=stage.path,
        outputs=stage.path / "outputs",
        location=None,
    )


def preparation_record(result: PreparationResult) -> dict[str, object]:
    """Describe preparation without implying source authenticity or usability."""

    return {
        "schema_version": 1,
        "status": result.status,
        "name": result.name,
        "version": result.version,
        "declaration_id": result.declaration_id,
        "stage": str(result.stage) if result.stage is not None else None,
        "outputs": str(result.outputs) if result.outputs is not None else None,
        "location": str(result.location) if result.location is not None else None,
        "verification_level": "full" if result.status == "already_exists" else None,
    }
