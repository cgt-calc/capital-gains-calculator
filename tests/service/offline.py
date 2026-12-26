"""Start the app's service with no way to reach the network.

`python -m tests.service.offline NOTES LIST LOOKUPS` runs the real service. The
two functions every request ends in, curl_cffi's for Yahoo and Requests' for the
rest, are replaced in this process: a request creates `NOTES/tried` and fails as
it would without a connection. A dead proxy would not do, because an inherited
`NO_PROXY` lets a request past it. The folder yfinance puts its caches in unless
told otherwise becomes `NOTES/default caches`.

Environment variables bring about what a request cannot:

- `CGT_TEST_BUG`: `describe` prints this text in three ways, then fails with it
  as a defect in cgt-calc would.
- `CGT_TEST_LOST_FILE`: `describe` fails with this text as it would when a file
  went away.
- `CGT_TEST_FUND_FILE`: calculations read this file of funds' figures, as with
  the command line's --eri-raw-file. No request can name one yet.
- `CGT_TEST_NO_EXEMPT_AMOUNTS`: no tax year has a known exempt amount, as a new
  year has none until cgt-calc is updated.
"""

from __future__ import annotations

import errno
import functools
import os
from pathlib import Path
import runpy
import sys
import types
from typing import TYPE_CHECKING, Never
from unittest import mock

import curl_cffi
import platformdirs
import requests
from requests.adapters import HTTPAdapter

from cgt_calc import core
from cgt_calc.core.const import CAPITAL_GAIN_ALLOWANCES

if TYPE_CHECKING:
    from collections.abc import Sequence


def _bug(_files: Sequence[Path]) -> Never:
    text = os.environ["CGT_TEST_BUG"]
    print(text)
    print(text, file=sys.stderr)
    for descriptor in (1, 2):
        os.write(descriptor, f"{text}\n".encode())

    def fail() -> Never:
        raise ValueError(os.environ["CGT_TEST_BUG"])

    # Generated code can have no module name for the diagnostics to look at.
    types.FunctionType(fail.__code__, {"os": os})()
    raise AssertionError("fail() always raises")


def _lost_file(files: Sequence[Path]) -> Never:
    raise OSError(errno.EACCES, os.environ["CGT_TEST_LOST_FILE"], str(files[0]))


def main() -> None:
    """Replace the functions, then run the service as `python -m` does."""
    notes = Path(sys.argv.pop(1))

    def no_curl(*_args: object, **_options: object) -> Never:
        (notes / "tried").touch()
        raise curl_cffi.CurlError("no connection")

    def no_requests(*_args: object, **_options: object) -> Never:
        (notes / "tried").touch()
        raise requests.ConnectionError("no connection")

    # Nothing is put back, because the process ends with the service.
    mock.patch.object(curl_cffi.Curl, "perform", no_curl).start()
    mock.patch.object(HTTPAdapter, "send", no_requests).start()
    mock.patch.object(
        platformdirs, "user_cache_dir", return_value=str(notes / "default caches")
    ).start()
    if "CGT_TEST_BUG" in os.environ:
        mock.patch.object(core, "inspect", _bug).start()
    if "CGT_TEST_LOST_FILE" in os.environ:
        mock.patch.object(core, "inspect", _lost_file).start()
    if funds := os.environ.get("CGT_TEST_FUND_FILE"):
        with_funds = functools.partial(
            core.CalculationRequest, input_files={"eri_raw_file": Path(funds)}
        )
        mock.patch.object(core, "CalculationRequest", with_funds).start()
    if "CGT_TEST_NO_EXEMPT_AMOUNTS" in os.environ:
        CAPITAL_GAIN_ALLOWANCES.clear()
    runpy.run_module("cgt_calc.service", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
