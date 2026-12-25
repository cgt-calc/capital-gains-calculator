"""Unit and integration tests."""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
from decimal import Decimal, localcontext
from enum import Enum
import itertools
import logging
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING

import pdfplumber
import pytest
import typst

from cgt_calc.cli import main
from cgt_calc.cli.render_text import render_text
from cgt_calc.core import stock_split_planning
from cgt_calc.core.calculator import CapitalGainsCalculator
from cgt_calc.core.const import (
    BALANCE_CHECK_CONTEXT_ROWS,
    BASIC_RATE_LIMITS,
    CAPITAL_GAIN_ALLOWANCES,
    CAPITAL_GAINS_TAX_RATES,
    DIVIDEND_ALLOWANCES,
    ERI_TAX_DATE_DELTA,
    PERSONAL_ALLOWANCES,
    PRE_POOLING_REFUSED_ACTIONS,
    RENAME_DESCRIPTION_PREFIX,
)
from cgt_calc.core.currency_converter import CurrencyConverter
from cgt_calc.core.current_price_fetcher import CurrentPriceFetcher
from cgt_calc.core.exceptions import (
    AmountMissingError,
    CalculationError,
    InvalidTransactionError,
    IsinMissingError,
    PriceMissingError,
    QuantityNotPositiveError,
    Shortfall,
)
from cgt_calc.core.isin_converter import IsinConverter
from cgt_calc.core.model import (
    ActionType,
    BrokerTransaction,
    CapitalGainsReport,
    CurrencyCode,
    DatePeriod,
    Isin,
    Position,
    RuleType,
    TransactionSource,
)
from cgt_calc.core.parsers.broker_registry import _transaction_sort_key
from cgt_calc.core.parsers.eri.model import ERITransaction
from cgt_calc.core.parsers.vanguard import VanguardTransaction
from cgt_calc.core.rename_planning import RENAME_DAY_UNSUPPORTED_ACTIONS
from cgt_calc.core.share_prices import SharePrices
from cgt_calc.core.spin_off_handler import SpinOffHandler
from cgt_calc.core.stock_splits import (
    QUANTITY_DECREASING_ACTIONS,
    QUANTITY_INCREASING_ACTIONS,
    SplitTransformation,
)
from cgt_calc.core.util import round_decimal
from tests.utils import (
    assert_stdout_matches,
    build_cmd,
    pdf_text,
    report_path,
    report_text,
    run_cli,
)

from .calc_test_data import (
    GBP,
    buy_transaction,
    calc_basic_data,
    eri_transaction,
    interest_transaction,
    sell_transaction,
    split_transaction,
    transaction,
    transfer_to_spouse_transaction,
    transfer_transaction,
)
from .calc_test_data_2 import calc_basic_data_2

if TYPE_CHECKING:
    import argparse

    from cgt_calc.core.model import CalculationLog


# USD to GBP exchange rate used in tests (creates repeating decimals)
USD_TO_GBP = Decimal(6) / Decimal(7)  # 0.857142857...


def gbp_from_usd(usd: str, qty: int) -> Decimal:
    """Convert USD amount to GBP for testing with repeating decimal exchange rate."""
    return Decimal(qty) * Decimal(usd) * USD_TO_GBP


def get_report(
    calculator: CapitalGainsCalculator, broker_transactions: list[BrokerTransaction]
) -> CapitalGainsReport:
    """Get calculation report.

    Hand-built transactions stand for one history written in order, the way a
    RAW file is, so they are given the provenance a parser would give them:
    one declared account, one file, and the order they are listed in. The
    calculator needs that to place a same-day row either side of a share
    reorganisation, and refuses rather than guess without it. A test that
    means two separate sources sets its own provenance.
    """
    for index, broker_transaction in enumerate(broker_transactions):
        if broker_transaction.source is None:
            broker_transaction.source = TransactionSource(
                parser="Testing",
                account="Testing account",
                file=Path("testing.csv"),
                row=index + 2,
                index=index,
                rows_in_time_order=True,
            )
    calculator.prepare_history(broker_transactions)
    prepared = copy.deepcopy(calculator.state.history)
    report = calculator.calculate_capital_gain()
    assert calculator.state.history == prepared, (
        "the matching replay wrote into the prepared history"
    )
    return report


def create_calculator(
    *,
    tax_year: int,
    balance_check: bool = True,
    cgt_exempt_tickers: list[str] | None = None,
    gifts_to_spouse: bool = False,
    interest_fund_tickers: list[str] | None = None,
) -> CapitalGainsCalculator:
    """Create a calculator with standard test configuration.

    Mirrors the command line: the tax year has to be given, by name, and
    the balance check is on unless a test turns it off. The converter
    comes from the factory so it follows the runtime mode, sharing the
    recorded rates file with the command-line runs: a missing rate is
    fetched and recorded under plain pytest and refused, with a message
    saying how to record it, under the strict pre-commit and CI runs.
    """
    currency_converter = CurrencyConverter.create(Path("tests/exchange_rates_data.csv"))
    price_fetcher = CurrentPriceFetcher(currency_converter, {}, {})
    return CapitalGainsCalculator(
        tax_year,
        currency_converter,
        IsinConverter(),
        price_fetcher,
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=interest_fund_tickers or [],
        cgt_exempt_tickers=cgt_exempt_tickers,
        balance_check=balance_check,
        gifts_to_spouse=gifts_to_spouse,
    )


@pytest.mark.parametrize("module", ["cli", "main"])
def test_main_prints_help_when_no_arguments(module: str) -> None:
    """Ensure CLI prints help text when invoked without arguments.

    argparse names the program `cli.py` or `main.py` up to Python 3.13, and by
    the whole command from 3.14.
    """
    result = subprocess.run(
        [sys.executable, "-m", f"cgt_calc.{module}"],
        capture_output=True,
        encoding="utf-8",
        check=False,
        # A narrow terminal would wrap the line straight after the name.
        env=os.environ | {"COLUMNS": "80"},
    )
    program = (
        f"{Path(sys.executable).name} -m cgt_calc.{module}"
        if sys.version_info >= (3, 14)
        else f"{module}.py"
    )

    assert result.returncode == 0
    assert result.stdout.startswith(f"usage: {program} [")
    assert "Calculate UK capital gains" in result.stdout
    assert "--no-report" in result.stdout


def test_no_report_completion_message() -> None:
    """Ensure a terminal-only run does not claim to generate a report."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "cgt_calc.main",
            "--year",
            "2022",
            "--raw-file",
            "tests/raw/data/test_data.csv",
            "--no-balance-check",
            "--no-report",
            "--exchange-rates-file",
            "tests/exchange_rates_data.csv",
        ],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 0
    stderr_lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert stderr_lines[-1] == "Done! Calculations complete (PDF generation skipped)."


def test_interest_tax_totals_are_positive() -> None:
    """Ensure interest tax totals are reported as positive amounts."""
    date = dt.date(2024, 5, 1)
    currency_converter = CurrencyConverter(
        None, {date: {CurrencyCode("USD"): Decimal(1)}}
    )
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )
    broker_transactions = [
        BrokerTransaction(
            date=date,
            action=ActionType.INTEREST_TAX,
            symbol=None,
            description="NRA Tax Adj",
            quantity=None,
            price=None,
            fees=Decimal(0),
            amount=Decimal("-20.31"),
            currency=CurrencyCode("USD"),
            broker="Charles Schwab",
        )
    ]
    report = get_report(calculator, broker_transactions)
    assert report.total_interest_tax == Decimal("20.31")


def test_interest_tax_reversals_cancel_across_months() -> None:
    """A withholding reversed in a later month must net to zero tax."""
    march = dt.date(2025, 3, 1)
    april = dt.date(2025, 4, 1)
    currency_converter = CurrencyConverter(
        None,
        {
            march: {CurrencyCode("USD"): Decimal(1)},
            april: {CurrencyCode("USD"): Decimal(1)},
        },
    )
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )
    broker_transactions = [
        BrokerTransaction(
            date=march,
            action=ActionType.INTEREST_TAX,
            symbol=None,
            description="NRA Tax Adj",
            quantity=None,
            price=None,
            fees=Decimal(0),
            amount=Decimal("-5.00"),
            currency=CurrencyCode("USD"),
            broker="Charles Schwab",
        ),
        BrokerTransaction(
            date=april,
            action=ActionType.INTEREST_TAX,
            symbol=None,
            description="NRA Tax Adj reversal",
            quantity=None,
            price=None,
            fees=Decimal(0),
            amount=Decimal("5.00"),
            currency=CurrencyCode("USD"),
            broker="Charles Schwab",
        ),
    ]
    report = get_report(calculator, broker_transactions)
    assert report.total_interest_tax == Decimal(0)


ERI_ISIN = Isin("US5949181045")


def test_eri_duplicate_report_within_tolerance_is_skipped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A second ERI report within the 0.0001 tolerance is a harmless duplicate.

    ``add_eri`` compares consecutive reports for the same symbol/date with
    ``approx_equal(previous_price, price, Decimal("0.0001"))``. Prices this
    close should be treated as the same report arriving twice (e.g. from
    overlapping input files) and simply skipped with a warning.
    """
    date = dt.date(2024, 6, 30)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"VWRL"}

    transactions: list[BrokerTransaction] = [
        ERITransaction(
            date=date,
            isin=ERI_ISIN,
            price=Decimal("1.00000"),
            currency=CurrencyCode("GBP"),
        ),
        ERITransaction(
            date=date,
            isin=ERI_ISIN,
            price=Decimal("1.00005"),
            currency=CurrencyCode("GBP"),
        ),
    ]

    calculator.prepare_history(transactions)

    assert "Skipping duplicated ERI transaction" in caplog.text
    assert calculator.eris[date]["VWRL"].price == Decimal("1.00000")


def test_eri_conflicting_report_raises_invalid_transaction_error() -> None:
    """A second ERI report that materially differs must raise, not be accepted.

    Regression test: ``approx_equal`` used to ignore its ``approx_quantity``
    argument and always compare against a hardcoded ``Decimal("0.01")``. Since
    ``add_eri`` calls it with a much tighter ``Decimal("0.0001")`` tolerance to
    tell apart a duplicate report from a genuinely conflicting one, that bug
    made any two ERI prices within 0.01 GBP of each other silently accepted as
    duplicates (first-seen price wins), even though they should have raised
    ``InvalidTransactionError``. Here the prices differ by 0.005, which is
    more than the intended 0.0001 tolerance but less than the old, buggy 0.01
    one.
    """
    date = dt.date(2024, 6, 30)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"VWRL"}

    transactions: list[BrokerTransaction] = [
        ERITransaction(
            date=date,
            isin=ERI_ISIN,
            price=Decimal("1.0000"),
            currency=CurrencyCode("GBP"),
        ),
        ERITransaction(
            date=date,
            isin=ERI_ISIN,
            price=Decimal("1.0050"),
            currency=CurrencyCode("GBP"),
        ),
    ]

    message = (
        "Two different excess reported income figures for VWRL for the period "
        "ending 2024-06-30: 1.0050 GBP a unit on the row below, and 1.0000 GBP a "
        "unit"
    )
    with pytest.raises(InvalidTransactionError, match=re.escape(message)):
        calculator.prepare_history(transactions)


def _eri_row(
    date: dt.date, price: str, currency: CurrencyCode, file: str, row: int
) -> ERITransaction:
    """Build an ERI row read from `row` of `file`, as the ERI parser records it."""
    transaction = ERITransaction(
        date=date, isin=ERI_ISIN, price=Decimal(price), currency=currency
    )
    transaction.source = TransactionSource(file=Path(file), row=row)
    return transaction


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("0", "0.0200", id="a figure after a nil report"),
        pytest.param("0.0200", "0", id="a nil report after a figure"),
    ],
)
def test_a_nil_eri_report_conflicts_with_a_figure_for_the_same_period(
    first: str, second: str
) -> None:
    """A nil report is a report, so a figure for the same period contradicts it.

    The two differ by 0.0200, far more than the 0.0001 tolerance, in either
    order. Nothing says which is right, so the run stops rather than use one.
    Both are rows 2 and 3 of the user's own file: the error prints row 3
    beneath it and names row 2 as where the other figure is.
    """
    date = dt.date(2024, 6, 30)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"VWRL"}
    transactions: list[BrokerTransaction] = [
        _eri_row(date, first, GBP, "eri.csv", 2),
        _eri_row(date, second, GBP, "eri.csv", 3),
    ]

    message = (
        "Two different excess reported income figures for VWRL for the period "
        f"ending 2024-06-30: {second} GBP a unit on the row below, and {first} GBP "
        "a unit on row 2 of your --eri-raw-file. cgt-calc cannot tell which is "
        "right. Check the fund's report, then correct or remove the row below."
    )
    with pytest.raises(InvalidTransactionError, match=re.escape(message)):
        calculator.prepare_history(transactions)


def test_two_nil_eri_reports_for_one_period_are_a_duplicate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A second nil report for the same period is the same report read twice.

    It is skipped with the duplicate warning, and neither reaches the
    calculation: a nil report adds nothing to the holding's cost or income.
    """
    date = dt.date(2024, 6, 30)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"VWRL"}

    calculator.prepare_history(
        [
            ERITransaction(date=date, isin=ERI_ISIN, price=Decimal(0), currency=GBP)
            for _ in range(2)
        ]
    )

    assert _warnings(caplog) == [
        (
            "Skipping duplicated ERI transaction: 2024-06-30 Excess reported "
            f"income, price 0 GBP\n  N/A (ISIN {ERI_ISIN})"
        )
    ]
    assert date not in calculator.eris


def _rename_transaction(date: dt.date, old: str, new: str) -> BrokerTransaction:
    """Build a RENAME BrokerTransaction that moves the pool from old to new."""
    return BrokerTransaction(
        date=date,
        action=ActionType.RENAME,
        symbol=new,
        description=f"{RENAME_DESCRIPTION_PREFIX}{old}",
        quantity=Decimal(0),
        price=None,
        fees=Decimal(0),
        amount=Decimal(0),
        currency=CurrencyCode("GBP"),
        broker="Test",
    )


# An ERI in dollars for the period ending 30 June 2024, distributed on
# 30 December 2024, at different rates on those two dates.
ERI_PERIOD_END = dt.date(2024, 6, 30)
ERI_DISTRIBUTION_DATE = ERI_PERIOD_END + ERI_TAX_DATE_DELTA
USD = CurrencyCode("USD")


def _eri_calculator(
    rates: dict[dt.date, dict[CurrencyCode, Decimal]],
    today: dt.date,
    tax_year: int = 2024,
    interest_fund_tickers: list[str] | None = None,
    period: tuple[dt.date, dt.date] | None = None,
    non_uk_resident_periods: list[DatePeriod] | None = None,
) -> CapitalGainsCalculator:
    """Create a calculator with only `rates`, running on `today`."""
    currency_converter = CurrencyConverter(None, rates)
    calculator = CapitalGainsCalculator(
        tax_year,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=interest_fund_tickers or [],
        balance_check=False,
        period_start=period[0] if period else None,
        period_end=period[1] if period else None,
        non_uk_resident_periods=non_uk_resident_periods,
    )
    calculator.isin_converter.data[ERI_ISIN] = {"VWRL"}
    calculator.ingester.today = today
    return calculator


def _usd_eri(price: str) -> ERITransaction:
    return ERITransaction(
        date=ERI_PERIOD_END, isin=ERI_ISIN, price=Decimal(price), currency=USD
    )


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]


def _provisional_warning(symbol: str) -> str:
    """Give the warning for this module's ERI applied while its rate is unknown."""
    return (
        f"The excess reported income of {symbol} for the period ending "
        "2024-06-30 is converted at the period-end rate for now: cgt-calc uses "
        "the rate for its fund distribution date, 2024-12-30, once that date has "
        "come. Run cgt-calc again on or after that date for the final figure."
    )


def _early_disposal_message(symbol: str, date: str) -> str:
    """Give the message for a disposal whose cost carries this module's ERI."""
    return (
        f"The cost of the disposal of {symbol} on {date} includes the excess "
        "reported income for the period ending 2024-06-30, whose fund "
        "distribution date, 2024-12-30, comes after the disposal. cgt-calc adds "
        "it to the cost at the same pound amount as the income. The regulations "
        "do not settle whether the cost should instead use the rate for the "
        "disposal date. See "
        "https://cgt-calc.uk/offshore-funds/#disposals-before-the-distribution-date"
    )


# The PDF's note on the disposal in the tests below, before its last words.
_EARLY_DISPOSAL_NOTE = (
    "Number of units left in the pool: 0. The cost of this disposal includes "
    "the excess reported income for the period ending 30 Jun 2024, whose fund "
    "distribution date, 30 Dec 2024, comes after the disposal. This calculation "
    "adds it to the cost at the same pound amount as the income, converted at the "
    "rate for its fund distribution date (Offshore Funds (Tax) Regulations 2009, "
    "regulation 99). The regulations do not say whether the rate for the disposal "
    "date should be used instead."
)
_ESTIMATED_COSTS_TEXT = (
    "Allowable costs include excess reported income estimated at the period-end "
    "rate. Run cgt-calc again on or after its distribution date for the final "
    "figures."
)


@pytest.mark.parametrize(
    (
        "today",
        "interest_fund",
        "costs",
        "estimated_until",
        "text_lines",
        "pdf_phrases",
        "warnings",
    ),
    [
        # The distribution date has come: 10 x USD 2 at its rate, 1.60, is
        # £12.50, and the costs are 800.00 + 12.50.
        pytest.param(
            ERI_DISTRIBUTION_DATE,
            False,
            "812.50",
            None,
            ["VWRL: £12.50 (included as dividend)"],
            [
                "VWRL cost increased by £12.50 (£1.2500/unit) Rule",
                _EARLY_DISPOSAL_NOTE,
                "Distribution 1: VWRL (dividend) for £12.50 (£1.2500/unit) Page",
                (
                    "dividends proceeds £12.50 (including £12.50 from excess "
                    "reported income distributions) Total"
                ),
            ],
            [],
            id="known",
        ),
        # It has not: the period-end rate, 1.25, stands in, so 10 x USD 2 is
        # £16.00 for now, and the costs are 800.00 + 16.00. The terminal output
        # marks every such figure and total, and the CLI writes no PDF until the
        # distribution date; the template prints no estimate wording at all.
        pytest.param(
            ERI_DISTRIBUTION_DATE - dt.timedelta(days=1),
            False,
            "816.00",
            ERI_DISTRIBUTION_DATE,
            [
                _ESTIMATED_COSTS_TEXT,
                (
                    "Proceeds include excess reported income estimated at the "
                    "period-end rate, marked below."
                ),
                (
                    "VWRL: £16.00 (included as dividend, estimated at the "
                    "period-end rate until 2024-12-30)"
                ),
            ],
            [
                (
                    "dividends proceeds £16.00 (including £16.00 from excess "
                    "reported income distributions) Total"
                ),
                "VWRL cost increased by £16.00 (£1.6000/unit) Rule",
                _EARLY_DISPOSAL_NOTE,
                "Distribution 1: VWRL (dividend) for £16.00 (£1.6000/unit) Page",
            ],
            [_provisional_warning("VWRL")],
            id="provisional",
        ),
        # A bond fund's ERI is interest, and the interest total is marked.
        pytest.param(
            ERI_DISTRIBUTION_DATE - dt.timedelta(days=1),
            True,
            "816.00",
            ERI_DISTRIBUTION_DATE,
            [
                _ESTIMATED_COSTS_TEXT,
                (
                    "Foreign proceeds include excess reported income estimated at "
                    "the period-end rate, marked below."
                ),
                (
                    "VWRL: £16.00 (included as interest, estimated at the "
                    "period-end rate until 2024-12-30)"
                ),
            ],
            [
                (
                    "foreign interests proceeds £16.00 (including £16.00 from "
                    "excess reported income distributions) Total"
                ),
                "VWRL cost increased by £16.00 (£1.6000/unit) Rule",
                _EARLY_DISPOSAL_NOTE,
                "Distribution 1: VWRL (interest) for £16.00 (£1.6000/unit) Page",
            ],
            [_provisional_warning("VWRL")],
            id="provisional interest",
        ),
    ],
)
def test_eri_is_converted_at_the_fund_distribution_date_rate(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    today: dt.date,
    interest_fund: bool,
    costs: str,
    estimated_until: dt.date | None,
    text_lines: list[str],
    pdf_phrases: list[str],
    warnings: list[str],
) -> None:
    """ERI is income on its distribution date, so it is converted at that rate.

    The cost added to the pool is the income charged to tax (Offshore Funds
    (Tax) Regulations 2009, reg 99(3)), so it uses the same figure. Ten units
    bought on 3 June 2024 for USD 1,000 at 1.25 cost £800.00. They are sold on
    2 September for USD 1,100 at 1.10, £1,000.00: before the distribution
    date, so the sale is flagged as resting on cgt-calc's assumption, and the
    sale date's rate takes no part in the ERI.

    The text report's lines that mention an estimate, and the PDF's phrases
    about the ERI, are pinned whole: each place says it once, or not at all.
    """
    sale_date = dt.date(2024, 9, 2)
    calculator = _eri_calculator(
        {
            dt.date(2024, 6, 3): {USD: Decimal("1.25")},
            ERI_PERIOD_END: {USD: Decimal("1.25")},
            sale_date: {USD: Decimal("1.10")},
            ERI_DISTRIBUTION_DATE: {USD: Decimal("1.60")},
        },
        today,
        interest_fund_tickers=["VWRL"] if interest_fund else None,
    )
    transactions = [
        transfer_transaction(dt.date(2024, 6, 3), 1000),
        buy_transaction(dt.date(2024, 6, 3), "VWRL", 10, 100, 0, -1000),
        _usd_eri("2"),
        sell_transaction(sale_date, "VWRL", 10, 110, 0, 1100),
    ]
    caplog.set_level(logging.INFO)

    report = calculator.calculate(transactions)

    assert report.allowable_costs == Decimal(costs)
    # The CLI writes no PDF until this date (see the CLI test in test_eri_raw).
    assert report.eri_estimated_until == estimated_until
    assert _early_disposals(caplog) == [_early_disposal_message("VWRL", "2024-09-02")]
    text = [line.strip() for line in render_text(report).splitlines()]
    assert [
        line for line in text if "stimated" in line or line.startswith("VWRL:")
    ] == text_lines
    pdf = report_text(report, tmp_path)
    assert [phrase for phrase in pdf_phrases if phrase not in pdf] == []
    # One mark for each phrase that carries one, and the disposal noted once.
    assert pdf.count("stimated at the period-end rate") == sum(
        "stimated at the period-end rate" in phrase for phrase in pdf_phrases
    )
    assert pdf.count("The cost of this disposal includes") == 1
    # The PDF is the user's own report: it does not name the tool, even split
    # across a line break, and has no links or other annotations.
    assert re.search(r"cgt-?\s*calc", pdf, re.IGNORECASE) is None
    with pdfplumber.open(tmp_path / "report.pdf") as document:
        assert [note for page in document.pages for note in page.annots] == []
    assert _warnings(caplog) == warnings


def test_the_same_eri_in_two_currencies_is_a_duplicate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reports in two currencies are compared in pounds, at the ERI's rate.

    USD 2 at the distribution date rate of 1.60 is the £1.25 the other report
    gives, so the second is skipped as the same report arriving twice.
    """
    calculator = _eri_calculator(
        {ERI_DISTRIBUTION_DATE: {USD: Decimal("1.60")}}, ERI_DISTRIBUTION_DATE
    )
    pounds = ERITransaction(
        date=ERI_PERIOD_END, isin=ERI_ISIN, price=Decimal("1.25"), currency=GBP
    )

    calculator.prepare_history([pounds, _usd_eri("2")])

    assert "Skipping duplicated ERI transaction" in caplog.text


def test_nil_eri_reports_in_two_currencies_are_a_duplicate_needing_no_rate(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A nil report in pounds and one in dollars agree without a rate.

    Nil is nil in any currency. The period ends on 2099-06-30, for which HMRC
    has published no rate, and the calculator has no rates of its own, so
    converting either figure to compare them would stop the run.
    """
    calculator = _eri_calculator({}, ERI_DISTRIBUTION_DATE)

    calculator.prepare_history(
        [
            ERITransaction(
                date=dt.date(2099, 6, 30),
                isin=ERI_ISIN,
                price=Decimal(0),
                currency=currency,
            )
            for currency in (GBP, USD)
        ]
    )

    assert "Skipping duplicated ERI transaction" in caplog.text


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(("0", GBP), ("0.0200", USD), id="a dollar figure after a nil one"),
        pytest.param(("0.0200", USD), ("0", GBP), id="a nil report after a dollar one"),
    ],
)
def test_a_nil_eri_report_conflicts_with_a_figure_in_another_currency_without_a_rate(
    first: tuple[str, CurrencyCode], second: tuple[str, CurrencyCode]
) -> None:
    """A nil report in pounds and a dollar figure disagree without a rate.

    However the 0.0200 dollars converted, it would not be nil, so the run
    stops with the conflict rather than ask for a rate, in either order. As
    above, HMRC has published no rate for the 2099-06-30 period end and the
    calculator has none, so a conversion would stop the run with another
    error. The first row is a bundled file's and the second the user's, so the
    error names the bundled data as where the other figure is. The bundled
    row has the lower number, so only the file, not the row order, tells
    them apart.
    """
    calculator = _eri_calculator({}, ERI_DISTRIBUTION_DATE)
    period_end = dt.date(2099, 6, 30)
    transactions: list[BrokerTransaction] = [
        _eri_row(period_end, *first, "bundled_eri.csv", 2),
        _eri_row(period_end, *second, "eri.csv", 5),
    ]

    message = (
        "Two different excess reported income figures for VWRL for the period "
        f"ending 2099-06-30: {second[0]} {second[1]} a unit on the row below, and "
        f"{first[0]} {first[1]} a unit in cgt-calc's bundled data. cgt-calc "
        "cannot tell which is right. Check the fund's report, then correct or "
        "remove the row below."
    )
    with pytest.raises(InvalidTransactionError, match=re.escape(message)):
        calculator.prepare_history(transactions)


def test_an_eri_that_is_never_used_needs_no_exchange_rate() -> None:
    """A report is converted when first used, so an unused one needs no rate.

    The bundled data reports on many funds a user never held. This report is
    for a period HMRC has published no rate for, and the calculator has no
    rates at all, so looking one up would fail the run.
    """
    calculator = _eri_calculator({}, ERI_DISTRIBUTION_DATE)
    unused = ERITransaction(
        date=dt.date(2099, 6, 30), isin=ERI_ISIN, price=Decimal(2), currency=USD
    )

    report = calculator.calculate([unused])

    assert "Excess Reported Income" not in render_text(report)


def _held_over_the_period_end(*trades: BrokerTransaction) -> list[BrokerTransaction]:
    """Ten units bought before this module's ERI period end, then `trades`."""
    return [
        transfer_transaction(dt.date(2024, 6, 3), 1000),
        buy_transaction(dt.date(2024, 6, 3), "VWRL", 10, 100, 0, -1000),
        *trades,
    ]


