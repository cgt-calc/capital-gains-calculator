"""Tests for what an error tells a program that runs the calculation.

The program reads these details instead of the message. The messages stay with
the tests of each refusal, and a failed lookup's details with its service's.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, localcontext
import io
import logging
from pathlib import Path
import shutil
import sys
from typing import TYPE_CHECKING

import pytest

from cgt_calc import core
from cgt_calc.cli import main
from cgt_calc.core import CalculationRequest
from cgt_calc.core.exceptions import (
    CgtError,
    InteractiveInputRequiredError,
    InvalidTransactionError,
    ParsingError,
    QuantityNotPositiveError,
    Shortfall,
)

if TYPE_CHECKING:
    from collections.abc import Callable

TESTS = Path(__file__).resolve().parents[1]
RAW_HEADER = "date,action,symbol,quantity,price,fees,currency"
HEADER_WITH_FEE_ASSET = f"{RAW_HEADER},fee_symbol,fee_quantity"
RAW_FORMAT = "a RAW format file"


def _write(path: Path, *lines: str) -> Path:
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _stop(*inputs: Path, **options: Path) -> CgtError:
    """Load and prepare the inputs as another program does; return what stops it."""
    request = CalculationRequest(
        tax_year=2023, inputs=inputs, input_files=options, balance_check=False
    )
    with pytest.raises(CgtError) as error:
        core.prepare(request, core.load(request))
    return error.value


@pytest.mark.parametrize(
    ("lines", "share", "quantity", "row", "shortfall"),
    [
        pytest.param(
            [RAW_HEADER, "2023-06-01,SELL,AAA,10,5,0,GBP"],
            "AAA",
            "10",
            2,
            Shortfall(available=Decimal(0), wanted=None),
            id="nothing held",
        ),
        pytest.param(
            [
                RAW_HEADER,
                "2023-05-02,BUY,AAA,4,5,0,GBP",
                "2023-06-01,SELL,AAA,10,5,0,GBP",
            ],
            "AAA",
            "10",
            3,
            Shortfall(available=Decimal(4), wanted=Decimal(10)),
            id="too few held",
        ),
        # Nothing held is found before the quantity is checked, so the count
        # wanted is not known here, not even to be 0.
        pytest.param(
            [RAW_HEADER, "2023-06-01,SELL,AAA,0,5,0,GBP"],
            "AAA",
            "0",
            2,
            Shortfall(available=Decimal(0), wanted=None),
            id="none sold with nothing held",
        ),
        # The row buys BTC. What is short is the ETH that pays its fee.
        pytest.param(
            [HEADER_WITH_FEE_ASSET, "2023-06-01,BUY,BTC,1,100,2,GBP,ETH,0.01"],
            "ETH",
            "0.01",
            2,
            Shortfall(available=Decimal(0), wanted=None),
            id="fee paid in an asset not held",
        ),
    ],
)
def test_a_disposal_of_more_than_is_held_gives_the_counts_and_the_row(
    tmp_path: Path,
    lines: list[str],
    share: str,
    quantity: str,
    row: int,
    shortfall: Shortfall,
) -> None:
    """Zero available is a normal value, so a program tests for None instead."""
    raw_file = _write(tmp_path / "raw.csv", *lines)

    error = _stop(raw_file)

    # Not a subclass: --verbose prints the name.
    assert type(error) is InvalidTransactionError
    assert error.shortfall == shortfall
    transaction = error.transaction
    assert (transaction.symbol, transaction.quantity) == (share, Decimal(quantity))
    assert transaction.date == dt.date(2023, 6, 1)
    assert transaction.source is not None
    assert (transaction.source.file, transaction.source.row) == (raw_file, row)


@pytest.mark.parametrize(
    ("rows", "kind"),
    [
        pytest.param(
            ["2023-05-02,BUY,AAA,4,5,0,GBP", "2023-06-01,SELL,AAA,0,5,0,GBP"],
            QuantityNotPositiveError,
            id="none sold with some held",
        ),
        pytest.param(
            ["2023-06-01,GIFT,AAA,10,5,0,GBP"],
            InvalidTransactionError,
            id="gift with nothing held",
        ),
    ],
)
def test_another_refused_row_has_no_shortfall(
    tmp_path: Path, rows: list[str], kind: type[InvalidTransactionError]
) -> None:
    """The first is a count that cannot be meant, and a gift is not a sale."""
    error = _stop(_write(tmp_path / "raw.csv", RAW_HEADER, *rows))

    assert type(error) is kind
    assert error.shortfall is None


@pytest.mark.parametrize(
    ("rows", "held"),
    [
        # GONE is sold out before the spin-off. NEW is held already.
        pytest.param(
            [
                "2023-05-02,BUY,OLD,4,5,0,GBP",
                "2023-05-02,BUY,NEW,2,5,0,GBP",
                "2023-05-02,BUY,GONE,3,5,0,GBP",
                "2023-05-03,SELL,GONE,3,5,0,GBP",
            ],
            ("NEW", "OLD"),
            id="some held",
        ),
        pytest.param([], (), id="nothing held"),
    ],
)
def test_a_spin_off_with_no_known_source_gives_the_holdings_and_the_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[str],
    held: tuple[str, ...],
) -> None:
    """A program can then ask which holding NEW came from, as the prompt does."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    raw_file = _write(
        tmp_path / "raw.csv", RAW_HEADER, *rows, "2023-06-01,SPIN_OFF,NEW,1,0,0,GBP"
    )

    error = _stop(raw_file)

    assert isinstance(error, InteractiveInputRequiredError)
    assert (error.symbol, error.date) == ("NEW", dt.date(2023, 6, 1))
    assert error.held == held
    assert error.transaction is not None
    assert error.transaction.source is not None
    assert error.transaction.source.file == raw_file
    # The heading, then the rows above the spin-off.
    assert error.transaction.source.row == 2 + len(rows)


