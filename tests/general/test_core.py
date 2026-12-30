"""Tests for running the calculation from another program, without the CLI."""

from __future__ import annotations

import ast
import datetime as dt
from decimal import Decimal, localcontext
from importlib.util import resolve_name
import os
from pathlib import Path
import sys
from typing import TYPE_CHECKING

import pytest

from cgt_calc import core
from cgt_calc.cli import main
from cgt_calc.core import CalculationRequest
from cgt_calc.core.exceptions import CgtError
from cgt_calc.core.model import CurrencyCode, DatePeriod
from cgt_calc.core.parsers.broker_registry import BrokerRegistry
from cgt_calc.core.request import check_paths

if TYPE_CHECKING:
    from cgt_calc.core.model import CapitalGainsReport

REPOSITORY = Path(__file__).resolve().parents[2]
THIS_YEAR = dt.datetime.now().year
RAW_HEADER = "date,action,symbol,quantity,price,fees,currency\n"
PAID_IN = "2023-04-10,TRANSFER,,1,2000,0,GBP"
# What each part of cgt_calc may import from it, "" being the package itself.
MAY_IMPORT = {
    "core": {"", "core", "resources"},
    "service": {"", "core", "resources", "service"},
    "cli": {"", "core", "resources", "cli", "version"},
}


def _source(module: str) -> Path | None:
    """Return the file of a cgt_calc module, or None for any other name."""
    if module.partition(".")[0] != "cgt_calc":
        return None
    path = REPOSITORY.joinpath(*module.split("."))
    files = (path / "__init__.py", path.with_suffix(".py"))
    return next((file for file in files if file.is_file()), None)


def _imported(module: str, source: Path) -> set[str]:
    """Name everything a module imports, inside functions and for types too.

    `from package import name` may import a module, so it gives both names.
    """
    package = module if source.name == "__init__.py" else module.rpartition(".")[0]
    names = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            origin = resolve_name("." * node.level + (node.module or ""), package)
            names |= {origin, *(f"{origin}.{alias.name}" for alias in node.names)}
    return names


def _must_not_import(part: str, name: str) -> bool:
    """Say whether a part of cgt_calc must not import this name.

    Any module not listed is refused, so a new one needs no entry here.
    """
    package, _, inside = name.partition(".")
    if package == "cgt_calc":
        return inside.partition(".")[0] not in MAY_IMPORT[part]
    return part != "cli" and package in {"argparse", "shtab"}


@pytest.mark.parametrize(
    ("part", "reached"),
    [
        (
            "core",
            {
                "cgt_calc.core.parsers.eri.importer",
                "cgt_calc.core.parsers.eri.importer.hsbc",
            },
        ),
        ("service", {"cgt_calc.service.__main__", "cgt_calc.service.requests"}),
        ("cli", {"cgt_calc.cli.args_parser", "cgt_calc.version"}),
    ],
)
def test_each_part_reaches_only_what_it_may_import(
    part: str, reached: set[str]
) -> None:
    """Nothing a module of the part imports, directly or not, is outside its reach.

    The core can then be used without the command line or the app's service, and
    neither of those depends on the other. Read from the source rather than from
    what is loaded, because a library may load argparse itself.
    """
    imported: dict[str, set[str]] = {}
    # Every file, because the core itself does not import the ERI importers.
    waiting = [
        ".".join(path.relative_to(REPOSITORY).with_suffix("").parts).removesuffix(
            ".__init__"
        )
        for path in (REPOSITORY / "cgt_calc" / part).rglob("*.py")
    ]
    while waiting:
        module = waiting.pop()
        source = _source(module)
        if module in imported or source is None:
            continue
        imported[module] = _imported(module, source)
        waiting += [
            name for name in imported[module] if not _must_not_import(part, name)
        ]
        # Importing a module runs the __init__.py of each package above it.
        waiting.append(module.rpartition(".")[0])

    found = {
        f"{module} imports {name}"
        for module, names in imported.items()
        for name in names
        if _must_not_import(part, name)
    }
    assert found == set()
    # The search read the part's own files, the packages and the data folder.
    packages = {"cgt_calc", "cgt_calc.core", "cgt_calc.resources"}
    assert packages | reached <= imported.keys()


