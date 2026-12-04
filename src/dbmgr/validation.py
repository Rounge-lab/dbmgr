"""Shared validation helpers for names, versions, paths, URLs, and SHA-256 checksums."""

import re
from typing import NoReturn
from urllib.parse import urlsplit

_WINDOWS_DRIVE_PATTERN = re.compile(r"[A-Za-z]:")
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_NAME_VERSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def validate_name_or_version(
    value: object,
    field_path: str,
    error_type: type[ValueError],
) -> str:
    if not isinstance(value, str) or not _NAME_VERSION_PATTERN.fullmatch(value):
        raise error_type(
            f"{field_path}: must match [A-Za-z0-9][A-Za-z0-9._-]*"
        )

    return value


def validate_relative_path(
    value: object,
    field_path: str,
    error_type: type[ValueError],
) -> str:
    def fail(message: str) -> NoReturn:
        raise error_type(f"{field_path}: {message}")

    if not isinstance(value, str) or not value:
        fail("must be a nonempty relative POSIX path")

    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        fail("must be valid UTF-8")

    if "\x00" in value:
        fail("must not contain NUL")
    if "\\" in value:
        fail("must use POSIX path separators")
    if value.startswith("/"):
        fail("must be relative")
    if _WINDOWS_DRIVE_PATTERN.match(value):
        fail("must not have a Windows drive prefix")

    components = value.split("/")
    if any(component == "" for component in components):
        fail("must not contain empty path components")
    if any(component in (".", "..") for component in components):
        fail("must not contain '.' or '..' path components")

    return value


def validate_http_url(
    url: object,
    field_path: str,
    error_type: type[ValueError],
) -> None:
    def fail(message: str) -> NoReturn:
        raise error_type(f"{field_path}: {message}")

    if not isinstance(url, str) or not url:
        fail("must be a nonempty HTTP(S) URL")
    if any(
        character.isspace()
        or ord(character) < 32
        or 127 <= ord(character) <= 159
        for character in url
    ):
        fail("must not contain whitespace or control characters")

    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise error_type(f"{field_path}: must be a valid HTTP(S) URL") from error

    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or not hostname
        or (port is not None and not 0 <= port <= 65535)
    ):
        fail("must be an absolute HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        fail("must not contain embedded credentials")


def validate_sha256(
    value: object,
    field_path: str,
    error_type: type[ValueError],
) -> str:
    if not isinstance(value, str) or not _SHA256_PATTERN.fullmatch(value):
        raise error_type(f"{field_path}: must be 64 lowercase hexadecimal characters")

    return value