@pytest.mark.parametrize(
    ("transactions", "flagged"),
    [
        # The last day before the distribution date is still before it.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(dt.date(2024, 12, 29), "VWRL", 10, 110, 0, 1100)
                ),
                _usd_eri("2"),
            ],
            ["VWRL on 2024-12-29"],
            id="the day before the distribution date",
        ),
        # On the distribution date the income has been received.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(ERI_DISTRIBUTION_DATE, "VWRL", 10, 110, 0, 1100)
                ),
                _usd_eri("2"),
            ],
            [],
            id="on the distribution date",
        ),
        # In pounds there is no rate to choose.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(dt.date(2024, 9, 2), "VWRL", 10, 110, 0, 1100)
                ),
                ERITransaction(
                    date=ERI_PERIOD_END, isin=ERI_ISIN, price=Decimal(2), currency=GBP
                ),
            ],
            [],
            id="sterling",
        ),
        # Sold in full, then bought again more than 30 days later: the new
        # pool never had the ERI.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(dt.date(2024, 7, 15), "VWRL", 10, 110, 0, 1100),
                    buy_transaction(dt.date(2024, 9, 16), "VWRL", 10, 100, 0, -1000),
                    sell_transaction(dt.date(2024, 10, 15), "VWRL", 10, 110, 0, 1100),
                ),
                _usd_eri("2"),
            ],
            ["VWRL on 2024-07-15"],
            id="sold in full and bought again",
        ),
        # Topped up while still holding: the pool keeps the ERI it had.
        pytest.param(
            [
                *_held_over_the_period_end(
                    buy_transaction(dt.date(2024, 8, 1), "VWRL", 5, 100, 0, -500),
                    sell_transaction(dt.date(2024, 9, 2), "VWRL", 15, 110, 0, 1650),
                ),
                _usd_eri("2"),
            ],
            ["VWRL on 2024-09-02"],
            id="topped up after the period end",
        ),
        # Sold in full and bought back within 30 days: that sale is matched
        # with the repurchase, which takes on the pool's cost, ERI included.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(dt.date(2024, 7, 15), "VWRL", 10, 110, 0, 1100),
                    buy_transaction(dt.date(2024, 7, 20), "VWRL", 10, 100, 0, -1000),
                    sell_transaction(dt.date(2024, 9, 2), "VWRL", 10, 110, 0, 1100),
                ),
                _usd_eri("2"),
            ],
            ["VWRL on 2024-09-02"],
            id="bought back within 30 days",
        ),
        # Sold before the period end and bought back after it, within 30
        # days: the ERI reaches the pool through the repurchase.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(dt.date(2024, 6, 25), "VWRL", 10, 110, 0, 1100),
                    buy_transaction(dt.date(2024, 7, 2), "VWRL", 10, 100, 0, -1000),
                    sell_transaction(dt.date(2024, 9, 2), "VWRL", 10, 110, 0, 1100),
                ),
                _usd_eri("2"),
            ],
            ["VWRL on 2024-09-02"],
            id="bought back across the period end",
        ),
        # Half held at the period end and half bought back: the ERI reaches
        # the pool both ways, and the sale is flagged once.
        pytest.param(
            [
                *_held_over_the_period_end(
                    sell_transaction(dt.date(2024, 6, 25), "VWRL", 5, 110, 0, 550),
                    buy_transaction(dt.date(2024, 7, 2), "VWRL", 5, 100, 0, -500),
                    sell_transaction(dt.date(2024, 9, 2), "VWRL", 10, 110, 0, 1100),
                ),
                _usd_eri("2"),
            ],
            ["VWRL on 2024-09-02"],
            id="half bought back across the period end",
        ),
        # A rename takes the pool and the ERI in its cost to the new name.
        pytest.param(
            [
                *_held_over_the_period_end(
                    _rename_transaction(dt.date(2024, 7, 10), "VWRL", "NEW"),
                    sell_transaction(dt.date(2024, 9, 2), "NEW", 10, 110, 0, 1100),
                ),
                _usd_eri("2"),
            ],
            ["NEW on 2024-09-02"],
            id="renamed",
        ),
    ],
)
def test_a_disposal_is_flagged_while_its_pool_carries_eri_not_yet_distributed(
    caplog: pytest.LogCaptureFixture,
    transactions: list[BrokerTransaction],
    flagged: list[str],
) -> None:
    """Only a disposal from a pool whose cost has foreign ERI still to come.

    For such a disposal cgt-calc assumes the ERI's cost is the income's
    figure, which the regulations do not settle. Every rate is 1, so only the
    flags differ.
    """
    calculator = _eri_calculator(_flat_rates(transactions), ERI_DISTRIBUTION_DATE)
    caplog.set_level(logging.INFO)

    calculator.calculate(transactions)

    assert _flagged_disposals(caplog) == flagged


def test_a_disposal_flagged_in_an_earlier_tax_year_is_not_flagged_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A later year's run names a disposal outside it only at debug level.

    Five of ten units are sold on 2 September 2024, before the distribution
    date, in 2024/25, and five on 2 May 2025, after it, in 2025/26. The
    2025/26 run has no flagged disposal to report: the first is in a report
    for an earlier year, so it is logged for debugging only, and the second
    comes after the distribution date.
    """
    transactions = [
        *_held_over_the_period_end(
            sell_transaction(dt.date(2024, 9, 2), "VWRL", 5, 110, 0, 550),
            sell_transaction(dt.date(2025, 5, 2), "VWRL", 5, 110, 0, 550),
        ),
        _usd_eri("2"),
    ]
    calculator = _eri_calculator(
        _flat_rates(transactions), ERI_DISTRIBUTION_DATE, tax_year=2025
    )
    caplog.set_level(logging.DEBUG)

    calculator.calculate(transactions)

    assert _flagged_disposals(caplog) == []
    assert _flagged_disposals(caplog, logging.DEBUG) == ["VWRL on 2024-09-02"]


@pytest.mark.parametrize(
    ("tax_year", "at_info", "at_debug"),
    [
        pytest.param(2024, ["VWRL on 2025-03-03"], [], id="the disposal's year"),
        pytest.param(
            2025, [], ["VWRL on 2025-03-03"], id="the distribution date's year"
        ),
    ],
)
def test_a_disposal_is_noted_in_its_own_tax_year_not_its_eris(
    caplog: pytest.LogCaptureFixture,
    tax_year: int,
    at_info: list[str],
    at_debug: list[str],
) -> None:
    """The message follows the disposal's tax year, not the distribution date's.

    The ERI is for the period ending 31 December 2024, so its distribution
    date is 30 June 2025, in 2025/26. The ten units are sold on 3 March 2025,
    in 2024/25: that year's run names the sale, and the next year's run logs
    it for debugging only.
    """
    period_end = dt.date(2024, 12, 31)
    transactions = [
        transfer_transaction(dt.date(2024, 12, 2), 1000),
        buy_transaction(dt.date(2024, 12, 2), "VWRL", 10, 100, 0, -1000),
        sell_transaction(dt.date(2025, 3, 3), "VWRL", 10, 110, 0, 1100),
        ERITransaction(date=period_end, isin=ERI_ISIN, price=Decimal(2), currency=USD),
    ]
    rate_dates = (
        dt.date(2024, 12, 2),
        period_end,
        dt.date(2025, 3, 3),
        period_end + ERI_TAX_DATE_DELTA,
    )
    calculator = _eri_calculator(
        {date: {USD: Decimal(1)} for date in rate_dates},
        dt.date(2025, 7, 1),
        tax_year=tax_year,
    )
    caplog.set_level(logging.DEBUG)

    calculator.calculate(transactions)

    assert _flagged_disposals(caplog) == at_info
    assert _flagged_disposals(caplog, logging.DEBUG) == at_debug


def test_an_estimated_eri_passed_to_a_spouse_is_not_called_an_allowable_cost(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A transfer to a spouse passes its base cost on rather than allowing it.

    The ten units go to the spouse on 2 September 2024, before the ERI's
    distribution date, on a run before that date. The transfer is flagged like
    any disposal, but the allowable costs, £0.00, hold no estimate to note.
    """
    transactions = [
        *_held_over_the_period_end(
            transfer_to_spouse_transaction(dt.date(2024, 9, 2), "VWRL", 10)
        ),
        _usd_eri("2"),
    ]
    calculator = _eri_calculator(
        _flat_rates(transactions), ERI_DISTRIBUTION_DATE - dt.timedelta(days=1)
    )
    caplog.set_level(logging.INFO)

    report = calculator.calculate(transactions)

    assert report.allowable_costs == 0
    assert _flagged_disposals(caplog) == ["VWRL on 2024-09-02"]
    assert "Allowable costs include" not in render_text(report)


@pytest.mark.parametrize(
    ("tax_year", "period", "estimated_until"),
    [
        pytest.param(2023, None, None, id="the sale's year"),
        pytest.param(2024, None, dt.date(2024, 10, 15), id="the repurchase's year"),
        # Only the ERI's income, distributed on 15 October, is in October.
        pytest.param(
            2024,
            (dt.date(2024, 10, 1), dt.date(2024, 10, 31)),
            dt.date(2024, 10, 15),
            id="its income's month",
        ),
    ],
)
def test_the_pdf_waits_only_for_eri_in_its_own_figures(
    caplog: pytest.LogCaptureFixture,
    tax_year: int,
    period: tuple[dt.date, dt.date] | None,
    estimated_until: dt.date | None,
) -> None:
    """A 30-day repurchase across the year end carries its ERI into the next year.

    Ten units bought on 1 March 2024 are sold on 28 March, in 2023/24, and
    bought back on 20 April, in 2024/25. The fund's period ends on 15 April,
    between the two, so the repurchase takes on its ERI, whose distribution
    date is 15 April + 6 months = 15 October 2024. On a run dated 1 June 2024
    that rate is not known yet: the 2024/25 PDF waits for it, the 2023/24 one,
    whose figures do not include it, does not.
    """
    transactions = [
        transfer_transaction(dt.date(2024, 3, 1), 1000),
        buy_transaction(dt.date(2024, 3, 1), "VWRL", 10, 100, 0, -1000),
        sell_transaction(dt.date(2024, 3, 28), "VWRL", 10, 110, 0, 1100),
        buy_transaction(dt.date(2024, 4, 20), "VWRL", 10, 100, 0, -1000),
        ERITransaction(
            date=dt.date(2024, 4, 15), isin=ERI_ISIN, price=Decimal(2), currency=USD
        ),
    ]
    calculator = _eri_calculator(
        _flat_rates(transactions), dt.date(2024, 6, 1), tax_year=tax_year, period=period
    )

    report = calculator.calculate(transactions)

    assert report.eri_estimated_until == estimated_until
    # The warning comes with the hold: only the year the ERI enters is told.
    assert _warnings(caplog) == (
        [
            (
                "The excess reported income of VWRL for the period ending 2024-04-15 "
                "is converted at the period-end rate for now: cgt-calc uses the rate "
                "for its fund distribution date, 2024-10-15, once that date has come. "
                "Run cgt-calc again on or after that date for the final figure."
            )
        ]
        if estimated_until
        else []
    )


@pytest.mark.parametrize(
    ("period", "estimated_until"),
    [
        # October holds only OTHER, so the June ERI reaches no figure.
        pytest.param(
            (dt.date(2024, 10, 1), dt.date(2024, 10, 31)), None, id="no ERI figure"
        ),
        # The 2 September sale's cost carries the June ERI.
        pytest.param(
            (dt.date(2024, 9, 1), dt.date(2024, 9, 30)),
            ERI_DISTRIBUTION_DATE,
            id="a disposal carries it",
        ),
        # The ERI's income is distributed on 30 December.
        pytest.param(
            (dt.date(2024, 12, 1), dt.date(2024, 12, 31)),
            ERI_DISTRIBUTION_DATE,
            id="its income is in the period",
        ),
    ],
)
def test_a_shortened_period_waits_only_for_eri_in_its_figures(
    caplog: pytest.LogCaptureFixture,
    period: tuple[dt.date, dt.date],
    estimated_until: dt.date | None,
) -> None:
    """A report for part of the year is held back only by ERI it prints.

    Ten VWRL bought on 3 June are held over the 30 June period end (USD 2 of
    ERI a unit, distributed 30 December 2024) and sold on 2 September; ten
    OTHER are bought on 1 October and sold on 15 October. On a run dated 1
    November 2024 the ERI's rate is not known yet.
    """
    transactions = [
        *_held_over_the_period_end(
            sell_transaction(dt.date(2024, 9, 2), "VWRL", 10, 110, 0, 1100),
            buy_transaction(dt.date(2024, 10, 1), "OTHER", 10, 100, 0, -1000),
            sell_transaction(dt.date(2024, 10, 15), "OTHER", 10, 110, 0, 1100),
        ),
        _usd_eri("2"),
    ]
    calculator = _eri_calculator(
        _flat_rates(transactions), dt.date(2024, 11, 1), period=period
    )

    report = calculator.calculate(transactions)

    assert report.eri_estimated_until == estimated_until
    # The warning comes with the hold: a report without the ERI is not told.
    assert _warnings(caplog) == (
        [_provisional_warning("VWRL")] if estimated_until else []
    )


def test_a_holding_the_terminal_shows_warns_without_holding_the_pdf(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A holding's cost in the terminal carries ERI that the PDF does not show.

    Ten VWRL bought on 3 June for GBP 1,000 are still held at the end of
    October, so the October report's terminal portfolio shows their cost:
    1,000 + the June ERI of 10 x USD 2 at the period-end rate of 1 = GBP
    1,020. On a run dated 1 November 2024 that rate is not final, so the
    warning gives its distribution date, 30 December 2024. No October entry
    includes the ERI, so the PDF is written.
    """
    transactions = [*_held_over_the_period_end(), _usd_eri("2")]
    calculator = _eri_calculator(
        _flat_rates(transactions),
        dt.date(2024, 11, 1),
        period=(dt.date(2024, 10, 1), dt.date(2024, 10, 31)),
    )

    report = calculator.calculate(transactions)

    assert report.eri_estimated_until is None
    assert _warnings(caplog) == [_provisional_warning("VWRL")]
    assert "VWRL: 10.00, £1,020.00" in render_text(report).splitlines()[1]


def test_a_renamed_holding_keeps_its_eri_for_the_pdf() -> None:
    """A rename prints the pool's cost, which carries the June ERI.

    Ten VWRL held over the 30 June period end are renamed VWRP on 7 October.
    The October report's rename line transfers the pool cost, which includes
    the ERI at the period-end rate, so on a run dated 1 November 2024 the PDF
    waits for its distribution date, 30 December 2024.
    """
    transactions = [
        *_held_over_the_period_end(
            _rename_transaction(dt.date(2024, 10, 7), "VWRL", "VWRP")
        ),
        _usd_eri("2"),
    ]
    calculator = _eri_calculator(
        _flat_rates(transactions),
        dt.date(2024, 11, 1),
        period=(dt.date(2024, 10, 1), dt.date(2024, 10, 31)),
    )

    report = calculator.calculate(transactions)

    assert report.eri_estimated_until == ERI_DISTRIBUTION_DATE


def test_the_pdf_waits_for_eri_whose_income_is_in_the_next_year() -> None:
    """The ERI's cost enters the year, though its income falls in the next.

    Ten units are held over a 31 December 2024 period end, so the ERI is
    added to the 2024/25 pool. Its distribution date, 31 December 2024 + 6
    months = 30 June 2025, is in 2025/26. On a run dated 1 May 2025 the 2024/25
    PDF waits until then.
    """
    transactions = [
        *_held_over_the_period_end(),
        ERITransaction(
            date=dt.date(2024, 12, 31), isin=ERI_ISIN, price=Decimal(2), currency=USD
        ),
    ]
    calculator = _eri_calculator(_flat_rates(transactions), dt.date(2025, 5, 1))

    report = calculator.calculate(transactions)

    assert report.eri_estimated_until == dt.date(2025, 6, 30)


def test_the_pdf_waits_for_the_latest_distribution_date() -> None:
    """With two ERIs at stand-in rates, the PDF waits for the later date.

    Ten units are held over two period ends, 30 June and 30 September 2024,
    with ERI of USD 2 a unit each; their distribution dates are 30 December
    2024 and 30 March 2025. On a run dated 1 December 2024 neither rate is
    known, so the PDF can be written from 30 March 2025.
    """
    transactions = [
        *_held_over_the_period_end(),
        _usd_eri("2"),
        ERITransaction(
            date=dt.date(2024, 9, 30), isin=ERI_ISIN, price=Decimal(2), currency=USD
        ),
    ]
    calculator = _eri_calculator(_flat_rates(transactions), dt.date(2024, 12, 1))

    report = calculator.calculate(transactions)

    assert report.eri_estimated_until == dt.date(2025, 3, 30)


def _flat_rates(
    transactions: list[BrokerTransaction],
) -> dict[dt.date, dict[CurrencyCode, Decimal]]:
    """Give a dollar rate of 1 for every date the transactions and ERI need."""
    dates = {t.date for t in transactions} | {ERI_DISTRIBUTION_DATE}
    return {date: {USD: Decimal(1)} for date in dates}


def _early_disposals(
    caplog: pytest.LogCaptureFixture, level: int = logging.INFO
) -> list[str]:
    """Give each message, logged at `level`, about a disposal's pending ERI."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == level
        and record.getMessage().startswith("The cost of the disposal of ")
    ]


def _flagged_disposals(
    caplog: pytest.LogCaptureFixture, level: int = logging.INFO
) -> list[str]:
    """Name each disposal noted at `level` for ERI before its distribution date."""
    return [
        re.sub(r"^The cost of the disposal of (\S+ on \S+) includes .*", r"\1", message)
        for message in _early_disposals(caplog, level)
    ]


# The text report's lines for ten units held at the end, costing £800.00
# plus an estimated ERI of £16.00, which is also the dividend. No allowable
# cost carries the ERI: the only disposal is matched with the repurchase,
# whose own cost it takes.
_ESTIMATED_30_DAY_TEXT = [
    "VWRL: 10.00, £816.00",
    (
        "Proceeds include excess reported income estimated at the period-end "
        "rate, marked below."
    ),
    (
        "VWRL: £16.00 (included as dividend, estimated at the period-end rate "
        "until 2024-12-30)"
    ),
]


@pytest.mark.parametrize(
    ("today", "sold", "pdf_line", "text_lines", "warnings"),
    [
        # 10 x USD 2 at the distribution date rate, 1.60, is £12.50.
        pytest.param(
            ERI_DISTRIBUTION_DATE,
            10,
            "Cost basis increased by £12.50 (10 units at £1.2500/unit), due to "
            "excess reported income on 30 Jun 2024.",
            ["VWRL: 10.00, £812.50", "VWRL: £12.50 (included as dividend)"],
            [],
            id="known",
        ),
        # At the period-end rate, 1.25, it is £16.00 for now.
        pytest.param(
            ERI_DISTRIBUTION_DATE - dt.timedelta(days=1),
            10,
            "Cost basis increased by £16.00 (10 units at £1.6000/unit), due to "
            "excess reported income on 30 Jun 2024.",
            _ESTIMATED_30_DAY_TEXT,
            [_provisional_warning("VWRL")],
            id="provisional",
        ),
        # Five held and five bought back: 5 x USD 2 / 1.25 = £8.00 each way,
        # £16.00 of income in all, and the one report is warned about once.
        pytest.param(
            ERI_DISTRIBUTION_DATE - dt.timedelta(days=1),
            5,
            "Cost basis increased by £8.00 (5 units at £1.6000/unit), due to "
            "excess reported income on 30 Jun 2024.",
            _ESTIMATED_30_DAY_TEXT,
            [_provisional_warning("VWRL")],
            id="half bought back, provisional",
        ),
    ],
)
def test_eri_reached_by_a_30_day_repurchase_is_marked_while_estimated(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    today: dt.date,
    sold: int,
    pdf_line: str,
    text_lines: list[str],
    warnings: list[str],
) -> None:
    """Units sold before the period end and bought back after it.

    The repurchase within 30 days is treated as if the units were held at the
    period end, so the ERI reaches its cost by the 30-day rule. With all ten
    sold, nothing is held on the day the ERI would otherwise be applied.
    """
    calculator = _eri_calculator(
        {
            dt.date(2024, 6, 3): {USD: Decimal("1.25")},
            dt.date(2024, 6, 25): {USD: Decimal("1.25")},
            ERI_PERIOD_END: {USD: Decimal("1.25")},
            dt.date(2024, 7, 2): {USD: Decimal("1.25")},
            ERI_DISTRIBUTION_DATE: {USD: Decimal("1.60")},
        },
        today,
    )
    transactions = _held_over_the_period_end(
        sell_transaction(dt.date(2024, 6, 25), "VWRL", sold, 110, 0, 110 * sold),
        buy_transaction(dt.date(2024, 7, 2), "VWRL", sold, 100, 0, -100 * sold),
        _usd_eri("2"),
    )

    report = calculator.calculate(transactions)

    # Only the provisional cases warn, and only they hold the PDF back.
    assert report.eri_estimated_until == (ERI_DISTRIBUTION_DATE if warnings else None)
    assert pdf_line in report_text(report, tmp_path)
    text = [line.strip() for line in render_text(report).splitlines()]
    assert [
        line for line in text if "stimated" in line or line.startswith("VWRL:")
    ] == text_lines
    assert _warnings(caplog) == warnings


def _period_end_eri_lines(report: CapitalGainsReport, tmp_path: Path) -> list[str]:
    """Give each statement in the report's PDF of ERI added to a cost, in order.

    These are an ERI entry's heading and a 30-day repurchase's note, each up
    to the figures it states.
    """
    return re.findall(
        r"VWRL cost increased by £[\d.]+|Cost basis increased by £[\d.]+ \([^)]*\)",
        report_text(report, tmp_path),
    )


@pytest.mark.parametrize(
    ("trades", "allowable_costs", "units", "eri_lines"),
    [
        # Sold on 25 March 2025, before the period end, for £200, and bought
        # back on 1 April, after it, for £100: both in 2024/25, so the 2025/26
        # report has no disposal. The repurchase is matched with the sale, so
        # its units count as held at the period end: it takes on the £100 the
        # sold units cost, plus their ERI, 10 x £2 = £20, which is income in
        # 2025/26. Nothing is held on 31 March, so only the repurchase states
        # the £20.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 10, 20, 0, 200),
                buy_transaction(dt.date(2025, 4, 1), "VWRL", 10, 10, 0, -100),
            ],
            "0",
            10,
            ["Cost basis increased by £20.00 (10 units at £2.0000/unit)"],
            id="period end between the sale and the repurchase",
        ),
        # Sold on 31 March 2025, the period end itself, and bought back on
        # 1 April for £100. The units are no longer held at the end of that
        # day, but units sold in one period and matched with a repurchase in
        # the next count as held at the end of the earlier one (reg 94(3A)).
        # So as in the first case the repurchase takes on the sold units'
        # £100 and their £20 of ERI.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 31), "VWRL", 10, 20, 0, 200),
                buy_transaction(dt.date(2025, 4, 1), "VWRL", 10, 10, 0, -100),
            ],
            "0",
            10,
            ["Cost basis increased by £20.00 (10 units at £2.0000/unit)"],
            id="sale on the period end",
        ),
        # Sold on 25 March for £200 and bought back on 31 March, the period
        # end itself, for USD 100, £50 at that day's rate of 2. The repurchase
        # is in the same period as the sale, so reg 94(3A) does not apply: the
        # ten units bought are held at the end of the period (reg 94(3)), and
        # their ERI counts once, 10 x £2 = £20. The repurchase takes on the
        # sold units' £100, so the pool is £120, not £140.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 10, 20, 0, 200),
                buy_transaction(dt.date(2025, 3, 31), "VWRL", 10, 10, 0, -100),
            ],
            "0",
            10,
            ["VWRL cost increased by £20.00"],
            id="repurchase on the period end",
        ),
        # As above, but only five units are bought back on 31 March, for
        # USD 50. Five of the units sold are matched with them and the other
        # five with the pool, which keeps five units and £50 of its £100. Only
        # the five bought back are held at the period end: 5 x £2 = £10 of
        # income, and a pool of £50 + £10 = £60.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 10, 20, 0, 200),
                buy_transaction(dt.date(2025, 3, 31), "VWRL", 5, 10, 0, -50),
            ],
            "0",
            5,
            ["VWRL cost increased by £10.00"],
            id="part bought back on the period end",
        ),
        # All ten sold on 25 March, for £200, and bought back in two halves:
        # five units on 31 March, the period end, and five on 1 April, in the
        # next period. The five bought on 31 March are held at the period end
        # (reg 94(3)), and the five sold units matched with 1 April's purchase
        # count as held then too (reg 94(3A)). So each of the ten carries its
        # £2 once, £20, and the pool keeps its ten units and £100, plus the £20:
        # £10 in the period end's entry and £10 in 1 April's note.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 10, 20, 0, 200),
                buy_transaction(dt.date(2025, 3, 31), "VWRL", 5, 10, 0, -50),
                buy_transaction(dt.date(2025, 4, 1), "VWRL", 5, 10, 0, -50),
            ],
            "0",
            10,
            [
                "VWRL cost increased by £10.00",
                "Cost basis increased by £10.00 (5 units at £2.0000/unit)",
            ],
            id="repurchase split across the period end",
        ),
        # Five of the ten units sold on 25 March, for £100, and bought back on
        # 31 March, the period end. The sale is matched with that repurchase,
        # so the pool keeps its ten units and £100, and all ten are held at
        # the period end: £20 of ERI, counted once, and a pool of £120.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 5, 20, 0, 100),
                buy_transaction(dt.date(2025, 3, 31), "VWRL", 5, 10, 0, -50),
            ],
            "0",
            10,
            ["VWRL cost increased by £20.00"],
            id="part sold and bought back on the period end",
        ),
        # Five units sold on 20 March and five on 25 March, £100 each time.
        # The earlier sale is matched first, with the five bought on 31 March,
        # the period end, which are held at the end of the period (reg 94(3)).
        # That purchase is then used up, so the later sale is matched with the
        # five bought on 1 April, in the next period, and the five it sold
        # count as held at the period end (reg 94(3A)). So each of the ten
        # carries its £2 once, £20, and the pool keeps its ten units and £100,
        # plus the £20: £10 in the period end's entry and £10 in 1 April's note.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 5, 20, 0, 100),
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 5, 20, 0, 100),
                buy_transaction(dt.date(2025, 3, 31), "VWRL", 5, 10, 0, -50),
                buy_transaction(dt.date(2025, 4, 1), "VWRL", 5, 10, 0, -50),
            ],
            "0",
            10,
            [
                "VWRL cost increased by £10.00",
                "Cost basis increased by £10.00 (5 units at £2.0000/unit)",
            ],
            id="earlier sale takes the period end's purchase",
        ),
        # Five units sold on 20 March and five on 25 March, £100 each time,
        # and all ten bought back on 1 April, after the period end, for £100.
        # Both sales are matched with that one repurchase, and the ten units
        # they sold count as held at the period end (reg 94(3A)): 10 x £2 =
        # £20. The repurchase states it once, for all ten units, not once for
        # each sale.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 5, 20, 0, 100),
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 5, 20, 0, 100),
                buy_transaction(dt.date(2025, 4, 1), "VWRL", 10, 10, 0, -100),
            ],
            "0",
            10,
            ["Cost basis increased by £20.00 (10 units at £2.0000/unit)"],
            id="two sales bought back after the period end",
        ),
        # One unit sold on 25 March for £20 and bought back on 1 April for
        # £10. The nine units held on 31 March take on 9 x £2 = £18 there, and
        # the one sold before the period end and bought back after it adds
        # 1 x £2 = £2 on 1 April: £20 in all, and a single unit in the note.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 25), "VWRL", 1, 20, 0, 20),
                buy_transaction(dt.date(2025, 4, 1), "VWRL", 1, 10, 0, -10),
            ],
            "0",
            10,
            [
                "VWRL cost increased by £18.00",
                "Cost basis increased by £2.00 (1 unit at £2.0000/unit)",
            ],
            id="one unit bought back after the period end",
        ),
        # Five units sold on 20 March, before the period end, and five on
        # 2 April, after it, £100 each time, and all ten bought back on 4 April
        # for £100. The five held on 31 March take on 5 x £2 = £10 there; the
        # sale on 2 April takes them out of the pool with that £10, and the
        # repurchase brings it back. Only the five sold on 20 March were sold
        # before the period end and bought back after it (reg 94(3A)), so the
        # repurchase adds 5 x £2 = £10 for five of its ten units: £20 in all.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 5, 20, 0, 100),
                sell_transaction(dt.date(2025, 4, 2), "VWRL", 5, 20, 0, 100),
                buy_transaction(dt.date(2025, 4, 4), "VWRL", 10, 10, 0, -100),
            ],
            "0",
            10,
            [
                "VWRL cost increased by £10.00",
                "Cost basis increased by £10.00 (5 units at £2.0000/unit)",
            ],
            id="sales either side of the period end bought back together",
        ),
        # Held over the period end, so the pool is £100 + £20 = £120. One unit
        # is sold on 1 June for £20 and bought back on 10 June for £10: the
        # sale's cost is the repurchase's £10, and the repurchase takes over
        # the sold unit's £12 share of the pool, which keeps ten units and
        # £120. No period end falls between the two, so the match adds no
        # ERI: the income stays £20, not £22.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 6, 1), "VWRL", 1, 20, 0, 20),
                buy_transaction(dt.date(2025, 6, 10), "VWRL", 1, 10, 0, -10),
            ],
            "10",
            10,
            ["VWRL cost increased by £20.00"],
            id="sale and repurchase after the period end",
        ),
    ],
)
def test_a_30_day_match_adds_eri_only_for_a_period_end_between_its_trades(
    trades: list[BrokerTransaction],
    allowable_costs: str,
    units: int,
    eri_lines: list[str],
    tmp_path: Path,
) -> None:
    """A 30-day match adds ERI only for a period end between its sale and repurchase.

    Ten units bought on 1 January 2025 for USD 100, at a rate of 1, cost £100.
    The fund reports ERI of USD 10 a unit for the period ending 31 March 2025,
    distributed on 30 September 2025, in 2025/26. At the rate for that date,
    5, that is £2 a unit, both the income and the cost added (Offshore Funds
    (Tax) Regulations 2009, regs 94(3) and 99(3)); at the period-end rate, 2,
    it would be £5. Each case below ends with £2 of income in the 2025/26
    report for each of `units`, the units held, or treated as held under
    reg 94(3A), at the period end, and those units in the pool at their £10
    cost plus £2, £12 each. The 2024/25 PDF states that same £2 a unit once
    for each of them (`eri_lines`): the period end's entry for the units held
    that day, and a note on a 30-day repurchase for the units sold before the
    period end and bought back after it, with how many they are.
    """
    period_end = dt.date(2025, 3, 31)
    distribution_date = period_end + ERI_TAX_DATE_DELTA
    transactions = [
        buy_transaction(dt.date(2025, 1, 1), "VWRL", 10, 10, 0, -100),
        ERITransaction(date=period_end, isin=ERI_ISIN, price=Decimal(10), currency=USD),
        *trades,
    ]
    rates = _flat_rates(transactions) | {
        period_end: {USD: Decimal(2)},
        distribution_date: {USD: Decimal(5)},
    }
    # Run on the distribution date, so its rate is the final one.
    calculator = _eri_calculator(rates, distribution_date, tax_year=2025)

    report = calculator.calculate(transactions)

    assert report.total_eri_amount(is_interest=False) == 2 * units
    assert report.allowable_costs == Decimal(allowable_costs)
    assert [(p.symbol, p.quantity, p.amount) for p in report.portfolio] == [
        ("VWRL", Decimal(units), Decimal(12 * units))
    ]
    lines = _period_end_eri_lines(
        _eri_calculator(rates, distribution_date, tax_year=2024).calculate(
            transactions
        ),
        tmp_path,
    )
    assert lines == eri_lines
    # Between them they add the income's £2 a unit to the cost once.
    assert sum(Decimal(re.findall(r"£([\d.]+)", line)[0]) for line in lines) == (
        2 * units
    )


