"""Tests for the desktop app's service, run as the separate program it is.

Every file here is made up. The service runs through `offline.py`, so a test that
would need the network fails instead of using it.
"""

from __future__ import annotations

from contextlib import contextmanager
import datetime as dt
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING

from dateutil.relativedelta import relativedelta
import pytest

from cgt_calc.core.dates import get_tax_year_for_date
from tests.hl.test_hl import BUY_NOTE_LINES, BUY_ROW, HL_CSV_HEADER, _note
from tests.utils import T212_HEADER, build_cmd, pdf_text, run_cli, summary_figure

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

REPOSITORY = Path(__file__).resolve().parents[2]
RAW_HEADER = "date,action,symbol,quantity,price,fees,currency"
SCHWAB_HEADER = "Date,Action,Symbol,Description,Price,Quantity,Fees & Comm,Amount"
FUND_HEADER = (
    "ISIN,Fund Reporting Period End Date,Currency,"
    "Excess of reporting income over distribution"
)
PAID_IN = "2023-04-10,TRANSFER,,1,20000,0,GBP"
# The gain is 11,992. See test_a_calculation_gives_the_figures_worked_out_by_hand.
GAIN = [
    RAW_HEADER,
    PAID_IN,
    "2023-05-02,BUY,ACME,1000,10,5,GBP",
    "2023-09-01,SELL,ACME,800,25,4,GBP",
]

type Request = tuple[str, dict[str, object]]


def _write(tmp_path: Path, name: str, lines: list[str]) -> Path:
    """Write a file in the folder of exports."""
    path = tmp_path / "exports" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return path


