"""Tests for `core.inspect`, which describes files without calculating.

The counts and dates are counted by hand from the rows of each file. What each
reader accepts and how it words a refusal stay with its broker's own tests:
here a refusal has to reach the right file's answer, unchanged.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import threading
from typing import TYPE_CHECKING

import pytest

from cgt_calc import core
from cgt_calc.core import CalculationRequest, InspectedFile
from cgt_calc.core.parsers.schwab import SchwabParser
from tests.hl.test_hl import _create_buy_pdf, _create_sell_pdf

if TYPE_CHECKING:
    from collections.abc import Callable

TESTS = Path(__file__).resolve().parents[1]
SCHWAB = TESTS / "schwab" / "data"
AWARDS = SCHWAB / "equity_award"
MSSB = TESTS / "morgan_stanley" / "data"
SHARESIGHT = TESTS / "sharesight" / "data" / "inputs"
T212 = TESTS / "trading212" / "data"
RAW = TESTS / "raw" / "data"
HL_SUMMARY = TESTS / "hl" / "data" / "inputs" / "hl-transaction-summary.csv"

HISTORY = "Charles Schwab transaction history"
AWARD_EXPORT = "a Charles Schwab Equity Awards export"
PRICES_ONLY = "a Charles Schwab Equity Awards export that only prices vests"
RAW_KIND = "a RAW format file"
T212_KIND = "a Trading 212 export"
SUMMARY_KIND = "a Hargreaves Lansdown Transaction Summary"
POSSIBLE_NOTE = "a possible Hargreaves Lansdown contract note"
UNREAD = "a Morgan Stanley report cgt-calc does not read"

RAW_HEADER = "date,action,symbol,quantity,price,fees,currency\n"
RAW_BUY = "2023-05-02,BUY,FOO,3,2,0,USD\n"
SCHWAB_HEADER = "Date,Action,Symbol,Description,Price,Quantity,Fees & Comm,Amount\n"
PRICES_HEADER = "Date,Action,Symbol,Quantity,AwardId,FairMarketValuePrice\n"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test whose description of a file connects to anything."""

    def refuse(*args: object) -> None:
        raise AssertionError(f"inspect opened a connection: {args}")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _describe(path: Path) -> InspectedFile:
    """Describe one file, given alone."""
    (described,) = core.inspect([path])
    assert described.path == path
    # Every answer is one or the other: a count, or why there is none.
    assert (described.transactions is None) == (described.reason is not None)
    if described.reason is not None:
        assert described.first_date is None
        assert described.last_date is None
    return described


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _edited(source: Path, target: Path, old: str, new: str) -> Path:
    """Copy `source` to `target` with the first `old` replaced."""
    text = source.read_text(encoding="utf-8")
    assert old in text
    return _write(target, text.replace(old, new, 1))


def _hl_folder(folder: Path) -> tuple[Path, Path, Path]:
    """Put a summary and the two contract notes it names in a folder."""
    folder.mkdir()
    summary = Path(shutil.copy(HL_SUMMARY, folder))
    buy, sell = folder / "B302087054_BOUGHT.pdf", folder / "S302087055_SOLD.pdf"
    _create_buy_pdf(str(buy))
    _create_sell_pdf(str(sell))
    return summary, buy, sell