def test_a_30_day_note_counts_the_units_sold_when_a_split_follows_the_period_end(
    tmp_path: Path,
) -> None:
    """A split after the period end does not change the ERI a repurchase takes on.

    Twenty units bought on 1 January 2025 for USD 200, at a rate of 1, cost
    £200, and ten of them are sold on 25 March for £200. The fund reports ERI
    of USD 10 a unit for the period ending 31 March 2025, £2 a unit at its
    distribution date's rate of 5, so the ten units held then take on
    10 x £2 = £20. On 1 April each unit is split into two, and on 3 April
    twenty units are bought for USD 100, £100, and matched with the ten sold.
    Those ten count as held at the period end (reg 94(3A)), before the split,
    so the repurchase adds 10 x £2 = £20, not £2 for each of the twenty units
    it bought. The income is £20 + £20 = £40, and the pool holds 40 units at
    £200 + £20 + £20 = £240.
    """
    period_end = dt.date(2025, 3, 31)
    distribution_date = period_end + ERI_TAX_DATE_DELTA
    transactions = [
        buy_transaction(dt.date(2025, 1, 1), "VWRL", 20, 10, 0, -200),
        ERITransaction(date=period_end, isin=ERI_ISIN, price=Decimal(10), currency=USD),
        sell_transaction(dt.date(2025, 3, 25), "VWRL", 10, 20, 0, 200),
        split_transaction(dt.date(2025, 4, 1), "VWRL", 10),
        buy_transaction(dt.date(2025, 4, 3), "VWRL", 20, 5, 0, -100),
    ]
    rates = _flat_rates(transactions) | {
        period_end: {USD: Decimal(2)},
        distribution_date: {USD: Decimal(5)},
    }

    report = _eri_calculator(rates, distribution_date, tax_year=2025).calculate(
        transactions
    )

    assert report.total_eri_amount(is_interest=False) == Decimal(40)
    assert [(p.symbol, p.quantity, p.amount) for p in report.portfolio] == [
        ("VWRL", Decimal(40), Decimal(240))
    ]
    assert _period_end_eri_lines(
        _eri_calculator(rates, distribution_date, tax_year=2024).calculate(
            transactions
        ),
        tmp_path,
    ) == [
        "VWRL cost increased by £20.00",
        "Cost basis increased by £20.00 (10 units at £2.0000/unit)",
    ]


@pytest.mark.parametrize(
    ("trades", "income", "pool_units", "pool_cost", "eri_lines"),
    [
        # Ten sold on 20 March; on 25 March each of the ten still held
        # becomes two. At 31 March the ten sold stand for 20 units, so the
        # twenty bought back on 3 April for USD 100 take on 20 x £2 = £40, as
        # do the 20 units held. Income £80; pool 40 units at £200 + £80.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 10, 20, 0, 200),
                split_transaction(dt.date(2025, 3, 25), "VWRL", 10),
                buy_transaction(dt.date(2025, 4, 3), "VWRL", 20, 5, 0, -100),
            ],
            80,
            40,
            280,
            [
                "VWRL cost increased by £40.00",
                "Cost basis increased by £40.00 (20 units at £2.0000/unit)",
            ],
            id="split between the sale and the period end",
        ),
        # As above, but every two units held on 25 March become one: the ten
        # held become 5, and the ten sold stand for 5 at 31 March. Each 5
        # carry 5 x £2 = £10. Income £20; pool 10 units at £200 + £20.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 10, 20, 0, 200),
                split_transaction(dt.date(2025, 3, 25), "VWRL", -5),
                buy_transaction(dt.date(2025, 4, 3), "VWRL", 5, 20, 0, -100),
            ],
            20,
            10,
            220,
            [
                "VWRL cost increased by £10.00",
                "Cost basis increased by £10.00 (5 units at £2.0000/unit)",
            ],
            id="consolidation between the sale and the period end",
        ),
        # Two 2-for-1 splits, on 22 and 26 March: the ten sold stand for
        # 10 x 2 x 2 = 40 units at 31 March, and so do the ten held. Each 40
        # carry 40 x £2 = £80. Income £160; pool 80 units at £200 + £160.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 10, 20, 0, 200),
                split_transaction(dt.date(2025, 3, 22), "VWRL", 10),
                split_transaction(dt.date(2025, 3, 26), "VWRL", 20),
                buy_transaction(dt.date(2025, 4, 3), "VWRL", 40, 2.5, 0, -100),
            ],
            160,
            80,
            360,
            [
                "VWRL cost increased by £80.00",
                "Cost basis increased by £80.00 (40 units at £2.0000/unit)",
            ],
            id="two splits between the sale and the period end",
        ),
        # A 2-for-1 split on 25 March and another on 1 April. Only the first
        # comes by 31 March, so the ten sold stand for 20 units then, not
        # the 40 bought back on 3 April, and carry 20 x £2 = £40, as do the
        # 20 held. Income £80; pool 80 units at £200 + £80.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 10, 20, 0, 200),
                split_transaction(dt.date(2025, 3, 25), "VWRL", 10),
                split_transaction(dt.date(2025, 4, 1), "VWRL", 20),
                buy_transaction(dt.date(2025, 4, 3), "VWRL", 40, 2.5, 0, -100),
            ],
            80,
            80,
            280,
            [
                "VWRL cost increased by £40.00",
                "Cost basis increased by £40.00 (20 units at £2.0000/unit)",
            ],
            id="a split either side of the period end",
        ),
        # The split takes effect on 31 March itself, so the units in issue
        # at the end of the period are the new ones: the ten sold stand for
        # 20 then, and the 20 held carry their £40 too. Income £80; pool
        # 40 units at £200 + £80.
        pytest.param(
            [
                sell_transaction(dt.date(2025, 3, 20), "VWRL", 10, 20, 0, 200),
                split_transaction(dt.date(2025, 3, 31), "VWRL", 10),
                buy_transaction(dt.date(2025, 4, 3), "VWRL", 20, 5, 0, -100),
            ],
            80,
            40,
            280,
            [
                "VWRL cost increased by £40.00",
                "Cost basis increased by £40.00 (20 units at £2.0000/unit)",
            ],
            id="split on the period end",
        ),
    ],
)
def test_a_30_day_match_counts_eri_in_the_units_at_the_period_end(
    trades: list[BrokerTransaction],
    income: int,
    pool_units: int,
    pool_cost: int,
    eri_lines: list[str],
    tmp_path: Path,
) -> None:
    """Units sold before a split count at the period end in the new units.

    Twenty units bought on 1 January 2025 for USD 200, at a rate of 1, cost
    £200. The fund reports ERI of USD 10 a unit in issue at the end of the
    period ending 31 March 2025 (Offshore Funds (Tax) Regulations 2009,
    reg 92(3)(a)), £2 a unit at its distribution date's rate of 5. Units
    sold before the period end and bought back after it, within 30 days,
    count as held at it (reg 94(3A)); a split or consolidation leaves them
    the same holding in new units (TCGA 1992 s127). So the units sold carry
    £2 for each unit they had become by 31 March. The repurchase takes on
    the sold units' share of the £200, so the pool keeps the £200 and adds
    every unit's ERI. The 2024/25 PDF states the ERI of the units held at
    31 March and of the units sold (`eri_lines`).
    """
    period_end = dt.date(2025, 3, 31)
    distribution_date = period_end + ERI_TAX_DATE_DELTA
    # In the command line's order, which puts a day's ERI after its trades.
    transactions = sorted(
        [
            buy_transaction(dt.date(2025, 1, 1), "VWRL", 20, 10, 0, -200),
            *trades,
            ERITransaction(
                date=period_end, isin=ERI_ISIN, price=Decimal(10), currency=USD
            ),
        ],
        key=_transaction_sort_key,
    )
    rates = _flat_rates(transactions) | {
        period_end: {USD: Decimal(2)},
        distribution_date: {USD: Decimal(5)},
    }

    report = _eri_calculator(rates, distribution_date, tax_year=2025).calculate(
        transactions
    )

    assert report.total_eri_amount(is_interest=False) == income
    assert [(p.symbol, p.quantity, p.amount) for p in report.portfolio] == [
        ("VWRL", Decimal(pool_units), Decimal(pool_cost))
    ]
    assert (
        _period_end_eri_lines(
            _eri_calculator(rates, distribution_date, tax_year=2024).calculate(
                transactions
            ),
            tmp_path,
        )
        == eri_lines
    )


TWO_PERIOD_ENDS = (dt.date(2025, 3, 31), dt.date(2025, 4, 10))


def _two_period_end_history(
    sale_day: dt.date,
    buy_day: dt.date,
    prices: tuple[str, str] = ("10", "10"),
    non_uk_resident_periods: list[DatePeriod] | None = None,
) -> tuple[CapitalGainsCalculator, list[BrokerTransaction]]:
    """Sell ten of twenty units and buy them back around two period ends.

    Twenty units cost USD 200, £200 at a rate of 1. The fund's periods end
    on 31 March and 10 April 2025, each with ERI of USD `prices` a unit,
    £2 for each USD 10 at its distribution date's rate of 5. The run is on
    the second distribution date.
    """
    transactions = [
        buy_transaction(dt.date(2025, 1, 1), "VWRL", 20, 10, 0, -200),
        sell_transaction(sale_day, "VWRL", 10, 20, 0, 200),
        *(
            ERITransaction(date=day, isin=ERI_ISIN, price=Decimal(price), currency=USD)
            for day, price in zip(TWO_PERIOD_ENDS, prices, strict=True)
        ),
        buy_transaction(buy_day, "VWRL", 10, 10, 0, -100),
    ]
    rates = _flat_rates(transactions) | {
        day + ERI_TAX_DATE_DELTA: {USD: Decimal(5)} for day in TWO_PERIOD_ENDS
    }
    calculator = _eri_calculator(
        rates,
        TWO_PERIOD_ENDS[1] + ERI_TAX_DATE_DELTA,
        tax_year=2025,
        non_uk_resident_periods=non_uk_resident_periods,
    )
    return calculator, transactions


@pytest.mark.parametrize(
    ("sale_day", "prices", "non_uk_resident_periods"),
    [
        pytest.param(dt.date(2025, 3, 20), ("10", "10"), None, id="both reports"),
        pytest.param(dt.date(2025, 3, 20), ("10", "0"), None, id="second report nil"),
        # The first report's distribution date, 30 September 2025, falls
        # while not UK resident, so its income is left out.
        pytest.param(
            dt.date(2025, 3, 20),
            ("10", "10"),
            [DatePeriod(dt.date(2025, 9, 1), dt.date(2025, 10, 5))],
            id="first report left out for non-residence",
        ),
        # A sale on 31 March is in the period that ends that day, so both
        # period ends still come before the repurchase.
        pytest.param(
            dt.date(2025, 3, 31), ("10", "10"), None, id="sale on the first period end"
        ),
    ],
)
def test_a_30_day_match_across_two_period_ends_is_refused(
    sale_day: dt.date,
    prices: tuple[str, str],
    non_uk_resident_periods: list[DatePeriod] | None,
) -> None:
    """A repurchase after two of the fund's period ends is refused.

    Ten units sold by 31 March 2025 are bought back on 12 April, after the
    fund's period ends on 31 March and 10 April. Units sold count as held at
    a period end only when they are bought back in the next reporting period
    (Offshore Funds (Tax) Regulations 2009, reg 94(3A)), and 12 April is not
    in the period after 31 March. Each date ends a period whatever its
    report says, so a nil report, or one left out for non-residence, is
    refused the same way.
    """
    calculator, transactions = _two_period_end_history(
        sale_day, dt.date(2025, 4, 12), prices, non_uk_resident_periods
    )

    with pytest.raises(
        CalculationError,
        match=re.escape(
            "the fund has reporting period ends on 2025-03-31 and 2025-04-10, "
            "from the disposal up to the day before the purchase. Units "
            "disposed of count as held at a period end only when they are "
            "bought back in the next reporting period"
        ),
    ):
        calculator.calculate(transactions)


def test_a_30_day_repurchase_on_the_next_period_end_is_worked_out() -> None:
    """A repurchase on the second period end is in the next period, so it is matched.

    Ten units sold on 20 March 2025 are bought back on 10 April, the second
    period end itself, which is in the period after 31 March's
    (reg 94(3A)). On 31 March the ten held and the ten sold each carry
    10 x £2 = £20; at the end of 10 April all twenty are held and carry
    20 x £2 = £40. Income £20 + £20 + £40 = £80, and the pool keeps its
    £200 cost for 20 units, plus the £80.
    """
    calculator, transactions = _two_period_end_history(
        dt.date(2025, 3, 20), dt.date(2025, 4, 10)
    )

    report = calculator.calculate(transactions)

    assert report.total_eri_amount(is_interest=False) == Decimal(80)
    assert [(p.symbol, p.quantity, p.amount) for p in report.portfolio] == [
        ("VWRL", Decimal(20), Decimal(280))
    ]


@pytest.mark.parametrize(
    ("isin", "price", "error"),
    [
        (None, Decimal(1), IsinMissingError),
        (ERI_ISIN, None, PriceMissingError),
        (ERI_ISIN, Decimal(-1), InvalidTransactionError),
        (ERI_ISIN, Decimal("NaN"), InvalidTransactionError),
    ],
)
def test_eri_missing_required_data_has_a_transaction_error(
    isin: Isin | None,
    price: Decimal | None,
    error: type[InvalidTransactionError],
) -> None:
    """Malformed ERI input identifies the transaction instead of asserting."""
    transaction = BrokerTransaction(
        date=dt.date(2024, 6, 30),
        action=ActionType.EXCESS_REPORTED_INCOME,
        symbol=None,
        description="",
        quantity=None,
        price=price,
        fees=Decimal(0),
        amount=None,
        currency=CurrencyCode("GBP"),
        broker="ERI input",
        isin=isin,
    )

    with pytest.raises(error):
        create_calculator(tax_year=2024, balance_check=False).prepare_history(
            [transaction]
        )


@pytest.mark.parametrize(
    ("amount", "error_match"),
    [
        # The whole first line, so the sentence saying how to fix the row is
        # checked as well as the reason.
        (
            Decimal(1),
            "^"
            + re.escape(
                "Fee amount must not be positive: a positive fee would reduce the "
                "pooled cost. Enter the charge as a negative price."
            )
            + "\n",
        ),
        (Decimal("NaN"), "must be a finite number"),
        (Decimal("Infinity"), "must be a finite number"),
        (Decimal("-Infinity"), "must be a finite number"),
    ],
)
def test_invalid_management_fee_has_a_transaction_error(
    amount: Decimal, error_match: str
) -> None:
    """A fee that would corrupt pooled cost is rejected before an invariant fires."""
    fee = BrokerTransaction(
        date=dt.date(2024, 6, 3),
        action=ActionType.FEE,
        symbol="FOO",
        description="management fee",
        quantity=None,
        price=None,
        fees=Decimal(0),
        amount=amount,
        currency=CurrencyCode("GBP"),
        broker="Test",
    )

    with pytest.raises(InvalidTransactionError, match=error_match):
        create_calculator(tax_year=2024, balance_check=False).prepare_history([fee])


def test_zero_management_fee_is_accepted() -> None:
    """A zero fee is valid input, whatever is held under its name.

    It adds no cost, so it needs no units to carry any: nothing is held under
    FOO here, and the whole calculation still runs.
    """
    fee = BrokerTransaction(
        date=dt.date(2024, 6, 3),
        action=ActionType.FEE,
        symbol="FOO",
        description="management fee",
        quantity=None,
        price=None,
        fees=Decimal(0),
        amount=Decimal(0),
        currency=CurrencyCode("GBP"),
        broker="Test",
    )

    get_report(create_calculator(tax_year=2024, balance_check=False), [fee])


@pytest.mark.parametrize(
    ("action", "amount", "message"),
    [
        pytest.param(
            ActionType.BUY,
            -60,
            "The calculated amount -51 differs from the supplied amount -60.",
            id="purchase",
        ),
        pytest.param(
            ActionType.SELL,
            60,
            "The calculated amount 49 differs from the supplied amount 60.",
            id="sale",
        ),
    ],
)
def test_an_amount_that_disagrees_with_quantity_and_price_is_refused(
    action: ActionType, amount: int, message: str
) -> None:
    """A trade's amount has to agree with its quantity, price and fees.

    To within rounding, a purchase costs quantity times price plus fees and a
    sale receives quantity times price minus fees. Ten shares at 5 with a fee
    of 1 come to 51 paid or 49 received, so an amount of 60 means one of the
    figures is wrong, and the calculator cannot tell which.
    """
    date = dt.date(2024, 5, 10)
    history = [transaction(date, action, "FOO", 10, 5, 1, amount, currency=GBP)]
    if action is ActionType.SELL:
        # A sale needs shares to sell, or selling shares not held is refused first.
        history.insert(0, transaction(date, ActionType.BUY, "FOO", 10, 5, 0, -50, GBP))

    with pytest.raises(InvalidTransactionError, match=re.escape(message)):
        create_calculator(tax_year=2024, balance_check=False).prepare_history(history)


@pytest.mark.parametrize(
    (
        "tax_year",
        "broker_transactions",
        "expected",
        "expected_unrealized",
        "gbp_prices",
        "current_prices",
        "expected_uk_interest",
        "expected_foreign_interest",
        "expected_dividend",
        "expected_dividend_gain",
        "calculation_log",
        "calculation_log_yields",
    ),
    calc_basic_data + calc_basic_data_2,
)
def test_basic(
    tax_year: int,
    broker_transactions: list[BrokerTransaction],
    expected: float,
    expected_unrealized: float | None,
    gbp_prices: dict[dt.date, dict[CurrencyCode, Decimal]] | None,
    current_prices: dict[str, Decimal | None] | None,
    expected_uk_interest: float,
    expected_foreign_interest: float,
    expected_dividend: float,
    expected_dividend_gain: float,
    calculation_log: CalculationLog | None,
    calculation_log_yields: CalculationLog | None,
) -> None:
    """Generate basic tests for test data."""
    if gbp_prices is None:
        # ERI is converted on its fund distribution date, so that date gets
        # the flat rate as well.
        dates = {t.date for t in broker_transactions} | {
            t.date + ERI_TAX_DATE_DELTA
            for t in broker_transactions
            if t.action is ActionType.EXCESS_REPORTED_INCOME
        }
        gbp_prices = {date: {CurrencyCode("USD"): Decimal(1)} for date in dates}
    currency_converter = CurrencyConverter(None, gbp_prices)
    isin_converter = IsinConverter()
    historical_prices = {
        "FOO": {dt.date(day=5, month=7, year=2023): Decimal(90)},
        "BAR": {dt.date(day=5, month=7, year=2023): Decimal(12)},
    }
    price_fetcher = CurrentPriceFetcher(
        currency_converter, current_prices, historical_prices
    )
    spin_off_handler = SpinOffHandler()
    spin_off_handler.cache = {"BAR": "FOO"}
    share_prices = SharePrices()
    calculator = CapitalGainsCalculator(
        tax_year,
        currency_converter,
        isin_converter,
        price_fetcher,
        spin_off_handler,
        share_prices,
        interest_fund_tickers=["FOO"],
        calc_unrealized_gains=expected_unrealized is not None,
    )
    report = get_report(calculator, broker_transactions)
    assert report.total_gain() == round_decimal(Decimal(expected), 2)
    print(render_text(report))
    if expected_unrealized is not None:
        assert report.total_unrealized_gains() == round_decimal(
            Decimal(expected_unrealized), 2
        )
    assert round_decimal(report.total_uk_interest, 2) == round_decimal(
        Decimal(expected_uk_interest), 2
    )
    assert round_decimal(report.total_foreign_interest, 2) == round_decimal(
        Decimal(expected_foreign_interest), 2
    )
    assert round_decimal(report.total_dividends_amount(), 2) == round_decimal(
        Decimal(expected_dividend), 2
    )
    taxable_dividends = report.taxable_dividends()
    assert taxable_dividends is not None
    assert round_decimal(taxable_dividends, 2) == round_decimal(
        Decimal(expected_dividend_gain), 2
    )
    if calculation_log is not None:
        result_log = report.calculation_log
        assert len(result_log) == len(calculation_log), (
            f"Actual:\n{result_log}\n\nExpected:\n{calculation_log}\n\n"
        )
        for date_index, expected_entries_map in calculation_log.items():
            assert date_index in result_log
            result_entries_map = result_log[date_index]
            print(date_index)
            print(result_entries_map)
            assert len(result_entries_map) == len(expected_entries_map)
            for entries_type, expected_entries_list in expected_entries_map.items():
                assert entries_type in result_entries_map
                result_entries_list = result_entries_map[entries_type]
                assert len(result_entries_list) == len(expected_entries_list)
                for i, expected_entry in enumerate(expected_entries_list):
                    result_entry = result_entries_list[i]
                    assert result_entry.rule_type == expected_entry.rule_type
                    assert result_entry.quantity == expected_entry.quantity
                    assert result_entry.new_quantity == expected_entry.new_quantity
                    assert round_decimal(
                        result_entry.new_pool_cost, 4
                    ) == round_decimal(expected_entry.new_pool_cost, 4)
                    assert round_decimal(result_entry.gain, 4) == round_decimal(
                        expected_entry.gain, 4
                    )
                    assert round_decimal(result_entry.amount, 4) == round_decimal(
                        expected_entry.amount, 4
                    )
                    assert round_decimal(
                        result_entry.allowable_cost, 4
                    ) == round_decimal(expected_entry.allowable_cost, 4)
                    assert (
                        result_entry.bed_and_breakfast_date_index
                        == expected_entry.bed_and_breakfast_date_index
                    )
                    assert round_decimal(result_entry.fees, 4) == round_decimal(
                        expected_entry.fees, 4
                    )

    if calculation_log_yields is not None:
        result_log = report.calculation_log_yields
        assert len(result_log) == len(calculation_log_yields)
        for date_index, expected_entries_map in calculation_log_yields.items():
            assert date_index in result_log
            result_entries_map = result_log[date_index]
            print(date_index)
            print(result_entries_map)
            assert len(result_entries_map) == len(expected_entries_map)
            for entries_type, expected_entries_list in expected_entries_map.items():
                assert entries_type in result_entries_map
                result_entries_list = result_entries_map[entries_type]
                assert len(result_entries_list) == len(expected_entries_list)
                for i, expected_entry in enumerate(expected_entries_list):
                    result_entry = result_entries_list[i]
                    assert result_entry.rule_type == expected_entry.rule_type
                    assert round_decimal(result_entry.amount, 4) == round_decimal(
                        expected_entry.amount, 4
                    )


def test_bed_and_breakfast_zero_available_quantity_skip() -> None:
    """Later acquisitions are ignored if the disposal was already satisfied."""

    currency_converter = CurrencyConverter(None, {})
    price_fetcher = CurrentPriceFetcher(currency_converter, {}, {})
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        price_fetcher,
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
    )

    symbol = "TEST"
    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=dt.date(2024, 1, 1),
            action=ActionType.TRANSFER,
            symbol=None,
            description="deposit",
            quantity=None,
            price=None,
            fees=Decimal(0),
            amount=Decimal(500),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 1, 10),
            action=ActionType.BUY,
            symbol=symbol,
            description="initial buy",
            quantity=Decimal(10),
            price=Decimal(10),
            fees=Decimal(0),
            amount=Decimal(-100),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 3, 1),
            action=ActionType.SELL,
            symbol=symbol,
            description="disposal",
            quantity=Decimal(5),
            price=Decimal(12),
            fees=Decimal(0),
            amount=Decimal(60),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 3, 5),
            action=ActionType.BUY,
            symbol=symbol,
            description="bed and breakfast buy",
            quantity=Decimal(5),
            price=Decimal(11),
            fees=Decimal(0),
            amount=Decimal(-55),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 3, 10),
            action=ActionType.BUY,
            symbol=symbol,
            description="unrelated buy",
            quantity=Decimal(3),
            price=Decimal(9),
            fees=Decimal(0),
            amount=Decimal(-27),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    report = get_report(calculator, transactions)

    # The original disposal is fully matched against the 5-share buy, so no gain.
    assert report.total_gain() == Decimal(0)

    first_match = dt.date(2024, 3, 5)
    assert calculator.bnb_list[first_match][symbol].quantity == Decimal(5)

    second_match = dt.date(2024, 3, 10)
    assert symbol not in calculator.bnb_list.get(second_match, {})


