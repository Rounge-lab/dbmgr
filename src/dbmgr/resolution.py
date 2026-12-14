"""Resolve fully verified managed artifacts in supported-version order."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dbmgr.filesystem import _validated_absolute_path
from dbmgr.managed_verification import inspect_managed_location, verify_managed_artifact
from dbmgr.validation import validate_name_or_version, validate_relative_path
from dbmgr.verification import VerificationError


class ResolutionValidationError(ValueError):
    """Raised when a resolution request is invalid."""


class ResolutionNotFoundError(LookupError):
    """Raised when none of the requested versions is installed."""

    def __init__(self, name: str, versions: tuple[str, ...]) -> None:
        self.name = name
        self.versions = versions
        super().__init__(
            f"{name}: no supported installation found; attempted versions: "
            f"{', '.join(versions)}"
        )


@dataclass(frozen=True)
class ResolutionResult:
    name: str
    version: str
    location: Path
    path: Path
    verification_level: Literal["full"] = "full"


class Resolver:
    """Resolve artifacts from a single managed database root."""

    def __init__(self, root: str | Path) -> None:
        if not isinstance(root, (str, Path)):
            raise ResolutionValidationError("root: must be a string or Path")
        self.root = _validated_absolute_path(
            root, label="root", error_type=ResolutionValidationError
        )

    def resolve(
        self,
        name: str,
        versions: Sequence[str],
        path: str | None = None,
    ) -> ResolutionResult:
        """Return the first installed supported version after full verification."""

        validated_name = validate_name_or_version(
            name, "name", ResolutionValidationError
        )
        if (
            not isinstance(versions, Sequence)
            or isinstance(versions, (str, bytes))
            or not versions
        ):
            raise ResolutionValidationError("versions: must be a nonempty sequence")

        validated_versions: list[str] = []
        seen: set[str] = set()
        for index, version in enumerate(versions):
            validated = validate_name_or_version(
                version, f"versions[{index}]", ResolutionValidationError
            )
            if validated in seen:
                raise ResolutionValidationError(
                    f"versions[{index}]: duplicates a previous version"
                )
            seen.add(validated)
            validated_versions.append(validated)
        requested_versions = tuple(validated_versions)

        relative = (
            validate_relative_path(path, "path", ResolutionValidationError)
            if path is not None
            else None
        )

        for version in requested_versions:
            location = inspect_managed_location(self.root, validated_name, version)
            if location is None:
                continue

            try:
                verified = verify_managed_artifact(self.root, validated_name, version)
            except FileNotFoundError as error:
                raise VerificationError(
                    f"{location}: present installation disappeared during verification"
                ) from error

            resolved_path = verified.path
            if relative is not None:
                file_paths = {entry.path for entry in verified.inventory}
                if relative not in verified.directories and relative not in file_paths:
                    raise FileNotFoundError(
                        f"{verified.path}: requested published path is missing: "
                        f"{relative}"
                    )
                resolved_path = verified.path.joinpath(*relative.split("/"))

            return ResolutionResult(
                name=validated_name,
                version=version,
                location=verified.path,
                path=resolved_path,
            )

        raise ResolutionNotFoundError(validated_name, requested_versions)


def resolution_record(result: ResolutionResult) -> dict[str, object]:
    """Return a machine-readable full-verification result."""

    return {
        "schema_version": 1,
        "name": result.name,
        "version": result.version,
        "location": str(result.location),
        "path": str(result.path),
        "verification_level": "full",
    }
