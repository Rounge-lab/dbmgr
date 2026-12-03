"""Resolve exact locked requirements against managed installation roots.

Routine resolution validates manifest consistency and declared path types, but
does not verify complete data integrity. Use full managed-artifact verification
to rehash output data. Resolution is not a race-free snapshot.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from dbmgr.loading import load_lockfile
from dbmgr.managed_verification import load_managed_manifest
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
    source_type: Literal["managed"] = "managed"
    verification_level: Literal["manifest_and_required_paths"] = (
        "manifest_and_required_paths"
    )


@dataclass(frozen=True)
class ResolutionExplanation:
    """The selected result, if any, and rejections encountered before selection."""

    requirement: str
    result: ResolutionResult | None
    rejections: tuple[CandidateRejection, ...]


def _validated_roots(roots: Sequence[str | Path]) -> tuple[Path, ...]:
    if isinstance(roots, (str, Path)) or not isinstance(roots, Sequence):
        raise ResolutionValidationError("roots must be a sequence of paths")
    if not roots:
        raise ResolutionValidationError("at least one root is required")

    result: list[Path] = []
    for root in roots:
        if not isinstance(root, (str, Path)):
            raise ResolutionValidationError("each root must be a string or Path")
        if isinstance(root, str) and (not root or "\x00" in root):
            raise ResolutionValidationError("root must be nonempty and contain no NUL")
        path = Path(root)
        if "\x00" in str(path):
            raise ResolutionValidationError("root must not contain NUL")
        if ".." in path.parts:
            raise ResolutionValidationError(
                f"{root}: traversal components are not allowed"
            )
        result.append(path.absolute())
    return tuple(result)


class Resolver:
    """Resolve a validated lockfile's requirements in candidate and root order."""

    def __init__(
        self,
        lockfile: str | Path,
        roots: Sequence[str | Path],
    ) -> None:
        self._lockfile = load_lockfile(lockfile)
        self._roots = _validated_roots(roots)

    def resolve(self, requirement: str) -> ResolutionResult:
        """Return the first valid managed candidate without hashing output data."""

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
                    specification = cast(dict[str, object], manifest["specification"])
                    if specification != locked_specification:
                        raise VerificationError(
                            f"{artifact_path}: manifest specification "
                            "does not match the lockfile"
                        )

                    constraints = cast(
                        dict[str, object], specification.get("constraints", {})
                    )
                    if constraints:
                        keys = ", ".join(sorted(constraints))
                        raise VerificationError(f"unsupported constraint keys: {keys}")

                    _check_declared_outputs(artifact_path, specification)
                    outputs = cast(dict[str, object], specification["outputs"])
                    tool_path = cast(dict[str, object], outputs["tool_path"])
                    relative_path = cast(str, tool_path["path"])
                    result = ResolutionResult(
                        requirement=requirement,
                        artifact_id=candidate,
                        content_digest=cast(str, manifest["content_digest"]),
                        location=artifact_path,
                        path=artifact_path.joinpath(*relative_path.split("/")),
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