def test_proportional_disposal_no_rounding_error() -> None:
    """Test that disposing all shares doesn't cause rounding errors.

    This test verifies the fix for the issue where sequential disposals
    using the divide-then-multiply pattern could accumulate rounding errors,
    causing assertions like "current amount -1E-23" to fail.

    The fix reorders operations from quantity * (amount / total) to
    (quantity * amount) / total, which ensures exact cancellation when
    disposing all shares: (total * amount) / total = amount.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    symbol = "TEST"

    # Create scenario that would trigger rounding errors:
    # Buy 3 shares for £10, then dispose all 3 shares
    # Using 3 creates a repeating decimal (10/3 = 3.333...) which triggers the issue
    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=dt.date(2024, 5, 1),  # Tax year 2024 (Apr 6, 2024 - Apr 5, 2025)
            action=ActionType.BUY,
            symbol=symbol,
            description="buy 3 shares",
            quantity=Decimal(3),
            price=Decimal("3.33"),
            fees=Decimal("0.01"),
            amount=Decimal("-10.00"),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 6, 1),  # Tax year 2024
            action=ActionType.SELL,
            symbol=symbol,
            description="sell all 3 shares",
            quantity=Decimal(3),
            price=Decimal("5.00"),
            fees=Decimal(0),
            amount=Decimal("15.00"),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    # This should complete without AssertionError about rounding errors
    # Before the fix, this could fail with: AssertionError: current amount -1E-23
    report = get_report(calculator, transactions)

    # Verify the calculation completed successfully
    # The exact gain is: £15.00 proceeds - £10.00 cost = £5.00 gain
    assert report.total_gain() == Decimal("5.00")

    # Verify portfolio is now empty (all shares disposed)
    assert calculator.portfolio[symbol].quantity == Decimal(0)

    # Verify pool amount is exactly zero (no rounding errors)
    # This is the key assertion - without operation reordering,
    # the pool amount could be a tiny non-zero value like -1E-27
    assert calculator.portfolio[symbol].amount == Decimal(0), (
        "Pool amount should be exactly zero (no rounding error)"
    )


def test_high_precision_amount_no_rounding_error() -> None:
    """Test that high-precision amounts (29+ digits) don't cause rounding errors.

    This test uses USD->GBP currency conversion (6/7 exchange rate) which creates
    repeating decimals. When combined with realistic share quantities, the amounts
    accumulate 29+ significant digits of precision.

    Without the fix (28-digit precision), this fails with:
    AssertionError: current amount 2E-23
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    symbol = "ACME"

    transactions: list[BrokerTransaction] = [
        # Acquisition 1
        BrokerTransaction(
            date=dt.date(2024, 5, 1),
            action=ActionType.BUY,
            symbol=symbol,
            description="Vest",
            quantity=Decimal(10000),
            price=Decimal("50.00") * USD_TO_GBP,
            fees=Decimal(0),
            amount=-gbp_from_usd("50.00", 10000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        # Acquisition 2
        BrokerTransaction(
            date=dt.date(2024, 6, 1),
            action=ActionType.BUY,
            symbol=symbol,
            description="Vest",
            quantity=Decimal(10000),
            price=Decimal("60.00") * USD_TO_GBP,
            fees=Decimal(0),
            amount=-gbp_from_usd("60.00", 10000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        # Sell all - triggers disposal with high-precision amounts
        BrokerTransaction(
            date=dt.date(2024, 7, 1),
            action=ActionType.SELL,
            symbol=symbol,
            description="Sale",
            quantity=Decimal(20000),
            price=Decimal("70.00") * USD_TO_GBP,
            fees=Decimal(0),
            amount=gbp_from_usd("70.00", 20000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    # Without proper precision handling we get
    # AssertionError: current amount 2E-23
    get_report(calculator, transactions)

    assert calculator.portfolio[symbol].quantity == Decimal(0)
    assert calculator.portfolio[symbol].amount == Decimal(0), (
        f"Rounding error: {calculator.portfolio[symbol].amount}"
    )


def test_same_day_rule_all_shares_disposed_no_rounding_error() -> None:
    """Test that same day rule disposing ALL shares doesn't cause rounding errors."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    symbol = "TEST"
    same_day = dt.date(2024, 5, 1)

    # Use 3 shares to create 1/3 repeating decimal (strongest case)
    buy_quantity = Decimal(3)
    buy_amount_gbp = -gbp_from_usd("100.00", 3)  # Creates amount/3 repeating
    sell_quantity = Decimal(3)
    sell_amount_gbp = gbp_from_usd("120.00", 3)

    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=same_day,
            action=ActionType.BUY,
            symbol=symbol,
            description="buy 3 shares USD",
            quantity=buy_quantity,
            price=Decimal("100.00") * USD_TO_GBP,
            fees=Decimal(0),
            amount=buy_amount_gbp,
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=same_day,
            action=ActionType.SELL,
            symbol=symbol,
            description="sell all 3 shares same day",
            quantity=sell_quantity,
            price=Decimal("120.00") * USD_TO_GBP,
            fees=Decimal(0),
            amount=sell_amount_gbp,
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    # No AssertionError should get thrown here
    report = get_report(calculator, transactions)

    # Verify the gain calculation
    # Buy: 3 * £100 * (6/7) = £257.14, Sell: 3 * £120 * (6/7) = £308.57
    # Gain = £308.57 - £257.14 = £51.43
    assert report.total_gain() == Decimal("51.43")

    assert calculator.portfolio[symbol].quantity == Decimal(0)
    assert calculator.portfolio[symbol].amount == Decimal(0), (
        f"Pool amount should be exactly zero after disposing all shares on same day, "
        f"got {calculator.portfolio[symbol].amount}"
    )


def _gbp_trade(
    date: dt.date,
    action: ActionType,
    symbol: str,
    quantity: Decimal | int,
    amount: Decimal | int,
) -> BrokerTransaction:
    """Build a GBP BUY or SELL, whole numbers or exact decimals."""
    return BrokerTransaction(
        date=date,
        action=action,
        symbol=symbol,
        description=f"{action.name.lower()} {symbol}",
        quantity=Decimal(quantity),
        price=Decimal(amount) / Decimal(quantity),
        fees=Decimal(0),
        amount=Decimal(-amount if action is ActionType.BUY else amount),
        currency=CurrencyCode("GBP"),
        broker="Test",
    )


def _gbp_fee(date: dt.date, symbol: str, amount: int) -> BrokerTransaction:
    """Build a management fee: pooled cost with no shares."""
    return BrokerTransaction(
        date=date,
        action=ActionType.FEE,
        symbol=symbol,
        description="management fee",
        quantity=None,
        price=None,
        fees=Decimal(0),
        amount=Decimal(-amount),
        currency=CurrencyCode("GBP"),
        broker="Test",
    )


def test_an_earlier_sale_gets_what_the_repurchase_day_s_own_sale_leaves() -> None:
    """The 30-day rule reaches only the shares the same-day rule left unmatched.

    Ten are sold. Nine days later ten are bought and four of them sold the
    same day. The same-day rule comes before the 30-day rule (CG51560), so
    those four are identified against that day's own sale, and the earlier
    sale is left six of the purchase with its other four from the pool.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    earlier_sale = dt.date(2024, 5, 7)
    repurchase = dt.date(2024, 5, 16)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "FOO", 20, 200),
        _gbp_trade(earlier_sale, ActionType.SELL, "FOO", 10, 120),
        _gbp_trade(repurchase, ActionType.BUY, "FOO", 10, 150),
        _gbp_trade(repurchase, ActionType.SELL, "FOO", 4, 64),
    ]

    report = get_report(calculator, transactions)

    bed_and_breakfast, section_104 = report.calculation_log[earlier_sale]["sell$FOO"]
    assert bed_and_breakfast.rule_type is RuleType.BED_AND_BREAKFAST
    assert bed_and_breakfast.quantity == Decimal(6)
    # Six of the ten bought for £150.
    assert bed_and_breakfast.allowable_cost == Decimal(90)
    assert section_104.rule_type is RuleType.SECTION_104
    assert section_104.quantity == Decimal(4)
    # Four of the twenty pooled for £200.
    assert section_104.allowable_cost == Decimal(40)
    (same_day,) = report.calculation_log[repurchase]["sell$FOO"]
    assert same_day.rule_type is RuleType.SAME_DAY
    # Four of the ten bought for £150.
    assert same_day.allowable_cost == Decimal(60)
    # £120 against £130, then £64 against £60.
    assert report.total_gain() == Decimal(-6)
    assert calculator.portfolio["FOO"] == Position(Decimal(16), Decimal(160))


def test_a_purchase_on_6_april_belongs_to_the_year_it_starts() -> None:
    """The tax year runs from 6 April: that day's purchase is listed, 5 April's is not."""
    calculator = create_calculator(tax_year=2023, balance_check=False)
    day_before = dt.date(2023, 4, 5)
    first_day = dt.date(2023, 4, 6)

    report = get_report(
        calculator,
        [
            _gbp_trade(day_before, ActionType.BUY, "FOO", 10, 100),
            _gbp_trade(first_day, ActionType.BUY, "FOO", 10, 150),
        ],
    )

    (entry,) = report.calculation_log[first_day]["buy$FOO"]
    assert entry.quantity == Decimal(10)
    # Both purchases are pooled, whichever year lists them.
    assert entry.new_quantity == Decimal(20)
    assert entry.new_pool_cost == Decimal(250)
    assert "buy$FOO" not in report.calculation_log.get(day_before, {})


@pytest.mark.parametrize(
    ("isin", "alias", "canonical"),
    [
        (Isin("US67066G1040"), "NVD", "NVDA"),
        (Isin("US11135F1012"), "1YD", "AVGO"),
        (Isin("IE00B3XXRP09"), "VUSD", "VUSA"),
    ],
)
def test_exchange_alias_pools_under_one_ticker(
    isin: Isin, alias: str, canonical: str
) -> None:
    """One security bought under two of its listings is one Section 104 pool.

    Trading 212 exports the Xetra line of a US share under its German code,
    and the dollar line of a fund under another code than its pound line, so
    a history can hold both. Pooling and matching are keyed by ticker, so
    without normalisation the two halves never meet: the sale below has only
    half the units it needs under its own name.

    The bundled list of securities names the fund's two tickers on one row,
    which on its own lets both through as two holdings.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    buy_alias = BrokerTransaction(
        date=dt.date(2024, 5, 1),
        action=ActionType.BUY,
        symbol=alias,
        description=f"buy {alias}",
        quantity=Decimal(10),
        price=Decimal(10),
        fees=Decimal(0),
        amount=Decimal(-100),
        currency=CurrencyCode("GBP"),
        broker="Trading 212",
        isin=isin,
    )
    transactions: list[BrokerTransaction] = [
        buy_alias,
        BrokerTransaction(
            date=dt.date(2024, 6, 1),
            action=ActionType.BUY,
            symbol=canonical,
            description=f"buy {canonical}",
            quantity=Decimal(10),
            price=Decimal(20),
            fees=Decimal(0),
            amount=Decimal(-200),
            currency=CurrencyCode("GBP"),
            broker="Trading 212",
            isin=isin,
        ),
        BrokerTransaction(
            date=dt.date(2024, 9, 1),
            action=ActionType.SELL,
            symbol=canonical,
            description=f"sell {canonical}",
            quantity=Decimal(15),
            price=Decimal(30),
            fees=Decimal(0),
            amount=Decimal(450),
            currency=CurrencyCode("GBP"),
            broker="Trading 212",
            isin=isin,
        ),
    ]

    report = get_report(calculator, transactions)

    assert buy_alias.symbol == canonical
    assert alias not in calculator.portfolio
    # 20 units costing 300 in one pool: 15 sold for 450 leaves 5 costing 75.
    assert calculator.portfolio[canonical].quantity == Decimal(5)
    assert calculator.portfolio[canonical].amount == Decimal(75)
    assert report.total_gain() == Decimal(225)


def test_exchange_alias_pools_under_one_ticker_without_a_transaction_isin() -> None:
    """The alias still normalises when a broker never reports an ISIN.

    docs/extra-data-and-options.md documents putting every verified ticker
    for an ISIN on one cache row, such as ``US67066G1040,NVD,NVDA``. A broker
    that never supplies an ISIN has its ISIN resolved from that row alone, so
    the alias has to be applied there too: resolving the ISIN without then
    normalising the ticker would leave this pooling as two holdings, exactly
    as it did before either check existed.
    """
    isin = Isin("US67066G1040")
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[isin] = {"NVD", "NVDA"}

    buy_alias = BrokerTransaction(
        date=dt.date(2024, 5, 1),
        action=ActionType.BUY,
        symbol="NVD",
        description="buy NVD",
        quantity=Decimal(10),
        price=Decimal(10),
        fees=Decimal(0),
        amount=Decimal(-100),
        currency=CurrencyCode("GBP"),
        broker="Test",
    )
    transactions: list[BrokerTransaction] = [
        buy_alias,
        BrokerTransaction(
            date=dt.date(2024, 6, 1),
            action=ActionType.BUY,
            symbol="NVDA",
            description="buy NVDA",
            quantity=Decimal(10),
            price=Decimal(20),
            fees=Decimal(0),
            amount=Decimal(-200),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 9, 1),
            action=ActionType.SELL,
            symbol="NVDA",
            description="sell NVDA",
            quantity=Decimal(5),
            price=Decimal(30),
            fees=Decimal(0),
            amount=Decimal(150),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    report = get_report(calculator, transactions)

    assert buy_alias.symbol == "NVDA"
    assert "NVD" not in calculator.portfolio
    # 20 units costing 300 in one pool: 5 sold for 150 leaves 15 costing 225.
    assert calculator.portfolio["NVDA"].quantity == Decimal(15)
    assert calculator.portfolio["NVDA"].amount == Decimal(225)
    assert report.total_gain() == Decimal(75)


def test_transaction_ticker_cannot_reassign_a_reference_owned_isin() -> None:
    """A transaction cannot silently move a reference-linked ticker to a new ISIN.

    Regression test: the ISIN/ticker link is also read to route ERI reports
    to the right pool via ``get_symbols``. If a transaction were allowed to
    quietly reassign a ticker reference already gave to a different ISIN,
    an ERI report for that other ISIN would be applied to both the correct
    holding and the one that stole its ticker, inflating the wrong pool's
    cost. This must be refused up front instead.
    """
    reassigned_isin = Isin("US0378331005")
    reference_isin = Isin("US5949181045")
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[reference_isin] = {"SAME"}

    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=dt.date(2024, 5, 1),
            action=ActionType.BUY,
            symbol="SAME",
            description="buy SAME",
            quantity=Decimal(10),
            price=Decimal(10),
            fees=Decimal(0),
            amount=Decimal(-100),
            currency=CurrencyCode("GBP"),
            broker="Test",
            isin=reassigned_isin,
        ),
        BrokerTransaction(
            date=dt.date(2024, 5, 1),
            action=ActionType.BUY,
            symbol="B2",
            description="buy B2",
            quantity=Decimal(10),
            price=Decimal(10),
            fees=Decimal(0),
            amount=Decimal(-100),
            currency=CurrencyCode("GBP"),
            broker="Test",
            isin=reference_isin,
        ),
    ]

    with pytest.raises(InvalidTransactionError, match="already used for"):
        calculator.prepare_history(transactions)


def test_rename_transfers_pool_to_new_ticker() -> None:
    """RENAME moves pool cost and quantity from old to new ticker; logs a RENAME entry."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    rename_date = dt.date(2024, 5, 10)
    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=dt.date(2024, 5, 1),
            action=ActionType.BUY,
            symbol="OLD",
            description="buy OLD",
            quantity=Decimal(100),
            price=Decimal(10),
            fees=Decimal(0),
            amount=Decimal(-1000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        _rename_transaction(rename_date, "OLD", "NEW"),
    ]

    report = get_report(calculator, transactions)

    assert "OLD" not in calculator.portfolio
    assert calculator.portfolio["NEW"].quantity == Decimal(100)
    assert calculator.portfolio["NEW"].amount == Decimal(1000)
    assert report.total_gain() == Decimal(0)

    entries = report.calculation_log[rename_date]["rename$OLD"]
    assert len(entries) == 1
    entry = entries[0]
    assert entry.rule_type is RuleType.RENAME
    assert entry.renamed_to == "NEW"
    assert entry.quantity == Decimal(100)
    assert entry.allowable_cost == Decimal(1000)
    assert entry.new_quantity == Decimal(100)
    assert entry.new_pool_cost == Decimal(1000)


@pytest.mark.parametrize("description", ["", RENAME_DESCRIPTION_PREFIX])
def test_rename_without_old_symbol_has_a_transaction_error(description: str) -> None:
    """A rename row that cannot name its source is invalid input."""
    transaction = _rename_transaction(dt.date(2024, 5, 10), "OLD", "NEW")
    transaction.description = description

    with pytest.raises(InvalidTransactionError, match="old symbol"):
        create_calculator(tax_year=2024, balance_check=False).prepare_history(
            [transaction]
        )


def test_rename_without_a_new_symbol_has_a_transaction_error() -> None:
    """A rename row that cannot name its destination is invalid input."""
    transaction = _rename_transaction(dt.date(2024, 5, 10), "OLD", "NEW")
    transaction.symbol = None

    with pytest.raises(InvalidTransactionError, match="Symbol missing"):
        create_calculator(tax_year=2024, balance_check=False).prepare_history(
            [transaction]
        )


def test_section_104_disposal_uses_renamed_pool_cost() -> None:
    """After a rename, S104 disposal under NEW uses the pool cost carried from OLD."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    sell_date = dt.date(2024, 6, 1)
    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=dt.date(2024, 5, 1),
            action=ActionType.BUY,
            symbol="OLD",
            description="buy OLD tranche 1",
            quantity=Decimal(100),
            price=Decimal(10),
            fees=Decimal(0),
            amount=Decimal(-1000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 5, 2),
            action=ActionType.BUY,
            symbol="OLD",
            description="buy OLD tranche 2",
            quantity=Decimal(50),
            price=Decimal(20),
            fees=Decimal(0),
            amount=Decimal(-1000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        _rename_transaction(dt.date(2024, 5, 15), "OLD", "NEW"),
        BrokerTransaction(
            date=sell_date,
            action=ActionType.SELL,
            symbol="NEW",
            description="partial sell NEW",
            quantity=Decimal(75),
            price=Decimal(20),
            fees=Decimal(0),
            amount=Decimal(1500),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    report = get_report(calculator, transactions)

    # Pool before sale: 150 units, £2,000 cost → £13.333.../unit.
    # Sell 75 units: cost £1,000, proceeds £1,500, gain £500.
    assert report.total_gain() == Decimal("500.00")
    sell_entries = report.calculation_log[sell_date]["sell$NEW"]
    assert len(sell_entries) == 1
    entry = sell_entries[0]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.quantity == Decimal(75)
    assert entry.allowable_cost == Decimal(1000)
    assert entry.gain == Decimal(500)
    # Remaining pool: 75 units at the same £13.333.../unit = £1,000.
    assert entry.new_quantity == Decimal(75)
    assert round_decimal(entry.new_pool_cost, 4) == Decimal(1000)
    assert calculator.portfolio["NEW"].quantity == Decimal(75)
    assert round_decimal(calculator.portfolio["NEW"].amount, 4) == Decimal(1000)


def test_bed_and_breakfast_matches_across_rename() -> None:
    """Sell of OLD is B&B-matched against a buy of NEW after a rename within 30 days."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        BrokerTransaction(
            date=dt.date(2024, 5, 1),
            action=ActionType.BUY,
            symbol="OLD",
            description="buy OLD",
            quantity=Decimal(100),
            price=Decimal(10),
            fees=Decimal(0),
            amount=Decimal(-1000),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        BrokerTransaction(
            date=dt.date(2024, 5, 10),
            action=ActionType.SELL,
            symbol="OLD",
            description="sell OLD",
            quantity=Decimal(100),
            price=Decimal(8),
            fees=Decimal(0),
            amount=Decimal(800),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
        _rename_transaction(dt.date(2024, 5, 15), "OLD", "NEW"),
        BrokerTransaction(
            date=dt.date(2024, 5, 20),
            action=ActionType.BUY,
            symbol="NEW",
            description="rebuy under NEW",
            quantity=Decimal(100),
            price=Decimal(9),
            fees=Decimal(0),
            amount=Decimal(-900),
            currency=CurrencyCode("GBP"),
            broker="Test",
        ),
    ]

    report = get_report(calculator, transactions)

    sell_date = dt.date(2024, 5, 10)
    rebuy_date = dt.date(2024, 5, 20)
    sell_entries = report.calculation_log[sell_date]["sell$OLD"]
    assert len(sell_entries) == 1
    sell_entry = sell_entries[0]
    assert sell_entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert sell_entry.bed_and_breakfast_date_index == rebuy_date
    assert sell_entry.allowable_cost == Decimal(900)

    # 100 sold at £8 = £800 proceeds against £900 B&B cost → £100 loss.
    assert report.total_gain() == Decimal(-100)


RENAME_DAY = dt.date(2024, 5, 10)


def _rename_day_rows(
    sale_spelling: str, order: tuple[str, ...], sale_quantity: int
) -> list[BrokerTransaction]:
    """Open with 100 OLD at GBP 10; buy 50 NEW at GBP 15 and sell at GBP 20."""
    rows = {
        "rename": _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        "sell": _gbp_trade(
            RENAME_DAY,
            ActionType.SELL,
            sale_spelling,
            sale_quantity,
            sale_quantity * 20,
        ),
        "buy": _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 50, 750),
    }
    return [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        *(rows[name] for name in order),
    ]


@pytest.mark.parametrize(
    ("sale_quantity", "allowable_cost", "gain", "closing_quantity"),
    [(50, 750, 250, 100), (120, 1450, 950, 30)],
    ids=["same-day match", "purchase needed for capacity"],
)
@pytest.mark.parametrize("sale_spelling", ["OLD", "NEW"])
@pytest.mark.parametrize(
    "order",
    list(itertools.permutations(("rename", "sell", "buy"))),
    ids=",".join,
)
def test_same_day_match_carries_the_disposal_date_rename(
    sale_spelling: str,
    order: tuple[str, ...],
    sale_quantity: int,
    allowable_cost: int,
    gain: int,
    closing_quantity: int,
) -> None:
    """A sale is matched with the day's purchase under either of its names.

    Selling 120 requires the day's purchase to count towards capacity even
    when the sale is read first. Each case must agree across all row orders.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator, _rename_day_rows(sale_spelling, order, sale_quantity)
    )

    entries = report.calculation_log[RENAME_DAY][f"sell${sale_spelling}"]
    assert len(entries) == (1 if sale_quantity == 50 else 2)
    assert entries[0].rule_type is RuleType.SAME_DAY
    assert entries[0].quantity == Decimal(50)
    assert entries[0].allowable_cost == Decimal(750)
    assert entries[0].gain == Decimal(250)
    if sale_quantity == 120:
        assert entries[1].rule_type is RuleType.SECTION_104
        assert entries[1].quantity == Decimal(70)
        assert entries[1].allowable_cost == Decimal(700)
        assert entries[1].gain == Decimal(700)
    assert report.allowable_costs == Decimal(allowable_cost)
    assert report.total_gain() == Decimal(gain)
    assert calculator.portfolio["NEW"] == Position(
        Decimal(closing_quantity), Decimal(closing_quantity * 10)
    )


def test_a_sale_under_the_new_name_draws_on_the_pool_under_the_old_one() -> None:
    """The holding is one pool whichever of the day's names the sale states.

    The rename is applied at the end of the day, so the pool is still under
    `OLD` while the sale, written `NEW`, is identified. Reading the pool from
    the row's own ticker finds an empty one.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 50, 1000),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[RENAME_DAY]["sell$NEW"]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.quantity == Decimal(50)
    assert entry.allowable_cost == Decimal(500)
    assert entry.gain == Decimal(500)
    assert report.total_gain() == Decimal(500)
    assert calculator.portfolio["NEW"] == Position(Decimal(50), Decimal(500))


def test_a_sale_the_day_s_purchase_only_half_covers_takes_the_rest_from_the_pool() -> (
    None
):
    """What the same-day rule does not identify is identified from the pool.

    The purchase and the sale are both written `NEW`; the pool they fall back
    on is still under `OLD` until the day closes.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 20, 300),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 50, 1000),
    ]

    report = get_report(calculator, transactions)

    same_day, section_104 = report.calculation_log[RENAME_DAY]["sell$NEW"]
    assert same_day.rule_type is RuleType.SAME_DAY
    assert same_day.quantity == Decimal(20)
    assert same_day.allowable_cost == Decimal(300)
    assert section_104.rule_type is RuleType.SECTION_104
    assert section_104.quantity == Decimal(30)
    assert section_104.allowable_cost == Decimal(300)
    assert report.total_gain() == Decimal(400)
    assert calculator.portfolio["NEW"] == Position(Decimal(70), Decimal(700))


def test_bed_and_breakfast_carries_the_disposal_date_rename() -> None:
    """A repurchase under the new name is still a repurchase of what was sold.

    The rename is recorded on the day of the sale, so the 30-day search has
    to start under the name it leaves the holding under (TCGA 1992 s106A).
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 100, 800),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.BUY, "NEW", 100, 900),
    ]

    report = get_report(calculator, transactions)

    entries = report.calculation_log[RENAME_DAY]["sell$OLD"]
    assert len(entries) == 1
    assert entries[0].rule_type is RuleType.BED_AND_BREAKFAST
    assert entries[0].bed_and_breakfast_date_index == dt.date(2024, 5, 20)
    assert entries[0].allowable_cost == Decimal(900)
    # 100 sold at £8 = £800 proceeds against £900 of repurchase cost.
    assert report.total_gain() == Decimal(-100)


def test_an_earlier_claim_cannot_take_the_rename_day_disposal_s_shares() -> None:
    """The day's own disposal has first claim on the day's purchase.

    The same-day rule comes before the 30-day rule (CG51560), so the earlier
    sale may only be identified against what the rename day's own sale leaves.
    Reserving that share only under the ticker the purchase was recorded
    under let both sales be identified against the same 50 shares.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    earlier_sale = dt.date(2024, 5, 5)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 200, 2000),
        _gbp_trade(earlier_sale, ActionType.SELL, "OLD", 50, 1000),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 50, 750),
    ]

    report = get_report(calculator, transactions)

    (earlier_entry,) = report.calculation_log[earlier_sale]["sell$OLD"]
    assert earlier_entry.rule_type is RuleType.SECTION_104
    assert earlier_entry.allowable_cost == Decimal(500)
    assert earlier_entry.gain == Decimal(500)
    (rename_day_entry,) = report.calculation_log[RENAME_DAY]["sell$OLD"]
    assert rename_day_entry.rule_type is RuleType.SAME_DAY
    assert rename_day_entry.allowable_cost == Decimal(750)
    assert rename_day_entry.gain == Decimal(250)
    assert report.total_gain() == Decimal(750)
    assert report.allowable_costs == Decimal(1250)
    assert calculator.portfolio["NEW"] == Position(Decimal(150), Decimal(1500))


def test_a_cost_only_pool_under_a_renamed_name_is_refused() -> None:
    """A fee recorded under the other name is cost the disposal cannot see.

    A management fee is pooled cost with no shares. Under the name the shares
    are held in it is part of what they cost; under the name the day's rename
    connects to them it only joins that pool at the end of the day, after the
    disposal has priced itself from the shares alone.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_fee(RENAME_DAY, "NEW", 500),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    message = str(excinfo.value)
    assert message.startswith(
        f"Cannot compute the disposal of OLD on {RENAME_DAY}: the day's renames "
        "make NEW and OLD one holding, and pooled cost with no shares of its "
        "own is recorded under NEW - a FEE row, most likely."
    )
    assert message.endswith(
        "Record the FEE row under the name the shares are held under, or work "
        "this day out by hand (consider professional advice)."
    )


def test_carried_cost_under_a_renamed_name_is_refused_behind_a_purchase() -> None:
    """A purchase under that name does not settle what the name carried in.

    The fee came in a week before the disposal date, so the name holds cost
    with no shares behind it until the day's purchase lands. Reading the pool
    after that purchase shows a positive quantity and hides the fee.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_fee(dt.date(2024, 5, 2), "NEW", 500),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 10, 100),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of OLD on {RENAME_DAY}: the day's renames "
        "make NEW and OLD one holding, and pooled cost with no shares of its "
        "own is recorded under NEW"
    )


def test_carried_cost_is_refused_under_the_name_the_sale_states() -> None:
    """The refusal reads the same when the sale states the carrying name.

    The pool is under `OLD` and the fee under `NEW`, but the sale is written
    `NEW` too. Naming the whole holding keeps the message from saying it is
    one holding with itself.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_fee(dt.date(2024, 5, 2), "NEW", 500),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 50, 1000),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of NEW on {RENAME_DAY}: the day's renames "
        "make NEW and OLD one holding, and pooled cost with no shares of its "
        "own is recorded under NEW"
    )


