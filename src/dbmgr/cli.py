"""Command-line interface for preparing, fetching, publishing, and resolving."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from dbmgr.definition import DefinitionValidationError
from dbmgr.fetching import FetchError, fetch, fetch_record
from dbmgr.loading import DefinitionLoadError, load_definition
from dbmgr.manifest import ManifestValidationError
from dbmgr.preparation import preparation_record, prepare
from dbmgr.publication import (
    PublicationConflictError,
    publication_record,
    publish_stage,
)
from dbmgr.records import write_record
from dbmgr.resolution import (
    ResolutionNotFoundError,
    ResolutionValidationError,
    Resolver,
    resolution_record,
)
from dbmgr.storage import StorageValidationError
from dbmgr.verification import VerificationError, load_stage_metadata

EXIT_SUCCESS = 0
EXIT_INVALID = 2
EXIT_NOT_FOUND = 3
EXIT_VERIFICATION = 4
EXIT_CONFLICT = 5
EXIT_IO = 6


def _copy_notes(source: BaseException, destination: BaseException) -> None:
    for note in getattr(source, "__notes__", ()):
        destination.add_note(note)


def _io_error(error: OSError) -> OSError:
    wrapped = OSError(str(error))
    _copy_notes(error, wrapped)
    return wrapped


def _diagnostic(error: BaseException) -> None:
    print(f"dbmgr: {error}", file=sys.stderr)
    for note in getattr(error, "__notes__", ()):
        print(note, file=sys.stderr)


def _emit(payload: dict[str, object], path: Path | None, json_mode: bool) -> None:
    if json_mode:
        print(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        )
    elif path is not None:
        print(path)


def _write_optional_record(
    record: str | None,
    payload: dict[str, object],
    *,
    root: str | Path,
    forbidden_paths: Sequence[str | Path] = (),
) -> None:
    if record is None:
        return
    try:
        write_record(
            record,
            payload,
            database_roots=(root,),
            forbidden_paths=forbidden_paths,
        )
    except OSError as error:
        raise _io_error(error) from error


def _fetch_command(args: argparse.Namespace) -> None:
    try:
        definition = load_definition(args.definition)
    except FileNotFoundError as error:
        raise _io_error(error) from error

    try:
        result = fetch(definition, args.root)
    except FileNotFoundError as error:
        raise _io_error(error) from error

    payload = fetch_record(result)
    try:
        _write_optional_record(
            args.record,
            payload,
            root=args.root,
            forbidden_paths=(args.definition,),
        )
    except OSError as error:
        if result.stage is not None:
            error.add_note(f"retained stage: {result.stage}")
        raise

    _emit(payload, result.stage, args.json)
    if not args.json and result.status == "already_exists":
        print("already exists", file=sys.stderr)


def _prepare_command(args: argparse.Namespace) -> None:
    try:
        definition = load_definition(args.definition)
        result = prepare(definition, args.root)
    except FileNotFoundError as error:
        raise _io_error(error) from error

    payload = preparation_record(result)
    try:
        _write_optional_record(
            args.record,
            payload,
            root=args.root,
            forbidden_paths=(args.definition,),
        )
    except OSError as error:
        if result.stage is not None:
            error.add_note(f"retained stage: {result.stage}")
        raise

    path = result.outputs if result.outputs is not None else result.location
    _emit(payload, path, args.json)
    if not args.json and result.status == "already_exists":
        print("already exists", file=sys.stderr)


def _publish_command(args: argparse.Namespace) -> None:
    if not args.file and not args.directory:
        raise StorageValidationError("at least one output selector is required")

    metadata = load_stage_metadata(args.stage)
    root = metadata["install_root"]
    if not isinstance(root, str):
        raise StorageValidationError("stage metadata has an invalid installation root")

    result = publish_stage(args.stage, files=args.file, directories=args.directory)
    payload = publication_record(result)
    try:
        _write_optional_record(args.record, payload, root=root)
    except OSError as error:
        wrapped = OSError(
            f"publication succeeded at {result.path}, "
            f"but result record writing failed: {error}"
        )
        _copy_notes(error, wrapped)
        raise wrapped from error

    _emit(payload, result.path, args.json)


def _resolve_command(args: argparse.Namespace) -> None:
    result = Resolver(args.root).resolve(args.name, args.version, args.path)
    payload = resolution_record(result)
    _write_optional_record(args.record, payload, root=args.root)
    _emit(payload, result.path, args.json)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dbmgr")
    commands = parser.add_subparsers(dest="command", required=True)

    fetch_parser = commands.add_parser("fetch", help="fetch and verify inputs")
    fetch_parser.add_argument("--definition", required=True)
    fetch_parser.add_argument("--root", required=True)
    fetch_parser.add_argument("--record")
    fetch_parser.add_argument("--json", action="store_true")

    prepare_parser = commands.add_parser(
        "prepare", help="prepare a private stage for external acquisition"
    )
    prepare_parser.add_argument("--definition", required=True)
    prepare_parser.add_argument("--root", required=True)
    prepare_parser.add_argument("--record")
    prepare_parser.add_argument("--json", action="store_true")

    publish_parser = commands.add_parser("publish", help="publish selected outputs")
    publish_parser.add_argument("--stage", required=True)
    publish_parser.add_argument("--file", action="append", default=[])
    publish_parser.add_argument("--directory", action="append", default=[])
    publish_parser.add_argument("--record")
    publish_parser.add_argument("--json", action="store_true")

    resolve_parser = commands.add_parser("resolve", help="resolve an installed version")
    resolve_parser.add_argument("--root", required=True)
    resolve_parser.add_argument("--name", required=True)
    resolve_parser.add_argument("--version", action="append", required=True)
    resolve_parser.add_argument("--path")
    resolve_parser.add_argument("--record")
    resolve_parser.add_argument("--json", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "fetch":
            _fetch_command(args)
        elif args.command == "prepare":
            _prepare_command(args)
        elif args.command == "publish":
            _publish_command(args)
        else:
            _resolve_command(args)
    except (VerificationError, ManifestValidationError) as error:
        _diagnostic(error)
        return EXIT_VERIFICATION
    except PublicationConflictError as error:
        _diagnostic(error)
        return EXIT_CONFLICT
    except ResolutionNotFoundError as error:
        _diagnostic(error)
        return EXIT_NOT_FOUND
    except (
        DefinitionLoadError,
        DefinitionValidationError,
        StorageValidationError,
        ResolutionValidationError,
    ) as error:
        _diagnostic(error)
        return EXIT_INVALID
    except FileNotFoundError as error:
        _diagnostic(error)
        return EXIT_NOT_FOUND
    except (FetchError, OSError) as error:
        _diagnostic(error)
        return EXIT_IO

    return EXIT_SUCCESS


if __name__ == "__main__":
    raise SystemExit(main())