def _raw(folder: Path, *rows: str) -> Path:
    """Write a RAW-format history and return its path."""
    path = folder / "raw.csv"
    path.write_text(RAW_HEADER + "".join(f"{row}\n" for row in rows), encoding="utf-8")
    return path


def _report(request: CalculationRequest) -> CapitalGainsReport:
    """Run the whole calculation."""
    return core.calculate(core.prepare(request, core.load(request)))


def test_the_core_calculates_a_gain_and_prints_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """40 of the 100 shares are sold in the tax year, and 10 bought after it.

    - The 100 shares cost 100 x 10 + 5 = 1005, so 40 of them cost 402.
    - The sale brings in 40 x 15 = 600 and costs 3 in fees.
    - The gain is 600 - 3 - 402 = 195.
    - The cash is 2000 - 1005 + 597 - 10 x 11 = 1482.
    """
    raw_file = _raw(
        tmp_path,
        PAID_IN,
        "2023-05-02,BUY,ACME,100,10,5,GBP",
        "2023-09-01,SELL,ACME,40,15,3,GBP",
        "2024-05-01,BUY,ACME,10,11,0,GBP",
    )
    request = CalculationRequest(tax_year=2023, input_files={"raw_file": raw_file})

    prepared = core.prepare(request, core.load(request))
    report = core.calculate(prepared)

    assert report.disposal_count == 1
    assert report.disposal_proceeds == Decimal(600)
    assert report.capital_gain == Decimal(195)
    assert report.capital_loss == 0
    assert prepared.totals.balance == {("Unknown", CurrencyCode("GBP")): Decimal(1482)}
    # The whole history's holding, even after the second pass, which stops at
    # the end of the tax year with 60 shares.
    assert {
        symbol: position.quantity for symbol, position in prepared.portfolio.items()
    } == {"ACME": Decimal(70)}
    assert capsys.readouterr().out == ""


def test_tickers_match_in_any_case_and_with_spaces(tmp_path: Path) -> None:
    """The CLI trims a ticker and puts it in upper case, and so does a request.

    FUND pays 10 x 0.70 = 7, which is interest once FUND is named. Selling GILT
    makes 20, which is exempt once GILT is named.
    """
    raw_file = _raw(
        tmp_path,
        PAID_IN,
        "2023-05-02,BUY,FUND,10,10,0,GBP",
        "2023-05-02,BUY,GILT,10,10,0,GBP",
        "2023-06-01,DIVIDEND,FUND,10,0.7,0,GBP",
        "2023-09-01,SELL,GILT,10,12,0,GBP",
    )

    report = _report(
        CalculationRequest(
            tax_year=2023,
            input_files={"raw_file": raw_file},
            interest_fund_tickers=(" fund ", ""),
            cgt_exempt_tickers=(" gilt ",),
        )
    )

    assert report.total_foreign_interest == Decimal(7)
    assert report.total_dividends_amount() == 0
    assert report.exempt_disposal_count == 1
    assert report.capital_gain == 0


def _days(start: str, end: str | None) -> DatePeriod:
    return DatePeriod(
        dt.date.fromisoformat(start), dt.date.fromisoformat(end) if end else None
    )