def test_carried_cost_under_the_held_name_is_part_of_what_it_cost() -> None:
    """The same two rows under the name the shares are held in are pooled."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_fee(dt.date(2024, 5, 2), "OLD", 500),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "OLD", 10, 100),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    report = get_report(calculator, transactions)

    same_day, section_104 = report.calculation_log[RENAME_DAY]["sell$OLD"]
    assert same_day.rule_type is RuleType.SAME_DAY
    assert same_day.quantity == Decimal(10)
    assert same_day.allowable_cost == Decimal(100)
    assert section_104.rule_type is RuleType.SECTION_104
    assert section_104.quantity == Decimal(40)
    assert section_104.allowable_cost == Decimal(600)
    assert report.total_gain() == Decimal(300)
    assert calculator.portfolio["NEW"] == Position(Decimal(60), Decimal(900))


def test_a_cost_only_pool_under_the_held_name_is_part_of_what_it_cost() -> None:
    """The same fee recorded under the name the shares are held in is pooled."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_fee(RENAME_DAY, "OLD", 500),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[RENAME_DAY]["sell$OLD"]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.allowable_cost == Decimal(750)
    assert entry.gain == Decimal(250)
    assert calculator.portfolio["NEW"] == Position(Decimal(50), Decimal(750))


def test_carried_cost_under_the_disposal_s_own_name_needs_no_refusal() -> None:
    """Cost in the pool the disposal prices from is not stranded by a rename.

    The fee, the purchase and the sale are all recorded under `OLD`, which is
    the pool the disposal draws on. What the rename does with that pool at the
    end of the day hides nothing from it.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(dt.date(2024, 5, 2), ActionType.SELL, "OLD", 100, 1000),
        _gbp_fee(dt.date(2024, 5, 3), "OLD", 500),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[RENAME_DAY]["sell$OLD"]
    assert entry.rule_type is RuleType.SAME_DAY
    assert entry.quantity == Decimal(50)
    assert entry.allowable_cost == Decimal(500)
    assert entry.gain == Decimal(500)
    assert report.total_gain() == Decimal(500)
    assert report.allowable_costs == Decimal(1500)
    assert calculator.portfolio["NEW"] == Position(Decimal(50), Decimal(1000))


def test_a_fee_beside_a_purchase_under_the_renamed_name_is_pooled() -> None:
    """The fee joins the pool the sale falls back on, not the day's purchase.

    The purchase gives `NEW` shares of its own that day, so the fee recorded
    beside it is not refused as stranded. It is still no part of what those
    20 shares cost: the same-day rule prices them at the £300 paid, and the
    other 30 come out of a pool that carries the £100, as they would had the
    fee been written `OLD`.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 20, 300),
        _gbp_fee(RENAME_DAY, "NEW", 100),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 50, 1000),
    ]

    report = get_report(calculator, transactions)

    same_day, section_104 = report.calculation_log[RENAME_DAY]["sell$NEW"]
    assert same_day.rule_type is RuleType.SAME_DAY
    assert same_day.allowable_cost == Decimal(300)
    assert section_104.rule_type is RuleType.SECTION_104
    assert section_104.allowable_cost == Decimal(330)
    assert calculator.portfolio["NEW"] == Position(Decimal(70), Decimal(770))


FEE_DAY = dt.date(2024, 5, 3)


@pytest.mark.parametrize(
    ("transactions", "symbol"),
    [
        pytest.param(
            [
                _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "FUND", 100, 1000),
                _gbp_fee(FEE_DAY, "FUNDX", 20),
                # A rename that day or still to come excuses a fee under either
                # of its own two names, and FUNDX is neither.
                _rename_transaction(FEE_DAY, "FUND", "FUNDY"),
                _rename_transaction(dt.date(2024, 5, 4), "FUNDY", "FUNDZ"),
            ],
            "FUNDX",
            id="a name nothing is held under",
        ),
        pytest.param(
            [
                _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "FUND", 100, 1000),
                _gbp_trade(dt.date(2024, 5, 2), ActionType.SELL, "FUND", 100, 1200),
                _gbp_fee(FEE_DAY, "FUND", 20),
            ],
            "FUND",
            id="after the whole holding was sold",
        ),
        pytest.param(
            [
                _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
                _rename_transaction(dt.date(2024, 5, 2), "OLD", "NEW"),
                _gbp_fee(FEE_DAY, "OLD", 20),
            ],
            "OLD",
            id="the name a holding was renamed from",
        ),
    ],
)
def test_a_fee_for_a_holding_with_no_units_is_refused(
    transactions: list[BrokerTransaction], symbol: str
) -> None:
    """Cost with no units to carry it is refused, not kept for a later purchase.

    Each fee names something that holds nothing on its day: a spelling the
    holding is not recorded under, a holding sold the day before, and the
    name a holding left the day before. Left in an empty pool, the £20 would
    be added to whatever was next bought under that name.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value) == (
        f"Cannot add the cost of the FEE row for {symbol} on {FEE_DAY}: no "
        f"units of {symbol} are held that day. Check the row's symbol and "
        "date. If the holding is recorded under another name, write the FEE "
        "row under that name. If you had disposed of all of it by then, "
        "whether this cost belongs to the units disposed of cannot be "
        "established: record the amount as an ADJUSTMENT instead, which adds "
        "it to no cost (consider professional advice)."
    )


def test_a_fee_on_the_day_the_whole_holding_is_sold_is_part_of_what_it_cost() -> None:
    """The holding still has its units when the day's cost is pooled.

    100 bought for £1,000 are all sold for £1,200 on the day a £20 fee is
    recorded. The sale carries £1,000 + £20 = £1,020, so the gain is £180 and
    the pool is left with nothing. Sold the day before, the same fee is
    refused.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        [
            _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "FUND", 100, 1000),
            _gbp_fee(FEE_DAY, "FUND", 20),
            _gbp_trade(FEE_DAY, ActionType.SELL, "FUND", 100, 1200),
        ],
    )

    (entry,) = report.calculation_log[FEE_DAY]["sell$FUND"]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.allowable_cost == Decimal(1020)
    assert entry.gain == Decimal(180)
    assert calculator.portfolio["FUND"] == Position(Decimal(0), Decimal(0))


def test_sales_under_two_names_of_one_holding_are_refused() -> None:
    """One acquisition cannot be shared between two disposal rows.

    Both sales are of the same holding and both are identified against the
    day's purchase, but each disposal row is matched against that purchase
    under a single name, so the second row would read the whole purchase
    again.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 50, 1000),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 25, 500),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 25, 500),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of NEW on {RENAME_DAY}: the day's "
        "renames make NEW and OLD one holding, and a disposal recorded under "
        "another of those names has already been identified against the day's "
        "purchase."
    )


def test_a_holding_renamed_twice_on_a_disposal_date_is_refused() -> None:
    """Where the shares end up depends on which of the two rename rows ran.

    Refused as the day opens, before any of its rows is read, because a
    holding renamed twice has no one name for the day to close under.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "MID"),
        _rename_transaction(RENAME_DAY, "MID", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot apply the renames of OLD on {RENAME_DAY}: it is renamed to "
        "MID, and MID is renamed to NEW, the same day."
    )


def test_a_rename_pooling_two_holdings_on_a_disposal_date_is_refused() -> None:
    """Two pools meet only at the end of the day, so neither is the one sold."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "NEW", 30, 600),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of OLD on {RENAME_DAY}: the day's renames "
        "pool NEW and OLD together, and each of them holds shares of its own."
    )


def test_a_day_buying_under_both_names_of_one_holding_is_refused() -> None:
    """One day's purchases are one acquisition, and it has one cost."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "OLD", 10, 150),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "NEW", 10, 250),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 5, 100),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of OLD on {RENAME_DAY}: the day's renames "
        "make NEW and OLD one holding, and shares were bought under each of "
        "them today."
    )


# A rename inside the 30-day window rather than on the disposal day itself.
WINDOW_SALE_DAY = dt.date(2024, 5, 5)
WINDOW_RENAME_DAY = dt.date(2024, 5, 20)


@pytest.mark.parametrize("repurchase_spelling", ["OLD", "NEW"])
def test_a_repurchase_under_either_of_the_day_s_names_is_bed_and_breakfasted(
    repurchase_spelling: str,
) -> None:
    """A rename on the repurchase day does not change what the sale is matched to.

    The rename is neither a disposal nor an acquisition (TCGA 1992 s127), so
    the shares bought back are the ones that were sold whichever of the day's
    two tickers the row states, and the 30-day rule reaches them either way.
    Searching only under the name the day ends with found the repurchase
    spelled NEW and missed the one spelled OLD, taking the sale to the
    Section 104 pool and a GBP 1,500 gain on the same facts.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 500),
        _gbp_trade(WINDOW_SALE_DAY, ActionType.SELL, "OLD", 100, 2000),
        _gbp_trade(WINDOW_RENAME_DAY, ActionType.BUY, repurchase_spelling, 100, 800),
        _rename_transaction(WINDOW_RENAME_DAY, "OLD", "NEW"),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[WINDOW_SALE_DAY]["sell$OLD"]
    assert entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert entry.bed_and_breakfast_date_index == WINDOW_RENAME_DAY
    assert entry.allowable_cost == Decimal(800)
    # GBP 2,000 of proceeds against the GBP 800 the repurchase cost.
    assert report.total_gain() == Decimal(1200)
    # The repurchase gives up the 800 its own units cost and takes on the 500
    # the sold shares carried, which only happens if the claim was reserved
    # under the ticker the purchase row states.
    assert calculator.portfolio["NEW"] == Position(Decimal(100), Decimal(500))


@pytest.mark.parametrize("new_first", [True, False], ids=["new first", "old first"])
def test_a_repurchase_split_across_the_day_s_two_names_is_refused(
    *, new_first: bool
) -> None:
    """One acquisition at one blended cost cannot be split back up by ticker.

    Both rows buy the one holding (TCGA 1992 s105(1)(a)). Identifying the sale
    against either on its own prices it differently, and the day gives nothing
    to choose between them by, so neither reading is established.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    purchases = [
        _gbp_trade(WINDOW_RENAME_DAY, ActionType.BUY, "NEW", 50, 500),
        _gbp_trade(WINDOW_RENAME_DAY, ActionType.BUY, "OLD", 50, 300),
    ]
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 500),
        _gbp_trade(WINDOW_SALE_DAY, ActionType.SELL, "OLD", 100, 2000),
        *(purchases if new_first else purchases[::-1]),
        _rename_transaction(WINDOW_RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of OLD on {WINDOW_SALE_DAY}: shares were "
        f"bought under NEW and OLD on {WINDOW_RENAME_DAY}, within 30 days of "
        "it, and that day's renames make them one holding."
    )


def _merged_window_rows(repurchase_spelling: str) -> list[BrokerTransaction]:
    """Sell OLD, then buy back the day OLD and OTHER are renamed into MERGED."""
    return [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 500),
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OTHER", 100, 700),
        _gbp_trade(WINDOW_SALE_DAY, ActionType.SELL, "OLD", 100, 2000),
        _gbp_trade(WINDOW_RENAME_DAY, ActionType.BUY, repurchase_spelling, 100, 800),
        _rename_transaction(WINDOW_RENAME_DAY, "OLD", "MERGED"),
        _rename_transaction(WINDOW_RENAME_DAY, "OTHER", "MERGED"),
    ]


@pytest.mark.parametrize("repurchase_spelling", ["MERGED", "OTHER"])
def test_a_repurchase_under_a_merged_holding_s_name_is_refused(
    repurchase_spelling: str,
) -> None:
    """Two holdings ending under one name leave a purchase belonging to either.

    OTHER was a separate holding until the renames, so a purchase under its
    name, or under the name both end up with, may be a repurchase of the
    shares sold here or a purchase of the other holding. The two give
    different figures and nothing in the input chooses between them.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, _merged_window_rows(repurchase_spelling))

    assert str(excinfo.value).startswith(
        f"Cannot compute the disposal of OLD on {WINDOW_SALE_DAY}: the renames "
        f"on {WINDOW_RENAME_DAY} make MERGED, OLD and OTHER one holding, and "
        f"shares were bought under {repurchase_spelling} there, within 30 days "
        "of this disposal."
    )


def test_a_repurchase_under_the_disposal_s_own_name_survives_a_merge() -> None:
    """The name the holding entered the day under is nobody else's.

    OTHER only shares a name with this holding from the close of the day, so
    a purchase recorded under OLD is a repurchase of the shares sold here
    whatever else the day pools them with, and the 30-day rule reaches it.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(calculator, _merged_window_rows("OLD"))

    (entry,) = report.calculation_log[WINDOW_SALE_DAY]["sell$OLD"]
    assert entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert entry.allowable_cost == Decimal(800)
    assert report.total_gain() == Decimal(1200)


def test_an_unrelated_rename_on_the_same_day_is_not_a_merge() -> None:
    """A second rename elsewhere on the day says nothing about this holding.

    A boundary pin rather than a fix: counting the day's renames instead of
    the ones ending under this holding's own closing name would read two
    unconnected ticker changes as two holdings becoming one, and refuse a
    repurchase that is not in doubt at all.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 500),
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "FOO", 50, 250),
        _gbp_trade(WINDOW_SALE_DAY, ActionType.SELL, "OLD", 100, 2000),
        _gbp_trade(WINDOW_RENAME_DAY, ActionType.BUY, "NEW", 100, 800),
        _rename_transaction(WINDOW_RENAME_DAY, "OLD", "NEW"),
        _rename_transaction(WINDOW_RENAME_DAY, "FOO", "BAR"),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[WINDOW_SALE_DAY]["sell$OLD"]
    assert entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert report.total_gain() == Decimal(1200)
    assert calculator.portfolio["BAR"] == Position(Decimal(50), Decimal(250))


def test_a_purchase_under_the_retired_name_after_the_rename_is_a_new_holding() -> None:
    """The 30-day walk does not keep looking under names the holding has left.

    A boundary pin rather than a fix: the rename takes effect at the close of
    its own day and the pool moves with it, so a row under the retired ticker
    on a later day opens a holding of its own and is not a repurchase of what
    was sold.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 500),
        _gbp_trade(WINDOW_SALE_DAY, ActionType.SELL, "OLD", 100, 2000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(WINDOW_RENAME_DAY, ActionType.BUY, "OLD", 100, 800),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[WINDOW_SALE_DAY]["sell$OLD"]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.allowable_cost == Decimal(500)
    assert report.total_gain() == Decimal(1500)
    assert calculator.portfolio["OLD"] == Position(Decimal(100), Decimal(800))


@pytest.mark.parametrize("rename_first", [True, False], ids=["rename first", "last"])
def test_a_rename_day_refuses_more_units_than_the_whole_holding_has(
    *, rename_first: bool
) -> None:
    """Selling 60 under one alias leaves only 40 available under the other.

    The second sale must be refused whether the rename is read first or last.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    rename = _rename_transaction(RENAME_DAY, "OLD", "NEW")
    sales = [
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 60, 900),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 60, 900),
    ]
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        *([rename, *sales] if rename_first else [*sales, rename]),
    ]

    with pytest.raises(InvalidTransactionError, match=r"the holding is 40\."):
        get_report(calculator, transactions)


def _malformed_purchase(date: dt.date, symbol: str, quantity: str) -> BrokerTransaction:
    """Build a purchase whose stated count is not a positive number."""
    return BrokerTransaction(
        date=date,
        action=ActionType.BUY,
        symbol=symbol,
        description=f"malformed buy {symbol}",
        quantity=Decimal(quantity),
        price=Decimal(20),
        fees=Decimal(0),
        amount=Decimal(-1000),
        currency=CurrencyCode("GBP"),
        broker="Test",
    )


@pytest.mark.parametrize("quantity", ["-50", "0"], ids=["negative", "zero"])
@pytest.mark.parametrize("buy_first", [True, False], ids=["buy first", "sale first"])
def test_a_malformed_purchase_on_a_rename_day_blames_its_own_row(
    *, quantity: str, buy_first: bool
) -> None:
    """The row with the impossible count is named, not the sale it shrinks.

    A rename day works out what the whole holding can give up before any of
    its rows is read, so a count of less than nothing there takes shares off
    that total and the sale of the whole holding is the row refused for it.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    sale = _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 100, 2000)
    malformed = _malformed_purchase(RENAME_DAY, "NEW", quantity)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        *([malformed, sale] if buy_first else [sale, malformed]),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(QuantityNotPositiveError) as excinfo:
        get_report(calculator, transactions)

    assert f"Buy {quantity} NEW" in str(excinfo.value)


@pytest.mark.parametrize(
    ("fee", "gain"),
    [
        # 150 NEW that cost 1000 and 750 sell for 3000, a gain of 1250, and
        # 15 BAR that cost 200 and 150 sell for 600, a gain of 250.
        pytest.param(None, 1500, id="trades only"),
        # A fee on the day adds 5 to the cost of NEW. It is also one of
        # RENAME_DAY_UNSUPPORTED_ACTIONS, so that holding's capacity is not
        # planned and its purchase is read where the row sits, after the pool
        # has left.
        pytest.param(5, 1495, id="with a fee"),
    ],
)
def test_a_purchase_under_the_retired_name_is_there_to_sell_later(
    fee: int | None, gain: int
) -> None:
    """A purchase under the retired ticker is available under NEW on a later day.

    Two holdings are renamed on the day, and each keeps what it bought.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    buy_day = dt.date(2024, 5, 1)
    sale_day = dt.date(2024, 5, 20)
    transactions = [
        _gbp_trade(buy_day, ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(buy_day, ActionType.BUY, "FOO", 10, 200),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _rename_transaction(RENAME_DAY, "FOO", "BAR"),
        *([] if fee is None else [_gbp_fee(RENAME_DAY, "NEW", fee)]),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "OLD", 50, 750),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "FOO", 5, 150),
        _gbp_trade(sale_day, ActionType.SELL, "NEW", 150, 3000),
        _gbp_trade(sale_day, ActionType.SELL, "BAR", 15, 600),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(gain)
    assert calculator.portfolio["NEW"] == Position()
    assert calculator.portfolio["BAR"] == Position()


def test_a_purchase_under_the_retired_name_survives_excess_reported_income() -> None:
    """Excess reported income on the rename day does not strand the purchase.

    An ERI row stops the whole day's capacity being planned. It follows the
    day's trades, where the command line puts it, and is never the row a day
    closes on.

    150 shares cost 1000 and 750, and income of 1 a share adds 150 to that:
    1900. Sold for 3000, they leave a gain of 1100.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"NEW"}
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(RENAME_DAY, ActionType.BUY, "OLD", 50, 750),
        ERITransaction(
            date=RENAME_DAY,
            isin=ERI_ISIN,
            price=Decimal(1),
            currency=CurrencyCode("GBP"),
        ),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.SELL, "NEW", 150, 3000),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(1100)


def _eri(date: dt.date, isin: Isin, price: int) -> BrokerTransaction:
    """Build a fund's report of excess income, in pounds a share."""
    return ERITransaction(
        date=date, isin=isin, price=Decimal(price), currency=CurrencyCode("GBP")
    )


@pytest.mark.parametrize(
    "report_date",
    [dt.date(2024, 5, 9), RENAME_DAY, dt.date(2024, 5, 11)],
    ids=["day before", "rename day", "day after"],
)
@pytest.mark.parametrize("known_name", ["OLD", "NEW"])
def test_excess_reported_income_finds_a_renamed_fund_under_either_name(
    known_name: str, report_date: dt.date
) -> None:
    """A report reaches the holding whichever of its tickers the ISIN is known by.

    The holding is OLD until the rename day closes and NEW from then on, and a
    report is applied to the name the shares have on its date.

    100 shares cost 1000, and income of 2 a share adds 200 to that: 1200. Sold
    for 3000, they leave a gain of 1800. QUIET is renamed too and no report
    names it: 10 shares cost 100 and sell for 350, a gain of 250. Together
    2050, on income of 200.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {known_name}
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "QUIET", 10, 100),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _rename_transaction(dt.date(2024, 5, 15), "QUIET", "QUIETER"),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.SELL, "NEW", 100, 3000),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.SELL, "QUIETER", 10, 350),
        _eri(report_date, ERI_ISIN, 2),
    ]
    # Where the command line puts a report: after its day's other rows.
    transactions.sort(key=_transaction_sort_key)

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(2050)
    assert report.total_eri_amount(is_interest=False) == Decimal(200)


def test_excess_reported_income_stays_off_a_name_another_isin_owns() -> None:
    """A renamed fund's report is not applied to a ticker with an ISIN of its own.

    OLD and NEW are mapped to two ISINs, and both funds report before the
    rename, a day apart, when the shares are OLD. Only the report for OLD's
    ISIN, of 3 a share, is theirs.

    100 shares cost 1000, and income of 3 a share adds 300 to that: 1300. Sold
    for 3000, they leave a gain of 1700.
    """
    other_isin = Isin("IE00BK5BQT80")
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"NEW"}
    calculator.isin_converter.data[other_isin] = {"OLD"}
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _eri(dt.date(2024, 5, 8), ERI_ISIN, 2),
        _eri(dt.date(2024, 5, 9), other_isin, 3),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.SELL, "NEW", 100, 3000),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(1700)
    assert report.total_eri_amount(is_interest=False) == Decimal(300)


# Bundled under IGCB, a London ticker that is also the NYSE symbol of a US bond
# fund.
IGCB_FUND = Isin("IE00BKW9SW28")
# Bundled under IHYG and SHYG. SHYG is also the symbol of a US iShares fund on
# NYSE Arca; IHYG is no US symbol.
SHYG_FUND = Isin("IE00B66F4759")
# Bundled under WLDS and WSML, both of them US symbols: Wearable Devices on
# Nasdaq, and a US iShares fund.
WLDS_FUND = Isin("IE00BF4RFH31")
# Bundled under VUSA and VUSD, neither of them a US symbol.
VUSA_FUND = Isin("IE00B3XXRP09")
# A Vanguard fund bundled under VERX, also Vertex's Nasdaq symbol.
VERX_FUND = Isin("IE00BKX55S42")


def _ticker_only_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the warnings about a report matched by a US symbol alone."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Excess reported income of fund")
    ]


def test_a_report_matched_by_a_us_symbol_alone_warns_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A report reaching a holding by a ticker that is also a US symbol warns.

    No row says whether the SHYG holding is the bundled fund or the US one.
    VUSA's fund is bundled too, but VUSA is no US symbol, so its report is
    applied without a word. The figures are as they were: both reports raise
    the costs, and SHYG's two reports give one warning between them. The
    rows it offers keep the fund's other ticker, IHYG, either way.

    SHYG: 100 shares cost 1000, and reports of 1 and 2 a share add 100 and
    200: 1300. Sold for 2000, a gain of 700. VUSA: 10 shares cost 500, and a
    report of 3 a share adds 30: 530. Sold for 600, a gain of 70. Together
    770.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "SHYG", 100, 1000),
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "VUSA", 10, 500),
        _eri(dt.date(2024, 6, 30), SHYG_FUND, 1),
        _eri(dt.date(2024, 6, 30), VUSA_FUND, 3),
        _eri(dt.date(2024, 12, 31), SHYG_FUND, 2),
        _gbp_trade(dt.date(2025, 2, 3), ActionType.SELL, "SHYG", 100, 2000),
        _gbp_trade(dt.date(2025, 2, 3), ActionType.SELL, "VUSA", 10, 600),
    ]
    transactions.sort(key=_transaction_sort_key)

    warning = (
        "Excess reported income of fund IE00B66F4759 was added to SHYG because "
        "cgt-calc's bundled ISIN list gives that fund the ticker SHYG, which is "
        "also a US symbol, and no row in your files says which security SHYG "
        "is.\n"
        "If your SHYG is not that fund, add this row to your ISIN translation "
        "file:\n"
        "    IE00B66F4759,IHYG\n"
        "If it is that fund, add this row instead:\n"
        "    IE00B66F4759,IHYG,SHYG\n"
        "See https://cgt-calc.uk/extra-data-and-options/"
        "#tickers-that-are-also-us-symbols"
    )

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(770)
    assert _ticker_only_warnings(caplog) == [warning]

    # A calculation run again over the same history warns again.
    calculator.calculate_capital_gain()

    assert _ticker_only_warnings(caplog) == [warning, warning]


def test_a_warning_names_the_fund_s_other_us_symbol_its_rows_keep(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both rows a WLDS warning offers keep WSML, also a US symbol, for the fund.

    Either row replaces the fund's bundled entry, and cgt-calc warns about no
    ticker on it again. So the warning names WSML too: a user settling WLDS
    alone would otherwise silence a later US WSML holding without knowing.

    100 shares cost 1000, and a report of 1 a share adds 100: 1100. Sold for
    1500, a gain of 400.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "WLDS", 100, 1000),
        _eri(dt.date(2024, 6, 30), WLDS_FUND, 1),
        _gbp_trade(dt.date(2025, 2, 3), ActionType.SELL, "WLDS", 100, 1500),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(400)
    assert _ticker_only_warnings(caplog) == [
        (
            "Excess reported income of fund IE00BF4RFH31 was added to WLDS because "
            "cgt-calc's bundled ISIN list gives that fund the ticker WLDS, which "
            "is also a US symbol, and no row in your files says which security "
            "WLDS is.\n"
            "If your WLDS is not that fund, add this row to your ISIN translation "
            "file:\n"
            "    IE00BF4RFH31,WSML\n"
            "If it is that fund, add this row instead:\n"
            "    IE00BF4RFH31,WLDS,WSML\n"
            "Either row also gives that fund WSML, which is a US symbol too: leave "
            "WSML out if your WSML is not that fund.\n"
            "See https://cgt-calc.uk/extra-data-and-options/"
            "#tickers-that-are-also-us-symbols"
        )
    ]


def test_a_report_carried_by_bed_and_breakfast_warns_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A report reaching the holding through a repurchase warns as well.

    All 100 IGCB are sold on 20 December, before the fund's report of 31
    December, and bought back on 10 January. The sale is matched with the
    repurchase, and the report, of 2 a share, goes with the shares as if they
    had been held on its date. Nothing is held on the date itself.

    The sale, for 1500, is matched with the repurchase at 1200: a gain of
    300. The repurchased shares take the pool's cost of 1000 and the report's
    200: 1200. Sold on 3 February for 1500, a gain of 300. Together 600.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "IGCB", 100, 1000),
        _gbp_trade(dt.date(2024, 12, 20), ActionType.SELL, "IGCB", 100, 1500),
        _eri(dt.date(2024, 12, 31), IGCB_FUND, 2),
        _gbp_trade(dt.date(2025, 1, 10), ActionType.BUY, "IGCB", 100, 1200),
        _gbp_trade(dt.date(2025, 2, 3), ActionType.SELL, "IGCB", 100, 1500),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(600)
    assert len(_ticker_only_warnings(caplog)) == 1


def test_a_report_on_a_holding_renamed_to_a_us_symbol_names_both(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A report reaching a holding before its rename to IGCB names both tickers.

    The shares are OLD when the fund reports and IGCB from the rename day.
    The report is applied to OLD, which no bundled row names: it reaches OLD
    only because IGCB is the fund's ticker, and the rows that settle it are
    IGCB's.

    100 shares cost 1000, and income of 2 a share adds 200: 1200. Sold for
    3000, a gain of 1800.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _eri(dt.date(2024, 5, 8), IGCB_FUND, 2),
        _rename_transaction(RENAME_DAY, "OLD", "IGCB"),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.SELL, "IGCB", 100, 3000),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(1800)
    [warning] = _ticker_only_warnings(caplog)
    assert warning.startswith(
        "Excess reported income of fund IE00BKW9SW28 was added to OLD (renamed "
        "to or from IGCB) because cgt-calc's bundled ISIN list gives that fund "
        "the ticker IGCB,"
    )
    assert "    IE00BKW9SW28,\n" in warning
    assert "    IE00BKW9SW28,IGCB\n" in warning


@pytest.mark.parametrize(
    ("other_broker_row", "warnings"),
    [(False, 0), (True, 1)],
    ids=["Vanguard only", "and another broker"],
)
def test_a_vanguard_holding_warns_only_with_another_broker_s_row(
    other_broker_row: bool, warnings: int, caplog: pytest.LogCaptureFixture
) -> None:
    """A holding seen only in Vanguard exports is Vanguard's own fund.

    VERX is a Vanguard fund's London ticker and Vertex's US symbol. Vanguard
    sells only its own funds, so its report is applied without a warning. A
    row under VERX from another broker, here a dividend, could be Vertex, and
    the warning is back.

    100 shares cost 1000, and a report of 1 a share adds 100: 1100. Sold for
    1500, a gain of 400, whichever rows name the holding.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        VanguardTransaction.from_fields(
            dt.date(2024, 5, 1),
            ActionType.BUY,
            "VERX",
            Decimal(100),
            Decimal(10),
            Decimal(-1000),
            CurrencyCode("GBP"),
            is_reversal=False,
        ),
        _eri(dt.date(2024, 6, 30), VERX_FUND, 1),
        VanguardTransaction.from_fields(
            dt.date(2025, 2, 3),
            ActionType.SELL,
            "VERX",
            Decimal(100),
            Decimal(15),
            Decimal(1500),
            CurrencyCode("GBP"),
            is_reversal=False,
        ),
    ]
    if other_broker_row:
        transactions.append(
            transaction(
                dt.date(2024, 7, 15),
                ActionType.DIVIDEND,
                "VERX",
                amount=5,
                currency=GBP,
            )
        )

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(400)
    assert len(_ticker_only_warnings(caplog)) == warnings