def test_each_file_that_is_no_export_is_given_with_its_own_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pairs follow the message, without its other problems or its advice.

    Most of the files are in a folder, and each pair names the file, not the
    folder that was given. Given among them are a good file twice, which is a
    conflict and not a file that cannot be read, and a PDF beside the Hargreaves
    Lansdown summary it belongs to, which is accepted. The other PDF is given
    first and comes last, as it waits until every summary is known.
    """
    monkeypatch.chdir(tmp_path)
    good = _write(Path("good.csv"), RAW_HEADER, "2023-05-02,BUY,AAA,4,5,0,GBP")
    summary = Path("hl/summary.csv")
    summary.parent.mkdir()
    shutil.copy2(TESTS / "hl/data/inputs/hl-transaction-summary.csv", summary)
    accepted = Path("hl/note.pdf")
    note = Path("note.pdf")
    for pdf in (accepted, note):
        pdf.write_bytes(b"%PDF-1.4\n")
    workbook = Path("book.xlsx")
    workbook.write_bytes(b"PK\x03\x04")
    folder = Path("folder")
    sharesight = TESTS / "sharesight/data/inputs"
    both = _write(
        folder / "both.csv",
        (sharesight / "All Trades Report - Test.csv").read_text(encoding="utf-8"),
        (sharesight / "Taxable Income Report - Test.csv").read_text(encoding="utf-8"),
    )
    empty = _write(folder / "empty.csv")
    # Text in neither UTF-8 nor Windows-1252, then in Windows-1252 only.
    neither = folder / "neither.csv"
    neither.write_bytes(b"\x81\n")
    pounds = folder / "pounds.csv"
    pounds.write_bytes(b"\xa35\n")
    spin_offs = _write(folder / "spin_offs.csv", "dst,src", "NEW,OLD")
    unknown = _write(folder / "unknown.csv", "a,b", "1,2")

    error = _stop(note, workbook, good, good, folder, summary, accepted)

    not_utf_8 = (
        "this file is not UTF-8 text. Save it as UTF-8, or use the original file "
        "if another program re-saved it."
    )
    before_the_conflict = [
        (
            workbook,
            (
                "book.xlsx is a spreadsheet workbook. Save the worksheet as a CSV file "
                "and pass that."
            ),
        ),
    ]
    after_it = [
        (
            both,
            (
                "folder/both.csv matches more than one format: a Sharesight All Trades "
                "Report, a Sharesight Taxable Income Report."
            ),
        ),
        (
            empty,
            (
                "folder/empty.csv is empty, so cgt-calc cannot tell which broker it is "
                "from."
            ),
        ),
        (neither, f"While parsing {neither}: {not_utf_8}"),
        (pounds, f"While parsing {pounds}: {not_utf_8}"),
        (
            spin_offs,
            (
                "folder/spin_offs.csv is a spin-offs file, not a broker export: move it "
                "out of folder and pass it with --spin-offs-file."
            ),
        ),
        (unknown, "folder/unknown.csv is not recognised."),
        (
            note,
            (
                "note.pdf is a PDF. cgt-calc reads a PDF only as a Hargreaves Lansdown "
                "contract note, in the folder of the Transaction Summary passed with it."
            ),
        ),
    ]
    # Read by name, as a program does: a named tuple equals any tuple of its values.
    rejected = [(item.path, item.reason) for item in error.rejected_inputs]
    assert rejected == [*before_the_conflict, *after_it]
    assert str(error).splitlines() == [
        "cgt-calc cannot use every INPUT:",
        *(f"  {reason}" for _, reason in before_the_conflict),
        "  good.csv is given twice, by good.csv and by good.csv. Give each file once.",
        *(f"  {reason}" for _, reason in after_it),
        (
            "  cgt-calc recognises an export by its column headings, so a file from a "
            "report or broker it does not read, or one without its heading row, is not "
            "recognised. If a file is from a supported broker, pass it with that "
            "broker's option (see cgt-calc --help): its reader then says what it "
            "expected. See https://cgt-calc.uk/brokers/"
        ),
        (
            "  cgt-calc does not guess: pass such a file with the option for the broker "
            "it came from, or keep one export per file."
        ),
    ]


@pytest.mark.parametrize(
    ("inputs", "options", "problem"),
    [
        pytest.param(
            ["good.csv", "good.csv"],
            {},
            "good.csv is given twice, by good.csv and by good.csv.",
            id="given twice",
        ),
        pytest.param(
            ["good.csv", "other.csv"],
            {},
            f"good.csv and other.csv are each {RAW_FORMAT}, and cgt-calc reads one",
            id="two of a format read once",
        ),
        pytest.param(
            ["good.csv"],
            {"raw_file": "other.csv"},
            f"good.csv is {RAW_FORMAT}, but --raw-file already gives that input.",
            id="an option already gives it",
        ),
        pytest.param(
            ["none"],
            {},
            "none holds no CSV or JSON file,",
            id="folder without an export",
        ),
        pytest.param(
            ["folder"],
            {},
            "folder/export.csv is a folder, a broken link or something else",
            id="folder entry that is not a file",
        ),
    ],
)
def test_inputs_that_only_conflict_reject_no_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inputs: list[str],
    options: dict[str, str],
    problem: str,
) -> None:
    """Every file here can be read, or the problem is a folder's."""
    monkeypatch.chdir(tmp_path)
    for name in ("good.csv", "other.csv"):
        _write(Path(name), RAW_HEADER, f"2023-05-02,BUY,{name[0]},4,5,0,GBP")
    Path("none").mkdir()
    Path("folder/export.csv").mkdir(parents=True)

    error = _stop(
        *map(Path, inputs), **{name: Path(file) for name, file in options.items()}
    )

    assert str(error).startswith(f"cgt-calc cannot use every INPUT:\n  {problem}")
    assert error.rejected_inputs == ()


