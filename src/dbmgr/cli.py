"""Command-line interface for validation, staging, fetching, and artifact management."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dbmgr.definition import DefinitionValidationError
from dbmgr.external_verification import verify_external_artifact
from dbmgr.fetching import fetch_record, fetch_stage
from dbmgr.identity import artifact_id
from dbmgr.loading import (
    CatalogLoadError,
    DefinitionLoadError,
    LockfileLoadError,
    _parse_document,
    load_definition,
    load_lockfile,
)
from dbmgr.lockfile import LockfileValidationError
from dbmgr.managed_verification import verify_managed_artifact
from dbmgr.publication import PublicationConflictError, publish_stage
from dbmgr.registration import register_external_artifact, registration_record
from dbmgr.resolution import (
    ResolutionNotFoundError,
    ResolutionValidationError,
    Resolver,
    resolution_record,
)
from dbmgr.specification import (
    SpecificationValidationError,
    validate_index_specification,
    validate_source_specification,
)
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.verification import VerificationError, verify_stage

EXIT_SUCCESS = 0
EXIT_INVALID_INPUT = 2
EXIT_NOT_FOUND = 3
EXIT_VERIFICATION_FAILURE = 4
EXIT_PUBLICATION_CONFLICT = 5
EXIT_IO_FAILURE = 6


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dbmgr",
        description=(
            "Validate artifacts and lockfiles, calculate IDs, stage artifacts, "
            "fetch source files, verify, publish, and register artifacts, and "
            "resolve managed or external artifacts."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_definition_parser = subparsers.add_parser(
        "validate-definition",
        help="validate an artifact download declaration",
    )
    validate_definition_parser.add_argument(
        "definition", help="definition YAML or JSON"
    )
    validate_definition_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    validate_lock_parser = subparsers.add_parser(
        "validate-lock",
        help="validate a lockfile and its artifact references",
    )
    validate_lock_parser.add_argument("lockfile", help="lockfile YAML or JSON")
    validate_lock_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    artifact_id_parser = subparsers.add_parser(
        "artifact-id",
        help="calculate the ID for an exact artifact specification",
    )
    artifact_id_parser.add_argument(
        "specification",
        help="resolved source or index specification YAML or JSON",
    )
    artifact_id_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    stage_parser = subparsers.add_parser(
        "stage",
        help="create a staging workspace for a locked artifact",
    )
    stage_parser.add_argument("--lock", required=True, help="lockfile YAML or JSON")
    stage_parser.add_argument("--artifact", required=True, help="locked artifact ID")
    stage_parser.add_argument("--root", required=True, help="installation root")
    stage_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    fetch_parser = subparsers.add_parser(
        "fetch",
        help="verify or download locked source files into an existing stage",
    )
    fetch_parser.add_argument(
        "--stage", required=True, help="existing source staging workspace"
    )
    fetch_parser.add_argument(
        "--offline",
        action="store_true",
        help="verify existing files without network access",
    )
    fetch_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    verify_stage_parser = subparsers.add_parser(
        "verify-stage",
        help="verify staged artifact outputs",
    )
    verify_stage_parser.add_argument("--stage", required=True, help="staging workspace")
    verify_stage_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    publish_parser = subparsers.add_parser(
        "publish",
        help="verify and publish a staged artifact",
    )
    publish_parser.add_argument("--stage", required=True, help="staging workspace")
    publish_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    verify_parser = subparsers.add_parser(
        "verify",
        help="fully verify a managed artifact",
    )
    verify_parser.add_argument("--root", required=True, help="installation root")
    verify_parser.add_argument("--artifact", required=True, help="artifact ID")
    verify_parser.add_argument(
        "--full",
        action="store_true",
        required=True,
        help="hash and verify all output files",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    verify_external_parser = subparsers.add_parser(
        "verify-external",
        help="fully verify an external artifact",
    )
    verify_external_parser.add_argument(
        "--directory", required=True, help="external artifact data root"
    )
    verify_external_parser.add_argument(
        "--manifest", required=True, help="external artifact manifest"
    )
    verify_external_parser.add_argument("--artifact", required=True, help="artifact ID")
    verify_external_parser.add_argument(
        "--full",
        action="store_true",
        required=True,
        help="hash and verify all output files",
    )
    verify_external_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    register_parser = subparsers.add_parser(
        "register",
        help="verify existing data and create a manifest without updating catalogs",
        description=(
            "Verify existing external data and create a manifest without "
            "creating or updating catalogs."
        ),
    )
    register_parser.add_argument("--lock", required=True, help="lockfile YAML or JSON")
    register_parser.add_argument("--artifact", required=True, help="locked artifact ID")
    register_parser.add_argument(
        "--directory", required=True, help="existing external data root"
    )
    register_parser.add_argument(
        "--manifest-out", required=True, help="new JSON manifest outside the data root"
    )
    register_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    resolve_parser = subparsers.add_parser(
        "resolve",
        help="resolve a locked requirement from managed roots and site catalogs",
    )
    resolve_parser.add_argument("--lock", required=True, help="lockfile YAML or JSON")
    resolve_parser.add_argument("--requirement", required=True, help="requirement name")
    resolve_parser.add_argument(
        "--root",
        action="append",
        default=[],
        help="managed installation root; may be supplied multiple times",
    )
    resolve_parser.add_argument(
        "--catalog",
        action="append",
        default=[],
        help="site catalog YAML or JSON; may be supplied multiple times",
    )
    resolve_parser.add_argument("--record", help="create a JSON resolution record")
    resolve_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    explain_parser = subparsers.add_parser(
        "explain",
        help="explain resolution of a locked requirement",
    )
    explain_parser.add_argument("--lock", required=True, help="lockfile YAML or JSON")
    explain_parser.add_argument("--requirement", required=True, help="requirement name")
    explain_parser.add_argument(
        "--root",
        action="append",
        default=[],
        help="managed installation root; may be supplied multiple times",
    )
    explain_parser.add_argument(
        "--catalog",
        action="append",
        default=[],
        help="site catalog YAML or JSON; may be supplied multiple times",
    )
    explain_parser.add_argument(
        "--json",
        action="store_true",
        help="emit machine-readable JSON",
    )

    return parser


def _emit_success(payload: dict[str, object], message: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        print(message)


def _validate_definition_command(path: str, as_json: bool) -> int:
    load_definition(path)
    _emit_success(
        {"valid": True, "path": path, "type": "definition"},
        f"Valid definition: {path}",
        as_json,
    )
    return EXIT_SUCCESS


def _validate_lock_command(path: str, as_json: bool) -> int:
    load_lockfile(path)
    _emit_success(
        {"valid": True, "path": path, "type": "lockfile"},
        f"Valid lockfile: {path}",
        as_json,
    )
    return EXIT_SUCCESS


def _load_and_validate_specification(path: str) -> dict[str, Any]:
    specification = _parse_document(path, ValueError)
    if not isinstance(specification, dict):
        raise ValueError(f"{path}: specification must be an object")

    kind = specification.get("kind")
    try:
        if kind == "source":
            validate_source_specification(specification)
        elif kind == "index":
            validate_index_specification(specification)
        else:
            raise ValueError(f'{path}: $.kind: must be either "source" or "index"')
    except SpecificationValidationError as error:
        raise ValueError(f"{path}: {error}") from error

    return specification


def _artifact_id_command(path: str, as_json: bool) -> int:
    specification = _load_and_validate_specification(path)
    calculated_id = artifact_id(specification)
    _emit_success(
        {
            "artifact_id": calculated_id,
            "path": path,
            "type": "artifact-id",
        },
        calculated_id,
        as_json,
    )
    return EXIT_SUCCESS


def _stage_command(lock: str, artifact: str, root: str, as_json: bool) -> int:
    lockfile = load_lockfile(lock)
    result = create_stage(lockfile, artifact, root)
    path = str(result.path)
    _emit_success(
        {"artifact_id": result.artifact_id, "path": path},
        path,
        as_json,
    )
    return EXIT_SUCCESS


def _fetch_command(stage: str, offline: bool, as_json: bool) -> int:
    result = fetch_stage(stage, offline=offline)
    _emit_success(fetch_record(result), str(result.path), as_json)
    return EXIT_SUCCESS


def _verify_stage_command(stage: str, as_json: bool) -> int:
    result = verify_stage(stage)
    inventory_payload = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in result.inventory
    ]
    _emit_success(
        {
            "artifact_id": result.artifact_id,
            "path": str(result.path),
            "content_digest": result.content_digest,
            "inventory": inventory_payload,
            "verification_level": "full",
        },
        f"Verified stage: {result.path}",
        as_json,
    )
    return EXIT_SUCCESS


def _publish_command(stage: str, as_json: bool) -> int:
    result = publish_stage(stage)
    path = str(result.path)
    _emit_success(
        {
            "artifact_id": result.artifact_id,
            "path": path,
            "content_digest": result.content_digest,
            "status": result.status,
        },
        path,
        as_json,
    )
    return EXIT_SUCCESS


def _verify_command(root: str, artifact: str, as_json: bool) -> int:
    result = verify_managed_artifact(root, artifact)
    inventory_payload = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in result.inventory
    ]
    _emit_success(
        {
            "artifact_id": result.artifact_id,
            "path": str(result.path),
            "content_digest": result.content_digest,
            "inventory": inventory_payload,
            "verification_level": result.verification_level,
        },
        f"Verified artifact: {result.path}",
        as_json,
    )
    return EXIT_SUCCESS


def _verify_external_command(
    directory: str, manifest: str, artifact: str, as_json: bool
) -> int:
    result = verify_external_artifact(directory, manifest, artifact)
    inventory_payload = [
        {"path": entry.path, "size": entry.size, "sha256": entry.sha256}
        for entry in result.inventory
    ]
    _emit_success(
        {
            "artifact_id": result.artifact_id,
            "path": str(result.path),
            "manifest_path": str(result.manifest_path),
            "content_digest": result.content_digest,
            "inventory": inventory_payload,
            "source_type": result.source_type,
            "verification_level": result.verification_level,
        },
        f"Verified external artifact: {result.path}",
        as_json,
    )
    return EXIT_SUCCESS


def _register_command(
    lock: str, artifact: str, directory: str, manifest_out: str, as_json: bool
) -> int:
    lockfile = load_lockfile(lock)
    result = register_external_artifact(lockfile, artifact, directory, manifest_out)
    _emit_success(
        registration_record(result),
        str(result.manifest_path),
        as_json,
    )
    return EXIT_SUCCESS


def _resolve_command(
    lock: str,
    requirement: str,
    roots: list[str],
    catalogs: list[str],
    record_path: str | None,
    as_json: bool,
) -> int:
    result = Resolver(lockfile=lock, roots=roots, catalogs=catalogs).resolve(
        requirement
    )
    record = resolution_record(result)
    if record_path is not None:
        serialized = json.dumps(
            record,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        with Path(record_path).open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(serialized + "\n")

    _emit_success(record, str(result.path), as_json)
    return EXIT_SUCCESS


def _explain_command(
    lock: str,
    requirement: str,
    roots: list[str],
    catalogs: list[str],
    as_json: bool,
) -> int:
    explanation = Resolver(lockfile=lock, roots=roots, catalogs=catalogs).explain(
        requirement
    )
    result = explanation.result
    payload: dict[str, object] = {
        "schema_version": 1,
        "requirement": explanation.requirement,
        "result": resolution_record(result) if result is not None else None,
        "rejections": [
            {
                "artifact_id": rejection.artifact_id,
                "location": str(rejection.location),
                "reason": rejection.reason,
            }
            for rejection in explanation.rejections
        ],
    }

    if as_json:
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        lines = [f"Requirement: {explanation.requirement}"]
        for rejection in explanation.rejections:
            lines.append(
                f"Rejected {rejection.artifact_id} at {rejection.location}: "
                f"{rejection.reason}"
            )
        if result is None:
            lines.append("No acceptable installed artifact found.")
        else:
            lines.append(f"Selected {result.artifact_id} at {result.location}")
            lines.append(f"Tool path: {result.path}")
        stream = sys.stdout if result is not None else sys.stderr
        print("\n".join(lines), file=stream)

    return EXIT_SUCCESS if result is not None else EXIT_NOT_FOUND


def _run_command(arguments: argparse.Namespace) -> int:  # noqa: C901
    if arguments.command == "validate-definition":
        return _validate_definition_command(arguments.definition, arguments.json)
    if arguments.command == "validate-lock":
        return _validate_lock_command(arguments.lockfile, arguments.json)
    if arguments.command == "artifact-id":
        return _artifact_id_command(arguments.specification, arguments.json)
    if arguments.command == "stage":
        return _stage_command(
            arguments.lock, arguments.artifact, arguments.root, arguments.json
        )
    if arguments.command == "fetch":
        return _fetch_command(arguments.stage, arguments.offline, arguments.json)
    if arguments.command == "verify-stage":
        return _verify_stage_command(arguments.stage, arguments.json)
    if arguments.command == "publish":
        return _publish_command(arguments.stage, arguments.json)
    if arguments.command == "verify":
        return _verify_command(arguments.root, arguments.artifact, arguments.json)
    if arguments.command == "verify-external":
        return _verify_external_command(
            arguments.directory,
            arguments.manifest,
            arguments.artifact,
            arguments.json,
        )
    if arguments.command == "register":
        return _register_command(
            arguments.lock,
            arguments.artifact,
            arguments.directory,
            arguments.manifest_out,
            arguments.json,
        )
    if arguments.command == "resolve":
        return _resolve_command(
            arguments.lock,
            arguments.requirement,
            arguments.root,
            arguments.catalog,
            arguments.record,
            arguments.json,
        )
    if arguments.command == "explain":
        return _explain_command(
            arguments.lock,
            arguments.requirement,
            arguments.root,
            arguments.catalog,
            arguments.json,
        )

    raise AssertionError(f"Unhandled command: {arguments.command}")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a documented process exit code."""

    parser = _build_parser()
    arguments = parser.parse_args(argv)

    try:
        return _run_command(arguments)
    except ResolutionNotFoundError as error:
        print(f"dbmgr: {error}", file=sys.stderr)
        return EXIT_NOT_FOUND
    except PublicationConflictError as error:
        print(f"dbmgr: {error}", file=sys.stderr)
        return EXIT_PUBLICATION_CONFLICT
    except VerificationError as error:
        print(f"dbmgr: {error}", file=sys.stderr)
        return EXIT_VERIFICATION_FAILURE
    except (
        CatalogLoadError,
        DefinitionLoadError,
        LockfileLoadError,
        DefinitionValidationError,
        LockfileValidationError,
        ResolutionValidationError,
        SpecificationValidationError,
        StorageValidationError,
        ValueError,
    ) as error:
        print(f"dbmgr: {error}", file=sys.stderr)
        return EXIT_INVALID_INPUT
    except FileNotFoundError as error:
        print(f"dbmgr: {error}", file=sys.stderr)
        return EXIT_NOT_FOUND
    except OSError as error:
        print(f"dbmgr: {error}", file=sys.stderr)
        return EXIT_IO_FAILURE


if __name__ == "__main__":
    raise SystemExit(main())
