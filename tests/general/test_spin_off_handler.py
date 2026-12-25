"""Tests for SpinOffHandler."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
import logging
import os
from pathlib import Path
import sys

import pytest

from cgt_calc.core.const import DEFAULT_SPIN_OFF_FILE
from cgt_calc.core.exceptions import (
    CgtError,
    InteractiveInputRequiredError,
    ParsingError,
)
from cgt_calc.core.model import Position
from cgt_calc.core.spin_off_handler import SpinOffHandler

SPIN_OFF_DATE = dt.date(2021, 5, 10)


def test_cached_source_needs_no_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spin-off already recorded in the file is returned without prompting."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text("dst,src\nNEW,OLD\n", encoding="utf8")
    handler = SpinOffHandler(spin_offs_file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    assert handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {}) == "OLD"


def test_spin_offs_file_with_a_byte_order_mark_is_read(tmp_path: Path) -> None:
    """A mapping file saved as Excel's "CSV UTF-8" keeps its dst column."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text("\ufeffdst,src\nNEW,OLD\n", encoding="utf8")

    assert SpinOffHandler(spin_offs_file).cache == {"NEW": "OLD"}


@pytest.mark.parametrize(
    ("row", "match"),
    [
        pytest.param(
            "NEW,OLD,",
            "This row has 3 columns, not 2",
            id="value beyond the last column",
        ),
        pytest.param("NEW", "needs both tickers", id="no source column"),
        pytest.param("NEW,", "needs both tickers", id="empty source"),
        pytest.param(",OLD", "needs both tickers", id="empty new ticker"),
        pytest.param("NEW,   ", "needs both tickers", id="source of only spaces"),
    ],
)
def test_spin_offs_file_refuses_a_malformed_row(
    tmp_path: Path, row: str, match: str
) -> None:
    """A row that is not a new ticker and its source is refused by row number."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text(f"dst,src\n{row}\n", encoding="utf8")

    with pytest.raises(ParsingError, match=match) as excinfo:
        SpinOffHandler(spin_offs_file)

    assert excinfo.value.row_index == 2


@pytest.mark.parametrize("blank", [",", "   "], ids=["only a comma", "only spaces"])
def test_spin_offs_file_skips_a_blank_row(tmp_path: Path, blank: str) -> None:
    """A row with nothing in it is ignored, not read as a mapping."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text(f"dst,src\nNEW,OLD\n{blank}\n", encoding="utf8")

    assert SpinOffHandler(spin_offs_file).cache == {"NEW": "OLD"}


def test_spin_offs_file_reads_its_columns_by_name(tmp_path: Path) -> None:
    """The header names the two columns in any order and letter case.

    A space around a name is not part of it. Read by position, the row would
    record ACME as spun off from NEWCO.
    """
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text("SRC,dst \nACME,NEWCO\n", encoding="utf8")

    assert SpinOffHandler(spin_offs_file).cache == {"NEWCO": "ACME"}


_WRONG_COLUMNS = (
    "This line must be the header, but it does not name the right columns:\n  "
)
_FIX_COLUMNS = (
    "Correct each name where it stands, so every value stays under its name; if "
    "this line is a row of data, add a header line above it instead. The header "
    "names these columns, once each, in any order:\n  dst,src"
)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        # Not read as a header with no rows under it, which is an empty file.
        pytest.param(
            "NEW,OLD\n",
            "This line must be the header, but it names none of the columns:\n"
            "  'NEW,OLD'\n"
            "If it is a row of data, add this header line above it, with the "
            "names in the order of its values. If it is the header, correct each "
            "name where it stands:\n  dst,src",
            id="one mapping and no header",
        ),
        # The header is the error, not the rows it makes too long.
        pytest.param(
            "dst\nNEW,OLD\n",
            f"{_WRONG_COLUMNS}'dst'\nMissing columns: 'src'.\n{_FIX_COLUMNS}",
            id="header with a column missing",
        ),
        # Not accepted with the last column of that name deciding the source.
        pytest.param(
            "dst,src,src\nNEW,OLD,OTHER\n",
            f"{_WRONG_COLUMNS}'dst,src,src'\nRepeated columns: 'src'.\n{_FIX_COLUMNS}",
            id="column named twice",
        ),
        # Escaped, or the line shown would look like the header it must be: a
        # zero-width space cannot be seen, and is not a space to ignore.
        pytest.param(
            "dst,src\u200b\nNEW,OLD\n",
            f"{_WRONG_COLUMNS}'dst,src\\u200b'\nMissing columns: 'src'. Unknown "
            f"columns: 'src\\u200b'.\n{_FIX_COLUMNS}",
            id="unseen character",
        ),
    ],
)
def test_spin_offs_file_reports_a_wrong_first_line(
    tmp_path: Path, content: str, message: str
) -> None:
    """The first line is checked as the header before any row is read."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text(content, encoding="utf8")

    with pytest.raises(ParsingError) as excinfo:
        SpinOffHandler(spin_offs_file)

    assert str(excinfo.value) == f"While parsing {spin_offs_file}, row 1: {message}"


def test_an_empty_spin_offs_file_holds_no_mappings(tmp_path: Path) -> None:
    """A file with nothing in it has no header to check, and is not an error."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.touch()

    assert SpinOffHandler(spin_offs_file).cache == {}