def test_a_fund_named_by_its_own_isin_keeps_its_report_without_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A row exporting IGCB with the fund's ISIN says which security it is.

    An Interactive Brokers dividend names its security that way. The report
    is the holding's own, and nothing is left to warn about.

    100 shares cost 1000, and a report of 1 a share adds 100: 1100. Sold for
    1500, a gain of 400.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "IGCB", 100, 1000),
        _eri(dt.date(2024, 6, 30), IGCB_FUND, 1),
        transaction(
            dt.date(2024, 7, 15),
            ActionType.DIVIDEND,
            "IGCB",
            amount=5,
            currency=GBP,
            isin=IGCB_FUND,
        ),
        _gbp_trade(dt.date(2025, 2, 3), ActionType.SELL, "IGCB", 100, 1500),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(400)
    assert _ticker_only_warnings(caplog) == []


@pytest.mark.parametrize(
    ("report_day", "buy_day", "sale_day"),
    [
        (dt.date(2024, 6, 30), dt.date(2024, 7, 1), dt.date(2024, 9, 2)),
        (dt.date(2024, 12, 31), dt.date(2024, 5, 1), dt.date(2024, 12, 20)),
        (dt.date(2024, 12, 31), dt.date(2024, 5, 1), dt.date(2024, 12, 31)),
    ],
    ids=["bought after it", "sold before it", "sold on its day"],
)
def test_a_report_dated_while_nothing_is_held_does_not_warn(
    report_day: dt.date,
    buy_day: dt.date,
    sale_day: dt.date,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A report read but applied to no holding gives no warning.

    Nothing is held at the end of the report's day. A sale in the 30 days
    before it, or on the day itself, is looked at for a repurchase that would
    carry the report, and there is none. Nothing was added to the cost, so
    there is nothing to warn about.

    100 shares cost 1000 and sell for 1500: a gain of 500.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions: list[BrokerTransaction] = [
        _eri(report_day, IGCB_FUND, 1),
        _gbp_trade(buy_day, ActionType.BUY, "IGCB", 100, 1000),
        _gbp_trade(sale_day, ActionType.SELL, "IGCB", 100, 1500),
    ]
    # Where the command line puts a report: after its day's other rows.
    transactions.sort(key=_transaction_sort_key)

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(500)
    assert _ticker_only_warnings(caplog) == []


def test_the_first_pass_leaves_a_rename_day_under_the_closing_ticker() -> None:
    """Reconciliation carries both shares and their source accounts to NEW."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    opening = _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000)
    opening.source = TransactionSource(account="Account A")
    purchase = _gbp_trade(RENAME_DAY, ActionType.BUY, "OLD", 50, 750)
    purchase.source = TransactionSource(account="Account B")

    calculator.prepare_history(
        [
            opening,
            _rename_transaction(RENAME_DAY, "OLD", "NEW"),
            purchase,
        ]
    )

    assert dict(calculator.portfolio) == {"NEW": Position(Decimal(150), Decimal(1750))}
    assert dict(calculator.state.history.holding_sources) == {
        "NEW": {"Account A", "Account B"}
    }


@pytest.mark.parametrize("backwards", [False, True], ids=["in order", "backwards"])
def test_a_day_whose_only_rows_are_a_rename_chain_is_refused(
    *, backwards: bool
) -> None:
    """Refuse a chain in either order even when no disposal invokes the matcher."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    renames = [
        _rename_transaction(RENAME_DAY, "OLD", "MID"),
        _rename_transaction(RENAME_DAY, "MID", "NEW"),
    ]
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        *(reversed(renames) if backwards else renames),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot apply the renames of OLD on {RENAME_DAY}: it is renamed to "
        "MID, and MID is renamed to NEW, the same day."
    )


def test_every_action_says_what_a_rename_day_does_with_it() -> None:
    """Every action must explicitly support planning, trigger fallback, or do neither.

    Adding an action without classifying it must fail this test.
    """
    read_as_one_holding = {
        ActionType.BUY,
        ActionType.SELL,
        ActionType.RENAME,
        # A spin-off names the holding it creates, which is the only one whose
        # count it changes, so a component can take it into account.
        ActionType.SPIN_OFF,
    }
    touch_no_holding = {
        ActionType.ADJUSTMENT,
        ActionType.CANCEL_BUY,
        ActionType.CAPITAL_GAIN,
        ActionType.DIVIDEND,
        ActionType.DIVIDEND_TAX,
        ActionType.INTEREST,
        ActionType.INTEREST_TAX,
        ActionType.OPTION_ASSIGNMENT,
        ActionType.OPTION_CLOSE,
        ActionType.OPTION_EXPIRY,
        ActionType.OPTION_GRANT,
        ActionType.REINVEST_DIVIDENDS,
        ActionType.TRANSFER,
        ActionType.WIRE_FUNDS_RECEIVED,
        # Replaced by their BUY and SELL legs before any day is planned.
        ActionType.EXCHANGE,
        ActionType.SPEND,
    }
    readings = [read_as_one_holding, touch_no_holding, RENAME_DAY_UNSUPPORTED_ACTIONS]

    assert set().union(*readings) == set(ActionType)
    assert sum(len(reading) for reading in readings) == len(ActionType)
    # Two of the unsupported rows carry no units at all, so a check on what
    # moves a share count would not notice either of them going missing.
    assert {ActionType.FEE, ActionType.EXCESS_REPORTED_INCOME} <= (
        RENAME_DAY_UNSUPPORTED_ACTIONS
    )
    # Nothing that moves a share count is read as part of the whole holding
    # but an ordinary purchase or sale, and a spin-off, which adds units to
    # the holding its own row names.
    assert (QUANTITY_INCREASING_ACTIONS | QUANTITY_DECREASING_ACTIONS) - {
        ActionType.BUY,
        ActionType.SELL,
        ActionType.SPIN_OFF,
    } <= RENAME_DAY_UNSUPPORTED_ACTIONS


def test_two_holdings_renamed_on_one_day_are_told_apart() -> None:
    """Sales under two retired tickers draw on their respective holdings."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    buy_day = dt.date(2024, 5, 1)
    transactions = [
        _gbp_trade(buy_day, ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(buy_day, ActionType.BUY, "FOO", 100, 2000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _rename_transaction(RENAME_DAY, "FOO", "BAR"),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 60, 900),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "FOO", 60, 1500),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(600)
    assert calculator.portfolio["NEW"] == Position(Decimal(40), Decimal(400))
    assert calculator.portfolio["BAR"] == Position(Decimal(40), Decimal(800))


def test_one_renamed_holding_cannot_borrow_the_other_s_shares() -> None:
    """A sale exceeding its holding's capacity cannot use another holding's shares."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    buy_day = dt.date(2024, 5, 1)
    transactions = [
        _gbp_trade(buy_day, ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(buy_day, ActionType.BUY, "FOO", 50, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
        _rename_transaction(RENAME_DAY, "FOO", "BAR"),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 60, 900),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "FOO", 60, 900),
    ]

    with pytest.raises(
        InvalidTransactionError,
        match=r"^Tried to sell 60 FOO on 2024-05-10, but the holding is 50\."
        r" Check that the history includes the purchase, vest or transfer that"
        r" acquired the shares and any split or rename since, and that no"
        r" disposal appears twice\. A purchase, vest or split the exports cannot"
        r" supply can go in a file passed with --raw-file, using an action listed"
        r" at https://cgt-calc\.uk/brokers/raw/#actions-to-use; a rename cannot:"
        r" report the old and new tickers so the pair can be added\.\n",
    ):
        get_report(calculator, transactions)


def test_a_rename_day_sale_above_a_purchase_is_not_blamed_on_the_order() -> None:
    """On a rename day a sale already counts every purchase that day makes.

    100 OLD held and 50 NEW bought that day give the holding 150 to sell, so
    a sale of 151 NEW is one short wherever the purchase is written, and
    moving the purchase above it would change nothing.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(
        InvalidTransactionError,
        match=r"^Tried to sell 151 NEW on 2024-05-10, but the holding is 150\."
        r" Check that the history includes the purchase",
    ) as excinfo:
        get_report(calculator, _rename_day_rows("NEW", ("rename", "sell", "buy"), 151))

    assert excinfo.value.shortfall == Shortfall(
        available=Decimal(150), wanted=Decimal(151)
    )


def test_a_holding_renamed_to_two_names_on_a_trading_day_is_refused() -> None:
    """The holding goes to one name or the other, and the day says neither."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _rename_transaction(RENAME_DAY, "OLD", "AAA"),
        _rename_transaction(RENAME_DAY, "OLD", "BBB"),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "OLD", 50, 1000),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"OLD is renamed to both AAA and BBB on {RENAME_DAY}."
    )


@pytest.mark.parametrize("backwards", [False, True], ids=["in order", "backwards"])
@pytest.mark.parametrize("third_row", ["fee", "excess reported income"])
def test_a_rename_chain_is_refused_whatever_else_the_day_holds(
    third_row: str, *, backwards: bool
) -> None:
    """Fees and ERI trigger different fallback paths.

    Neither may bypass rename-chain validation, in either row order.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"OLD"}
    renames = [
        _rename_transaction(RENAME_DAY, "OLD", "MID"),
        _rename_transaction(RENAME_DAY, "MID", "NEW"),
    ]
    extra: BrokerTransaction = (
        _gbp_fee(RENAME_DAY, "OLD", 5)
        if third_row == "fee"
        else ERITransaction(
            date=RENAME_DAY,
            isin=ERI_ISIN,
            price=Decimal(1),
            currency=CurrencyCode("GBP"),
        )
    )
    transactions = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        extra,
        *(reversed(renames) if backwards else renames),
        _gbp_trade(dt.date(2024, 5, 20), ActionType.SELL, "NEW", 100, 1500),
    ]

    with pytest.raises(CalculationError) as excinfo:
        get_report(calculator, transactions)

    assert str(excinfo.value).startswith(
        f"Cannot apply the renames of OLD on {RENAME_DAY}: it is renamed to "
        "MID, and MID is renamed to NEW, the same day."
    )


def test_a_rename_day_carrying_excess_reported_income_is_read_row_by_row() -> None:
    """An ERI day preserves the existing refusal of a sale before its ticker exists.

    ERI names an ISIN, so ticker-based filtering cannot exclude affected holdings.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.isin_converter.data[ERI_ISIN] = {"OLD"}
    transactions: list[BrokerTransaction] = [
        _gbp_trade(dt.date(2024, 5, 1), ActionType.BUY, "OLD", 100, 1000),
        _gbp_trade(RENAME_DAY, ActionType.SELL, "NEW", 50, 1000),
        ERITransaction(
            date=RENAME_DAY,
            isin=ERI_ISIN,
            price=Decimal(1),
            currency=CurrencyCode("GBP"),
        ),
        _rename_transaction(RENAME_DAY, "OLD", "NEW"),
    ]

    with pytest.raises(InvalidTransactionError, match=r"but no NEW is held"):
        get_report(calculator, transactions)


def test_same_day_vest_ordered_before_sale() -> None:
    """A sale listed before the same-day vest is reordered so it can be processed.

    Equity-award exports (e.g. Schwab or Morgan Stanley) can list the sale of
    vested shares before the vest itself. A disposal is validated against the
    current holding as soon as it is read, so the raw order fails; the registry
    sort places the balance-neutral vest first so the sale is processed.
    """
    day = dt.date(2024, 6, 3)
    vest = transaction(
        day,
        ActionType.STOCK_ACTIVITY,
        "SYM",
        quantity=10,
        price=10,
        currency=CurrencyCode("GBP"),
    )
    sale = transaction(
        day,
        ActionType.SELL,
        "SYM",
        quantity=5,
        price=20,
        amount=100,
        currency=CurrencyCode("GBP"),
    )

    # Raw order (sale before vest) fails the ownership check.
    with pytest.raises(InvalidTransactionError):
        get_report(create_calculator(tax_year=2024, balance_check=False), [sale, vest])

    # The registry sort orders the vest first, so the sale succeeds.
    report = get_report(
        create_calculator(tax_year=2024, balance_check=False),
        sorted([sale, vest], key=_transaction_sort_key),
    )
    assert report.total_gain() == Decimal(50)  # 5 * (20 - 10)


def test_same_day_sale_funding_purchase_survives_sort() -> None:
    """Ordering vests first must not disturb the 'sales before purchases' order.

    Only vests are moved, so a same-day sale that funds a purchase is still
    processed before the purchase and the running balance stays non-negative
    under the balance check.
    """
    day0 = dt.date(2024, 6, 1)
    day1 = dt.date(2024, 6, 2)
    transactions = [
        transaction(day0, ActionType.TRANSFER, amount=50, currency=CurrencyCode("GBP")),
        transaction(
            day0,
            ActionType.BUY,
            "SYM",
            quantity=5,
            price=10,
            amount=-50,
            currency=CurrencyCode("GBP"),
        ),
        transaction(
            day1,
            ActionType.SELL,
            "SYM",
            quantity=5,
            price=20,
            amount=100,
            currency=CurrencyCode("GBP"),
        ),
        transaction(
            day1,
            ActionType.BUY,
            "OTH",
            quantity=10,
            price=10,
            amount=-100,
            currency=CurrencyCode("GBP"),
        ),
    ]

    report = get_report(
        create_calculator(tax_year=2024),
        sorted(transactions, key=_transaction_sort_key),
    )
    assert report.total_gain() == Decimal(50)  # 5 * (20 - 10)


@pytest.mark.parametrize(
    "action",
    [ActionType.STOCK_ACTIVITY, ActionType.TRANSFER_FROM_SPOUSE],
    ids=["vest", "transfer from a spouse"],
)
def test_shares_that_arrive_without_a_payment_are_valued_to_the_penny(
    action: ActionType,
) -> None:
    """A sterling arrival's value, quantity times price, is rounded to the penny.

    Three shares at £10.018 come to £30.054, which is £30.05. Two such arrivals
    put £60.10 in the pool, so selling all six for £100 gains £39.90. Valued
    to a tenth of a penny the gain would be £39.89, to ten pence £39.80 and to
    the pound £40.00; with the price rounded before it is multiplied, £39.88.
    """
    transactions = [
        transaction(day, action, "SYM", 3, price=10.018, currency=GBP)
        for day in (dt.date(2024, 6, 3), dt.date(2024, 6, 4))
    ]
    transactions.append(_gbp_trade(dt.date(2024, 9, 2), ActionType.SELL, "SYM", 6, 100))
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal("39.90")


def test_disposal_debug_log_keeps_fractional_quantity(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fractional share quantities must not be truncated in debug logs.

    Quantities were formatted with ``%d``, which truncates a ``Decimal`` to an
    integer (e.g. 2.5 -> 2). They must use ``%s`` so partial shares are logged
    in full.
    """
    buy_day = dt.date(2024, 6, 1)
    sell_day = dt.date(2024, 6, 10)
    transactions = [
        transaction(
            buy_day,
            ActionType.BUY,
            "SYM",
            quantity=5,
            price=10,
            amount=-50,
            currency=CurrencyCode("GBP"),
        ),
        transaction(
            sell_day,
            ActionType.SELL,
            "SYM",
            quantity=2.5,
            price=20,
            amount=50,
            currency=CurrencyCode("GBP"),
        ),
    ]

    with caplog.at_level(logging.DEBUG, logger="cgt_calc.core.matching"):
        get_report(create_calculator(tax_year=2024, balance_check=False), transactions)

    disposal_logs = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("DISPOSAL on")
    ]
    assert disposal_logs
    assert all("quantity 2.5" in message for message in disposal_logs)


def test_run_with_example_files(request: pytest.FixtureRequest) -> None:
    """Runs the script and verifies it doesn't fail."""
    cmd = build_cmd(
        "--year",
        "2020",
        "--schwab-file",
        "tests/schwab/data/schwab_transactions.csv",
        "--trading212-dir",
        "tests/trading212/data/2020/",
        "--mssb-dir",
        "tests/morgan_stanley/data/",
        # The example's Schwab rows hold a London fund under its London
        # ticker, VUAG. Schwab symbols are US ones, so the fund is matched
        # the way a real Schwab holding of it is: by a row of the user's own.
        "--isin-translation-file",
        "tests/general/data/example_isin_translation.csv",
        "--output",
        report_path(request),
    )
    result = run_cli(cmd)

    # The progress narrative is a contract: it must reach stderr, in order.
    pdf = Path(report_path(request)).with_suffix(".pdf")
    stderr_lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert stderr_lines == [
        "Parsing tests/schwab/data/schwab_transactions.csv...",
        "Loaded 13 transactions from Charles Schwab",
        "Parsing tests/morgan_stanley/data/Releases Report.csv...",
        "Parsing tests/morgan_stanley/data/Withdrawals Report.csv...",
        "Loaded 6 transactions from Morgan Stanley",
        "Parsing tests/trading212/data/2020/from_2020-09-11_to_2021-04-02.csv...",
        "Loaded 9 transactions from Trading 212",
        "Found 28 broker transactions",
        "First pass complete",
        "Bed & breakfast match: VUAG disposed 2020-06-03, re-acquired 2020-07-02",
        "Second pass complete",
        f"Writing PDF report to {pdf}...",
        "Done! Report generated successfully.",
    ]
    expected_file = (
        Path("tests") / "general" / "data" / "test_run_with_example_files_output.txt"
    )
    assert_stdout_matches(result, cmd, expected_file)

    # The PDF's text is pinned too.
    expected_report = (
        Path("tests") / "general" / "data" / "test_run_with_example_files_report.txt"
    )
    cmd_str = " ".join([param or "''" for param in cmd])
    assert pdf_text(pdf) == expected_report.read_text(encoding="utf-8"), (
        "Run with example files generated an unexpected PDF report, "
        "if the change is intended update the golden with:\n"
        f"{cmd_str} && uv run python -c 'from pathlib import Path; "
        "from tests.utils import pdf_text; "
        f'Path("{expected_report}").write_text(pdf_text(Path("{pdf}")), '
        'encoding="utf-8")\''
    )


# The advice on reporting a failure, written out as it was agreed, with a
# made-up version where the running one goes.
REPORTING_ADVICE = (
    "This may need a cgt-calc update. Upgrade and retry; for an import, use a fresh,\n"
    "unchanged export. If it still fails, open an issue with cgt-calc 9.8.7, the\n"
    "complete error, and the smallest redacted example that still fails:\n"
    "https://github.com/cgt-calc/capital-gains-calculator/issues/new\n"
    "Never upload unredacted data. What to send and what to redact:\n"
    "https://cgt-calc.uk/reporting-problems/\n"
)


def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    """Run the CLI in this process as version 9.8.7, reading and saving no cache."""
    monkeypatch.setattr("cgt_calc.cli.get_version", lambda: "9.8.7")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cgt-calc",
            *args,
            "--exchange-rates-file=",
            "--isin-translation-file=",
            "--spin-offs-file=",
        ],
    )
    # main() enables the FloatOperation trap on the active decimal context;
    # keep that from leaking into other tests in the same worker.
    with localcontext():
        return main()


def test_an_unexpected_error_prints_its_traceback_then_how_to_report_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failure cgt-calc did not expect ends with the advice on reporting it.

    The advice follows the last line of the traceback and the blank line that
    closes every error. The traceback itself still opens the output, after
    the line saying the error was unexpected.
    """

    def explode(args: argparse.Namespace) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("cgt_calc.cli.calculate_cgt", explode)

    assert _run_main(monkeypatch, "--year", "2021") == 1

    err = capsys.readouterr().err
    assert err.startswith(
        "CRITICAL: Unexpected error!\n"
        "\n"
        "ERROR: Details:\n"
        "Traceback (most recent call last):\n"
    )
    assert err.endswith(f"RuntimeError: boom\n\n{REPORTING_ADVICE}")


@pytest.mark.parametrize(
    ("export", "message"),
    [
        pytest.param(
            "Action,Time,ISIN,Ticker,Name,Currency (Price / share)\n"
            "ADR Fee,2024-12-02 12:00:00,,,,\n",
            "row 2: Unknown action: ADR Fee",
            id="unknown action",
        ),
        pytest.param(
            "Action,Time,Bogus\n", "row 1: Unknown column(s) Bogus", id="header"
        ),
    ],
)
def test_a_broker_export_cgt_calc_does_not_know_ends_with_how_to_report_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    export: str,
    message: str,
) -> None:
    """A broker may add an action or change its columns after a release.

    The error keeps its file and row, and the advice on reporting it follows
    once, after the blank line that closes every error. Trading 212 needs only
    the columns every row is read from, which keeps the export small.
    """
    (tmp_path / "export.csv").write_text(export, encoding="utf-8")

    status = _run_main(
        monkeypatch, "--year", "2024", "--trading212-dir", str(tmp_path), "--no-report"
    )

    assert status == 1
    err = capsys.readouterr().err
    assert err.endswith(
        f"\nERROR: While parsing {tmp_path / 'export.csv'}, {message}\n"
        f"\n{REPORTING_ADVICE}"
    )
    assert err.count(REPORTING_ADVICE) == 1


@pytest.mark.parametrize(
    ("field", "message"),
    [
        pytest.param(
            "day_open_quantity",
            "the holding opens at 10 units here and at 11 where the "
            "reorganisation was worked out.",
            id="opening",
        ),
        pytest.param(
            "expected_day_close",
            "the day closes at 20 units where the reorganisation and the day's "
            "activity come to 21.",
            id="closing",
        ),
    ],
)
def test_two_passes_that_disagree_on_a_reorganisation_end_with_how_to_report_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    field: str,
    message: str,
) -> None:
    """The second pass checks each reorganisation against the first pass's plan.

    The history buys 10 FOO, then a STOCK_SPLIT row adds 10, so the split day
    opens at 10 units and closes at 20. Only a fault in cgt-calc makes the
    passes disagree, so no input reaches these checks; the plan is given one
    unit too many here instead, making it 11 or 21.
    """

    @dataclasses.dataclass(frozen=True)
    class OneUnitOut(SplitTransformation):
        """The first pass's plan, with `field` one unit too high."""

        def __post_init__(self) -> None:
            object.__setattr__(self, field, getattr(self, field) + 1)

    monkeypatch.setattr(stock_split_planning, "SplitTransformation", OneUnitOut)
    raw_file = tmp_path / "raw.csv"
    raw_file.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2023-04-28,TRANSFER,,1,100.00,0.00,GBP\n"
        "2023-05-01,BUY,FOO,10,10.00,0.00,GBP\n"
        "2023-06-01,STOCK_SPLIT,FOO,10,0.00,0.00,GBP\n",
        encoding="utf-8",
    )

    status = _run_main(
        monkeypatch, "--year", "2023", "--raw-file", str(raw_file), "--no-report"
    )

    assert status == 1
    err = capsys.readouterr().err
    assert err.endswith(
        "\nERROR: Cannot apply the reorganisation of FOO on 2023-06-01: "
        f"{message} The two passes over the history disagree.\n"
        f"\n{REPORTING_ADVICE}"
    )
    assert err.count(REPORTING_ADVICE) == 1


def test_a_report_typst_cannot_compile_ends_with_how_to_report_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Typst failing on cgt-calc's own template is a fault in cgt-calc.

    Every value reaches the template as checked JSON data, never as markup, so
    no input is known to make Typst fail; the compiler is replaced by one that
    does. The failure is not one cgt-calc expects, so its traceback is shown,
    followed by the advice.
    """

    class FailingCompiler:
        def __init__(self, **options: object) -> None:
            pass

        def compile(self, **options: object) -> bytes:
            raise typst.TypstError("made-up failure", "made-up diagnostic")

    monkeypatch.setattr(typst, "Compiler", FailingCompiler)
    raw_file = tmp_path / "raw.csv"
    raw_file.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2023-04-28,TRANSFER,,1,100.00,0.00,GBP\n",
        encoding="utf-8",
    )

    status = _run_main(
        monkeypatch,
        "--year",
        "2023",
        "--raw-file",
        str(raw_file),
        "--output",
        str(tmp_path / "report.pdf"),
    )

    assert status == 1
    err = capsys.readouterr().err
    # Python prints an exception made with two arguments as their tuple.
    assert err.endswith(
        "typst.TypstError: ('made-up failure', 'made-up diagnostic')\n"
        f"\n{REPORTING_ADVICE}"
    )


def test_a_known_error_prints_its_message_and_no_reporting_advice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An error with a message of its own is all that is printed.

    An error stands apart from the progress lines with a blank line before it
    and one after, and nothing follows it.
    """

    def refuse(args: argparse.Namespace) -> None:
        raise CalculationError("made-up refusal")

    monkeypatch.setattr("cgt_calc.cli.calculate_cgt", refuse)

    assert _run_main(monkeypatch, "--year", "2021") == 1

    assert capsys.readouterr().err == "\nERROR: made-up refusal\n\n"


def test_negative_balance_error_trims_long_history() -> None:
    """A long transaction dump is trimmed to the most recent entries."""
    start = dt.date(2024, 5, 1)
    transactions = [transfer_transaction(start, 13.0)] + [
        transfer_transaction(start + dt.timedelta(days=day), -1.0)
        for day in range(1, 15)
    ]
    calculator = create_calculator(tax_year=2024)

    with pytest.raises(CalculationError) as excinfo:
        calculator.prepare_history(transactions)

    message = str(excinfo.value)
    assert "... 5 earlier transaction(s) omitted ..." in message
    assert message.count("Balance after transaction=") == BALANCE_CHECK_CONTEXT_ROWS


def test_negative_balance_error_shows_short_history_in_full() -> None:
    """A dump that fits within the limit is shown without omissions."""
    transactions = [transfer_transaction(dt.date(2024, 5, 1), -1.0)]
    calculator = create_calculator(tax_year=2024)

    with pytest.raises(CalculationError) as excinfo:
        calculator.prepare_history(transactions)

    message = str(excinfo.value)
    assert "Reached a negative balance of -1.000000 USD" in message
    assert "omitted" not in message
    assert message.count("Balance after transaction=") == 1
    assert message.endswith(
        "A negative balance usually means deposits or other transactions are "
        "missing from your input files, so check that they cover each account's "
        "whole history. Use --no-balance-check only if the guide for your broker "
        "says to, or after you understand why the history cannot reconcile. "
        "See https://cgt-calc.uk/usage/#check-the-result"
    )


RAW_HEADER = "date,action,symbol,quantity,price,fees,currency\n"