@pytest.mark.parametrize(
    ("file", "broker", "kind", "transactions", "first", "last"),
    [
        # 18 rows, and a dividend's withheld tax becomes a row of its own twice.
        pytest.param(
            TESTS / "freetrade/data/transactions.csv",
            "Freetrade",
            "a Freetrade export",
            20,
            "2021-12-13",
            "2024-01-16",
            id="Freetrade",
        ),
        pytest.param(
            TESTS / "interactive_brokers/data/test_basic.csv",
            "Interactive Brokers",
            "an Interactive Brokers Transaction History",
            13,
            "2025-01-01",
            "2025-11-30",
            id="Interactive Brokers",
        ),
        pytest.param(
            MSSB / "Releases Report.csv",
            "Morgan Stanley",
            "a Morgan Stanley Releases Report",
            2,
            "2021-03-25",
            "2023-03-25",
            id="Morgan Stanley releases",
        ),
        # The note below the four rows is not one.
        pytest.param(
            MSSB / "Withdrawals Report.csv",
            "Morgan Stanley",
            "a Morgan Stanley Withdrawals Report",
            4,
            "2021-04-01",
            "2023-02-09",
            id="Morgan Stanley withdrawals",
        ),
        pytest.param(
            RAW / "test_data.csv",
            "RAW format",
            RAW_KIND,
            16,
            "2022-05-03",
            "2023-02-09",
            id="RAW",
        ),
        # An EXCHANGE row is one transaction, though it moves two assets.
        pytest.param(
            RAW / "test_data_exchange.csv",
            "RAW format",
            RAW_KIND,
            6,
            "2024-05-01",
            "2025-01-10",
            id="RAW exchanges",
        ),
        pytest.param(
            TESTS / "spouse/data/sender.csv",
            "RAW format",
            RAW_KIND,
            4,
            "2023-05-10",
            "2024-07-01",
            id="RAW transfer to a spouse",
        ),
        pytest.param(
            TESTS / "spouse/data/recipient.csv",
            "RAW format",
            RAW_KIND,
            2,
            "2024-06-15",
            "2024-09-01",
            id="RAW transfer from a spouse",
        ),
        # 16 rows, less the two that only move the account to another company.
        pytest.param(
            TESTS / "revolut/data/transactions.csv",
            "Revolut",
            "a Revolut account statement",
            14,
            "2021-01-04",
            "2026-03-26",
            id="Revolut",
        ),
        pytest.param(
            SCHWAB / "schwab_transactions.csv",
            "Charles Schwab",
            HISTORY,
            13,
            "2016-03-01",
            "2021-02-03",
            id="Schwab history",
        ),
        # The two rows of the merger count apart, though they are one sale.
        pytest.param(
            SCHWAB / "cash_merger/transactions.csv",
            "Charles Schwab",
            HISTORY,
            6,
            "2016-03-01",
            "2021-03-02",
            id="Schwab history with a cash merger",
        ),
        # Its vests have no price: only the award export beside it states one.
        pytest.param(
            SCHWAB / "lapse_pricing/transactions.csv",
            "Charles Schwab",
            HISTORY,
            8,
            "2023-05-01",
            "2024-02-06",
            id="Schwab history with vests",
        ),
        # The expired and assigned options count apart from their grants.
        pytest.param(
            SCHWAB / "options/transactions.csv",
            "Charles Schwab",
            HISTORY,
            7,
            "2024-04-29",
            "2024-06-21",
            id="Schwab history with options",
        ),
        pytest.param(
            AWARDS / "schwab_equity_award_v1.json",
            "Charles Schwab",
            AWARD_EXPORT,
            4,
            "2022-04-25",
            "2022-11-16",
            id="Schwab awards, first JSON schema",
        ),
        # Nine rows, less the Journal. A deposit is dated by its vest.
        pytest.param(
            AWARDS / "schwab_equity_award_v2.json",
            "Charles Schwab",
            AWARD_EXPORT,
            8,
            "2023-04-25",
            "2024-07-12",
            id="Schwab awards JSON",
        ),
        pytest.param(
            AWARDS / "schwab_equity_award_v2.csv",
            "Charles Schwab",
            AWARD_EXPORT,
            8,
            "2023-04-25",
            "2024-07-12",
            id="Schwab awards CSV",
        ),
        pytest.param(
            SCHWAB / "lapse_pricing/awards.json",
            "Charles Schwab",
            PRICES_ONLY,
            0,
            None,
            None,
            id="Schwab awards JSON that only prices vests",
        ),
        pytest.param(
            SCHWAB / "rsu_settlement/awards.csv",
            "Charles Schwab",
            PRICES_ONLY,
            0,
            None,
            None,
            id="Schwab awards CSV that only prices vests",
        ),
        pytest.param(
            SHARESIGHT / "All Trades Report - Test.csv",
            "Sharesight",
            "a Sharesight All Trades Report",
            13,
            "2019-08-01",
            "2020-11-03",
            id="Sharesight trades",
        ),
        # Two dividends, and the tax withheld from the foreign one.
        pytest.param(
            SHARESIGHT / "Taxable Income Report - Test.csv",
            "Sharesight",
            "a Sharesight Taxable Income Report",
            3,
            "2020-10-10",
            "2020-11-10",
            id="Sharesight income",
        ),
        # The dividend's withheld tax is a cell, not a row: 8 rows, 8 counted.
        pytest.param(
            T212 / "2020/from_2020-09-11_to_2021-04-02.csv",
            "Trading 212",
            T212_KIND,
            8,
            "2020-06-24",
            "2021-04-02",
            id="Trading 212",
        ),
        # One half of FOO's split, and both halves of BAR's.
        pytest.param(
            T212 / "splits/inputs/from_2024-06-10_to_2025-04-05.csv",
            "Trading 212",
            T212_KIND,
            5,
            "2024-06-10",
            "2024-10-02",
            id="Trading 212 splits",
        ),
        # The rows of the cash table: the investment table repeats the trades.
        pytest.param(
            TESTS / "vanguard/data/cash_investment_report.csv",
            "Vanguard",
            "a Vanguard report",
            17,
            "2022-03-08",
            "2022-10-02",
            id="Vanguard",
        ),
    ],
)
def test_an_export_is_described_by_its_own_rows(
    file: Path,
    broker: str,
    kind: str,
    transactions: int,
    first: str | None,
    last: str | None,
) -> None:
    """The broker, what the file is, how much it holds and the days it covers."""
    assert _describe(file) == InspectedFile(
        path=file,
        broker=broker,
        kind=kind,
        transactions=transactions,
        first_date=dt.date.fromisoformat(first) if first else None,
        last_date=dt.date.fromisoformat(last) if last else None,
        reason=None,
    )


