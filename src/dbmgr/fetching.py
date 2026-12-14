"""Fetch declared inputs into generated stages or reuse verified installations.

Failed stages and previously verified inputs are retained. Fetching is not a
race-free snapshot; callers must prevent concurrent changes to the stage.
"""

import hashlib
import http.client
import os
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Literal, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from dbmgr.definition import DefinitionValidationError, validate_definition
from dbmgr.filesystem import (
    _create_directory_path,
    _require_directory_path,
    _validated_absolute_path,
)
from dbmgr.managed_verification import (
    inspect_managed_location,
    verify_managed_artifact,
)
from dbmgr.storage import StorageValidationError, create_stage
from dbmgr.validation import validate_http_url
from dbmgr.verification import VerificationError

_CHUNK_SIZE = 1024 * 1024
_TIMEOUT = 30


class FetchError(OSError):
    """Raised when a declared input cannot be transferred."""


@dataclass(frozen=True)
class FetchedFile:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class FetchResult:
    name: str
    version: str
    status: Literal["staged", "already_exists"]
    stage: Path | None
    location: Path | None


class _TransferFailureError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _UnsafeRedirectError(Exception):
    pass


class _Response(Protocol):
    headers: HTTPMessage

    def read(self, size: int = -1) -> bytes: ...

    def close(self) -> None: ...


class _SafeRedirectHandler(HTTPRedirectHandler):
    def http_error_302(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
    ) -> object:
        # Check the raw location before urljoin can discard unsafe characters.
        location = headers.get("Location") or headers.get("URI")
        if location:
            if any(
                character.isspace()
                or ord(character) < 32
                or 127 <= ord(character) <= 159
                for character in location
            ):
                raise _UnsafeRedirectError from None
            try:
                target = urljoin(req.full_url, location)
                validate_http_url(target, "$.redirect", ValueError)
            except TypeError, ValueError:
                raise _UnsafeRedirectError from None
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def _destination_parent(inputs: Path, relative: str) -> Path:
    _require_directory_path(inputs, error_type=VerificationError)
    parent = inputs.joinpath(*relative.split("/")[:-1])
    _create_directory_path(parent, error_type=VerificationError)
    return parent


def _open_response(opener: OpenerDirector, url: str) -> _Response:
    try:
        return cast(_Response, opener.open(url, timeout=_TIMEOUT))
    except _UnsafeRedirectError:
        raise _TransferFailureError("unsafe redirect") from None
    except HTTPError as error:
        raise _TransferFailureError(f"HTTP status {error.code}") from None
    except URLError, http.client.HTTPException, OSError, ValueError:
        raise _TransferFailureError("transfer failure") from None


def _read_chunk(response: _Response) -> bytes:
    try:
        return response.read(_CHUNK_SIZE)
    except http.client.HTTPException, OSError, ValueError:
        raise _TransferFailureError("transfer failure") from None


def _content_length(response: _Response) -> int | None:
    value = response.headers.get("Content-Length")
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _download(
    opener: OpenerDirector,
    url: str,
    descriptor: int,
) -> tuple[int, str]:
    try:
        stream = os.fdopen(descriptor, "wb")
    except BaseException:
        os.close(descriptor)
        raise

    digest = hashlib.sha256()
    size = 0
    with stream:
        response = _open_response(opener, url)
        try:
            expected_size = _content_length(response)
            while chunk := _read_chunk(response):
                stream.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            if expected_size is not None and size != expected_size:
                raise _TransferFailureError("transfer failure")
        finally:
            response.close()
    return size, digest.hexdigest()


def _transfer_input(
    opener: OpenerDirector,
    inputs: Path,
    relative: str,
    expected: str,
    url: str,
) -> FetchedFile:
    parent = _destination_parent(inputs, relative)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".dbmgr-fetch-", dir=parent)
    temporary = Path(temporary_name)
    try:
        size, actual = _download(opener, url, descriptor)
        if actual != expected:
            raise VerificationError(f"{relative}: downloaded input checksum mismatch")

        _require_directory_path(parent, error_type=VerificationError)
        destination = parent / relative.split("/")[-1]
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f"{relative}: destination appeared during transfer")

        os.rename(temporary, destination)
        return FetchedFile(relative, size, actual)
    except BaseException as error:
        try:
            temporary.unlink(missing_ok=True)
        except OSError as cleanup_error:
            raise OSError(
                "temporary-download cleanup failed; retained temporary file: "
                f"{temporary}: {cleanup_error}"
            ) from error
        raise


def fetch(definition: object, root: str | Path) -> FetchResult:
    """Reuse a verified installation or download inputs into a generated stage.

    The caller must prevent concurrent modifications to the stage. Failed
    stages and successfully downloaded earlier inputs are retained.
    """

    validate_definition(definition)
    declaration = deepcopy(cast(dict[str, object], definition))
    if "acquisition" in declaration:
        raise DefinitionValidationError(
            "external acquisition is not supported by fetch; use dbmgr prepare"
        )
    name = cast(str, declaration["name"])
    version = cast(str, declaration["version"])
    root_path = _validated_absolute_path(
        root, label="root", error_type=StorageValidationError
    )

    if inspect_managed_location(root_path, name, version) is not None:
        try:
            verified = verify_managed_artifact(root_path, name, version)
        except FileNotFoundError as error:
            raise VerificationError(
                f"{root_path / name / version}: "
                "installed artifact disappeared during verification"
            ) from error

        if verified.manifest["declaration"] != declaration:
            raise StorageValidationError(
                f"{root_path / name / version}: installed declaration differs "
                "for this immutable name/version pair"
            )
        return FetchResult(
            name=name,
            version=version,
            status="already_exists",
            stage=None,
            location=verified.path,
        )

    stage_result = create_stage(declaration, root_path)
    try:
        inputs = stage_result.path / "inputs"
        _require_directory_path(inputs, error_type=VerificationError)
        opener = build_opener(_SafeRedirectHandler())
        downloads = cast(list[dict[str, object]], declaration["downloads"])
        for download in downloads:
            relative = cast(str, download["path"])
            expected = cast(str, download["sha256"])
            url = cast(str, download["url"])
            try:
                _transfer_input(opener, inputs, relative, expected, url)
            except _TransferFailureError as error:
                raise FetchError(f"{relative}: {error.reason}") from None
    except BaseException as error:
        error.add_note(f"retained stage: {stage_result.path}")
        raise

    return FetchResult(
        name=name,
        version=version,
        status="staged",
        stage=stage_result.path,
        location=None,
    )


def fetch_record(result: FetchResult) -> dict[str, object]:
    """Return a machine-readable result without acquisition URLs."""

    return {
        "schema_version": 1,
        "status": result.status,
        "name": result.name,
        "version": result.version,
        "stage": str(result.stage) if result.stage is not None else None,
        "location": str(result.location) if result.location is not None else None,
    }