@pytest.mark.parametrize(
    ("tax_year", "period", "message"),
    [
        pytest.param(
            2007,
            None,
            f"tax_year must be between 2008 and {THIS_YEAR}, got 2007",
            id="before the first supported year",
        ),
        pytest.param(
            THIS_YEAR + 1,
            None,
            f"tax_year must be between 2008 and {THIS_YEAR}, got {THIS_YEAR + 1}",
            id="a year that has not begun",
        ),
        pytest.param(
            2007,
            _days("2007-05-01", "2007-06-01"),
            "tax_year must not be before 2008, got 2007",
            id="a period before the first supported year",
        ),
        pytest.param(
            2023,
            _days("2023-05-01", None),
            "period: the period from 2023-05-01 needs an end date",
            id="a period without an end",
        ),
        pytest.param(
            2023,
            _days("2023-05-02", "2023-05-01"),
            "period: the period from 2023-05-02 to 2023-05-01 ends before it starts",
            id="a period that ends before it starts",
        ),
        pytest.param(
            2023,
            _days("2023-04-05", "2023-05-01"),
            "period: 2023-04-05 to 2023-05-01 is not within tax_year 2023, "
            "6 April 2023 to 5 April 2024",
            id="a period that starts a day early",
        ),
        pytest.param(
            2023,
            _days("2024-04-01", "2024-04-06"),
            "period: 2024-04-01 to 2024-04-06 is not within tax_year 2023, "
            "6 April 2023 to 5 April 2024",
            id="a period that ends a day late",
        ),
        pytest.param(
            202324,
            _days("2023-05-01", "2023-06-01"),
            "period: 2023-05-01 to 2023-06-01 is not within tax_year 202324, "
            "6 April 202324 to 5 April 202325",
            id="a year too large for a date",
        ),
    ],
)
def test_a_tax_year_or_period_that_cannot_be_reported_is_refused(
    tax_year: int, period: DatePeriod | None, message: str
) -> None:
    """The request refuses what the CLI refuses while it reads the options."""
    with pytest.raises(CgtError) as error:
        CalculationRequest(tax_year=tax_year, period=period)

    assert str(error.value) == message


def test_a_non_residence_period_that_ends_before_it_starts_is_refused() -> None:
    """It would match no date, so it would change nothing without a word."""
    with pytest.raises(CgtError) as error:
        CalculationRequest(
            tax_year=2023,
            non_uk_resident_periods=(
                _days("2020-01-01", "2020-12-31"),
                _days("2022-05-02", "2022-05-01"),
            ),
        )

    assert str(error.value) == (
        "non_uk_resident_periods: the period from 2022-05-02 to 2022-05-01 ends "
        "before it starts"
    )


@pytest.mark.parametrize(
    ("tax_year", "period"),
    [
        pytest.param(2008, None, id="the first supported year"),
        pytest.param(THIS_YEAR, None, id="this year"),
        pytest.param(2023, _days("2023-04-06", "2024-04-05"), id="all of the tax year"),
        pytest.param(2023, _days("2023-05-01", "2023-05-01"), id="one day"),
        pytest.param(
            THIS_YEAR + 1,
            _days(f"{THIS_YEAR + 1}-05-01", f"{THIS_YEAR + 1}-06-01"),
            id="a period of a later year, as --from and --to allow",
        ),
    ],
)
def test_a_tax_year_or_period_at_the_edge_of_the_rules_is_accepted(
    tax_year: int, period: DatePeriod | None
) -> None:
    """The refusals stop where the CLI's do."""
    request = CalculationRequest(
        tax_year=tax_year,
        period=period,
        # One with no end is still running, and one may last a single day.
        non_uk_resident_periods=(
            _days("2022-05-01", None),
            _days("2020-05-01", "2020-05-01"),
        ),
    )

    assert (request.tax_year, request.period) == (tax_year, period)


WITHOUT_CACHE = "To run without reading or saving this file, pass {}= with nothing after the = sign."