def test_spin_offs_file_refuses_two_sources_for_one_ticker(tmp_path: Path) -> None:
    """The first row's source is not dropped for the second's without a word."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text("dst,src\nNEW,OLD\nKID,MUM\nNEW,OTHER\n", encoding="utf8")

    with pytest.raises(
        ParsingError, match="NEW is spun off from OTHER here but from OLD on row 2"
    ) as excinfo:
        SpinOffHandler(spin_offs_file)

    assert excinfo.value.row_index == 4


def test_spin_offs_file_accepts_the_same_mapping_twice(tmp_path: Path) -> None:
    """A second row that says what the first did is not an error."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text("dst,src\nNEW,OLD\nNEW, OLD\n", encoding="utf8")

    assert SpinOffHandler(spin_offs_file).cache == {"NEW": "OLD"}


def test_spin_offs_file_ignores_spaces_around_a_ticker(tmp_path: Path) -> None:
    """Spaces typed beside the comma are not part of either ticker."""
    spin_offs_file = tmp_path / "spin_offs.csv"
    spin_offs_file.write_text("dst,src\n NEW , OLD \n", encoding="utf8")

    assert SpinOffHandler(spin_offs_file).cache == {"NEW": "OLD"}


def test_non_interactive_run_raises_clear_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a terminal the prompt is replaced by an actionable error.

    Nothing is read: piped input may be the transactions themselves.
    """

    def no_prompt(prompt: str) -> str:
        raise AssertionError("prompted without a terminal")

    spin_offs_file = tmp_path / "spin_offs.csv"
    handler = SpinOffHandler(spin_offs_file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr("builtins.input", no_prompt)

    with pytest.raises(InteractiveInputRequiredError) as excinfo:
        handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {"OLD": Position()})

    assert str(excinfo.value) == (
        "Cannot ask which stock NEW was spun off from on 2021-05-10: standard "
        "input is not a terminal (this also applies when piping transactions "
        f"via '-'). Add a 'NEW,<source>' row to {spin_offs_file} (header "
        "'dst,src') and rerun."
    )


def test_input_ending_at_the_prompt_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ending input at the prompt on a terminal is not called a missing terminal.

    `input` raises EOFError when Ctrl-D (Ctrl-Z then Enter on Windows) is
    pressed instead of an answer. OLD is held, so a ticker could have been
    entered.
    """

    def read_eof(prompt: str) -> str:
        raise EOFError

    spin_offs_file = tmp_path / "spin_offs.csv"
    handler = SpinOffHandler(spin_offs_file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", read_eof)

    with pytest.raises(InteractiveInputRequiredError) as excinfo:
        handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {"OLD": Position()})

    assert str(excinfo.value) == (
        "Input ended while asking which stock NEW was spun off from on "
        f"2021-05-10. Add a 'NEW,<source>' row to {spin_offs_file} "
        "(header 'dst,src') and rerun."
    )


@pytest.mark.parametrize("terminal", [False, True], ids=["no terminal", "input ended"])
def test_both_refusals_give_every_holding_with_shares(
    monkeypatch: pytest.MonkeyPatch, *, terminal: bool
) -> None:
    """The holdings are in order, and not cut to the ten the prompt shows.

    KKK is the eleventh. SOLD is left out: a holding sold out and then renamed
    stays in the portfolio with no shares.
    """

    def read_eof(prompt: str) -> str:
        raise EOFError

    held = tuple(letter * 3 for letter in "ABCDEFGHIJK")
    portfolio = {name: Position(Decimal(1)) for name in reversed(held)}
    portfolio["SOLD"] = Position(Decimal(0))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: terminal)
    monkeypatch.setattr("builtins.input", read_eof)

    with pytest.raises(InteractiveInputRequiredError) as excinfo:
        SpinOffHandler(None).get_spin_off_source("NEW", SPIN_OFF_DATE, portfolio)

    assert (excinfo.value.symbol, excinfo.value.date) == ("NEW", SPIN_OFF_DATE)
    assert excinfo.value.held == held