def _run_raw_history(
    tmp_path: Path, rows: str, *options: str
) -> subprocess.CompletedProcess[str]:
    """Run the command line over a RAW history, whatever it returns."""
    history = tmp_path / "history.csv"
    history.write_text(RAW_HEADER + rows, encoding="utf-8")
    return subprocess.run(
        build_cmd("--raw-file", str(history), "--no-report", *options),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


def test_the_balance_check_is_on_unless_it_is_turned_off(tmp_path: Path) -> None:
    """A purchase no deposit paid for stops the run until the check is switched off.

    The check is how a user learns that an export is missing rows, so it has to
    run without being asked for. The second run shows the history is refused
    for its balance and nothing else.
    """
    rows = "2023-05-02,BUY,FOO,20,10,0,GBP\n"

    refused = _run_raw_history(tmp_path, rows, "--year", "2023")
    accepted = _run_raw_history(tmp_path, rows, "--year", "2023", "--no-balance-check")

    assert refused.returncode == 1
    # 20 shares at £10 with nothing paid in.
    assert "Reached a negative balance of -200 GBP" in refused.stderr
    assert accepted.returncode == 0


def test_a_custom_period_reaches_the_report_through_the_command_line(
    tmp_path: Path,
) -> None:
    """--from and --to decide what the summary counts.

    All three sales fall in 2023/24: one before the period, one inside it and
    one after. So one disposal is counted: 10 shares for £120, from 30 pooled
    for £300.
    """
    rows = (
        "2023-05-02,BUY,FOO,30,10,0,GBP\n"
        "2023-06-01,SELL,FOO,10,15,0,GBP\n"
        "2024-02-01,SELL,FOO,10,12,0,GBP\n"
        "2024-04-02,SELL,FOO,10,14,0,GBP\n"
    )

    result = _run_raw_history(
        tmp_path,
        rows,
        "--from",
        "2024-01-10",
        "--to",
        "2024-03-31",
        "--no-balance-check",
    )

    assert result.returncode == 0, result.stderr
    heading = "Tax summary for period 2024-01-10 to 2024-03-31"
    assert heading in result.stdout, result.stdout
    _, summary = result.stdout.split(heading)
    lines = [" ".join(line.split()) for line in summary.splitlines()]
    assert "Disposals: 1" in lines
    assert "Disposal proceeds: £120.00" in lines
    assert "Allowable costs: £100.00" in lines


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX pseudo-terminal")
@pytest.mark.skipif(
    signal.getsignal(signal.SIGINT) == signal.SIG_IGN,
    reason="SIGINT is ignored here, as in a background job, so the run would be too",
)
@pytest.mark.parametrize("verbose", [False, True], ids=["plain", "verbose"])
def test_ctrl_c_at_the_spin_off_prompt_stops_the_run_with_one_line(
    tmp_path: Path, verbose: bool
) -> None:
    """Ctrl-C ends the run with one line instead of a traceback.

    The spin-off source prompt is where a run waits for the user, and with
    nothing held no answer is accepted, so Ctrl-C is a likely way out. stdin
    is a pseudo-terminal, so the run asks, and SIGINT is sent once the prompt
    is on stdout, as a terminal sends it on Ctrl-C. The process must still die
    by SIGINT, which a shell shows as 130 and which stops a calling script.
    --verbose keeps the traceback, once, after the same line.
    """
    history = tmp_path / "history.csv"
    history.write_text(
        RAW_HEADER + "2020-11-16,SPIN_OFF,NEW,10,0,0,GBP\n", encoding="utf-8"
    )
    cmd = build_cmd(
        "--raw-file",
        str(history),
        "--year",
        "2020",
        "--no-report",
        "--spin-offs-file=",
        *(["--verbose"] if verbose else []),
    )
    prompt = (
        b"For a spin-off, please enter the original ticker from which the new "
        b"stock (symbol: NEW) was spun off on 2020-11-16: "
    )

    primary, secondary = os.openpty()
    try:
        with (
            subprocess.Popen(
                cmd, stdin=secondary, stdout=subprocess.PIPE, stderr=subprocess.PIPE
            ) as run,
            # Not select.select, which refuses descriptors numbered 1024 or more.
            selectors.DefaultSelector() as selector,
        ):
            assert run.stdout is not None
            selector.register(run.stdout, selectors.EVENT_READ)
            try:
                # Nothing else goes to stdout first. A run that never asks is
                # waited for a minute, then fails the checks below.
                shown = b""
                while len(shown) < len(prompt) and selector.select(60):
                    if not (chunk := os.read(run.stdout.fileno(), len(prompt))):
                        break
                    shown += chunk
                # Wait as a person would, so the signal finds the read waiting.
                # One that lands after the prompt is written but before the
                # read begins is only noted, and the read then waits; on a busy
                # machine that can still happen, and a second one ends it.
                time.sleep(0.2)
                run.send_signal(signal.SIGINT)
                try:
                    out, err = run.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    run.send_signal(signal.SIGINT)
                    out, err = run.communicate(timeout=60)
            finally:
                run.kill()  # Does nothing once the run has ended.
    finally:
        os.close(primary)
        os.close(secondary)

    assert shown + out == prompt, err
    assert run.returncode == -signal.SIGINT, err
    assert err.count(b"Stopped by Ctrl-C") == 1, err
    # An error stands apart, with a blank line before and after it.
    line = b"\nERROR: Stopped by Ctrl-C before the run finished.\n"
    if verbose:
        # Logged with the line; Python does not print it a second time.
        assert line + b"Traceback (most recent call last):\n" in err
        assert err.endswith(b"\nKeyboardInterrupt\n\n")
        assert err.count(b"Traceback") == 1
    else:
        assert err.endswith(line + b"\n")
        assert b"Traceback" not in err


def test_negative_balance_error_shows_only_relevant_transactions() -> None:
    """Other currencies and cash-neutral transactions are left out of the dump."""
    day = dt.date(2024, 5, 1)
    transactions = [
        transfer_transaction(day, 100.0),
        buy_transaction(
            day + dt.timedelta(days=1),
            "FOO",
            quantity=1,
            price=10.0,
            fees=0.0,
            amount=-10.0,
        ),
        split_transaction(day + dt.timedelta(days=2), "FOO", quantity=1),
        transaction(
            day + dt.timedelta(days=3),
            ActionType.TRANSFER,
            amount=5.0,
            currency=CurrencyCode("EUR"),
        ),
        transfer_transaction(day + dt.timedelta(days=4), -91.0),
    ]
    calculator = create_calculator(tax_year=2024)

    with pytest.raises(CalculationError) as excinfo:
        calculator.prepare_history(transactions)

    message = str(excinfo.value)
    assert message.count("Balance after transaction=") == 3
    assert "amount 5 EUR" not in message
    assert "Split of FOO" not in message
    # Each listed row is a headline, its own indented second line, and the
    # running balance, all at the depth of one entry.
    assert message.count("\n  Balance after transaction=") == 3
    assert message.count("\n    ") == 3


@pytest.mark.parametrize("deposit_first", [True, False])
def test_balance_check_accepts_same_day_funding_in_either_order(
    deposit_first: bool,
) -> None:
    """A purchase funded on the day it is made passes whichever row is first."""
    day = dt.date(2024, 5, 1)
    rows = [
        transfer_transaction(day, 5000.0),
        buy_transaction(day, "FOO", quantity=100, price=50.0, fees=0.0, amount=-5000.0),
    ]
    calculator = create_calculator(tax_year=2024)

    calculator.prepare_history(rows if deposit_first else rows[::-1])


def test_balance_check_reports_an_overdraft_left_at_the_end_of_the_day() -> None:
    """A day that ends short is still reported, and the message names the day."""
    day = dt.date(2024, 5, 1)
    transactions = [
        transfer_transaction(day, 4000.0),
        buy_transaction(day, "FOO", quantity=100, price=50.0, fees=0.0, amount=-5000.0),
    ]
    calculator = create_calculator(tax_year=2024)

    with pytest.raises(CalculationError) as excinfo:
        calculator.prepare_history(transactions)

    message = str(excinfo.value)
    assert "Reached a negative balance of -1000.000000 USD" in message
    assert "at the end of 2024-05-01 after processing" in message


@pytest.mark.parametrize(
    ("date", "broker", "currency"),
    [
        (dt.date(2024, 5, 2), "Testing", CurrencyCode("USD")),
        (dt.date(2024, 5, 1), "Another broker", CurrencyCode("USD")),
        (dt.date(2024, 5, 1), "Testing", CurrencyCode("EUR")),
    ],
    ids=["later date", "other broker", "other currency"],
)
def test_balance_check_is_not_funded_by_a_later_day_or_another_pool(
    date: dt.date, broker: str, currency: CurrencyCode
) -> None:
    """Funding must be in the same broker and currency by the purchase date.

    A deposit dated on or before the purchase funds it, wherever it sits
    in the export. A deposit dated after the purchase does not, and
    neither does money at another broker or in another currency.
    """
    purchase = buy_transaction(
        dt.date(2024, 5, 1),
        "FOO",
        quantity=100,
        price=50.0,
        fees=0.0,
        amount=-5000.0,
    )
    deposit = transaction(
        date, ActionType.TRANSFER, amount=5000.0, currency=currency, broker=broker
    )
    calculator = create_calculator(tax_year=2024)

    with pytest.raises(CalculationError, match=r"negative balance of -5000"):
        calculator.prepare_history(
            sorted([deposit, purchase], key=lambda row: row.date)
        )


def test_balance_check_is_not_silenced_by_a_trailing_eri_row() -> None:
    """Excess reported income skips the check, so it cannot stand in for day close."""
    day = dt.date(2024, 5, 1)
    isin = Isin("USFOO0000006")
    transactions = [
        transfer_transaction(day, 100.0),
        buy_transaction(
            day, "FOO", quantity=1, price=101.0, fees=0.0, amount=-101.0, isin=isin
        ),
        eri_transaction(day, isin, 2.1),
    ]
    calculator = create_calculator(tax_year=2024)

    with pytest.raises(CalculationError, match=r"negative balance of -1"):
        calculator.prepare_history(transactions)


def test_custom_period_narrows_reporting_window() -> None:
    """Only dates inside the custom period count towards the report."""
    currency_converter = CurrencyConverter(None, {})
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
        period_start=dt.date(2024, 5, 1),
        period_end=dt.date(2024, 10, 29),
    )

    assert not calculator.date_in_tax_year(dt.date(2024, 4, 30))
    assert calculator.date_in_tax_year(dt.date(2024, 5, 1))
    assert calculator.date_in_tax_year(dt.date(2024, 10, 29))
    assert not calculator.date_in_tax_year(dt.date(2024, 10, 30))
    assert calculator.tax_year_end_date == dt.date(2024, 10, 29)


def test_report_labels_custom_period() -> None:
    """Report headings and title show the custom period when set."""
    report = CapitalGainsReport(
        2024,
        [],
        0,
        Decimal(0),
        Decimal(0),
        {},
        Decimal(0),
        None,
        None,
        {},
        {},
        Decimal(0),
        Decimal(0),
        Decimal(0),
        show_unrealized_gains=False,
        period_start=dt.date(2024, 4, 6),
        period_end=dt.date(2024, 10, 29),
    )

    assert report.title_period == "2024-04-06 to 2024-10-29"
    assert "period 2024-04-06 to 2024-10-29" in render_text(report)


def test_report_labels_full_tax_year() -> None:
    """Report headings keep the tax year wording without a custom period."""
    report = CapitalGainsReport(
        2024,
        [],
        0,
        Decimal(0),
        Decimal(0),
        {},
        Decimal(0),
        None,
        None,
        {},
        {},
        Decimal(0),
        Decimal(0),
        Decimal(0),
        show_unrealized_gains=False,
    )

    assert report.title_period == "2024-25"
    assert "Tax summary for 2024/2025" in render_text(report)


def test_taxable_gain_requires_an_allowance() -> None:
    """Taxable gain cannot be derived when the tax-year allowance is unknown."""
    report = CapitalGainsReport(
        2024,
        [],
        0,
        Decimal(0),
        Decimal(0),
        {},
        Decimal(0),
        None,
        None,
        {},
        {},
        Decimal(0),
        Decimal(0),
        Decimal(0),
        show_unrealized_gains=False,
    )

    with pytest.raises(CalculationError, match=r"allowance.*unavailable"):
        report.taxable_gain()


def test_summary_says_what_a_missing_allowance_leaves_out() -> None:
    """A year with no annual exempt amount gets no Taxable gain row, and a note."""
    report = CapitalGainsReport(
        2027,
        [],
        0,
        Decimal(0),
        Decimal(0),
        {},
        Decimal(0),
        None,
        None,
        {},
        {},
        Decimal(0),
        Decimal(0),
        Decimal(0),
        show_unrealized_gains=False,
    )

    lines = render_text(report).splitlines()

    assert not any(line.strip().startswith("Taxable gain:") for line in lines)
    assert (
        "WARNING: cgt-calc does not know the annual exempt amount for 2027/2028, so "
        "Taxable gain and any tax estimate are left out. Update cgt-calc, or take "
        "the amount from GOV.UK and work out the taxable gain yourself."
    ) in lines


def test_foreign_fees_folded_into_gbp_transaction() -> None:
    """Convert foreign fees to the transaction currency and re-derive price."""
    date = dt.date(2024, 5, 1)
    currency_converter = CurrencyConverter(
        None, {date: {CurrencyCode("USD"): Decimal("1.25")}}
    )
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )
    buy = BrokerTransaction(
        date=date,
        action=ActionType.BUY,
        symbol="FOO",
        description="Foo Inc",
        quantity=Decimal(10),
        price=Decimal(10),
        fees=Decimal(0),
        amount=Decimal(-100),
        currency=CurrencyCode("GBP"),
        broker="Trading212",
        foreign_fees={CurrencyCode("USD"): Decimal("1.25")},
    )

    calculator.prepare_history([buy])

    assert buy.foreign_fees == {}
    assert buy.fees == Decimal(1)
    assert buy.price == Decimal("9.9")


def test_foreign_fees_folded_into_non_gbp_transaction() -> None:
    """Convert GBP fees into a non-GBP transaction currency."""
    date = dt.date(2024, 5, 1)
    currency_converter = CurrencyConverter(
        None, {date: {CurrencyCode("USD"): Decimal("1.25")}}
    )
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )
    buy = BrokerTransaction(
        date=date,
        action=ActionType.BUY,
        symbol="FOO",
        description="Foo Inc",
        quantity=Decimal(10),
        price=Decimal("12.5"),
        fees=Decimal(0),
        amount=Decimal(-125),
        currency=CurrencyCode("USD"),
        broker="Trading212",
        foreign_fees={CurrencyCode("GBP"): Decimal(1)},
    )

    calculator.prepare_history([buy])

    assert buy.foreign_fees == {}
    assert buy.fees == Decimal("1.25")
    assert buy.price == Decimal("12.375")


def test_multiple_foreign_fee_currencies_on_sell() -> None:
    """Convert each foreign fee currency and re-derive the sell price."""
    date = dt.date(2024, 5, 1)
    currency_converter = CurrencyConverter(
        None,
        {
            date: {
                CurrencyCode("USD"): Decimal("1.25"),
                CurrencyCode("EUR"): Decimal("1.10"),
            }
        },
    )
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )
    buy = BrokerTransaction(
        date=date,
        action=ActionType.BUY,
        symbol="FOO",
        description="Foo Inc",
        quantity=Decimal(10),
        price=Decimal(9),
        fees=Decimal(0),
        amount=Decimal(-90),
        currency=CurrencyCode("GBP"),
        broker="Trading212",
    )
    sell = BrokerTransaction(
        date=date,
        action=ActionType.SELL,
        symbol="FOO",
        description="Foo Inc",
        quantity=Decimal(10),
        price=Decimal("9.93"),
        fees=Decimal(0),
        amount=Decimal("99.30"),
        currency=CurrencyCode("GBP"),
        broker="Trading212",
        foreign_fees={
            CurrencyCode("USD"): Decimal("0.25"),
            CurrencyCode("EUR"): Decimal("0.55"),
        },
    )

    calculator.prepare_history([buy, sell])

    assert sell.foreign_fees == {}
    assert sell.fees == Decimal("0.70")
    assert sell.price == Decimal(10)


def report_values(obj: object) -> object:
    """Rebuild a report out of things that compare by value.

    Two reports built by separate runs cannot be compared with ==:
    `PortfolioEntry` and `CalculationEntry` define no `__eq__`, so the
    generated comparison falls back to identity on the portfolio and both
    calculation logs. Rendering to text is not the comparison either -- it
    leaves out most calculation log entries, drops empty positions and
    rounds. This walks the whole structure into dicts and lists, so every
    field of every entry is compared, including the ones only the PDF reads.
    """
    if isinstance(obj, Enum):
        return obj
    if isinstance(obj, dict):
        return {key: report_values(value) for key, value in obj.items()}
    if isinstance(obj, list | tuple):
        return [report_values(item) for item in obj]
    attributes = getattr(obj, "__dict__", None)
    if attributes is None:
        return obj
    return {name: report_values(value) for name, value in attributes.items()}


def test_calculate_capital_gain_is_repeatable() -> None:
    """A second run rebuilds the same report from the same prepared history."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    calculator.prepare_history(
        [
            transaction(
                dt.date(2024, 6, 1), ActionType.BUY, "FOO", 10, 10, 0, -100, GBP
            ),
            transaction(
                dt.date(2024, 6, 10), ActionType.SELL, "FOO", 10, 12, 0, 120, GBP
            ),
            # Within 30 days of the sale, so the walk records a bed and
            # breakfast claim as it matches it.
            transaction(
                dt.date(2024, 6, 20), ActionType.BUY, "FOO", 10, 11, 0, -110, GBP
            ),
            transaction(
                dt.date(2024, 7, 1),
                ActionType.DIVIDEND,
                "FOO",
                None,
                None,
                0,
                5,
                GBP,
            ),
            transaction(
                dt.date(2024, 7, 2),
                ActionType.INTEREST,
                None,
                None,
                None,
                0,
                3,
                GBP,
            ),
        ]
    )
    prepared = copy.deepcopy(calculator.state.history)

    first = calculator.calculate_capital_gain()
    second = calculator.calculate_capital_gain()

    assert report_values(second) == report_values(first)
    assert calculator.state.history == prepared


def test_prepare_history_runs_once() -> None:
    """A second ingestion would accumulate into the history already recorded."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        transaction(dt.date(2024, 6, 1), ActionType.BUY, "FOO", 1, 10, 0, -10, GBP)
    ]
    calculator.prepare_history(transactions)

    with pytest.raises(RuntimeError, match="runs once per calculator"):
        calculator.prepare_history(transactions)


def test_calculate_capital_gain_requires_ingestion() -> None:
    """Calculating before ingesting used to return an empty report."""
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(RuntimeError, match="must complete before"):
        calculator.calculate_capital_gain()


def test_failed_ingestion_can_be_neither_retried_nor_calculated() -> None:
    """A history that stopped part way through is not a history to report on."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        buy_transaction(dt.date(2024, 5, 1), "FOO", 10, 10, 0, -100),
        transaction(dt.date(2024, 5, 2), ActionType.BUY, "BAR", 10, 10, 0, None),
    ]

    with pytest.raises(AmountMissingError):
        calculator.prepare_history(transactions)

    with pytest.raises(RuntimeError, match="runs once per calculator"):
        calculator.prepare_history(transactions)

    with pytest.raises(RuntimeError, match="must complete before"):
        calculator.calculate_capital_gain()


def test_calculate_matches_the_two_step_sequence() -> None:
    """calculate() is the two steps in the only order that works."""

    def transactions() -> list[BrokerTransaction]:
        return [
            buy_transaction(dt.date(2024, 5, 1), "FOO", 10, 10, 0, -100),
            sell_transaction(dt.date(2024, 6, 3), "FOO", 10, 12, 0, 120),
            buy_transaction(dt.date(2024, 6, 10), "FOO", 10, 11, 0, -110),
        ]

    combined = create_calculator(tax_year=2024, balance_check=False)
    two_step = create_calculator(tax_year=2024, balance_check=False)
    two_step.prepare_history(transactions())

    assert str(combined.calculate(transactions())) == str(
        two_step.calculate_capital_gain()
    )


BUY_DAY = dt.date(2024, 5, 1)
SELL_DAY = dt.date(2024, 5, 10)
REBUY_DAY = dt.date(2024, 5, 20)


def test_a_repurchase_of_shares_that_cost_nothing_computes() -> None:
    """Shares that cost nothing leave a repurchase holding nothing.

    A repurchase within 30 days of a disposal gives up what its own units
    cost and takes on the basis the disposal carried. Where the shares sold
    cost nothing, the two cancel and the pool keeps exactly nothing, which is
    a real cost rather than a broken invariant. The run used to stop here on a
    bare assertion with no message.
    """
    calculator = create_calculator(tax_year=2024)
    transactions = [
        _gbp_trade(BUY_DAY, ActionType.BUY, "FOO", 10, 0),
        _gbp_trade(SELL_DAY, ActionType.SELL, "FOO", 10, 100),
        _gbp_trade(REBUY_DAY, ActionType.BUY, "FOO", 10, 50),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[SELL_DAY]["sell$FOO"]
    assert entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert entry.bed_and_breakfast_date_index == REBUY_DAY
    assert entry.allowable_cost == Decimal(50)
    # GBP 100 of proceeds against the GBP 50 the repurchase cost.
    assert report.total_gain() == Decimal(50)
    assert calculator.portfolio["FOO"] == Position(Decimal(10), Decimal(0))


def test_a_part_of_a_cost_never_comes_to_more_than_the_whole() -> None:
    """A repurchase's cost is not always on the grid its share is rounded to.

    The share of a repurchase claimed under the 30-day rule is rounded to ten
    decimal places, and an amount converted out of another currency need not
    sit on that grid, so the part can round to more than all of it. Here
    2.9999999999 of the 3 shares repurchased for GBP 1.00000000009 are
    claimed, and the unrounded share rounds up past the whole. The run used to
    stop on a bare assertion once the pool went a hundred-billionth of a pound
    negative.
    """
    calculator = create_calculator(tax_year=2024)
    quantity = Decimal("2.9999999999")
    transactions = [
        _gbp_trade(BUY_DAY, ActionType.BUY, "FOO", quantity, 0),
        _gbp_trade(SELL_DAY, ActionType.SELL, "FOO", quantity, 3),
        _gbp_trade(REBUY_DAY, ActionType.BUY, "FOO", 3, Decimal("1.00000000009")),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[SELL_DAY]["sell$FOO"]
    assert entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert entry.allowable_cost == Decimal("1.00000000009")
    # GBP 3 of proceeds against the whole of what the repurchase cost.
    assert report.total_gain() == Decimal(2)
    assert calculator.portfolio["FOO"].amount == Decimal(0)


def test_proceeds_sitting_on_a_rounding_step_reconcile() -> None:
    """The recorded proceeds and the rebuilt ones are compared as one figure.

    A disposal's proceeds are checked against the sum rebuilt from its
    calculation entries. One side is the amount as recorded, the other adds
    the parts back up, so they can differ far below the calculator's
    precision. Rounding each on its own used to send a recorded amount sitting
    exactly on a rounding step to a different grid point from the rebuilt one,
    and the run stopped. A part that takes the whole disposal has to take the
    amount as it stands for the same reason: this one has more than ten
    decimal places, and a ten-place copy of it is half a unit away.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    quantity = Decimal("0.6245225058")
    transactions = [
        _gbp_trade(BUY_DAY, ActionType.BUY, "FOO", quantity, Decimal("6.245225058")),
        _gbp_trade(
            SELL_DAY, ActionType.SELL, "FOO", quantity, Decimal("9.40968379635")
        ),
    ]

    report = get_report(calculator, transactions)

    # GBP 9.40968379635 of proceeds against a GBP 6.245225058 cost.
    assert report.total_gain() == Decimal("3.16")


def test_claiming_the_whole_of_an_acquisition_costs_the_whole_of_it() -> None:
    """All of a repurchase costs all of it, down to the last figure.

    The share claimed under the 30-day rule is rounded to ten decimal places,
    and an amount converted out of another currency need not sit on that grid.
    Where the whole repurchase is claimed, going through the arithmetic rounds
    a figure that is already exact, and the relief the disposal is given comes
    out short of what the repurchase cost, so the whole is handed over as it
    stands. The pool is normalised as it is written and shows nothing of this;
    the allowable cost is where it survives.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    cost = Decimal("1.00000000001")
    transactions = [
        _gbp_trade(BUY_DAY, ActionType.BUY, "FOO", 3, 30),
        _gbp_trade(SELL_DAY, ActionType.SELL, "FOO", 3, 5),
        _gbp_trade(REBUY_DAY, ActionType.BUY, "FOO", 3, cost),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[SELL_DAY]["sell$FOO"]
    assert entry.rule_type is RuleType.BED_AND_BREAKFAST
    assert entry.allowable_cost == cost
    # GBP 5 of proceeds against the GBP 1.00000000001 the repurchase cost.
    assert report.total_gain() == Decimal(4)
    # The repurchase keeps the basis of the shares it replaces, and nothing of
    # its own cost is left behind.
    assert calculator.portfolio["FOO"] == Position(Decimal(3), Decimal(30))


@pytest.mark.parametrize(
    ("proceeds", "reported"),
    [(Decimal("1.005"), Decimal("0.01")), (Decimal("0.995"), Decimal("-0.01"))],
)
def test_a_gain_of_exactly_half_a_penny_is_reported_not_rejected(
    proceeds: Decimal, reported: Decimal
) -> None:
    """A gain landing exactly on the half-penny is rounded, not refused.

    What a disposal reports is its gain rounded to the penny, and the walk
    checks that figure against the entries it was built from. Half a penny
    rounds up to a whole one, so measuring how far the reported figure moved
    lands on the same step again and the run stopped. Asking instead whether
    the raw gain rounds to the figure already reported settles it.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    transactions = [
        _gbp_trade(BUY_DAY, ActionType.BUY, "ABC", 1, 1),
        _gbp_trade(SELL_DAY, ActionType.SELL, "ABC", 1, proceeds),
    ]

    report = get_report(calculator, transactions)

    (entry,) = report.calculation_log[SELL_DAY]["sell$ABC"]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.gain == proceeds - 1
    assert report.total_gain() == reported


@pytest.mark.parametrize(
    ("purchases", "price", "fees", "rules", "gain"),
    [
        pytest.param(
            [_gbp_trade(SELL_DAY, ActionType.BUY, "ABC", 4, Decimal("119.86"))],
            Decimal("12.66"),
            Decimal(1),
            [RuleType.SAME_DAY],
            Decimal("-52.92"),
            id="same day",
        ),
        pytest.param(
            [
                _gbp_trade(BUY_DAY, ActionType.BUY, "ABC", 3, 30),
                _gbp_trade(REBUY_DAY, ActionType.BUY, "ABC", 4, Decimal("119.86")),
            ],
            Decimal("12.66"),
            Decimal(1),
            [RuleType.BED_AND_BREAKFAST],
            Decimal("-52.92"),
            id="30-day rule",
        ),
        pytest.param(
            [_gbp_trade(BUY_DAY, ActionType.BUY, "ABC", 4, Decimal("119.86"))],
            Decimal("12.66"),
            Decimal(1),
            [RuleType.SECTION_104],
            Decimal("-52.92"),
            id="Section 104",
        ),
        pytest.param(
            [
                _gbp_trade(BUY_DAY, ActionType.BUY, "ABC", 2, Decimal("20.01")),
                _gbp_trade(SELL_DAY, ActionType.BUY, "ABC", 1, 10),
                _gbp_trade(REBUY_DAY, ActionType.BUY, "ABC", 1, 10),
            ],
            Decimal("20.73"),
            Decimal(2),
            [RuleType.SAME_DAY, RuleType.BED_AND_BREAKFAST, RuleType.SECTION_104],
            Decimal("30.19"),
            id="three parts",
        ),
    ],
)
def test_a_gain_of_exactly_half_a_penny_rounds_up(
    purchases: list[BrokerTransaction],
    price: Decimal,
    fees: Decimal,
    rules: list[RuleType],
    gain: Decimal,
) -> None:
    """Proceeds and fees that do not divide by the shares sold lose nothing.

    3 of 4 shares bought for £119.86 cost £89.895, and sold at £12.66 with a
    £1 fee they bring in £36.98, a loss of £52.915. £36.98 does not divide by
    three, and a price per share multiplied back by the three came to a hair
    more, which rounded the loss down to £52.91.

    The sale in three parts brings in £60.19 against costs of £10, £10 and half
    of £20.01, a gain of £30.185. A third of £60.19 taken three times is a
    hair short of it, so the part that finishes the sale takes what is left.
    """
    sale = BrokerTransaction(
        date=SELL_DAY,
        action=ActionType.SELL,
        symbol="ABC",
        description="sell ABC",
        quantity=Decimal(3),
        price=price,
        fees=fees,
        amount=3 * price - fees,
        currency=CurrencyCode("GBP"),
        broker="Test",
    )

    report = get_report(
        create_calculator(tax_year=2024, balance_check=False), [*purchases, sale]
    )

    entries = report.calculation_log[SELL_DAY]["sell$ABC"]
    assert [entry.rule_type for entry in entries] == rules
    assert report.total_gain() == gain
    # What the parts brought in is what the report states as the proceeds.
    assert sum(entry.amount + entry.fees for entry in entries) == 3 * price