@pytest.mark.parametrize(
    ("rows", "transactions", "day"),
    [
        # A calculation cancels the two against each other and is left with none.
        pytest.param(
            "01/10/2023,Cancel Buy,FOO,FOO,$10,100,,$1000\n"
            "01/10/2023,Buy,FOO,FOO,$10,100,,-$1000\n",
            2,
            "2023-01-10",
            id="cancelled purchase",
        ),
        # The vest is taxed as of the 15th, but Schwab's row is of the 18th.
        pytest.param(
            "08/18/2023 as of 08/15/2023,Stock Plan Activity,FOO,FOO,,200,,\n",
            1,
            "2023-08-18",
            id="vest posted later",
        ),
        pytest.param("", 0, None, id="headings with no rows"),
    ],
)
def test_a_schwab_history_is_described_as_schwab_states_it(
    tmp_path: Path, rows: str, transactions: int, day: str | None
) -> None:
    """Its rows and the dates it posted them, before anything is worked out."""
    described = _describe(_write(tmp_path / "history.csv", SCHWAB_HEADER + rows))

    date = dt.date.fromisoformat(day) if day else None
    assert (described.transactions, described.first_date, described.last_date) == (
        transactions,
        date,
        date,
    )


@pytest.mark.parametrize(
    "report", ["Releases Net Shares Report.csv", "Withdrawal Wire Report.csv"]
)
def test_a_report_that_is_not_read_says_so_and_what_it_is(report: str) -> None:
    """The command line skips these two; their rows are in the other reports."""
    file = MSSB / report

    assert _describe(file) == InspectedFile(
        file,
        "Morgan Stanley",
        UNREAD,
        reason=f"{file.as_posix()} is {UNREAD}.",
    )


@pytest.mark.parametrize(
    ("source", "name"),
    [
        (MSSB / "Withdrawals Report.csv", "download.csv"),
        (SHARESIGHT / "Taxable Income Report - Test.csv", "income.csv"),
    ],
    ids=["Morgan Stanley", "Sharesight"],
)
def test_a_renamed_report_is_described_as_under_its_own_name(
    tmp_path: Path, source: Path, name: str
) -> None:
    """A folder option goes by the name; here the contents say which report it is."""
    renamed = Path(shutil.copy(source, tmp_path / name))

    original, copy = core.inspect([source, renamed])

    assert copy.transactions is not None
    assert copy.kind == original.kind
    assert copy.transactions == original.transactions