def _run(
    tmp_path: Path, *lines: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    """Send lines to a new service, and wait for it to answer them and end."""
    for name in ("home", "work", "notes", "lists", "lookups"):
        (tmp_path / name).mkdir(exist_ok=True)
    rates = tmp_path / "lookups" / "exchange_rates.csv"
    if not rates.exists():
        shutil.copy2(REPOSITORY / "tests" / "exchange_rates_data.csv", rates)
    folders = [str(tmp_path / name) for name in ("notes", "lists", "lookups")]
    return subprocess.run(
        [sys.executable, "-m", "tests.service.offline", *folders],
        input="".join(f"{line}\n" for line in lines),
        capture_output=True,
        encoding="utf-8",
        check=True,
        cwd=tmp_path / "work",
        env={
            **os.environ,
            "PYTHONPATH": str(REPOSITORY),
            "HOME": str(tmp_path / "home"),
            "USERPROFILE": str(tmp_path / "home"),
            **environment,
        },
    )


def _lines(*requests: Request) -> list[str]:
    """Write requests as the app sends them, numbered from 1."""
    return [
        json.dumps({"v": 2, "id": number, "do": do, "with": fields}, default=str)
        for number, (do, fields) in enumerate(requests, 1)
    ]


def _ask(
    tmp_path: Path, *requests: Request, **environment: str
) -> list[SimpleNamespace]:
    """Return a new service's answers. Requests are numbered from 1.

    Nothing is on the diagnostic stream, which has a line for each fault.
    """
    result = _run(tmp_path, *_lines(*requests), **environment)
    assert result.stderr == ""
    return [
        json.loads(line, object_hook=lambda fields: SimpleNamespace(**fields))
        for line in result.stdout.splitlines()
    ]


@contextmanager
def _started(module: str, *folders: Path) -> Generator[Callable[[str], str]]:
    """Start a service that answers a line at a time, for a test to act between."""
    with subprocess.Popen(
        [sys.executable, "-m", module, *map(str, folders)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        encoding="utf-8",
        cwd=REPOSITORY,
    ) as service:
        questions, answers = service.stdin, service.stdout
        assert questions is not None
        assert answers is not None

        def ask(line: str) -> str:
            questions.write(f"{line}\n")
            questions.flush()
            return answers.readline()

        # Without an answer the wait would never end.
        too_late = threading.Timer(60, service.kill)
        too_late.start()
        try:
            yield ask
        finally:
            too_late.cancel()
            questions.close()
    assert service.returncode == 0


def _calculate(*files: Path, year: int = 2023, **more: object) -> Request:
    return "calculate", {"files": files, "tax_year": year, **more}


def _save(calculation: int, path: Path) -> Request:
    return "save_pdf", {"calculation": calculation, "path": path}


def _figures(reply: SimpleNamespace) -> dict[str, object]:
    """Return a calculation's result without the number of the request."""
    return {**vars(reply.result), "calculation": None}


def _files(tmp_path: Path) -> set[str]:
    """Name every file a run could have written."""
    return {
        path.relative_to(tmp_path).as_posix()
        for path in tmp_path.rglob("*")
        if path.is_file()
    }


# ===== starting =====


def test_the_real_program_answers_before_its_input_ends(tmp_path: Path) -> None:
    """The app waits for each answer with the pipe open, so none may be held back."""
    with _started("cgt_calc.service", tmp_path, tmp_path) as ask:
        reply = ask('{"v": 2, "id": "first", "do": "hello"}')

    assert reply == '{"v": 2, "id": "first", "result": {}}\n'


@pytest.mark.parametrize(
    "folders",
    [
        pytest.param([str(REPOSITORY)], id="one folder"),
        pytest.param([str(REPOSITORY), "lookups"], id="a relative folder"),
    ],
)
def test_it_does_not_start_without_two_absolute_folders(folders: list[str]) -> None:
    """A folder relative to wherever the app starts would scatter the user's files."""
    result = subprocess.run(
        [sys.executable, "-m", "cgt_calc.service", *folders],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 1
    assert result.stderr == (
        "Give the absolute paths of the list folder and the lookups folder.\n"
    )


def test_a_packaged_app_without_a_module_says_which() -> None:
    """Standard error already goes nowhere when the core is imported."""
    start = (
        "import runpy, sys; sys.modules['cgt_calc.service.options'] = None; "
        "runpy.run_module('cgt_calc.service', run_name='__main__', alter_sys=True)"
    )
    result = subprocess.run(
        [sys.executable, "-c", start, str(REPOSITORY), str(REPOSITORY)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert (result.returncode, result.stdout) == (1, "")
    assert result.stderr == "fault ModuleNotFoundError cgt_calc.service.options\n"


# ===== figures =====


def test_a_calculation_gives_the_figures_worked_out_by_hand(tmp_path: Path) -> None:
    """800 of 1,000 shares are sold in 2023/24, when 6,000 of gains is exempt.

    - The 1,000 shares cost 1,000 x 10 + 5 = 10,005, so 800 of them cost 8,004
      and the 200 left cost 2,001.
    - The sale brings in 800 x 25 = 20,000, and its fee of 4 is a cost too:
      8,004 + 4 = 8,008. The gain is 20,000 - 8,008 = 11,992.
    - The taxable gain is 11,992 - 6,000 = 5,992.
    - An income of 30,000 is 17,430 above the Personal Allowance of 12,570. That
      leaves 37,700 - 17,430 = 20,270 of the basic rate band, so all of the gain
      is taxed at 10%: 599.20. An income of 60,000 leaves none of it, and the
      tax is 20%: 1,198.40. Without an income the answer has both.
    """
    history = _write(tmp_path, "raw.csv", GAIN)

    basic, higher, unknown = _ask(
        tmp_path,
        _calculate(history, income=30000),
        _calculate(history, income="60000"),
        _calculate(history),
    )

    result = basic.result
    assert result.calculation == 1
    assert result.report.title_period == "2023-24"
    summary = result.report.summary
    assert (summary.disposal_proceeds, summary.allowable_costs, summary.net_gain) == (
        "20000.00",
        "8008.00",
        "11992.00",
    )
    assert (summary.disposal_count, summary.total_loss) == (1, "0.00")
    assert [day.date for day in result.report.days] == ["2023-05-02", "2023-09-01"]
    assert result.annual_exempt_amount == "6000"
    assert (result.tax_free_gain, result.taxable_gain) == ("6000.00", "5992.00")
    assert [vars(holding) for holding in result.holdings] == [
        {"symbol": "ACME", "shown_quantity": "200.00", "shown_cost": "2001.00"}
    ]
    assert vars(result.pdf) == {
        "fund_income_missing": False,
        "fund_income_estimated_until": None,
    }
    assert result.checks == []
    assert vars(result.tax) == {"amount": "599.20"}
    assert vars(higher.result.tax) == {"amount": "1198.40"}
    assert vars(unknown.result.tax) == {
        "at_basic_rate": "599.20",
        "at_higher_rate": "1198.40",
    }


def test_a_calculation_gives_the_command_lines_figures(tmp_path: Path) -> None:
    """The history has a repurchase within 30 days, a split, losses and a dividend.

    The command line prints a loss with a pound sign before the minus.
    """
    history = REPOSITORY / "tests/raw/data/test_data_2.csv"

    (reply,) = _ask(tmp_path, _calculate(history, year=2022, income=30000))
    printed = run_cli(
        build_cmd("--year", "2022", "--income", "30000", "--no-report", str(history))
    ).stdout

    result, summary = reply.result, reply.result.report.summary
    income = result.report.income_summary
    figures = {
        "Disposal proceeds": summary.disposal_proceeds,
        "Allowable costs": summary.allowable_costs,
        "Gain": summary.total_gain,
        "Loss": summary.total_loss,
        "Taxable gain": result.taxable_gain,
        "Tax-free allowance": income.dividend_allowance,
        "Taxable proceeds": income.taxable_dividends,
    }
    assert {label: Decimal(figure) for label, figure in figures.items()} == {
        label: Decimal(summary_figure(printed, label).replace(",", ""))
        for label in figures
    }
    assert f"Total gain:         £{Decimal(summary.net_gain):,}\n" in printed
    for holding in result.holdings:
        cost = f"£{Decimal(holding.shown_cost):,}"
        assert f"  {holding.symbol}: {holding.shown_quantity}, {cost}\n" in printed
    assert len(result.holdings) == 2


def test_a_year_whose_exempt_amount_is_not_known_has_only_its_gain(
    tmp_path: Path,
) -> None:
    """A new tax year is one until cgt-calc is updated. Its report is still there."""
    history = _write(tmp_path, "raw.csv", GAIN)

    (reply,) = _ask(
        tmp_path, _calculate(history, income=30000), CGT_TEST_NO_EXEMPT_AMOUNTS="1"
    )

    result = reply.result
    assert result.report.summary.net_gain == "11992.00"
    assert (
        result.annual_exempt_amount,
        result.tax_free_gain,
        result.taxable_gain,
        result.tax,
    ) == (None, None, None, None)


def test_a_history_in_between_does_not_change_a_calculation(tmp_path: Path) -> None:
    """The parsers keep what they recognised between runs of one process."""
    first = REPOSITORY / "tests/raw/data/test_data_2.csv"
    second = REPOSITORY / "tests/trading212/data/2024/inputs/transactions.csv"

    _, before, between, after = _ask(
        tmp_path,
        ("describe", {"files": [second, first]}),
        _calculate(first, year=2022),
        _calculate(second, year=2024),
        _calculate(first, year=2022),
    )
    (alone,) = _ask(tmp_path, _calculate(second, year=2024))

    assert _figures(before) == _figures(after)
    assert _figures(between) == _figures(alone)


def test_describe_says_what_each_file_is(tmp_path: Path) -> None:
    """The files keep their order, and only one that cannot be used has a reason."""
    history = _write(tmp_path, "raw.csv", GAIN)
    spin_offs = _write(tmp_path, "spin_offs.csv", ["dst,src", "NEW,OLD"])

    (reply,) = _ask(tmp_path, ("describe", {"files": [spin_offs, history]}))

    refused, read = reply.result.files
    assert (refused.path, refused.broker, refused.transactions) == (
        str(spin_offs),
        None,
        None,
    )
    assert "pass it with --spin-offs-file" in refused.reason
    assert [vars(option) for option in refused.options] == [
        {"option": "--spin-offs-file", "name": "Your answers"}
    ]
    assert (read.path, read.transactions, read.reason) == (str(history), 3, None)
    assert (read.first_date, read.last_date) == ("2023-04-10", "2023-09-01")


# ===== stops =====


@pytest.mark.parametrize(
    ("lines", "kind", "row", "details"),
    [
        pytest.param(
            [RAW_HEADER, PAID_IN, *GAIN[2:3], "2023-06-01,SELL,ACME,4000,2,0,GBP"],
            "short_holding",
            (4, "2023-06-01", "Sell", "ACME", "4000"),
            {"available": "1000", "wanted": "4000"},
            id="more sold than held",
        ),
        pytest.param(
            [
                *(RAW_HEADER, PAID_IN),
                "2023-05-02,BUY,OLD,10,1,0,GBP",
                "2023-05-02,BUY,NEW,10,1,0,GBP",
                "2023-05-02,BUY,ZED,10,1,0,GBP",
                "2023-06-01,SPIN_OFF,NEW,10,0,0,GBP",
            ],
            "spin_off_source",
            (6, "2023-06-01", "Spin off", "NEW", "10"),
            # NEW is held already, and is not its own source.
            {"symbol": "NEW", "date": "2023-06-01", "held": ["OLD", "ZED"]},
            id="spin-off from an unknown share",
        ),
        pytest.param(
            [RAW_HEADER, PAID_IN, *GAIN[2:3], "2023-06-01,SELL,ACME,0,2,0,GBP"],
            "transaction",
            (4, "2023-06-01", "Sell", "ACME", "0"),
            {},
            id="another refused row",
        ),
        pytest.param(
            [RAW_HEADER, PAID_IN, "2023-06-01,SELL,ACME"],
            "file",
            None,
            {"path": "{path}", "row": 3},
            id="a row that cannot be read",
        ),
        pytest.param(
            [RAW_HEADER, "2023-05-02,BUY,ACME,10,5,0,GBP"],
            "other",
            None,
            {},
            id="negative balance",
        ),
    ],
)
def test_a_refusal_says_what_the_app_can_show_for_it(
    tmp_path: Path,
    lines: list[str],
    kind: str,
    row: tuple[object, ...] | None,
    details: dict[str, object],
) -> None:
    """The row and the details are data, so the app does not read the message."""
    history = _write(tmp_path, "raw.csv", lines)

    (reply,) = _ask(tmp_path, _calculate(history))

    stop = reply.stop
    assert stop.kind == kind
    names = ("path", "row", "date", "action", "symbol", "quantity")
    assert (stop.row and vars(stop.row)) == (
        row and dict(zip(names, (str(history), *row), strict=True))
    )
    assert vars(stop.details) == {
        name: str(history) if value == "{path}" else value
        for name, value in details.items()
    }
    assert (stop.needs_update, stop.checks) == (False, [])


def test_files_that_are_no_exports_are_each_given_with_the_reason(
    tmp_path: Path,
) -> None:
    """The app can then mark each one in its list of files."""
    unknown = _write(tmp_path, "unknown.csv", ["a,b", "1,2"])
    empty = _write(tmp_path, "empty.csv", [])

    (reply,) = _ask(tmp_path, _calculate(unknown, empty))

    assert reply.stop.kind == "unusable_files"
    assert [vars(each) for each in reply.stop.details.files] == [
        {"path": str(unknown), "reason": f"{unknown.as_posix()} is not recognised."},
        {
            "path": str(empty),
            "reason": f"{empty.as_posix()} is empty, so cgt-calc cannot tell which "
            "broker it is from.",
        },
    ]


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="Windows and an administrator open the locked file",
)
def test_a_file_that_cannot_be_opened_is_given_with_the_reason(tmp_path: Path) -> None:
    """The service looks for a summary before the core says what each file is.

    Opening a pipe would wait for a program to write to it.
    """
    locked = _write(tmp_path, "locked.csv", GAIN)
    locked.chmod(0)
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    request = {"v": 2, "id": 1, "do": "describe", "with": {"files": [locked, pipe]}}

    with _started("tests.service.offline", tmp_path, tmp_path, tmp_path) as ask:
        reply = ask(json.dumps(request, default=str))

    assert "Permission denied" in reply
    assert "can be read only once" in reply


def test_an_export_moved_away_is_named_as_the_file_it_was(tmp_path: Path) -> None:
    """The user can have moved it since they added it."""
    gone = tmp_path / "raw.csv"

    (reply,) = _ask(tmp_path, _calculate(gone))

    assert reply.stop.kind == "unusable_files"
    assert [vars(each) for each in reply.stop.details.files] == [
        {"path": str(gone), "reason": f"path does not exist: '{gone}'"}
    ]


def test_a_gift_to_nobody_named_has_its_own_kind_and_the_apps_names(
    tmp_path: Path,
) -> None:
    """The message names --raw-file, which the app shows as `Your accounts`.

    A row of a JSON export has no number.
    """
    gift: dict[str, object] = {
        "Date": "11/20/2023",
        "Action": "Gift",
        "Symbol": "GOOG",
        "Quantity": "3",
        "Description": "Share Transfer",
        "FeesAndCommissions": None,
        "Amount": None,
        "TransactionDetails": [],
    }
    vest_details = {
        "AwardDate": "01/01/2019",
        "AwardId": "C987654",
        "VestDate": "09/25/2023",
        "VestFairMarketValue": "$131.25",
    }
    vest = {
        **gift,
        "Date": "09/27/2023",
        "Action": "Deposit",
        "Quantity": "13.6",
        "Description": "RS",
        "TransactionDetails": [{"Details": vest_details}],
    }
    awards = _write(
        tmp_path, "awards.json", [json.dumps({"Transactions": [gift, vest]})]
    )

    (reply,) = _ask(tmp_path, _calculate(awards))

    assert reply.stop.kind == "gift"
    assert vars(reply.stop.row) == {
        "path": str(awards),
        "row": None,
        "date": "2023-11-20",
        "action": "Unclassified gift",
        "symbol": "GOOG",
        "quantity": "3",
    }
    assert [vars(option) for option in reply.stop.options] == [
        {"option": "--raw-file", "name": "Your accounts"}
    ]


def test_a_refusal_a_newer_version_may_not_make_says_so(tmp_path: Path) -> None:
    """The app can then offer an update beside the message."""
    export = _write(
        tmp_path,
        "schwab.csv",
        [SCHWAB_HEADER, "06/03/2024,Mystery,AAA,AAA INC,,,,$5"],
    )

    (reply,) = _ask(tmp_path, _calculate(export, year=2024))

    assert (reply.stop.kind, reply.stop.needs_update) == ("file", True)


def test_a_file_lost_after_its_check_is_a_stop_without_the_systems_words(
    tmp_path: Path,
) -> None:
    """The system's words are in its language, and can name more than the file."""
    history = _write(tmp_path, "raw.csv", GAIN)

    (reply,) = _ask(
        tmp_path,
        ("describe", {"files": [history]}),
        CGT_TEST_LOST_FILE="access refused",
    )

    assert reply.stop.kind == "file_access"
    assert vars(reply.stop.details) == {"path": str(history)}
    assert reply.stop.message == (
        "A file could not be read or written. Check that it is still in its place "
        "and that no other program is using it, then try again."
    )


@pytest.mark.parametrize(
    ("exports", "year", "shown", "hidden"),
    [
        pytest.param(
            {
                "raw.csv": [
                    *(RAW_HEADER, PAID_IN),
                    "2023-05-02,BUY,ACME,10,11.13,0,GBP",
                    "2023-06-01,SELL,ACME,40,13.57,4.19,GBP",
                ]
            },
            2023,
            ["\n2023-06-01 Sell 40 ACME, GBP\n", "read from row 4 of {folder}raw.csv"],
            # The amount is 40 x 13.57 - 4.19 = 538.61.
            ["13.57", "4.19", "538.61"],
            id="the refused row",
        ),
        pytest.param(
            {
                "schwab.csv": [
                    SCHWAB_HEADER,
                    "06/03/2024,Qualified Dividend,AAA,SECRET INC,,,,$5.27",
                ],
                "raw.csv": [RAW_HEADER, "2024-06-03,DIVIDEND,AAA,1,3.95,0,GBP"],
            },
            2024,
            [
                "currencies: USD and GBP. The AAA dividend on 2024-06-03",
                "\n2024-06-03 Dividend AAA, USD\n",
                "read from row 2 of {folder}schwab.csv\n",
                "\n2024-06-03 Dividend 1 AAA, GBP\n",
                "read from row 2 of {folder}raw.csv\n",
            ],
            ["5.27", "3.95", "SECRET INC"],
            id="two rows inside the sentence",
        ),
        pytest.param(
            {
                "raw.csv": [
                    f"{RAW_HEADER},market",
                    f"{PAID_IN},",
                    "2023-05-02,BUY,OPEN,10,11.13,0,GBP,US",
                    "2023-06-01,SELL,OPEN,4,13.57,4.19,GBP,LSE",
                ]
            },
            2023,
            [
                "\n  2023-05-02 Buy 10 OPEN, GBP\n",
                "read from row 3 of {folder}raw.csv\n",
                "\n2023-06-01 Sell 4 OPEN, GBP\n",
                "read from row 4 of {folder}raw.csv",
            ],
            # 10 x 11.13 = 111.3 and 4 x 13.57 - 4.19 = 50.09.
            ["11.13", "111.3", "13.57", "4.19", "50.09"],
            id="an indented row",
        ),
        pytest.param(
            {
                "raw.csv": [
                    RAW_HEADER,
                    "2023-04-10,TRANSFER,,1,1000.11,0,GBP",
                    "2023-05-02,BUY,ACME,10,13.57,4.19,GBP",
                    "2023-05-02,BUY,BETA,10,100.03,0,GBP",
                ]
            },
            2023,
            # 1,000.11 - (135.70 + 4.19) = 860.22, less 1,000.30 is -140.08.
            ["negative balance of -140.08 GBP for broker Unknown", "of 2023-05-02."],
            ["1000.11", "13.57", "139.89", "860.22", "100.03", "1000.3"],
            id="rows with a running balance",
        ),
        pytest.param(
            {
                "raw.csv": [
                    *(RAW_HEADER, PAID_IN),
                    "2023-05-02,BUY,ACME,10,13.57,4.19,GBP,SECRET",
                ]
            },
            2023,
            ["{folder}raw.csv, row 3: This row has 8 columns, not 7."],
            ["13.57", "4.19", "SECRET"],
            id="the cells of a row",
        ),
        pytest.param(
            {
                "t212.csv": [
                    T212_HEADER,
                    (
                        "Stock split close,2026-02-02 07:44:13,US0000000002,FOO,Foo,"
                        "1.0000000000,111.27,USD,1.2345,,,90.13,GBP,S1"
                    ),
                ]
            },
            2025,
            [
                (
                    "Stock split close at {folder}t212.csv, row 2 (Ticker='FOO', "
                    "No. of shares=1.0000000000, Time=2026-02-02 07:44:13)."
                ),
            ],
            ["111.27", "1.2345", "90.13"],
            id="half of a split",
        ),
        pytest.param(
            {
                "t212.csv": [
                    T212_HEADER,
                    (
                        "Stock split close,2026-02-02 07:44:13,US0000000002,FOO,Foo,"
                        "1.0000000000,111.27,,,,,90.13,GBP,S1"
                    ),
                ]
            },
            2025,
            ["row 2: Stock split close states a price but leaves Currency"],
            ["111.27"],
            id="a price without a currency",
        ),
        pytest.param(
            {
                "hl.csv": [
                    *HL_CSV_HEADER.splitlines(),
                    "23/01/2026,23/01/2026,BANKPAY,FROM MRS SECRET,n/a,n/a,131.70",
                ]
            },
            2025,
            ["hl.csv, row 7: Unknown transaction type for reference 'BANKPAY'\n"],
            ["FROM MRS SECRET"],
            id="a description beside a reference",
        ),
        pytest.param(
            {
                "vanguard.csv": [
                    "Date,Details,Amount,Balance",
                    "09/03/2022,Withdrawal to MRS SECRET,-131.70,0",
                ]
            },
            2021,
            ["vanguard.csv, row 2: Unknown action\n"],
            ["Withdrawal to MRS SECRET"],
            id="a description as the action",
        ),
        pytest.param(
            {
                "vanguard.csv": [
                    "Date,Details,Amount,Balance",
                    "09/03/2022,Reversal of Bought 10 SECRET Fund (FOO),131.70,0",
                ]
            },
            2021,
            ["vanguard.csv, row 2: Cannot import a reversed trade. A reversed"],
            ["Bought 10 SECRET Fund"],
            id="the description of a reversed trade",
        ),
    ],
)
def test_a_refusal_names_the_row_without_its_money(
    tmp_path: Path,
    exports: dict[str, list[str]],
    year: int,
    shown: list[str],
    hidden: list[str],
) -> None:
    """The app needs to know which row. The command line prints it whole.

    So the command line's run proves that each value was there to leak.
    """
    paths = [_write(tmp_path, name, lines) for name, lines in exports.items()]

    described, stopped = _ask(
        tmp_path, ("describe", {"files": paths}), _calculate(*paths, year=year)
    )
    printed = subprocess.run(
        build_cmd("--year", str(year), "--no-report", *map(str, paths)),
        capture_output=True,
        encoding="utf-8",
        check=False,
    ).stderr

    folder = f"{paths[0].parent}{os.sep}"
    # A message can end where the next line would start.
    message = f"{stopped.stop.message}\n"
    assert [
        text for text in shown if text.replace("{folder}", folder) not in message
    ] == []
    assert [text for text in hidden if text not in printed] == []
    replies = f"{described}{stopped}"
    assert [text for text in hidden if text in replies] == []


def test_a_row_describe_cannot_read_is_named_without_its_cells(tmp_path: Path) -> None:
    """A file's reason goes in the same limited form as a stop's message."""
    history = _write(
        tmp_path,
        "raw.csv",
        [RAW_HEADER, "2023-05-02,BUY,ACME,10,13.57,4.19,GBP,SECRET"],
    )

    (reply,) = _ask(tmp_path, ("describe", {"files": [history]}))

    (described,) = reply.result.files
    assert described.reason == (
        f"While parsing {history}, row 2: This row has 8 columns, not 7."
    )


# ===== checks =====


def test_a_warning_is_a_check_of_the_calculation_and_of_nothing_else(
    tmp_path: Path,
) -> None:
    """Schwab writes a redemption as two rows, and joining them is a warning.

    Reading the file for `describe` joins them too. The second export has no
    purchase, so its calculation stops after the warning. The app asks for colour
    here, which must not reach the text.
    """
    redemption = [
        "06/15/2023,Full Redemption Adj,BAR,BAR CORP,,,,$2500.50",
        "06/15/2023,Full Redemption,BAR,BAR CORP,,-50,,",
    ]
    bought = [
        "06/12/2023,Buy,BAR,BAR CORP,$40,50,$1,-$2001",
        "06/12/2023,Wire Funds Received,,WIRE,,,,$3000",
    ]
    whole = _write(tmp_path, "whole.csv", [SCHWAB_HEADER, *redemption, *bought])
    short = _write(tmp_path, "short.csv", [SCHWAB_HEADER, *redemption])

    described, calculated, stopped = _ask(
        tmp_path,
        ("describe", {"files": [whole]}),
        _calculate(whole),
        _calculate(short),
        FORCE_COLOR="1",
        NO_COLOR="",
    )
    printed = run_cli(build_cmd("--year", "2023", "--no-report", str(whole))).stderr

    (check,) = calculated.result.checks
    assert "price 50.01 USD, amount 2500.5\n" in check.text
    assert '"BAR CORP"' in check.text
    assert f"\nWARNING: {check.text}\n" in printed
    assert check.options == []
    assert stopped.stop.kind == "short_holding"
    assert [each.text for each in stopped.stop.checks] == [
        check.text.replace(str(whole), str(short))
    ]
    # The same redemption in the message, and in what describe says, has no money.
    assert "2500.5" not in stopped.stop.message
    assert "2500.5" not in str(described)


# ===== faults and versions =====


def test_a_defect_tells_nobody_what_it_was_working_on(tmp_path: Path) -> None:
    """Stray output is dropped, and a defect is only its class and its place.

    The service goes on to answer the next request. The text has a pound sign and
    the streams take only ASCII, as a Windows code page may lack a character: a
    program that fails while it prints would hide what went wrong.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    requests = [
        {"v": 2, "id": 1, "do": "describe", "with": {"files": [str(history)]}},
        {"v": 2, "id": 2, "do": "hello"},
    ]

    result = _run(
        tmp_path,
        *map(json.dumps, requests),
        CGT_TEST_BUG=f"Sell 40 ACME, price £13.57 in {history}",
        PYTHONIOENCODING="ascii",
    )

    assert result.stdout == (
        '{"v": 2, "id": 1, "fault": {}}\n{"v": 2, "id": 2, "result": {}}\n'
    )
    assert re.fullmatch(r"fault ValueError service/requests\.py:\d+\n", result.stderr)


def test_a_request_the_service_does_not_know_is_a_fault(tmp_path: Path) -> None:
    """Only a change to the app puts these right, so none is ignored or guessed at."""
    history = str(_write(tmp_path, "raw.csv", GAIN))
    asked = {"files": [history], "tax_year": 2023}
    requests: list[dict[str, object]] = [
        {"do": "save-pdf"},
        {"do": "hello", "with": {"name": "the app"}},
        {"do": "hello", "until": 5},
        {"do": "calculate", "with": {"files": [history]}},
        {"do": "calculate", "with": {**asked, "balance_check": False}},
        {"do": "calculate", "with": {**asked, "tax_year": "2023"}},
        {"do": "calculate", "with": {**asked, "income": "a lot"}},
        {"do": "calculate", "with": {**asked, "files": history}},
        {"do": "calculate", "with": {**asked, "files": ["raw.csv"]}},
        # The core reads "-" from standard input, which holds the requests.
        {"do": "describe", "with": {"files": ["-"]}},
        {"do": "describe", "with": ["files"]},
    ]
    lines = [
        json.dumps({"v": 2, "id": number, **request})
        for number, request in enumerate(requests)
    ]

    result = _run(tmp_path, "not JSON", *lines)

    assert result.stdout.splitlines() == [
        json.dumps({"v": 2, "id": number, "fault": {}})
        for number in (None, *range(len(requests)))
    ]
    faults = result.stderr.splitlines()
    assert len(faults) == 1 + len(requests)
    for fault in faults:
        assert re.fullmatch(r"fault \w+ service/requests\.py:\d+", fault)


def test_an_app_of_another_version_is_told_so_and_nothing_is_run(
    tmp_path: Path,
) -> None:
    """The first version answered `hello` alike, so only the number tells them apart.

    The report of the refused calculation is not there to save.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    pdf = tmp_path / "report.pdf"
    asked = {"files": [str(history)], "tax_year": 2023}
    requests = [
        {"v": 1, "id": 1, "do": "hello"},
        {"v": 1, "id": 2, "do": "calculate", "with": asked},
        {"id": 3, "do": "hello"},
    ]
    save = {"calculation": 2, "path": str(pdf)}

    result = _run(
        tmp_path,
        *map(json.dumps, requests),
        json.dumps({"v": 2, "id": 4, "do": "save_pdf", "with": save}),
    )

    *others, refused = result.stdout.splitlines()
    assert others == [
        json.dumps({"v": 2, "id": number, "mismatch": {"service": 2}})
        for number in (1, 2, 3)
    ]
    assert json.loads(refused)["stop"]["details"] == {"reason": "calculation"}
    assert result.stderr == ""


# ===== saving =====


def test_the_pdf_has_the_figures_of_the_calculation_it_is_asked_for(
    tmp_path: Path,
) -> None:
    """The app calculates every year, so the last one is often not on screen.

    Calculating a year again, or a stop, leaves nothing of the year to save. A
    PDF saved earlier can be replaced. It is the only file written outside the
    folder of lookups.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    other = _write(tmp_path, "other.csv", [RAW_HEADER, PAID_IN])
    broken = _write(tmp_path, "broken.csv", [RAW_HEADER, "2023-05-02,BUY,ACME"])
    pdf = tmp_path / "Gains 2023.24.pdf"
    replaced = tmp_path / "replaced.pdf"
    before = _files(tmp_path)

    replies = _ask(
        tmp_path,
        _calculate(history),
        _calculate(history, year=2024),
        _save(2, pdf),
        _save(1, pdf),
        _calculate(other),
        _save(1, replaced),
        _calculate(broken, year=2024),
        _save(2, replaced),
    )

    assert [vars(replies[number].result) for number in (2, 3)] == [{}, {}]
    text = pdf_text(pdf)
    assert "2023-24" in text
    assert "£11,992.00" in text
    for number in (5, 7):
        assert replies[number].stop.kind == "pdf"
        assert vars(replies[number].stop.details) == {"reason": "calculation"}
    written = _files(tmp_path) - before
    assert {path for path in written if not path.startswith("lookups/")} == {pdf.name}


def test_a_pdf_is_saved_though_the_exports_have_been_moved_away(tmp_path: Path) -> None:
    """The figures are kept, so the exports are not needed again.

    The PDF replaces an earlier one, which is compared with the exports and with
    the files beside a Hargreaves Lansdown summary.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    summary, _ = _hl_exports(tmp_path)
    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"an earlier report")
    notes = tmp_path / "notes"
    notes.mkdir()
    describe, calculate, save = _lines(
        ("describe", {"files": [summary]}), _calculate(history), _save(2, pdf)
    )

    with _started("tests.service.offline", notes, tmp_path, tmp_path) as ask:
        ask(describe)
        ask(calculate)
        history.parent.rename(tmp_path / "elsewhere")
        reply = ask(save)

    assert reply == '{"v": 2, "id": 3, "result": {}}\n'
    assert "£11,992.00" in pdf_text(pdf)


def test_only_a_name_the_pdf_really_gets_is_accepted(tmp_path: Path) -> None:
    """The core puts .pdf in place of what it takes for a suffix.

    For these it would write `Gains 2023.pdf` and `Gains.pdf`, which the user
    was not asked about.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    names = ("Gains 2023.24", "Gains.PDF", "Gains")
    before = _files(tmp_path)

    _, *replies = _ask(
        tmp_path, _calculate(history), *(_save(1, tmp_path / name) for name in names)
    )

    assert [vars(reply.stop.details) for reply in replies] == [{"reason": "name"}] * 3
    assert {name for name in _files(tmp_path) - before if "Gains" in name} == set()


def _hl_exports(tmp_path: Path) -> tuple[Path, Path]:
    """Write a Hargreaves Lansdown summary and the contract note it needs."""
    summary = _write(tmp_path, "hl.csv", [])
    # Newest first. The money arrives before the purchase of 150,006.84.
    receipt = (
        '"23/01/2026","23/01/2026","FPC","HL Fund & Share Account Receipt",'
        '"n/a","n/a","160,000.00"\n'
    )
    summary.write_text(HL_CSV_HEADER + BUY_ROW + receipt, encoding="windows-1252")
    note = summary.parent / "B302087054_BOUGHT_Vanguard.pdf"
    _note(note, BUY_NOTE_LINES)
    return summary, note


@pytest.mark.parametrize("request_name", ["describe", "calculate"])
def test_an_export_added_after_the_calculation_is_not_replaced_either(
    tmp_path: Path, request_name: str
) -> None:
    """The figures on screen can be from before the user added an account.

    The calculation with that account stops while the core reads the exports: it
    reads a RAW file last, and this one is broken.
    """
    history = tmp_path / "raw.csv"
    history.write_text("\n".join(GAIN), encoding="utf-8")
    summary, note = _hl_exports(tmp_path)
    broken = _write(tmp_path, "broken.csv", [RAW_HEADER, "2023-05-02,BUY,ACME"])
    content = note.read_bytes()
    added: dict[str, Request] = {
        "describe": ("describe", {"files": [summary]}),
        "calculate": _calculate(summary, broken, year=2025),
    }

    first, second, refused = _ask(
        tmp_path, _calculate(history), added[request_name], _save(1, note)
    )

    assert vars(first).keys() == {"v", "id", "result"}
    if request_name == "calculate":
        assert second.stop.details.path == str(broken)
    assert vars(refused.stop.details) == {"reason": "export"}
    assert note.read_bytes() == content


def test_an_export_in_a_folder_is_not_replaced_through_a_link(tmp_path: Path) -> None:
    """The request names the folder, and the core reads the exports in it.

    An earlier report beside them is not one, so it can be replaced.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    link = tmp_path / "link.pdf"
    link.hardlink_to(history)
    content = history.read_bytes()
    earlier = history.parent / "report.pdf"
    earlier.write_bytes(b"an earlier report")

    _, refused, saved = _ask(
        tmp_path, _calculate(history.parent), _save(1, link), _save(1, earlier)
    )

    assert vars(refused.stop.details) == {"reason": "export"}
    assert history.read_bytes() == content
    assert vars(saved.result) == {}
    assert "£11,992.00" in pdf_text(earlier)


def test_a_contract_note_renamed_after_it_was_read_is_not_replaced(
    tmp_path: Path,
) -> None:
    """The user can tidy up the folder while the figures are on screen."""
    summary, note = _hl_exports(tmp_path)
    content = note.read_bytes()
    renamed = note.with_name("January.pdf")
    link = tmp_path / "link.pdf"
    notes = tmp_path / "notes"
    notes.mkdir()
    calculate, *saves = _lines(
        _calculate(summary, year=2025), _save(1, renamed), _save(1, link)
    )

    with _started("tests.service.offline", notes, tmp_path, tmp_path) as ask:
        calculated = json.loads(ask(calculate))
        note.rename(renamed)
        link.hardlink_to(renamed)
        replies = [json.loads(ask(save)) for save in saves]

    assert "result" in calculated
    assert renamed.read_bytes() == content
    reasons = [reply["stop"]["details"] for reply in replies]
    assert reasons == [{"reason": "export"}] * 2


@pytest.mark.parametrize("request_name", ["describe", "calculate"])
@pytest.mark.parametrize(
    "then",
    [
        pytest.param({}, id="then left there"),
        pytest.param({"CGT_TEST_DOWNLOAD_REPLACED": "1"}, id="then replaced"),
    ],
)
def test_a_contract_note_beside_a_summary_that_was_downloading_is_not_replaced(
    tmp_path: Path, request_name: str, then: dict[str, str]
) -> None:
    """The service finds an empty file, and the core a moment later a summary.

    Once replaced, the summary was never there when the service looked.
    """
    history = tmp_path / "raw.csv"
    history.write_text("\n".join(GAIN), encoding="utf-8")
    summary, note = _hl_exports(tmp_path)
    summary.rename(summary.with_name("hl.csv.part"))
    summary.touch()
    content = note.read_bytes()
    added: dict[str, Request] = {
        "describe": ("describe", {"files": [summary]}),
        "calculate": _calculate(summary, year=2025),
    }

    _, read, refused = _ask(
        tmp_path,
        _calculate(history),
        added[request_name],
        _save(1, note),
        CGT_TEST_DOWNLOAD=str(summary),
        **then,
    )

    # The core did read the note, which the purchase needs and which names VHVG.
    if request_name == "describe":
        assert [described.transactions for described in read.result.files] == [2]
    else:
        assert [holding.symbol for holding in read.result.holdings] == ["VHVG"]
    assert note.read_bytes() == content
    assert vars(refused.stop.details) == {"reason": "export"}


def test_a_report_in_a_folder_added_before_its_export_is_replaced(
    tmp_path: Path,
) -> None:
    """A folder with no export in it is not one itself."""
    earlier = tmp_path / "exports" / "report.pdf"
    earlier.parent.mkdir()
    earlier.write_bytes(b"an earlier report")
    notes = tmp_path / "notes"
    notes.mkdir()
    describe, calculate, save = _lines(
        ("describe", {"files": [earlier.parent]}),
        _calculate(earlier.parent),
        _save(2, earlier),
    )

    with _started("tests.service.offline", notes, tmp_path, tmp_path) as ask:
        described = ask(describe)
        _write(tmp_path, "raw.csv", GAIN)
        ask(calculate)
        saved = ask(save)

    assert "holds no CSV or JSON file" in described
    assert saved == '{"v": 2, "id": 3, "result": {}}\n'
    assert "£11,992.00" in pdf_text(earlier)


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="Windows and an administrator open the locked folder",
)
def test_a_year_whose_exports_are_locked_away_leaves_no_figures_to_save(
    tmp_path: Path,
) -> None:
    """The service looks at the exports itself, and that must not stop it first.

    Python 3.12 and 3.13 raise an error for a file in a locked folder where 3.14
    says that there is none.
    """
    history = _write(tmp_path, "raw.csv", GAIN)
    pdf = tmp_path / "report.pdf"
    notes = tmp_path / "notes"
    notes.mkdir()
    describe, calculate, again, save = _lines(
        ("describe", {"files": [history]}),
        _calculate(history),
        _calculate(history),
        _save(2, pdf),
    )

    with _started("tests.service.offline", notes, tmp_path, tmp_path) as ask:
        calculated = json.loads(ask(calculate))
        history.parent.chmod(0)
        try:
            replies = [json.loads(ask(line)) for line in (describe, again, save)]
        finally:
            history.parent.chmod(0o700)

    assert "result" in calculated
    assert not pdf.exists()
    described, stopped, refused = replies
    assert refused["stop"]["details"] == {"reason": "calculation"}
    (file,) = described["result"]["files"]
    assert file["path"] == str(history)
    assert file["reason"]
    assert stopped["stop"]["kind"] == "unusable_files"
    (file,) = stopped["stop"]["details"]["files"]
    assert file["path"] == str(history)


def test_an_export_is_never_replaced_by_the_pdf(tmp_path: Path) -> None:
    """The core reads the contract note beside a summary, which no request names.

    A link to an export is the export under another name. A note's name can end
    in .PDF, which is the same file as .pdf on macOS and Windows; the link stands
    for that here. Any PDF beside the summary could be a note, so a report can be
    saved there under a new name but not replaced.
    """
    summary, note = _hl_exports(tmp_path)
    capitals = summary.parent / "B302087055_BOUGHT_Vanguard.PDF"
    _note(capitals, BUY_NOTE_LINES)
    exports = (summary, note, capitals)
    contents = [export.read_bytes() for export in exports]
    protected = [note]
    for number, export in enumerate(exports):
        hard_link = tmp_path / f"hard {number}.pdf"
        hard_link.hardlink_to(export)
        protected.append(hard_link)
    # Windows lets only some users make a symbolic link.
    if sys.platform != "win32":
        soft_link = tmp_path / "soft.pdf"
        soft_link.symlink_to(note)
        protected.append(soft_link)
    report = summary.parent / "report.pdf"
    protected.append(report)

    _, saved, *replies = _ask(
        tmp_path,
        _calculate(summary, year=2025),
        _save(1, report),
        *(_save(1, path) for path in protected),
    )

    assert vars(saved.result) == {}
    assert report.read_bytes().startswith(b"%PDF")
    assert len(replies) == len(protected)
    for reply in replies:
        assert reply.stop.kind == "pdf"
        assert vars(reply.stop.details) == {"reason": "export"}
    assert [export.read_bytes() for export in exports] == contents


def test_no_pdf_while_fund_income_is_missing_or_not_final(tmp_path: Path) -> None:
    """Two funds are held: one has a figure missing, one a rate that is not final.

    The dates are set from today, so that the report's year has not ended.
    LATE's income is treated as received on `received`, which has come, and its
    last figure is a year older. SOON's period ends today, so the rate for its
    income is known in six months. The app cannot give the core the funds'
    figures yet, so the starter does.
    """
    today = dt.date.today()
    received = today if today.day <= 27 else today.replace(day=27)
    late_end = received - relativedelta(months=6)
    bought = late_end - relativedelta(months=13)
    year = get_tax_year_for_date(today)
    history = _write(
        tmp_path,
        "raw.csv",
        [
            RAW_HEADER,
            f"{bought},TRANSFER,,1,2000,0,GBP",
            f"{bought},BUY,LATE,10,100,0,GBP",
            f"{today - dt.timedelta(days=1)},BUY,SOON,10,100,0,GBP",
        ],
    )
    funds = _write(
        tmp_path,
        "funds.csv",
        [
            FUND_HEADER,
            f"XS0123456781,{late_end - relativedelta(years=1):%d/%m/%Y},GBP,0.50",
            f"XS9999999998,{today:%d/%m/%Y},USD,2.00",
        ],
    )
    lookups = tmp_path / "lookups"
    lookups.mkdir()
    rates = lookups / "exchange_rates.csv"
    rates.write_text(f"month,currency,rate\n{today},USD,1.25\n", encoding="utf-8")
    isins = lookups / "isin_translation.csv"
    isins.write_text(
        "ISIN,symbol\nXS0123456781,LATE\nXS9999999998,SOON\n", encoding="utf-8"
    )
    pdf = tmp_path / "report.pdf"

    calculated, refused = _ask(
        tmp_path,
        _calculate(history, year=year),
        _save(1, pdf),
        CGT_TEST_FUND_FILE=str(funds),
    )
    printed = run_cli(
        [
            *(sys.executable, "-m", "cgt_calc.main", "--year", str(year)),
            *("--raw-file", str(history), "--eri-raw-file", str(funds)),
            *("--isin-translation-file", str(isins)),
            *("--exchange-rates-file", str(rates), "--output", str(pdf)),
        ]
    ).stderr

    held_back = {
        "fund_income_missing": True,
        "fund_income_estimated_until": str(today + relativedelta(months=6)),
    }
    assert vars(calculated.result.pdf) == held_back
    assert vars(refused.stop.details) == {"reason": "fund_income", **held_back}
    assert not pdf.exists()
    not_written = "\nWARNING: The PDF report was not written: the "
    assert f"{not_written}income in this report lacks" in printed
    assert f"{not_written}excess reported income in these figures is" in printed


# ===== files the service writes =====


def test_a_failed_price_lookup_leaves_yahoos_files_in_the_lookups_folder(
    tmp_path: Path,
) -> None:
    """A spin-off whose price nobody gave makes the core ask Yahoo.

    Where the share came from is in the list folder. Yahoo's library keeps its
    own files, in the user's home folder unless told otherwise. The second
    calculation uses them again. The library logs its own errors, which are not
    written for the user.
    """
    history = _write(
        tmp_path,
        "raw.csv",
        [
            *(RAW_HEADER, PAID_IN),
            "2023-05-02,BUY,OLD,10,1,0,GBP",
            "2023-06-01,SPIN_OFF,NEW,10,0,0,GBP",
        ],
    )
    (tmp_path / "lists").mkdir()
    (tmp_path / "lists" / "spin_offs.csv").write_text("dst,src\nNEW,OLD\n")
    before = _files(tmp_path)

    replies = _ask(tmp_path, _calculate(history), _calculate(history))

    for reply in replies:
        assert reply.stop.kind == "lookup_failed"
        assert reply.stop.details.symbol in {"OLD", "NEW"}
        assert reply.stop.details.date == "2023-06-01"
        assert reply.stop.checks == []
    written = _files(tmp_path) - before
    # Without it, no request was tried and the test would show nothing.
    assert "notes/tried" in written
    assert "lookups/yahoo/tkr-tz.db" in written
    assert {path for path in written if not path.startswith("lookups/")} == {
        "notes/tried"
    }
