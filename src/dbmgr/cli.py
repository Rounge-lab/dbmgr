"""Command-line interface for dbmgr validation and artifact identity."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.identity import artifact_id
from dbmgr.loading import (
    DefinitionLoadError,
    LockfileLoadError,
    _parse_document,
    load_definition,
    load_lockfile,
)
from dbmgr.lockfile import LockfileValidationError, validate_lockfile
from dbmgr.specification import (
    SpecificationValidationError,
    validate_index_specification,
    validate_source_specification,
)


EXIT_SUCCESS = 0
EXIT_INVALID_INPUT = 2
EXIT_NOT_FOUND = 3
EXIT_VERIFICATION_FAILURE = 4
EXIT_PUBLICATION_CONFLICT = 5
EXIT_IO_FAILURE = 6


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dbmgr",
        description="Validate artifact definitions and lockfiles, and calculate IDs.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_definition_parser = subparsers.add_parser(
        "validate-definition",
        help="validate a source or index definition",
    )
    validate_definition_parser.add_argument("definition", help="definition YAML or JSON")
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

    return parser


def _emit_success(payload: dict[str, object], message: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
    else:
        print(message)


def _validate_definition_command(path: str, as_json: bool) -> int:
    definition = load_definition(path)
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
            raise ValueError(
                f"{path}: $.kind: must be either \"source\" or \"index\""
            )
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


def _run_command(arguments: argparse.Namespace) -> int:
    if arguments.command == "validate-definition":
        return _validate_definition_command(arguments.definition, arguments.json)
    if arguments.command == "validate-lock":
        return _validate_lock_command(arguments.lockfile, arguments.json)
    if arguments.command == "artifact-id":
        return _artifact_id_command(arguments.specification, arguments.json)

    raise AssertionError(f"Unhandled command: {arguments.command}")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a documented process exit code."""

    parser = _build_parser()
    arguments = parser.parse_args(argv)

    try:
        return _run_command(arguments)
    except (DefinitionLoadError, LockfileLoadError, DefinitionValidationError,
            LockfileValidationError, SpecificationValidationError, ValueError) as error:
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