# What each action needs, as the first pass refuses it. The price of a vest, a
# spin-off and a transfer to a spouse comes from elsewhere or is not used. A RAW
# row's amount is its quantity times its price, so a row that needs an amount
# needs both. A split states only how many shares it added or took away.
NEEDS = {
    "BUY": {"symbol", "quantity above 0", "price"},
    "SELL": {"symbol", "quantity above 0", "price"},
    "REINVEST_SHARES": {"symbol", "quantity above 0", "price"},
    "CASH_MERGER": {"symbol", "quantity above 0", "price"},
    "FULL_REDEMPTION": {"symbol", "quantity above 0", "price"},
    "TRANSFER_FROM_SPOUSE": {"symbol", "quantity above 0", "price"},
    "GIFT": {"symbol", "quantity above 0", "price"},
    "GIFT_UNCONNECTED": {"symbol", "quantity above 0", "price"},
    "STOCK_ACTIVITY": {"symbol", "quantity above 0"},
    "SPIN_OFF": {"symbol", "quantity above 0"},
    "TRANSFER_TO_SPOUSE": {"symbol", "quantity above 0"},
    "UNCLASSIFIED_GIFT": {"symbol", "quantity above 0"},
    "DIVIDEND": {"symbol", "quantity", "price"},
    "DIVIDEND_TAX": {"symbol", "quantity", "price"},
    "CAPITAL_GAIN": {"symbol", "quantity", "price"},
    "STOCK_SPLIT": {"symbol", "quantity"},
    "INTEREST": {"quantity", "price"},
    "INTEREST_TAX": {"quantity", "price"},
    "TRANSFER": {"quantity", "price"},
    "ADJUSTMENT": {"quantity", "price"},
    "WIRE_FUNDS_RECEIVED": {"quantity", "price"},
    "FEE": {"symbol", "quantity", "price"},
}


@pytest.mark.parametrize("action", NEEDS)
def test_a_row_without_a_value_it_needs_is_refused(tmp_path: Path, action: str) -> None:
    """The reason names the file, the row and the first blank cell.

    A calculation refuses the same rows, but only once every file is loaded.
    The second row is the broken one, so the row number has to be its own.
    """
    # RAW takes a fee or the tax withheld as a negative price.
    price = "-2" if action in {"DIVIDEND_TAX", "INTEREST_TAX", "FEE"} else "2"
    if action == "STOCK_SPLIT":
        price = "0"  # A calculation refuses a split with a price.
    reasons = {}
    for blank, cells in {
        "none": f"FOO,3,{price}",
        "symbol": f"  ,3,{price}",
        "quantity": f"FOO,,{price}",
        "price": "FOO,3,",
        "zero price": "FOO,3,0",
    }.items():
        file = _write(
            tmp_path / f"{blank}.csv",
            f"{RAW_HEADER}{RAW_BUY}2023-05-03,{action},{cells},0,USD\n",
        )
        described = _describe(file)
        assert (described.broker, described.kind) == ("RAW format", RAW_KIND)
        if described.reason is not None:
            start = f"While parsing {file}, row 3: The "
            assert described.reason.startswith(start)
            reasons[blank] = described.reason.removesuffix(".").split(" has no ")[1]

    assert set(reasons.values()) == NEEDS[action]
    # Zero is a value, and each blank cell is named by its own reason.
    assert all(value.startswith(blank) for blank, value in reasons.items())


@pytest.mark.parametrize(
    ("source", "old", "new", "problem"),
    [
        # The price is worked out from the total, so the total is what is missing.
        pytest.param(
            T212 / "2020/from_2020-09-11_to_2021-04-02.csv",
            ",8.07,",
            ",,",
            ", row 3: The Buy of 2020-06-24 has no amount.",
            id="Trading 212 total",
        ),
        pytest.param(
            SCHWAB / "schwab_transactions.csv",
            "VUAG INC,$30.2,30.5",
            "VUAG INC,,30.5",
            ", row 4: The Buy of 2020-07-02 has no price.",
            id="Schwab price",
        ),
        # Schwab's reader keeps the spaces, which name no share.
        pytest.param(
            SCHWAB / "schwab_transactions.csv",
            "Buy,VUAG,VUAG INC,$30.2",
            "Buy,  ,VUAG INC,$30.2",
            ", row 4: The Buy of 2020-07-02 has no symbol.",
            id="Schwab symbol of spaces",
        ),
        # Without its other half, the merger has no quantity to be sold.
        pytest.param(
            SCHWAB / "cash_merger/transactions.csv",
            "03/02/2021,Cash Merger Adj,FOO,FOO INC,,-100,,\n",
            "",
            ", row 2: The Cash merger of 2021-03-02 has no quantity above 0.",
            id="Schwab half of a merger",
        ),
        # The reader takes null for 0, and an award export has no row to name.
        pytest.param(
            AWARDS / "schwab_equity_award_v2.json",
            '"Quantity": "13.6"',
            '"Quantity": null',
            ": The Stock activity of 2023-09-25 has no quantity above 0.",
            id="Schwab award quantity",
        ),
        # The reader joins the two cells, so the symbol itself is never blank.
        pytest.param(
            SHARESIGHT / "All Trades Report - Test.csv",
            "NYSE,BAR,BAR Inc,Buy",
            ",BAR,BAR Inc,Buy",
            ", row 8: The Buy of 2020-10-02 has no symbol.",
            id="Sharesight market",
        ),
        pytest.param(
            SHARESIGHT / "All Trades Report - Test.csv",
            "NYSE,BAR,BAR Inc,Buy",
            "NYSE,,BAR Inc,Buy",
            ", row 8: The Buy of 2020-10-02 has no symbol.",
            id="Sharesight code",
        ),
    ],
)
def test_a_cell_blanked_in_a_broker_export_is_named(
    tmp_path: Path, source: Path, old: str, new: str, problem: str
) -> None:
    """Checked after the reader has worked out what it can from the other cells."""
    file = _edited(source, tmp_path / "export.csv", old, new)

    assert _describe(file).reason == f"While parsing {file}{problem}"