def test_interactive_prompt_uses_clear_spin_off_wording(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prompt identifies the new and original tickers in clear English."""
    prompts: list[str] = []

    def enter_source(prompt: str) -> str:
        prompts.append(prompt)
        return "OLD"

    handler = SpinOffHandler(tmp_path / "spin_offs.csv")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", enter_source)

    handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {"OLD": Position()})

    assert prompts == [
        (
            "For a spin-off, please enter the original ticker from which the new stock "
            "(symbol: NEW) was spun off on 2021-05-10: "
        )
    ]


@pytest.mark.parametrize(
    ("held", "listed"),
    [
        pytest.param(
            10,
            "Available choices: AAA, BBB, CCC, DDD, EEE, FFF, GGG, HHH, III, JJJ",
            id="ten holdings, all listed",
        ),
        pytest.param(
            11,
            "Available choices (first 10 of 11): AAA, BBB, CCC, DDD, EEE, FFF, "
            "GGG, HHH, III, JJJ",
            id="eleven holdings, ten listed",
        ),
        pytest.param(
            12,
            "Available choices (first 10 of 12): AAA, BBB, CCC, DDD, EEE, FFF, "
            "GGG, HHH, III, JJJ",
            id="twelve holdings, ten listed",
        ),
    ],
)
def test_a_ticker_not_held_lists_the_holdings_to_choose_from(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    held: int,
    listed: str,
) -> None:
    """After a ticker not held, the holdings are listed as plain tickers.

    They are comma-separated, at most ten. The holdings are AAA, BBB and so
    on, `held` of them, put in the portfolio in reverse so the listing has to
    sort them. Ten fit the list whole. Eleven is the first count the cap cuts:
    the first ten are AAA to JJJ, KKK is left out, and the label says the ten
    shown are out of 11. Of twelve, KKK and LLL are left out, out of 12.
    """
    tickers = [letter * 3 for letter in "ABCDEFGHIJKL"[:held]]
    portfolio: dict[str, Position] = {
        ticker: Position() for ticker in reversed(tickers)
    }
    answers = iter(["ACME", "AAA"])
    handler = SpinOffHandler(tmp_path / "spin_offs.csv")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    with caplog.at_level(logging.INFO):
        source = handler.get_spin_off_source("NEW", SPIN_OFF_DATE, portfolio)

    assert source == "AAA"
    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Available choices")
    ] == [listed]


def test_with_no_holdings_the_choices_read_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With nothing held, the choices line says none rather than ending blank.

    No answer can name a holding, so the prompt repeats until input ends,
    which stops the run.
    """
    answers = iter(["ACME"])

    def answer(prompt: str) -> str:
        if (reply := next(answers, None)) is None:
            raise EOFError
        return reply

    handler = SpinOffHandler(tmp_path / "spin_offs.csv")
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", answer)

    with caplog.at_level(logging.INFO), pytest.raises(InteractiveInputRequiredError):
        handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {})

    assert [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Available choices")
    ] == ["Available choices: none"]


def test_recording_spin_off_creates_missing_parent_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving a newly entered spin-off creates the file's parent directories."""
    spin_offs_file = tmp_path / "missing" / "nested" / "spin_offs.csv"
    handler = SpinOffHandler(spin_offs_file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "OLD")

    source = handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {"OLD": Position()})

    assert source == "OLD"
    content = spin_offs_file.read_text(encoding="utf8")
    assert content.splitlines() == ["dst,src", "NEW,OLD"]


@pytest.mark.parametrize(
    "locked",
    [
        pytest.param("out/spin_offs.csv", id="the file is read-only"),
        pytest.param("out", id="the file can be written but its folder cannot"),
    ],
)
def test_a_spin_offs_file_that_cannot_be_saved_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: str
) -> None:
    """A spin-offs file that cannot be saved stops the run with the reason.

    `locked` is made read-only. The new rows are written beside the file and
    moved into its place, so a folder that cannot be written to stops the save
    even where the file itself could be written.
    """
    monkeypatch.chdir(tmp_path)
    spin_offs_file = Path("out/spin_offs.csv")
    spin_offs_file.parent.mkdir()
    spin_offs_file.write_bytes(b"dst,src\r\nSPUN,FIRST\r\n")
    blocked = Path(locked)
    blocked.chmod(0o444 if blocked.is_file() else 0o555)
    handler = SpinOffHandler(spin_offs_file)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "OLD")
    try:
        if os.access(blocked, os.W_OK):
            pytest.skip("this user may write there all the same")

        with pytest.raises(CgtError) as raised:
            handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {"OLD": Position()})
    finally:
        blocked.chmod(0o755)

    assert str(raised.value) == (
        f"Cannot save spin-offs to {spin_offs_file}: Permission denied. Close the "
        "file if another program has it open, and check that it and its folder can "
        "be written to. To run without reading or saving this file, pass "
        "--spin-offs-file= with nothing after the = sign."
    )


def test_disabled_cache_error_asks_for_a_non_empty_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the cache disabled the error asks for a path to put the row in."""
    handler = SpinOffHandler(spin_offs_file=None)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    with pytest.raises(InteractiveInputRequiredError) as excinfo:
        handler.get_spin_off_source("NEW", SPIN_OFF_DATE, {})

    message = str(excinfo.value)
    assert "non-empty --spin-offs-file" in message
    assert "'NEW,<source>' row" in message
    # The disabled cache is never read, so its default path must not be named.
    assert str(DEFAULT_SPIN_OFF_FILE) not in message
