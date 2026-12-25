"""Tests for colour and emoji aware logging."""

from __future__ import annotations

import io
import logging
from pathlib import Path
import subprocess
import sys
from typing import TYPE_CHECKING, TextIO, cast

import colorama

from cgt_calc.core.logging import ColourMessageFormatter, ConsoleUI, force_utf8_stdio
from tests.utils import stderr_alerts

if TYPE_CHECKING:
    import pytest


class FakeStream:
    """Stream stub with a configurable encoding and tty flag."""

    def __init__(self, encoding: str = "utf-8", *, atty: bool = False) -> None:
        """Create the stream stub."""
        self.encoding = encoding
        self._atty = atty

    def isatty(self) -> bool:
        """Return the configured tty flag."""
        return self._atty


def _stream(encoding: str = "utf-8", *, atty: bool = False) -> TextIO:
    """Create a stream stub typed as TextIO."""
    return cast("TextIO", FakeStream(encoding, atty=atty))


def _record(level: int, msg: str) -> logging.LogRecord:
    """Create a log record."""
    return logging.LogRecord(
        name="test",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=None,
        exc_info=None,
    )


def test_painted_with_colour_and_emoji(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wrap the message in colour codes and prefix the emoji."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("NO_EMOJI", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")

    result = ConsoleUI().painted(
        _stream(), "hello", colour=colorama.Fore.CYAN, emoji="📄"
    )

    assert result == f"📄  {colorama.Fore.CYAN}hello{colorama.Style.RESET_ALL}"


def test_painted_respects_no_emoji(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep colours but drop emoji when NO_EMOJI is set."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("NO_EMOJI", "1")

    result = ConsoleUI().painted(
        _stream(), "hello", colour=colorama.Fore.CYAN, emoji="📄"
    )

    assert "📄" not in result
    assert colorama.Fore.CYAN in result


def test_painted_plain_without_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return the plain message for non-tty streams."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.delenv("NO_EMOJI", raising=False)

    result = ConsoleUI().painted(
        _stream(), "hello", colour=colorama.Fore.CYAN, emoji="📄"
    )

    assert result == "hello"


def test_painted_uses_tty_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Colourise tty streams without FORCE_COLOR."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)

    assert ConsoleUI().supports_colour(_stream(atty=True)) is True
    assert ConsoleUI().supports_colour(_stream(atty=False)) is False


def test_no_emoji_for_non_unicode_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable emoji when the stream encoding is not unicode."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("NO_EMOJI", raising=False)
    monkeypatch.setenv("FORCE_COLOR", "1")

    assert ConsoleUI().supports_emoji(_stream(encoding="latin-1")) is False


def test_formatter_colours_and_wraps_alerts() -> None:
    """Colourise warnings, add emoji and pad alerts with blank lines."""
    formatter = ColourMessageFormatter("%(message)s", use_colour=True, use_emoji=True)

    first = formatter.format(_record(logging.WARNING, "danger\nsecond line"))
    second = formatter.format(_record(logging.WARNING, "again"))

    assert "⚠️" in first
    assert colorama.Fore.YELLOW in first
    assert "WARNING: danger" in first
    # Continuation lines are indented.
    assert "\n    " in first
    # The first alert is padded with a leading blank line,
    # consecutive alerts are not.
    assert first.startswith("\n")
    assert not second.startswith("\n")


def test_formatter_plain_info() -> None:
    """Leave info messages untouched without colour and emoji."""
    formatter = ColourMessageFormatter("%(message)s", use_colour=False, use_emoji=False)

    assert formatter.format(_record(logging.INFO, "hello")) == "hello"


def test_force_utf8_stdio_reconfigures_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Piped input decodes as UTF-8 whatever the platform locale reports."""
    stream = io.TextIOWrapper(io.BytesIO("CAFÉ".encode()), encoding="cp1252")
    monkeypatch.setattr(sys, "stdin", stream)

    force_utf8_stdio()

    assert sys.stdin.read() == "CAFÉ"


def test_force_utf8_stdio_keeps_stderr_able_to_print_any_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file name that is not valid UTF-8 is escaped on stderr, not an error."""
    written = io.BytesIO()
    monkeypatch.setattr(
        sys,
        "stderr",
        io.TextIOWrapper(written, encoding="cp1252", errors="backslashreplace"),
    )
    # What a Latin-1 file name looks like once the operating system hands it over.
    name = b"r\xe9sum\xe9.csv".decode("utf-8", "surrogateescape")

    force_utf8_stdio()
    sys.stderr.write(name)
    sys.stderr.flush()

    assert written.getvalue() == b"r\\udce9sum\\udce9.csv"


def test_run_as_a_module_its_own_errors_are_still_shown(tmp_path: Path) -> None:
    """`python -m cgt_calc.cli` prints its own error line and exits with 1.

    Other libraries' records are left out, so the filter must know this run's
    logger as cgt-calc's own.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2024-05-01,SWAP,AAA,1,1,0,GBP\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cgt_calc.cli",
            "--year",
            "2024",
            "--raw-file",
            str(raw),
            "--no-report",
            "--exchange-rates-file=",
            "--isin-translation-file=",
            "--spin-offs-file=",
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 1
    alerts = stderr_alerts(result.stderr)
    assert len(alerts) == 1, result.stderr
    assert alerts[0].endswith(", row 2: Unknown action: SWAP"), result.stderr


def test_a_file_beside_the_package_is_shown_by_its_short_path() -> None:
    """The progress line leaves out the folder that holds the package.

    So a file in a checkout reads the same whether it was given by its short
    or its full path, with forward slashes on every platform.
    """
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cgt_calc.main",
            "--year",
            "2022",
            "--raw-file",
            str(Path("tests/raw/data/test_data.csv").resolve()),
            "--no-balance-check",
            "--no-report",
            "--exchange-rates-file",
            "tests/exchange_rates_data.csv",
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Parsing tests/raw/data/test_data.csv..." in result.stderr.splitlines()
