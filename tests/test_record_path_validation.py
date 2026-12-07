"""Regression tests for raw record destination paths."""

import os
from pathlib import Path
from typing import NoReturn

import pytest

import dbmgr.records as records


@pytest.mark.parametrize(
    "case", ["dot", "relative-dot", "absolute-dot", "absolute-parent"]
)
def test_record_rejects_raw_traversal_before_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    if case == "dot":
        destination = "."
    elif case == "relative-dot":
        destination = f".{os.sep}record.json"
    elif case == "absolute-dot":
        destination = f"{tmp_path}{os.sep}.{os.sep}record.json"
    else:
        destination = f"{tmp_path}{os.sep}unused{os.sep}..{os.sep}record.json"

    def fail_mkstemp(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("temporary file creation must not be attempted")

    monkeypatch.setattr(records.tempfile, "mkstemp", fail_mkstemp)

    with pytest.raises(OSError, match="traversal"):
        records.write_record(destination, {"status": "ok"})

    assert list(tmp_path.iterdir()) == []