@pytest.mark.parametrize(
    ("asked", "message"),
    [
        pytest.param(
            CalculationRequest(
                tax_year=2023,
                input_files={
                    "raw_file": Path("raw.csv"),
                    "trading212_dir": Path("gone"),
                },
            ),
            "input_files['trading212_dir']: path does not exist: 'gone'",
            id="a folder that does not exist beside a good file",
        ),
        pytest.param(
            CalculationRequest(
                tax_year=2023,
                input_files={
                    "raw_file": Path("raw.csv"),
                    "trading212_dir": Path("raw.csv"),
                },
            ),
            "input_files['trading212_dir']: expected directory path, got: 'raw.csv'",
            id="a file given as a folder",
        ),
        pytest.param(
            CalculationRequest(
                tax_year=2023,
                input_files={"raw_file": Path("raw.csv"), "trading212_dir": Path("-")},
            ),
            "input_files['trading212_dir']: path does not exist: '-'",
            id="stdin given as a folder",
        ),
        pytest.param(
            CalculationRequest(tax_year=2023, input_files={"raw_file": Path("folder")}),
            "input_files['raw_file']: expected file path, got: 'folder'",
            id="a folder given as a file",
        ),
        pytest.param(
            CalculationRequest(tax_year=2023, inputs=(Path("raw.csv"), Path("gone"))),
            "inputs: path does not exist: 'gone'",
            id="an INPUT that does not exist",
        ),
        pytest.param(
            CalculationRequest(
                tax_year=2023, input_files={"raw_file": Path("-")}, inputs=(Path("-"),)
            ),
            "input_files and inputs: '-' reads from stdin and can be given only "
            "once, but was given 2 times",
            id="stdin given twice",
        ),
        pytest.param(
            CalculationRequest(tax_year=2023, prices_file=Path("gone")),
            "prices_file: path does not exist: 'gone'",
            id="a prices file that does not exist",
        ),
        pytest.param(
            CalculationRequest(tax_year=2023, exchange_rates_file=Path("folder")),
            "exchange_rates_file: expected file path, got directory: 'folder'. "
            + WITHOUT_CACHE.format("--exchange-rates-file"),
            id="a folder as the exchange rates file",
        ),
        pytest.param(
            CalculationRequest(tax_year=2023, isin_translation_file=Path("folder")),
            "isin_translation_file: expected file path, got directory: 'folder'. "
            + WITHOUT_CACHE.format("--isin-translation-file"),
            id="a folder as the ISIN translation file",
        ),
        pytest.param(
            CalculationRequest(tax_year=2023, spin_offs_file=Path("folder")),
            "spin_offs_file: expected file path, got directory: 'folder'. "
            + WITHOUT_CACHE.format("--spin-offs-file"),
            id="a folder as the spin-offs file",
        ),
    ],
)
def test_a_path_that_cannot_be_the_one_meant_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    asked: CalculationRequest,
    message: str,
) -> None:
    """Each would otherwise leave out an export or a file without a word."""
    monkeypatch.chdir(tmp_path)
    _raw(Path(), PAID_IN)
    Path("folder").mkdir()

    with pytest.raises(CgtError) as error:
        core.load(asked)

    assert str(error.value) == message


def test_an_option_name_no_parser_declares_is_refused(tmp_path: Path) -> None:
    """A misspelt name would leave its export out, so the names are listed."""
    request = CalculationRequest(
        tax_year=2023, input_files={"raw_fle": _raw(tmp_path, PAID_IN)}
    )

    with pytest.raises(CgtError) as error:
        core.load(request)

    refusal, _, names = str(error.value).partition(" The names are ")
    assert refusal == "input_files: no option is named 'raw_fle'."
    assert {"raw_file", "schwab_dir", "eri_raw_file"} <= set(names.split(", "))


def test_a_folder_that_cannot_be_searched_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python 3.12 and 3.13 raise from `exists` for a file in such a folder."""

    def refuse(_self: Path) -> bool:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "exists", refuse)
    request = CalculationRequest(tax_year=2023, prices_file=Path("locked/prices.csv"))

    with pytest.raises(CgtError) as error:
        core.load(request)

    assert str(error.value) == "prices_file: [Errno 13] Permission denied"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes are POSIX only")
def test_a_pipe_is_accepted_without_being_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening one waits for its writer and could use up what it holds."""
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    monkeypatch.setattr(
        Path, "open", lambda *_args, **_options: pytest.fail("the pipe was opened")
    )

    check_paths(
        CalculationRequest(
            tax_year=2023,
            input_files={"raw_file": pipe},
            inputs=(pipe,),
            prices_file=pipe,
        ),
        BrokerRegistry.input_options(),
    )


def _run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    """Run cgt-calc in this process with exactly these arguments."""
    monkeypatch.setattr(sys, "argv", ["cgt-calc", *argv])
    # main() makes accidental float arithmetic fail for the whole process.
    with localcontext():
        return main()