@pytest.mark.parametrize(
    ("rows", "problem"),
    [
        pytest.param(
            "2023-05-02,BUY,FOO,3,2,0\n",
            "row 2: This row has 6 columns, not 7:\n  2023-05-02,BUY,FOO,3,2,0",
            id="short row",
        ),
        pytest.param(
            f"{RAW_BUY}2023-05-03,SELL,FOO,3,2,0,USD,x\n",
            "row 3: This row has 8 columns, not 7:\n  2023-05-03,SELL,FOO,3,2,0,USD,x",
            id="long row",
        ),
        pytest.param(
            "2023-05-02,BUY,FOO,3,2,0,USD,x\n2023-05-03,SELL,FOO,3,2,0,USD,y,z\n",
            "row 2: This row has 8 columns, not 7:\n  2023-05-02,BUY,FOO,3,2,0,USD,x",
            id="two long rows",
        ),
    ],
)
def test_a_reader_s_own_refusal_is_given_as_it_is(
    tmp_path: Path, rows: str, problem: str
) -> None:
    """The file is still named as what it is, without a count of the rows before."""
    file = _write(tmp_path / "raw.csv", RAW_HEADER + rows)

    assert _describe(file) == InspectedFile(
        file, "RAW format", RAW_KIND, reason=f"While parsing {file}, {problem}"
    )


def test_a_consolidation_states_the_shares_lost(tmp_path: Path) -> None:
    """The guide gives a negative quantity for one, so it is not a missing value."""
    split = "2023-05-03,STOCK_SPLIT,FOO,-2,0,0,USD\n"
    file = _write(tmp_path / "raw.csv", RAW_HEADER + RAW_BUY + split)

    assert _describe(file).transactions == 2


def _changed_award(folder: Path, change: Callable[[dict[str, object]], object]) -> Path:
    """Write the award JSON with something else in place of its deposit."""
    export = json.loads(
        (AWARDS / "schwab_equity_award_v2.json").read_text(encoding="utf-8")
    )
    export["Transactions"][3] = change(export["Transactions"][3])
    return _write(folder / "awards.json", json.dumps(export))


def _null_details(folder: Path) -> Path:
    """Write an award JSON whose deposit has null where its lots should be."""
    return _changed_award(folder, lambda row: row | {"TransactionDetails": None})


def _no_action(folder: Path) -> Path:
    """Write an award JSON with a transaction that does not say what it is."""
    return _changed_award(
        folder, lambda row: {name: row[name] for name in row if name != "Action"}
    )


def _text_for_a_transaction(folder: Path) -> Path:
    """Write an award JSON with a word where a transaction should be."""
    return _changed_award(folder, lambda _: "Deposit")


def _oversized_cell(folder: Path) -> Path:
    """Write award prices with a cell longer than Python's CSV reader takes."""
    cell = "x" * (csv.field_size_limit() + 1)
    rows = f"08/15/2023,Lapse,{cell},4,,\n,,,,1,$5\n"
    return _write(folder / "awards.csv", PRICES_HEADER + rows)


def _zero_currency_trade(folder: Path) -> Path:
    """Write a Sharesight report whose crypto purchase divides its value by 0."""
    return _edited(
        SHARESIGHT / "All Trades Report - Test.csv",
        folder / "trades.csv",
        "Buy,01/08/2019,1,",
        "Buy,01/08/2019,0,",
    )


