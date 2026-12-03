"""Resolve exact locked requirements against managed roots and site catalogs.

Routine resolution validates manifest consistency and declared path types, but
does not hash output data. Resolution is not a race-free snapshot.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.loading import _parse_document, load_catalog, load_lockfile
from dbmgr.managed_verification import (
    _check_directory_path,
    _check_metadata,
    load_managed_manifest,
)
from dbmgr.manifest import ManifestValidationError, validate_manifest
from dbmgr.storage import artifact_directory
from dbmgr.verification import VerificationError, _check_declared_outputs


class ResolutionValidationError(ValueError):
    """Raised for invalid resolver configuration or an unknown requirement."""


@dataclass(frozen=True)
class CandidateRejection:
    artifact_id: str
    location: Path
    reason: str


class ResolutionNotFoundError(LookupError):
    """Raised when no configured location supplies an acceptable artifact."""

    def __init__(
        self,
        requirement: str,
        rejections: tuple[CandidateRejection, ...],
    ) -> None:
        self.requirement = requirement
        self.rejections = rejections
        details = "\n".join(
            f"  {rejection.artifact_id} at {rejection.location}: {rejection.reason}"
            for rejection in rejections
        )
        super().__init__(
            f"No acceptable installed artifact found for requirement {requirement!r}:\n"
            f"{details}"
        )


@dataclass(frozen=True)
class ResolutionResult:
    requirement: str
    artifact_id: str
    content_digest: str
    location: Path
    path: Path
    source_type: Literal["managed", "external"] = "managed"
    verification_level: Literal["manifest_and_required_paths"] = (
        "manifest_and_required_paths"
    )


@dataclass(frozen=True)
class ResolutionExplanation:
    """The selected result, if any, and rejections encountered before selection."""

    requirement: str
    result: ResolutionResult | None
    rejections: tuple[CandidateRejection, ...]


def _validated_paths(
    paths: Sequence[str | Path],
    label: str,
) -> tuple[Path, ...]:
    if isinstance(paths, (str, Path)) or not isinstance(paths, Sequence):
        raise ResolutionValidationError(f"{label} must be a sequence of paths")

    result: list[Path] = []
    for value in paths:
        if not isinstance(value, (str, Path)):
            raise ResolutionValidationError(f"each {label} entry must be a string or Path")
        if isinstance(value, str) and (not value or "\x00" in value):
            raise ResolutionValidationError(
                f"{label} entry must be nonempty and contain no NUL"
            )
        path = Path(value)
        if "\x00" in str(path):
            raise ResolutionValidationError(f"{label} entry must not contain NUL")
        if ".." in path.parts:
            raise ResolutionValidationError(
                f"{value}: traversal components are not allowed"
            )
        result.append(path.absolute())
    return tuple(result)


def _load_external_manifest(
    root: Path,
    manifest_path: Path,
    artifact_id: str,
) -> dict[str, object]:
    """Load an external manifest without hashing or following artifact symlinks."""

    _check_directory_path(root)
    _check_directory_path(manifest_path.parent)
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
    return manifest


def _candidate_result(
    requirement: str,
    candidate: str,
    location: Path,
    manifest: dict[str, object],
    locked_specification: dict[str, object],
    source_type: Literal["managed", "external"],
) -> ResolutionResult:
    specification = cast(dict[str, object], manifest["specification"])
    if specification != locked_specification:
        raise VerificationError(
            f"{location}: manifest specification does not match the lockfile"
        )

    constraints = cast(dict[str, object], specification.get("constraints", {}))
    if constraints:
        keys = ", ".join(sorted(constraints))
        raise VerificationError(f"unsupported constraint keys: {keys}")

    _check_declared_outputs(location, specification)
    outputs = cast(dict[str, object], specification["outputs"])
    tool_path = cast(dict[str, object], outputs["tool_path"])
    relative_path = cast(str, tool_path["path"])
    return ResolutionResult(
        requirement=requirement,
        artifact_id=candidate,
        content_digest=cast(str, manifest["content_digest"]),
        location=location,
        path=location.joinpath(*relative_path.split("/")),
        source_type=source_type,
    )


class Resolver:
    """Resolve requirements in candidate, managed-root, and catalog order.

    Catalogs are loaded and validated at construction time. Invalid or
    unreadable catalogs are configuration errors, rather than candidate
    rejections. Individual catalog entries are checked during resolution.
    """

    def __init__(
        self,
        lockfile: str | Path,
        roots: Sequence[str | Path],
        catalogs: Sequence[str | Path] = (),
    ) -> None:
        self._lockfile = load_lockfile(lockfile)
        self._roots = _validated_paths(roots, "roots")
        catalog_paths = _validated_paths(catalogs, "catalogs")
        if not self._roots and not catalog_paths:
            raise ResolutionValidationError("at least one root or catalog is required")
        self._catalogs = tuple(load_catalog(path) for path in catalog_paths)

    def resolve(self, requirement: str) -> ResolutionResult:
        """Return the first valid candidate without hashing output data."""

        explanation = self.explain(requirement)
        if explanation.result is None:
            raise ResolutionNotFoundError(requirement, explanation.rejections)
        return explanation.result

    def explain(self, requirement: str) -> ResolutionExplanation:
        """Report the first valid candidate and all preceding rejections.

        If no candidate resolves, the result is None and all searched locations
        are included in the rejection list. Output data is not hashed.
        """

        requirements = cast(
            dict[str, dict[str, object]], self._lockfile["requirements"]
        )
        if (
            not isinstance(requirement, str)
            or not requirement
            or requirement not in requirements
        ):
            raise ResolutionValidationError(f"unknown requirement: {requirement!r}")

        acceptable = cast(list[str], requirements[requirement]["acceptable"])
        artifacts = cast(dict[str, dict[str, object]], self._lockfile["artifacts"])
        rejections: list[CandidateRejection] = []

        for candidate in acceptable:
            locked_specification = cast(
                dict[str, object], artifacts[candidate]["specification"]
            )
            for root in self._roots:
                location = artifact_directory(root, candidate)
                try:
                    artifact_path, manifest = load_managed_manifest(root, candidate)
                    result = _candidate_result(
                        requirement,
                        candidate,
                        artifact_path,
                        manifest,
                        locked_specification,
                        "managed",
                    )
                    return ResolutionExplanation(requirement, result, tuple(rejections))
                except (VerificationError, OSError) as error:
                    rejections.append(
                        CandidateRejection(candidate, location, str(error))
                    )

            for catalog in self._catalogs:
                entries = cast(list[dict[str, str]], catalog["artifacts"])
                for entry in entries:
                    if entry["id"] != candidate:
                        continue
                    location = Path(entry["root"])
                    manifest_path = Path(entry["manifest"])
                    try:
                        manifest = _load_external_manifest(
                            location, manifest_path, candidate
                        )
                        result = _candidate_result(
                            requirement,
                            candidate,
                            location,
                            manifest,
                            locked_specification,
                            "external",
                        )
                        return ResolutionExplanation(
                            requirement, result, tuple(rejections)
                        )
                    except (VerificationError, OSError) as error:
                        rejections.append(
                            CandidateRejection(candidate, location, str(error))
                        )

        return ResolutionExplanation(requirement, None, tuple(rejections))


def resolution_record(result: ResolutionResult) -> dict[str, object]:
    """Create a run record using the selected manifest's recorded digest."""

    return {
        "schema_version": 1,
        "requirement": result.requirement,
        "artifact_id": result.artifact_id,
        "content_digest": result.content_digest,
        "source_type": result.source_type,
        "location": str(result.location),
        "tool_path": str(result.path),
        "verification_level": result.verification_level,
    }
