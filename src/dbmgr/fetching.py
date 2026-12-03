"""Explicit acquisition of locked source files into existing stages.

Fetching is not a race-free snapshot. Callers must prevent concurrent changes
to the stage, including between the final destination check and rename.
"""

import hashlib
import http.client
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from dbmgr.specification import _validate_acquisition_url
from dbmgr.storage import StorageValidationError, _artifact_hex
from dbmgr.verification import VerificationError, _hash_file, load_stage_metadata

_CHUNK_SIZE = 1024 * 1024
_TIMEOUT = 30


class FetchError(OSError):
    """Raised when all mirrors fail to transfer a source file."""


@dataclass(frozen=True)
class FetchedFile:
    path: str
    size: int
    sha256: str
    status: Literal["downloaded", "existing"]


@dataclass(frozen=True)
class FetchResult:
    artifact_id: str
    path: Path
    files: tuple[FetchedFile, ...]


class _MirrorFailureError(Exception):
    def __init__(self, reason: str, *, checksum_mismatch: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.checksum_mismatch = checksum_mismatch


class _UnsafeRedirectError(Exception):
    pass


class _Response(Protocol):
    headers: object

    def read(self, size: int = -1) -> bytes: ...

    def close(self) -> None: ...


class _SafeRedirectHandler(HTTPRedirectHandler):
    def http_error_302(
        self,
        req: Request,
        fp: object,
        code: int,
        msg: str,
        headers: object,
    ) -> object:
        # Validate the raw Location before urllib's redirect handler can reject
        # a scheme or include the URL in an exception message.
        location = None
        if hasattr(headers, "get"):
            location = headers.get("Location") or headers.get("URI")
        if location:
            try:
                target = urljoin(req.full_url, location)
                _validate_acquisition_url(target, "$.redirect", ValueError)
            except TypeError, ValueError:
                raise _UnsafeRedirectError from None
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_302
    http_error_303 = http_error_302
    http_error_307 = http_error_302
    http_error_308 = http_error_302


def _stage_path(stage: str | Path) -> Path:
    supplied = os.fspath(stage)
    if not supplied or "\x00" in supplied:
        raise StorageValidationError("stage path must be nonempty and contain no NUL")
    path = Path(supplied)
    if ".." in path.parts:
        raise StorageValidationError("stage path must not contain '..' components")
    return path.absolute()


def _validate_location(stage: Path, metadata: dict[str, object]) -> None:
    root = Path(cast(str, metadata["install_root"]))
    if ".." in root.parts:
        raise StorageValidationError(
            "recorded installation root must not contain '..' components"
        )

    digest = _artifact_hex(cast(str, metadata["artifact_id"]))
    prefix = f"sha256-{digest}-"
    if stage.parent != root / ".staging":
        raise StorageValidationError(
            "stage must be directly beneath the recorded installation root's "
            ".staging directory"
        )
    if not stage.name.startswith(prefix) or len(stage.name) == len(prefix):
        raise StorageValidationError("stage name does not match its artifact ID")


def _check_output_tree(stage: Path, directory: Path) -> None:
    for child in directory.iterdir():
        if directory == stage and child.name == "stage.json":
            continue
        relative = child.relative_to(stage).as_posix()
        if directory == stage and child.name in {"manifest.json", "receipt.json"}:
            raise VerificationError(f"{relative}: publication metadata is not allowed")

        mode = child.lstat().st_mode
        if stat.S_ISDIR(mode):
            _check_output_tree(stage, child)
        elif not stat.S_ISREG(mode):
            raise VerificationError(f"{relative}: unsafe output entry")


def _destination_parent(stage: Path, relative: str, *, create: bool) -> Path | None:
    current = stage
    for component in relative.split("/")[:-1]:
        current = current / component
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            if not create:
                return None
            current.mkdir()
            mode = current.lstat().st_mode
        if not stat.S_ISDIR(mode):
            raise VerificationError(f"{relative}: parent is not a real directory")
    return current


def _existing_file(stage: Path, relative: str, expected: str) -> FetchedFile | None:
    parent = _destination_parent(stage, relative, create=False)
    if parent is None:
        return None

    destination = parent / relative.split("/")[-1]
    try:
        mode = destination.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise VerificationError(f"{relative}: source destination is not a regular file")

    entry = _hash_file(destination, relative)
    if entry.sha256 != expected:
        raise VerificationError(f"{relative}: existing source checksum mismatch")
    return FetchedFile(relative, entry.size, entry.sha256, "existing")


def _open_response(opener: OpenerDirector, url: str) -> _Response:
    try:
        return cast(_Response, opener.open(url, timeout=_TIMEOUT))
    except _UnsafeRedirectError:
        raise _MirrorFailureError("unsafe redirect") from None
    except HTTPError as error:
        raise _MirrorFailureError(f"HTTP status {error.code}") from None
    except URLError, http.client.HTTPException, OSError, ValueError:
        raise _MirrorFailureError("transfer failure") from None


def _read_chunk(response: _Response) -> bytes:
    try:
        return response.read(_CHUNK_SIZE)
    except http.client.HTTPException, OSError, ValueError:
        raise _MirrorFailureError("transfer failure") from None


def _content_length(response: _Response) -> int | None:
    headers = response.headers
    if not hasattr(headers, "get"):
        return None
    value = headers.get("Content-Length")
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    return None


def _download(
    opener: OpenerDirector,
    url: str,
    temporary: Path,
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
                raise _MirrorFailureError("transfer failure")
        finally:
            response.close()
    return size, digest.hexdigest()


def _transfer_mirror(
    opener: OpenerDirector,
    stage: Path,
    relative: str,
    expected: str,
    url: str,
) -> FetchedFile:
    parent = _destination_parent(stage, relative, create=True)
    assert parent is not None
    descriptor, temporary_name = tempfile.mkstemp(prefix=".dbmgr-fetch-", dir=parent)
    temporary = Path(temporary_name)
    try:
        size, actual = _download(opener, url, temporary, descriptor)
        if actual != expected:
            raise _MirrorFailureError("checksum mismatch", checksum_mismatch=True)

        checked_parent = _destination_parent(stage, relative, create=False)
        if checked_parent is None:
            raise VerificationError(f"{relative}: destination parent disappeared")
        destination = checked_parent / relative.split("/")[-1]
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError(f"{relative}: destination appeared during transfer")

        os.rename(temporary, destination)
        return FetchedFile(relative, size, actual, "downloaded")
    except BaseException as error:
        try:
            temporary.unlink()
        except OSError as cleanup_error:
            raise cleanup_error from error
        raise


def _fetch_missing(
    opener: OpenerDirector,
    stage: Path,
    relative: str,
    expected: str,
    urls: list[str],
) -> FetchedFile:
    reasons: list[str] = []
    mismatch = False
    for index, url in enumerate(urls, start=1):
        try:
            return _transfer_mirror(opener, stage, relative, expected, url)
        except _MirrorFailureError as error:
            reasons.append(f"mirror {index}: {error.reason}")
            mismatch = mismatch or error.checksum_mismatch

    message = f"{relative}: all mirrors failed: " + "; ".join(reasons)
    if mismatch:
        raise VerificationError(message) from None
    raise FetchError(message) from None


def fetch_stage(stage: str | Path, *, offline: bool = False) -> FetchResult:
    """Verify or fetch every source file declared by an existing stage.

    Existing mismatched files are never overwritten. Successfully fetched files
    remain in place if a later file fails. The caller must prevent concurrent
    stage modification.
    """

    stage_path = _stage_path(stage)
    metadata = load_stage_metadata(stage_path)
    specification = cast(dict[str, object], metadata["specification"])
    if specification["kind"] != "source":
        raise StorageValidationError("fetching requires a source stage")
    _validate_location(stage_path, metadata)
    _check_output_tree(stage_path, stage_path)

    acquisitions: dict[str, list[str]] = {}
    if "acquisition" in metadata:
        acquisition = cast(dict[str, object], metadata["acquisition"])
        entries = cast(list[dict[str, object]], acquisition["files"])
        acquisitions = {
            cast(str, entry["path"]): cast(list[str], entry["urls"])
            for entry in entries
        }

    files = cast(list[dict[str, object]], specification["files"])
    results: list[FetchedFile] = []
    opener: OpenerDirector | None = None
    for source in files:
        relative = cast(str, source["path"])
        expected = cast(str, source["sha256"])
        existing = _existing_file(stage_path, relative, expected)
        if existing is not None:
            results.append(existing)
            continue
        if offline:
            raise FileNotFoundError(
                f"{relative}: source file is missing; offline fetching cannot download it"
            )
        urls = acquisitions.get(relative)
        if not urls:
            raise StorageValidationError(
                f"{relative}: missing acquisition URLs for absent source file"
            )
        if opener is None:
            opener = build_opener(_SafeRedirectHandler())
        results.append(_fetch_missing(opener, stage_path, relative, expected, urls))

    return FetchResult(
        artifact_id=cast(str, metadata["artifact_id"]),
        path=stage_path,
        files=tuple(results),
    )


def fetch_record(result: FetchResult) -> dict[str, object]:
    """Return a machine-readable record without acquisition URLs."""

    return {
        "schema_version": 1,
        "artifact_id": result.artifact_id,
        "path": str(result.path),
        "files": [
            {
                "path": entry.path,
                "size": entry.size,
                "sha256": entry.sha256,
                "status": entry.status,
            }
            for entry in result.files
        ],
    }