@pytest.mark.parametrize(
    "transactions",
    [
        pytest.param(
            [
                _gbp_trade(dt.date(2020, 6, 1), ActionType.BUY, "AAA", 100, 1000),
                _gbp_trade(dt.date(2020, 7, 1), ActionType.SELL, "AAA", 100, -1200),
            ],
            id="sale",
        ),
        # Beside a purchase the negative cost was absorbed into the pool, and
        # the later sale reported a gain of 150 instead of 50.
        pytest.param(
            [
                _gbp_trade(dt.date(2020, 6, 1), ActionType.BUY, "AAA", 100, 1000),
                transaction(
                    dt.date(2020, 6, 1),
                    ActionType.TRANSFER_FROM_SPOUSE,
                    "AAA",
                    10,
                    price=-5,
                    currency=GBP,
                ),
                _gbp_trade(dt.date(2020, 7, 1), ActionType.SELL, "AAA", 110, 1100),
            ],
            id="spouse transfer beside a purchase",
        ),
    ],
)
def test_a_negative_share_price_is_refused(
    transactions: list[BrokerTransaction],
) -> None:
    """An acquisition or sale priced below zero is a sign mistake, not a figure."""
    calculator = create_calculator(tax_year=2020, balance_check=False)

    with pytest.raises(
        InvalidTransactionError,
        match=r"A share price cannot be negative\. Enter the price per share as a "
        r"positive number\.",
    ):
        get_report(calculator, transactions)


TAX_CREDIT_NOTE = (
    "Most dividends before 6 April 2016 carried a tax credit, so cgt-calc does not "
    "work out the taxable amount. Use your dividend vouchers and HMRC's guidance on "
    "tax credits."
)


@pytest.mark.parametrize(
    ("tax_year", "with_dividends", "taxable_shown", "note_shown"),
    [
        pytest.param(2015, True, False, True, id="last year with a tax credit"),
        pytest.param(2015, False, False, False, id="tax credit year, no dividends"),
        pytest.param(2016, True, True, False, id="first year with an allowance"),
        pytest.param(
            max(DIVIDEND_ALLOWANCES) + 1,
            True,
            False,
            False,
            id="new year before its allowance is added",
        ),
    ],
)
def test_taxable_dividends_are_stated_only_beside_a_known_allowance(
    tax_year: int, *, with_dividends: bool, taxable_shown: bool, note_shown: bool
) -> None:
    """A taxable dividend figure needs that year's allowance.

    Before 2016/17 there was none, and most dividends carried a tax credit, so
    the report says so instead, when it has dividends to say it about. A new
    year whose allowance is not recorded yet gets no figure either, even with
    treaty relief to deduct.
    """
    us_isin = Isin("US9220427424")
    day = dt.date(tax_year, 6, 1)
    calculator = create_calculator(tax_year=tax_year, balance_check=False)
    dividend = [
        transaction(
            day, ActionType.DIVIDEND, "BAR", None, None, 0, 100, GBP, isin=us_isin
        ),
        transaction(
            day, ActionType.DIVIDEND_TAX, "BAR", None, None, 0, -15, GBP, isin=us_isin
        ),
    ]
    sale = [
        _gbp_trade(day, ActionType.BUY, "FOO", 10, 100),
        _gbp_trade(day + dt.timedelta(days=1), ActionType.SELL, "FOO", 10, 120),
    ]
    transactions = dividend if with_dividends else sale

    text = render_text(get_report(calculator, transactions))

    assert ("Taxable proceeds" in text) is taxable_shown
    assert (TAX_CREDIT_NOTE in text) is note_shown


def _sold_at_a_gain_or_loss(
    sales: list[tuple[dt.date, int, int]],
) -> list[BrokerTransaction]:
    """Buy each holding at its cost on 6 April 2008, and sell it on its own day."""
    return [
        trade
        for index, (day, cost, proceeds) in enumerate(sales)
        for trade in (
            _gbp_trade(dt.date(2008, 4, 6), ActionType.BUY, f"S{index}", 10, cost),
            _gbp_trade(day, ActionType.SELL, f"S{index}", 10, proceeds),
        )
    ]


def _lines_after_taxable_gain(text: str) -> list[str]:
    """Return what the terminal's capital gains summary says below its taxable gain."""
    section = text.split("\nCapital gains\n")[1].split("\n\n", maxsplit=1)[0]
    lines = [re.sub(r"\s+", " ", line.strip()) for line in section.splitlines()]
    return lines[
        next(i for i, line in enumerate(lines) if line.startswith("Taxable gain:"))
        + 1 :
    ]


def _who_pays_each_rate(
    year: str,
    basic: str,
    higher: str,
    limit: str,
    *,
    gain: str = "the taxable gain",
    that: str = "the taxable gain",
) -> list[str]:
    """Return the notes saying who pays which rate, as the terminal words them."""
    return [
        (
            f"Basic rate ({basic}): your taxable income for {year} plus {gain} is "
            f"{limit} or less."
        ),
        f"Higher rate ({higher}): your taxable income for {year} is {limit} or more.",
        (
            f"If your taxable income is under {limit} but {that} takes you over it, "
            f"you pay the basic rate on the part of it that fits under {limit} and "
            "the higher rate on the rest. Your tax is then between the two figures."
        ),
        (
            "Taxable income is your income after the Personal Allowance and other "
            "Income Tax reliefs."
        ),
    ]


def _note_to_add_income(year: str, added: str = "the dividends and interest") -> str:
    """Return the note saying how to get one figure, as the terminal words it."""
    return (
        f"To get a single figure, add --income with your income for {year} before "
        f"the Personal Allowance, such as the pay on your P60. cgt-calc adds {added} "
        "in these files."
    )


HIGHEST_RATE_FIRST_NOTE = (
    "Losses and the annual exempt amount are deducted from the gains taxed at the "
    "highest rate first."
)
GAINS_BEFORE_23_JUNE_2010_NOTE = (
    "Gains before 23 June 2010 are taxed at 18% whatever your income and do not "
    "count towards the £37,400."
)
ESTIMATE_NOTE = (
    "The tax is an estimate: it leaves out gains that are not in the files you "
    "supplied, losses brought forward and reliefs. See "
    "https://cgt-calc.uk/tax-estimates/#what-the-estimates-leave-out"
)
NOTES_FOR_2024 = [
    *_who_pays_each_rate(
        "2024/2025",
        "10%, or 18% from 30 October 2024",
        "20%, or 24% from 30 October 2024",
        "£37,700",
    ),
    HIGHEST_RATE_FIRST_NOTE,
    _note_to_add_income("2024/2025"),
    ESTIMATE_NOTE,
]


@pytest.mark.parametrize(
    ("tax_year", "sales", "lines"),
    [
        pytest.param(
            2024,
            [
                (dt.date(2024, 10, 29), 1000, 11000),
                (dt.date(2024, 10, 30), 1000, 9000),
                (dt.date(2024, 6, 3), 3000, 1000),
            ],
            [
                "Tax at basic rate: £1,540.00",
                "Tax at higher rate: £2,720.00",
                *NOTES_FOR_2024,
            ],
            id="an earlier loss and the exempt amount come off the later gains",
        ),
        pytest.param(
            2024,
            [
                (dt.date(2024, 10, 29), 1000, 11000),
                (dt.date(2024, 10, 30), 1000, 3000),
            ],
            [
                "Tax at basic rate: £900.00",
                "Tax at higher rate: £1,800.00",
                *NOTES_FOR_2024,
            ],
            id="what the later gains cannot absorb comes off the earlier ones",
        ),
        pytest.param(
            2010,
            [
                (dt.date(2010, 6, 22), 1000, 6000),
                (dt.date(2010, 6, 23), 1000, 21000),
            ],
            [
                "Tax at basic rate: £2,682.00",
                "Tax at higher rate: £3,672.00",
                *_who_pays_each_rate(
                    "2010/2011",
                    "18%",
                    "18%, or 28% from 23 June 2010",
                    "£37,400",
                    gain="the £9,900.00 of taxable gain made from 23 June 2010",
                    that="that £9,900.00",
                ),
                HIGHEST_RATE_FIRST_NOTE,
                GAINS_BEFORE_23_JUNE_2010_NOTE,
                _note_to_add_income("2010/2011", "the interest"),
                ESTIMATE_NOTE,
            ],
            id="only gains from 23 June 2010 count towards the limit",
        ),
        pytest.param(
            2010,
            [
                (dt.date(2010, 6, 22), 1000, 16000),
                (dt.date(2010, 6, 23), 1000, 6000),
            ],
            ["Tax at 18%: £1,782.00", ESTIMATE_NOTE],
            id="one rate when the exempt amount covers the gains from 23 June 2010",
        ),
        # The rates were cut from 6 April 2016, the first day of 2016/2017. In each
        # of the next two rows the gain is 22,100 - 1,000 = 21,100, less the exempt
        # amount of 11,100, so 10,000 is taxed. On 5 April 2016 the tax is 1,800 at
        # 18% or 2,800 at 28%; on 6 April 2016 it is 1,000 at 10% or 2,000 at 20%.
        pytest.param(
            2015,
            [(dt.date(2016, 4, 5), 1000, 22100)],
            [
                "Tax at basic rate: £1,800.00",
                "Tax at higher rate: £2,800.00",
                *_who_pays_each_rate("2015/2016", "18%", "28%", "£31,785"),
                _note_to_add_income("2015/2016", "the interest"),
                ESTIMATE_NOTE,
            ],
            id="18% and 28% until 5 April 2016",
        ),
        pytest.param(
            2016,
            [(dt.date(2016, 4, 6), 1000, 22100)],
            [
                "Tax at basic rate: £1,000.00",
                "Tax at higher rate: £2,000.00",
                *_who_pays_each_rate("2016/2017", "10%", "20%", "£32,000"),
                _note_to_add_income("2016/2017"),
                ESTIMATE_NOTE,
            ],
            id="10% and 20% from 6 April 2016",
        ),
        pytest.param(
            2009,
            [(dt.date(2009, 6, 1), 1000, 21100)],
            ["Tax at 18%: £1,800.00", ESTIMATE_NOTE],
            id="one rate for everyone all year",
        ),
        pytest.param(
            2025,
            [(dt.date(2025, 6, 2), 1000, 4000)],
            [],
            id="a gain the exempt amount covers",
        ),
    ],
)
def test_tax_is_shown_at_the_basic_and_the_higher_rate(
    tax_year: int, sales: list[tuple[dt.date, int, int]], lines: list[str]
) -> None:
    """The terminal shows the tax on the taxable gain at each rate, and who pays it.

    The rate depends on taxable income the calculation never sees, so both
    figures are given. Where the rates changed during the year, losses and the
    annual exempt amount come off the gains taxed at the highest rate first,
    whenever the loss arose (TCGA 1992 s1F and s1K(5), s4B before 2019/20). A
    year with one pair of rates is owned by the command-line golden outputs;
    the 2015/2016 and 2016/2017 rows are here only for the two sides of the day
    the rates were cut.
    """
    calculator = create_calculator(tax_year=tax_year, balance_check=False)

    text = render_text(get_report(calculator, _sold_at_a_gain_or_loss(sales)))

    assert _lines_after_taxable_gain(text) == lines


LEFT_OUT_NOTE = (
    "The tax leaves out gains that are not in the files you supplied, losses "
    "brought forward and reliefs. See "
    "https://cgt-calc.uk/tax-estimates/#estimate-the-tax-from-your-income"
)
LOWEST_TAX_NOTE = (
    "Losses, the annual exempt amount and the unused part of the limit are set "
    "against the gains where they save the most tax."
)
US_FUND = Isin("US9220427424")
EITHER_SIDE_OF_23_JUNE_2010 = [
    (dt.date(2010, 6, 22), 1000, 6000),
    (dt.date(2010, 6, 23), 1000, 21000),
]
EITHER_SIDE_OF_30_OCTOBER_2024 = [
    (dt.date(2024, 10, 29), 1000, 11000),
    (dt.date(2024, 10, 30), 1000, 9000),
    (dt.date(2024, 6, 3), 3000, 1000),
]
WITH_DIVIDENDS_AND_INTEREST = [
    *_sold_at_a_gain_or_loss([(dt.date(2025, 6, 2), 1000, 16000)]),
    transaction(
        dt.date(2025, 6, 2),
        ActionType.DIVIDEND,
        "BAR",
        None,
        None,
        0,
        1200,
        GBP,
        isin=US_FUND,
    ),
    interest_transaction(dt.date(2025, 6, 2), 300, GBP),
    # £1,000 at the rate of 1.3412 recorded for this day.
    interest_transaction(dt.date(2025, 6, 30), 1341.2),
]
WITH_A_DIVIDEND_IN_2015 = [
    *_sold_at_a_gain_or_loss([(dt.date(2015, 6, 1), 1000, 32100)]),
    transaction(
        dt.date(2015, 6, 1),
        ActionType.DIVIDEND,
        "BAR",
        None,
        None,
        0,
        1200,
        GBP,
        isin=US_FUND,
    ),
]


@pytest.mark.parametrize(
    ("tax_year", "income", "transactions", "lines"),
    [
        pytest.param(
            2025,
            0,
            _sold_at_a_gain_or_loss([(dt.date(2025, 6, 2), 1000, 44000)]),
            [
                "Estimated tax: £7,338.00",
                (
                    "Income £0.00, less the £12,570 Personal Allowance: taxable income "
                    "£0.00, which leaves £37,700.00 of the £37,700 basic rate limit "
                    "unused."
                ),
                (
                    "Of the taxable gain, £37,700.00 is taxed at 18% and £2,300.00 at "
                    "24%."
                ),
                LEFT_OUT_NOTE,
            ],
            id="no income leaves the whole limit, and unused allowance adds nothing",
        ),
        pytest.param(
            2025,
            45000,
            WITH_DIVIDENDS_AND_INTEREST,
            [
                "Estimated tax: £2,713.80",
                (
                    "Income £45,000.00, plus £1,200.00 dividends and £1,300.00 "
                    "interest from these files, less the £12,570 Personal Allowance: "
                    "taxable income £34,930.00, which leaves £2,770.00 of the £37,700 "
                    "basic rate limit unused."
                ),
                "Of the taxable gain, £2,770.00 is taxed at 18% and £9,230.00 at 24%.",
                LEFT_OUT_NOTE,
            ],
            id="the report's dividends and UK and foreign interest are income too",
        ),
        pytest.param(
            2025,
            45000,
            [
                *_sold_at_a_gain_or_loss([(dt.date(2025, 6, 2), 1000, 16000)]),
                interest_transaction(dt.date(2025, 6, 2), -500, GBP),
                transaction(
                    dt.date(2025, 6, 2),
                    ActionType.DIVIDEND,
                    "BAR",
                    None,
                    None,
                    0,
                    -200,
                    GBP,
                    isin=US_FUND,
                ),
            ],
            [
                "Estimated tax: £2,563.80",
                (
                    "Income £45,000.00, less the £12,570 Personal Allowance: taxable "
                    "income £32,430.00, which leaves £5,270.00 of the £37,700 basic "
                    "rate limit unused."
                ),
                (
                    "Of the taxable gain, £5,270.00 is taxed at 18% and £6,730.00 "
                    "at 24%."
                ),
                LEFT_OUT_NOTE,
            ],
            id="reversals in the year do not reduce the income",
        ),
        pytest.param(
            2015,
            30000,
            WITH_A_DIVIDEND_IN_2015,
            [
                "Estimated tax: £4,361.50",
                (
                    "Income £30,000.00, less the £10,600 Personal Allowance: taxable "
                    "income £19,400.00, which leaves £12,385.00 of the £31,785 basic "
                    "rate limit unused."
                ),
                (
                    "Dividends before 6 April 2016 are not added: include their "
                    "taxable amount in --income."
                ),
                (
                    "Of the taxable gain, £12,385.00 is taxed at 18% and £7,615.00 at "
                    "28%."
                ),
                LEFT_OUT_NOTE,
            ],
            id="dividends that carried a tax credit are not added",
        ),
        pytest.param(
            2010,
            36475,
            _sold_at_a_gain_or_loss(EITHER_SIDE_OF_23_JUNE_2010),
            [
                "Estimated tax: £2,932.00",
                (
                    "Income £36,475.00, less the £6,475 Personal Allowance: taxable "
                    "income £30,000.00, which leaves £7,400.00 of the £37,400 basic "
                    "rate limit unused."
                ),
                (
                    "Of the taxable gain, £12,400.00 is taxed at 18% and £2,500.00 at "
                    "28%."
                ),
                LOWEST_TAX_NOTE,
                GAINS_BEFORE_23_JUNE_2010_NOTE,
                LEFT_OUT_NOTE,
            ],
            id="gains before 23 June 2010 leave the limit to the later ones",
        ),
        pytest.param(
            2024,
            38270,
            _sold_at_a_gain_or_loss(EITHER_SIDE_OF_30_OCTOBER_2024),
            [
                "Estimated tax: £1,600.00",
                (
                    "Income £38,270.00, less the £12,570 Personal Allowance: taxable "
                    "income £25,700.00, which leaves £12,000.00 of the £37,700 basic "
                    "rate limit unused."
                ),
                (
                    "Of the taxable gain, £10,000.00 is taxed at 10%, £2,000.00 at "
                    "18% and £1,000.00 at 24%."
                ),
                LOWEST_TAX_NOTE,
                LEFT_OUT_NOTE,
            ],
            id="the limit goes to the gains before 30 October 2024 first",
        ),
        pytest.param(
            2024,
            50270,
            _sold_at_a_gain_or_loss(EITHER_SIDE_OF_30_OCTOBER_2024),
            [
                "Estimated tax: £2,720.00",
                (
                    "Income £50,270.00 less the Personal Allowance (£12,570 at most) "
                    "is £37,700 or more, so none of the basic rate limit is unused."
                ),
                (
                    "Of the taxable gain, £10,000.00 is taxed at 20% and £3,000.00 at "
                    "24%."
                ),
                HIGHEST_RATE_FIRST_NOTE,
                LEFT_OUT_NOTE,
            ],
            id="income at the limit leaves none of it unused",
        ),
        pytest.param(
            2009,
            45000,
            _sold_at_a_gain_or_loss([(dt.date(2009, 6, 1), 1000, 21100)]),
            ["Tax at 18%: £1,800.00", ESTIMATE_NOTE],
            id="income makes no difference to a single rate",
        ),
    ],
)
def test_income_narrows_the_tax_to_one_estimate(
    tax_year: int,
    income: int,
    transactions: list[BrokerTransaction],
    lines: list[str],
) -> None:
    """With the year's income the terminal shows one figure and how it was reached.

    The income is what the user has outside the files; the report's own
    dividends and interest are added and the Personal Allowance deducted. In
    2024/25 the unused part of the limit may go to either period's gains (TCGA
    1992 s1I(7)), and goes where it saves the most. HMRC's 2024/25 adjustment
    calculator gives £200 and £120 for the two 2024 cases: these figures less
    the same gains taxed at 10% and 20%.
    """
    calculator = create_calculator(tax_year=tax_year, balance_check=False)

    text = render_text(get_report(calculator, transactions), Decimal(income))

    assert _lines_after_taxable_gain(text) == lines


def test_income_option_reaches_the_terminal_summary(tmp_path: Path) -> None:
    """`--income` on the command line replaces the two tax rows with the estimate."""
    raw_file = tmp_path / "raw.csv"
    raw_file.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2025-04-10,BUY,FOO,10,100,0,GBP\n"
        "2025-06-02,SELL,FOO,10,1600,0,GBP\n",
        encoding="utf-8",
    )
    cmd = build_cmd("--year", "2025", "--raw-file", str(raw_file), "--income", "45000")
    cmd += ["--no-balance-check", "--no-report"]

    summary = _lines_after_taxable_gain(run_cli(cmd).stdout)

    assert summary[0] == "Estimated tax: £2,563.80"


def test_a_report_of_part_of_a_tax_year_shows_no_tax() -> None:
    """The taxable gain of a custom period is not the year's, so it is not taxed."""
    currency_converter = CurrencyConverter(None, {})
    calculator = CapitalGainsCalculator(
        2025,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(currency_converter, {}, {}),
        SpinOffHandler(),
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
        period_start=dt.date(2025, 4, 6),
        period_end=dt.date(2025, 12, 31),
    )
    sales = [(dt.date(2025, 6, 2), 1000, 16000)]

    text = render_text(get_report(calculator, _sold_at_a_gain_or_loss(sales)))

    assert _lines_after_taxable_gain(text) == []


def test_every_year_with_two_rates_has_a_basic_rate_limit() -> None:
    """Adding a year's exempt amount without its basic rate limit must fail here.

    The limit decides the rate from 2010/11, the first year with a higher rate.
    """
    assert set(BASIC_RATE_LIMITS) == {
        year for year in CAPITAL_GAIN_ALLOWANCES if year >= 2010
    }


def test_each_change_of_rates_keeps_the_deduction_rule() -> None:
    """Adding rates the deductions cannot follow must fail here.

    Losses and the annual exempt amount are deducted from the gains with the
    highest higher rate, then the highest basic rate, first. That gives the
    lowest tax while one pair of rates is at least the other in both its rates.
    """
    rates = [(basic, higher) for _, basic, higher in CAPITAL_GAINS_TAX_RATES]
    for before, after in itertools.pairwise(rates):
        assert all(a >= b for a, b in zip(before, after, strict=True)) or all(
            a <= b for a, b in zip(before, after, strict=True)
        ), (before, after)


def test_every_year_with_a_basic_rate_limit_has_a_personal_allowance() -> None:
    """Adding a year's limit without its Personal Allowance must fail here."""
    assert set(PERSONAL_ALLOWANCES) == set(BASIC_RATE_LIMITS)


def test_acquisitions_before_2010_join_the_pool() -> None:
    """A purchase from 2009 is part of the pool a 2020 sale draws on (CG51550)."""
    calculator = create_calculator(tax_year=2020, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(2009, 6, 1), ActionType.BUY, "AAA", 100, 100),
        _gbp_trade(dt.date(2015, 6, 1), ActionType.BUY, "AAA", 100, 300),
        _gbp_trade(dt.date(2020, 6, 1), ActionType.SELL, "AAA", 50, 200),
    ]

    report = get_report(calculator, transactions)

    assert report.allowable_costs == Decimal(100)
    assert report.total_gain() == Decimal(100)


@pytest.mark.parametrize(
    ("transactions", "message"),
    [
        pytest.param(
            [_gbp_trade(dt.date(1982, 4, 5), ActionType.BUY, "AAA", 100, 100)],
            "shares held on 6 April 1982 are pooled at their 31 March 1982 "
            "market value",
            id="held on 6 April 1982",
        ),
        pytest.param(
            [
                _gbp_trade(dt.date(2005, 1, 3), ActionType.BUY, "AAA", 100, 100),
                _gbp_trade(dt.date(2008, 4, 5), ActionType.SELL, "AAA", 50, 200),
            ],
            "it disposes of shares or changes their cost before 6 April 2008",
            id="sold before 6 April 2008",
        ),
    ],
)
def test_history_the_pooling_rules_cannot_price_is_refused(
    transactions: list[BrokerTransaction], message: str
) -> None:
    """Refuse a pre-1982 holding and a disposal under the pre-2008 rules."""
    calculator = create_calculator(tax_year=2020, balance_check=False)

    with pytest.raises(CalculationError, match=message):
        get_report(calculator, transactions)


def test_history_from_the_first_day_each_rule_allows_is_used() -> None:
    """A purchase on 6 April 1982 and a sale on 6 April 2008 are both priced."""
    calculator = create_calculator(tax_year=2008, balance_check=False)
    transactions = [
        _gbp_trade(dt.date(1982, 4, 6), ActionType.BUY, "AAA", 100, 100),
        _gbp_trade(dt.date(2008, 4, 6), ActionType.SELL, "AAA", 50, 200),
    ]

    report = get_report(calculator, transactions)

    assert report.total_gain() == Decimal(150)


def test_every_action_says_whether_it_may_come_before_6_april_2008() -> None:
    """Every action must be allowed or refused before the pooling rules began.

    Adding an action without classifying it must fail this test.
    """
    allowed = {
        # Acquisitions at cost, pooled at cost from 2008.
        ActionType.BUY,
        ActionType.REINVEST_SHARES,
        ActionType.STOCK_ACTIVITY,
        ActionType.REWARD,
        # Restate a holding without disposing of it (TCGA 1992 s127).
        ActionType.STOCK_SPLIT,
        ActionType.RENAME,
        # Apportions cost in the same proportion across every part of the
        # old holding, so the pool comes out the same either way.
        ActionType.SPIN_OFF,
        # Cash or income only.
        ActionType.ADJUSTMENT,
        ActionType.CAPITAL_GAIN,
        ActionType.DIVIDEND,
        ActionType.DIVIDEND_TAX,
        ActionType.INTEREST,
        ActionType.INTEREST_TAX,
        ActionType.TRANSFER,
        ActionType.WIRE_FUNDS_RECEIVED,
        ActionType.REINVEST_DIVIDENDS,
        # Removed with its Buy by the Schwab parser.
        ActionType.CANCEL_BUY,
        # Replaced by their BUY and SELL legs, which are classified themselves.
        ActionType.EXCHANGE,
        ActionType.SPEND,
    }

    assert allowed | PRE_POOLING_REFUSED_ACTIONS == set(ActionType)
    assert not allowed & PRE_POOLING_REFUSED_ACTIONS


def test_an_action_the_calculation_does_not_process_is_refused_by_name() -> None:
    """A RAW file can name any action, including ones only a broker parser uses.

    `CANCEL_BUY` is paired off by the Schwab parser and never reaches the
    calculation from there; written by hand, it does.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    cancel = _gbp_trade(dt.date(2024, 5, 1), ActionType.CANCEL_BUY, "FOO", 1, 10)

    with pytest.raises(
        InvalidTransactionError,
        match=r"^cgt-calc does not process CANCEL_BUY rows\. In a RAW file, use one of"
        r" the actions listed at https://cgt-calc\.uk/brokers/raw/#actions-to-use\n",
    ):
        get_report(calculator, [cancel])


def test_a_reinvested_dividend_row_is_ignored_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The row adds no income or holding, and the warning names it.

    Schwab writes it, and a RAW file can name it too, so the warning names
    no broker.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    row = _gbp_trade(dt.date(2024, 5, 1), ActionType.REINVEST_DIVIDENDS, "FOO", 1, 10)

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.ingestion"):
        report = get_report(calculator, [row])

    assert report.total_dividends_amount() == 0
    assert report.portfolio == []
    assert (
        "Ignored the reinvested dividend row for FOO on 2024-05-01, so any dividend "
        "or share purchase it records is left out of the report. Check your broker "
        "statement that other rows record the dividend and the shares bought with it."
    ) in caplog.messages
