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
- `CGT_TEST_DOWNLOAD`: this file is still being downloaded. When the core starts
  to read it, the browser puts the whole file, `<name>.part`, in its place.
- `CGT_TEST_DOWNLOAD_REPLACED`: the user puts another file in its place once the
  core has read it.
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
    from collections.abc import Callable, Sequence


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


def _during_a_download[Given, Read](
    read: Callable[[Given], Read], files_in: Callable[[Given], Sequence[Path]]
) -> Callable[[Given], Read]:
    file = Path(os.environ["CGT_TEST_DOWNLOAD"])

    def read_meanwhile(given: Given) -> Read:
        if file not in files_in(given):
            return read(given)
        file.with_name(f"{file.name}.part").replace(file)
        found = read(given)
        if "CGT_TEST_DOWNLOAD_REPLACED" in os.environ:
            file.write_text("another file", encoding="utf-8")
        return found

    return read_meanwhile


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
    if "CGT_TEST_DOWNLOAD" in os.environ:
        load = _during_a_download(core.load, lambda request: request.inputs)
        inspect = _during_a_download(core.inspect, lambda files: files)
        mock.patch.multiple(core, load=load, inspect=inspect).start()
    runpy.run_module("cgt_calc.service", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