def _malformed_note(folder: Path) -> Path:
    """Put a contract note whose page has a broken size beside its summary."""
    summary, _, sell = _hl_folder(folder / "hl")
    size = b"/MediaBox [ 0 0 612 792 ]"
    note = sell.read_bytes()
    assert size in note
    sell.write_bytes(note.replace(size, size + b" /ArtBox [ 0 0 612 /A ]"))
    return summary


def _note_that_is_a_folder(folder: Path) -> Path:
    """Put a folder named as a contract note beside its summary."""
    summary, _, sell = _hl_folder(folder / "hl")
    sell.unlink()
    sell.mkdir()
    return summary


@pytest.mark.parametrize(
    ("make", "broker", "kind"),
    [
        (_null_details, "Charles Schwab", AWARD_EXPORT),
        (_no_action, "Charles Schwab", AWARD_EXPORT),
        (_text_for_a_transaction, "Charles Schwab", AWARD_EXPORT),
        (_oversized_cell, "Charles Schwab", AWARD_EXPORT),
        (_zero_currency_trade, "Sharesight", "a Sharesight All Trades Report"),
        (_malformed_note, "Hargreaves Lansdown", SUMMARY_KIND),
        (_note_that_is_a_folder, "Hargreaves Lansdown", SUMMARY_KIND),
    ],
    ids=[
        "TypeError",
        "KeyError",
        "AttributeError",
        "csv.Error",
        "DivisionByZero",
        "MalformedPDFException",
        "OSError",
    ],
)
def test_a_python_error_from_a_reader_becomes_a_plain_reason(
    tmp_path: Path,
    make: Callable[[Path], Path],
    broker: str,
    kind: str,
) -> None:
    """A malformed file is the file's problem, and must not stop the others."""
    file = make(tmp_path)

    broken, good = core.inspect([file, RAW / "test_data.csv"])

    assert broken == InspectedFile(
        file,
        broker,
        kind,
        reason=f"{file.as_posix()} is {kind}, but cgt-calc cannot read what it holds.",
    )
    assert good.transactions == 16


@pytest.mark.parametrize(
    ("rows", "problem"),
    [
        pytest.param(
            "08/15/2023,Lapse,,4,,\n,,,,1,$5\n",
            "row 2: This award has no Symbol, so its price cannot be used.",
            id="vest without a symbol",
        ),
        # The price is on the second of the award's two rows.
        pytest.param(
            "08/15/2023,Lapse,FOO,4,,\n,,,,1,\n",
            "row 3: This award of FOO has no FairMarketValuePrice.",
            id="vest without a price",
        ),
        pytest.param(
            "08/15/2023,Journal,,4,,\n,,,,1,$5\n",
            "row 2: This award has no Symbol, so its price cannot be used.",
            id="price without a symbol",
        ),
        pytest.param(
            "08/15/2023,Journal,,,,\n,,,,1,\n", None, id="cash row with neither"
        ),
        pytest.param(
            "08/15/2023,Journal,FOO,,,\n,,,,1,\n", None, id="cash row without a price"
        ),
    ],
)
def test_a_file_that_only_prices_vests_has_to_price_each(
    tmp_path: Path, rows: str, problem: str | None
) -> None:
    """A calculation leaves such a row out, and stops only if a vest needs it.

    Each file also holds a vest it does price, which stays in no later answer:
    the prices are kept on the parser's class while the file is read.
    """
    priced = "08/16/2023,Lapse,FOO,4,,\n,,,,2,$6\n"
    file = _write(tmp_path / "awards.csv", PRICES_HEADER + priced + rows)
    # The unpriced rows come second, after the two of the vest that is priced.
    if problem is not None:
        number = int(problem[4])
        problem = f"While parsing {file}, row {number + 2}{problem[5:]}"

    described = _describe(file)

    assert described.reason == problem
    assert described.kind == (PRICES_ONLY if problem is None else AWARD_EXPORT)
    assert SchwabParser.awards_prices.award_prices == {}


def test_a_price_file_without_an_action_column_may_leave_out_a_price(
    tmp_path: Path,
) -> None:
    """Nothing says whether the row is a vest, so only a lost price is refused."""
    file = _write(
        tmp_path / "awards.csv",
        "Date,Symbol,Quantity,AwardId,FairMarketValuePrice\n08/15/2023,FOO,4,,\n"
        ",,,1,\n",
    )

    assert _describe(file) == InspectedFile(file, "Charles Schwab", PRICES_ONLY, 0)