def test_a_folder_at_a_default_cache_path_stops_the_run_before_the_dump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing is saved to the cache here, so the run used to ignore the folder.

    No option names the cache, so the CLI's option checks do not see it.
    """
    monkeypatch.chdir(tmp_path)
    Path("out/spin_offs.csv").mkdir(parents=True)
    _raw(Path(), PAID_IN, "2023-05-02,BUY,ACME,100,10,5,GBP")

    status = _run_cli(
        monkeypatch,
        *("--year", "2023", "--raw-file", "raw.csv", "--no-report"),
        *("--dump-transactions", "dump.csv"),
    )

    assert status == 1
    assert (
        "ERROR: spin_offs_file: expected file path, got directory: "
        f"'{Path('out/spin_offs.csv')}'. " + WITHOUT_CACHE.format("--spin-offs-file")
    ) in capsys.readouterr().err
    assert not Path("dump.csv").exists()


def test_a_default_cache_in_a_locked_folder_stops_the_run_before_the_dump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The file is there, so going on without it would leave out what it holds.

    From Python 3.14, `Path.exists` answers False for a file in such a folder.
    """
    monkeypatch.chdir(tmp_path)
    cache = Path("out/spin_offs.csv")
    cache.parent.mkdir()
    cache.write_text("dst,src\nSPUN,ACME\n", encoding="utf-8")
    _raw(Path(), PAID_IN, "2023-05-02,BUY,ACME,100,10,5,GBP")
    cache.parent.chmod(0)
    try:
        if os.access(cache.parent, os.X_OK):
            pytest.skip("this user may search the folder all the same")

        status = _run_cli(
            monkeypatch,
            *("--year", "2023", "--raw-file", "raw.csv", "--no-report"),
            # The other two defaults are in the same folder.
            *("--exchange-rates-file=", "--isin-translation-file="),
            *("--dump-transactions", "dump.csv"),
        )
    finally:
        cache.parent.chmod(0o755)

    assert status == 1
    assert (
        f"ERROR: spin_offs_file: unable to read file path: '{cache}': [Errno 13] "
        f"Permission denied: '{cache}'. " + WITHOUT_CACHE.format("--spin-offs-file")
    ) in capsys.readouterr().err
    assert not Path("dump.csv").exists()


def test_a_default_cache_path_below_a_file_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No cache can be there, so the run leaves nothing out by going on."""
    monkeypatch.chdir(tmp_path)
    Path("out").touch()
    _raw(Path(), PAID_IN)

    status = _run_cli(
        monkeypatch, "--year", "2023", "--raw-file", "raw.csv", "--no-report"
    )

    assert status == 0


def test_a_cache_path_no_file_can_have_is_refused() -> None:
    """Python raises a ValueError for it, which a caller would not expect."""
    request = CalculationRequest(tax_year=2023, spin_offs_file=Path("spin\0offs"))

    with pytest.raises(CgtError, match="spin_offs_file: unable to read file path: "):
        core.load(request)


@pytest.mark.parametrize(
    ("option", "content"),
    [
        ("--prices-file", 'date,symbol,price\n"May 02, 2023",ACME,10\n'),
        ("--spin-offs-file", "dst,src\nSPUN,ACME\n"),
    ],
    ids=["prices", "cache"],
)
def test_a_file_named_like_the_stdin_marker_can_be_given_as_a_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, option: str, content: str
) -> None:
    """`./-` names a file, although Python reads it as the same path as `-`."""
    monkeypatch.chdir(tmp_path)
    Path("-").write_text(content, encoding="utf-8")
    _raw(Path(), PAID_IN)

    status = _run_cli(
        monkeypatch,
        *("--year", "2023", "--raw-file", "raw.csv", "--no-report", option, "./-"),
    )

    assert status == 0


def test_the_summary_is_printed_before_an_error_in_the_second_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The balance helps to find the row that stopped the run.

    Only the second pass finds that no ACME is held to take the cost.
    """
    monkeypatch.chdir(tmp_path)
    _raw(Path(), PAID_IN, "2023-05-02,FEE,ACME,1,0,5,GBP")

    status = _run_cli(
        monkeypatch, "--year", "2023", "--raw-file", "raw.csv", "--no-report"
    )

    assert status == 1
    printed = capsys.readouterr()
    assert "Cannot add the cost of the FEE row for ACME" in printed.err
    assert "Final balance\n  Unknown: 1995.00 (GBP)\n" in printed.out