@pytest.mark.parametrize(
    ("export", "others"),
    [
        pytest.param(
            "trading212/data/2024/inputs/transactions.csv",
            (),
            id="format read from a folder",
        ),
        pytest.param(
            "schwab/data/schwab_transactions.csv",
            ("schwab/data/2023/transactions.csv",),
            id="format whose files are read together",
        ),
    ],
)
def test_an_export_that_must_be_saved_first_is_not_rejected(
    monkeypatch: pytest.MonkeyPatch, export: str, others: tuple[str, ...]
) -> None:
    """The export can be read. Only standard input is wrong for it."""
    text = (TESTS / export).read_text(encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))

    error = _stop(Path("-"), *(TESTS / other for other in others))

    assert str(error).endswith("save it to a file and pass that.")
    assert error.rejected_inputs == ()


def test_a_bad_row_in_a_recognised_export_rejects_no_file(tmp_path: Path) -> None:
    """The file is an export. The error already names it, and the row."""
    raw_file = _write(tmp_path / "raw.csv", RAW_HEADER, "2023-05-02,BUY,AAA,4")

    error = _stop(raw_file)

    assert isinstance(error, ParsingError)
    assert (error.file, error.row_index) == (raw_file, 2)
    assert error.rejected_inputs == ()


@pytest.mark.parametrize("verbose", [False, True], ids=["plain", "verbose"])
@pytest.mark.parametrize(
    ("make", "name", "message"),
    [
        pytest.param(
            lambda path: _write(path, RAW_HEADER, "2023-06-01,SELL,AAA,10,5,0,GBP"),
            "InvalidTransactionError",
            "Tried to sell AAA on 2023-06-01, but no AAA is held.",
            id="shortfall",
        ),
        pytest.param(
            lambda path: _write(path, "a,b", "1,2"),
            "CgtError",
            "cgt-calc cannot use every INPUT:\n  in.csv is not recognised.",
            id="rejected input",
        ),
    ],
)
def test_the_command_line_names_the_same_error_as_before(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    make: Callable[[Path], Path],
    name: str,
    message: str,
    *,
    verbose: bool,
) -> None:
    """--verbose prints the error's class, so a new class would change its output."""
    monkeypatch.chdir(tmp_path)
    make(Path("in.csv"))
    caches = ("exchange-rates", "isin-translation", "spin-offs")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            *("cgt-calc", "--year", "2023", "--no-report", "--no-balance-check"),
            *(f"--{cache}-file=" for cache in caches),
            *(["--verbose"] if verbose else []),
            "in.csv",
        ],
    )
    root = logging.getLogger()
    level = root.level
    try:
        # main() makes accidental float arithmetic fail for the whole process.
        with localcontext():
            status = main()
    finally:
        # --verbose lowers it for the whole process, not only this run.
        root.setLevel(level)

    assert status == 1
    err = capsys.readouterr().err
    if verbose:
        assert f"\ncgt_calc.core.exceptions.{name}: {message}" in err
    else:
        assert f"ERROR: {message}" in err
        assert "Traceback" not in err