def test_a_symbol_that_is_a_number_in_an_award_export_is_one(tmp_path: Path) -> None:
    """A calculation reads such a file, so its eight transactions count."""
    file = _edited(
        AWARDS / "schwab_equity_award_v2.json",
        tmp_path / "awards.json",
        '"Symbol": "GOOG"',
        '"Symbol": 5',
    )

    assert _describe(file).transactions == 8


def test_the_answers_do_not_depend_on_what_was_read_before(tmp_path: Path) -> None:
    """Neither the other files, their order nor an earlier load changes one.

    A complete award export prices no vest, so while its state is left behind
    the history of vests beside it cannot be read. The load leaves it so.
    """
    broken = _write(tmp_path / "broken.csv", RAW_HEADER + "2023-05-02,BUY,FOO\n")
    awards = AWARDS / "schwab_equity_award_v2.json"
    files = [awards, broken, SCHWAB / "lapse_pricing/transactions.csv", HL_SUMMARY]
    alone = [_describe(file) for file in files]
    assert [file.transactions for file in alone] == [8, None, 8, None]

    core.load(
        CalculationRequest(
            tax_year=2023, inputs=(SCHWAB / "schwab_transactions.csv", awards)
        )
    )

    assert list(core.inspect(files[2:])) == alone[2:]
    assert list(core.inspect(files)) == alone
    assert list(core.inspect(files[::-1])) == alone[::-1]
    assert not SchwabParser.awards_prices.from_complete_export


def test_every_path_given_has_its_own_answer_in_its_place(tmp_path: Path) -> None:
    """A repeat is described again: whether it may be given twice is for `load`."""
    good = RAW / "test_data.csv"
    missing = tmp_path / "missing.csv"
    unknown = _write(tmp_path / "unknown.csv", "a,b\n1,2\n")

    described = core.inspect([good, missing, good, unknown])

    assert [file.path for file in described] == [good, missing, good, unknown]
    assert described[1] == InspectedFile(
        missing, reason=f"path does not exist: '{missing}'"
    )
    assert described[0] == described[2] == _describe(good)
    # Without the command line's advice on what to pass instead.
    assert described[3] == InspectedFile(
        unknown, reason=f"{unknown.as_posix()} is not recognised."
    )


def test_a_file_of_two_formats_is_neither(tmp_path: Path) -> None:
    """The reason names both, without the command line's advice on its options."""
    file = _write(
        tmp_path / "both.csv",
        (SHARESIGHT / "All Trades Report - Test.csv").read_text(encoding="utf-8")
        + (SHARESIGHT / "Taxable Income Report - Test.csv").read_text(encoding="utf-8"),
    )

    assert _describe(file) == InspectedFile(
        file,
        reason=f"{file.as_posix()} matches more than one format: a Sharesight All "
        "Trades Report, a Sharesight Taxable Income Report.",
    )


def test_a_folder_gives_an_answer_for_each_export_in_it(tmp_path: Path) -> None:
    """The CSV and JSON files directly inside it, by name, and nothing else."""
    folder = tmp_path / "exports"
    (folder / "b.csv").mkdir(parents=True)
    _write(folder / "b.csv" / "deeper.csv", RAW_HEADER + RAW_BUY)
    _write(folder / "c.CSV", RAW_HEADER + RAW_BUY)
    shutil.copy(SCHWAB / "lapse_pricing/awards.json", folder / "a.json")
    _write(folder / "notes.txt", "not an export")

    described = core.inspect([folder])

    assert [(file.path, file.transactions) for file in described] == [
        (folder / "a.json", 0),
        (folder / "b.csv", None),
        (folder / "c.CSV", 1),
    ]
    assert described[1].reason == (
        f"{(folder / 'b.csv').as_posix()} is a folder, a broken link or something "
        "else that is not a file, so cgt-calc cannot read it. Replace it with the "
        f"export, or move it out of {folder.as_posix()}."
    )


def test_a_folder_with_no_export_is_named_itself(tmp_path: Path) -> None:
    """There is no file to name, and saying nothing would hide the mistake."""
    assert _describe(tmp_path) == InspectedFile(
        tmp_path,
        reason=f"{tmp_path.as_posix()} holds no CSV or JSON file, so no broker can "
        "be named for it.",
    )


@pytest.mark.skipif(
    sys.platform == "win32", reason="making a link needs a privilege on Windows"
)
def test_a_link_is_described_beside_the_file_it_leads_to(tmp_path: Path) -> None:
    """The command line refuses one file given twice; that is not asked here."""
    link = tmp_path / "link.csv"
    link.symlink_to(RAW / "test_data.csv")

    described = core.inspect([RAW / "test_data.csv", link])

    assert [(file.path, file.transactions) for file in described] == [
        (RAW / "test_data.csv", 16),
        (link, 16),
    ]


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs file permissions that bind the user",
)
def test_a_file_that_cannot_be_opened_does_not_stop_the_others(tmp_path: Path) -> None:
    """Given in a folder, it passes the path check and fails when it is read."""
    locked = _write(tmp_path / "a.csv", RAW_HEADER + RAW_BUY)
    locked.chmod(0)
    _write(tmp_path / "b.csv", RAW_HEADER + RAW_BUY)

    described = core.inspect([tmp_path])

    assert described[0] == InspectedFile(
        locked, reason=f"cgt-calc cannot read {locked.as_posix()}."
    )
    assert described[1].transactions == 1


def test_standard_input_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A program that shows these answers may use it for its own messages."""
    monkeypatch.setattr(sys, "stdin", None)

    assert _describe(Path("-")).reason == (
        "cgt-calc cannot describe standard input, which can be read only once: "
        "save it to a file and pass that."
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX only")
def test_a_pipe_is_not_opened(tmp_path: Path) -> None:
    """Opening one waits for a writer, and there is none here.

    If it is opened after all, the test becomes the writer to end that wait.
    """
    pipe = tmp_path / "pipe.csv"
    os.mkfifo(pipe)
    described: list[InspectedFile] = []
    reader = threading.Thread(
        target=lambda: described.append(_describe(pipe)), daemon=True
    )
    reader.start()
    reader.join(10)
    if reader.is_alive():
        pipe.open("w", encoding="utf-8").close()
        reader.join(10)
        pytest.fail("the pipe was opened")

    assert described[0].reason == (
        f"cgt-calc cannot describe {pipe.as_posix()}, which can be read only once: "
        "save it to a file and pass that."
    )


def test_a_contract_note_is_described_by_the_summary_beside_it(tmp_path: Path) -> None:
    """The summary may come after it, and holds the transactions of both.

    Its five rows are a fee, interest, a sale, a purchase and a payment in.
    """
    summary, buy, sell = _hl_folder(tmp_path / "hl")

    described = core.inspect([buy, summary, sell])

    note = ("Hargreaves Lansdown", POSSIBLE_NOTE, 0, None, None, None)
    assert described == (
        InspectedFile(buy, *note),
        InspectedFile(
            summary,
            "Hargreaves Lansdown",
            SUMMARY_KIND,
            5,
            dt.date(2026, 1, 24),
            dt.date(2026, 4, 4),
        ),
        InspectedFile(sell, *note),
    )


def test_a_contract_note_with_no_summary_beside_it_is_refused(tmp_path: Path) -> None:
    """Neither a summary elsewhere nor another broker's file vouches for it."""
    summary, buy, _ = _hl_folder(tmp_path / "hl")
    elsewhere = tmp_path / "elsewhere.pdf"
    shutil.copy(buy, elsewhere)
    neighbour = _write(tmp_path / "raw.csv", RAW_HEADER + RAW_BUY)

    described = core.inspect([summary, elsewhere, neighbour])

    assert described[1] == InspectedFile(
        elsewhere,
        reason=f"{elsewhere.as_posix()} is a PDF. cgt-calc reads a PDF only as a "
        "Hargreaves Lansdown contract note, in the folder of the Transaction "
        "Summary passed with it.",
    )


def test_a_missing_contract_note_is_the_summary_s_problem(tmp_path: Path) -> None:
    """The note beside it is still one, and the reason names the trade without."""
    summary, buy, sell = _hl_folder(tmp_path / "hl")
    sell.unlink()

    described = core.inspect([buy, summary])

    assert described[0].kind == POSSIBLE_NOTE
    assert (described[1].kind, described[1].transactions) == (SUMMARY_KIND, None)
    assert described[1].reason is not None
    assert (
        "Cannot find contract note pdf for transaction S302087055"
        in described[1].reason
    )
