"""Tests for the figures another program can show from a calculated report.

They run whole calculations through the core and read its result, never the text
or PDF made from it. Every expected figure is worked out in the comments from the
rows of the input files.
"""

from __future__ import annotations

from dataclasses import replace
import datetime as dt
from decimal import Decimal
from pathlib import Path
import shutil
from typing import TYPE_CHECKING

import pytest

from cgt_calc import core
from cgt_calc.core import CalculationRequest
from cgt_calc.core.exceptions import CalculationError
from cgt_calc.core.model import DatePeriod
from cgt_calc.core.report_view import build_report_view
from cgt_calc.core.tax_estimate import TaxRange, estimate_tax

if TYPE_CHECKING:
    from cgt_calc.core.model import CapitalGainsReport

TESTS = Path(__file__).resolve().parents[1]
SCHWAB = TESTS / "schwab" / "data" / "schwab_transactions.csv"
TRADING_212 = TESTS / "trading212" / "data" / "2020"
MORGAN_STANLEY = TESTS / "morgan_stanley" / "data"
THREE_ACCOUNTS = (SCHWAB, TRADING_212, MORGAN_STANLEY)


def _example(folder: Path, tax_year: int, *inputs: Path) -> CapitalGainsReport:
    """Report the example exports, using copies of the files a run may write to."""
    rates = shutil.copy(TESTS / "exchange_rates_data.csv", folder)
    isins = shutil.copy(
        TESTS / "general" / "data" / "example_isin_translation.csv", folder
    )
    request = CalculationRequest(
        tax_year=tax_year,
        inputs=inputs,
        exchange_rates_file=Path(rates),
        isin_translation_file=Path(isins),
    )
    return core.calculate(core.prepare(request, core.load(request)))


def _report(
    folder: Path, tax_year: int, *rows: str, period: DatePeriod | None = None
) -> CapitalGainsReport:
    """Report a history in the RAW format, one row for each string."""
    path = folder / "raw.csv"
    path.write_text(
        "\n".join(("date,action,symbol,quantity,price,fees,currency", *rows, "")),
        encoding="utf-8",
    )
    request = CalculationRequest(
        tax_year=tax_year,
        period=period,
        input_files={"raw_file": path},
        balance_check=False,
    )
    return core.calculate(core.prepare(request, core.load(request)))


def _disposals(report: CapitalGainsReport) -> list[tuple[object, ...]]:
    """Return each disposal's date, number, symbol, units, proceeds, cost and gain."""
    return [
        (
            day.date.isoformat(),
            event.number,
            event.symbol,
            event.quantity,
            str(event.proceeds),
            str(event.cost),
            str(event.gain),
        )
        for day in build_report_view(report).days
        for event in day.events
        if event.is_disposal
    ]


def _holdings(report: CapitalGainsReport) -> list[tuple[str, str, str]]:
    return [
        (holding.symbol, str(holding.shown_quantity), str(holding.shown_cost))
        for holding in report.holdings()
    ]


# US dollars to the pound: 1.2270 in June 2020, 1.2540 in July 2020, 1.3303 in
# December 2020, 1.3632 in February 2021, 1.4051 in March 2021 and 1.3721 in
# April 2021. The proceeds are before the sale fees, which are in the cost.
#
# 3 June 2020, 254 VUAG. The sales bring in (3219 + 1395 + 2595) net of 15 in
# fees, so 7224 / 1.2270 = 5887.53. Each unit sold bears 15 / 1.2270 / 254 of the
# fees. The cost is 3577.09 + 739.19 + 1422.80 = 5739.08, from three matches:
# - the 154 bought that day cost (120 + 2905 + 1355) / 1.2270 = 3569.68, and
#   7.41 of fees;
# - the 30.5 bought back on 2 July 2020 cost 925.1 / 1.2540 = 737.72, and 1.47;
# - 69.5 of the 100 in the pool cost 2506 / 1.2270 x 0.695 = 1419.45, and 3.35.
#
# 6 June 2020, 90 VUAG. Proceeds 2970 / 1.2270 = 2420.54, cost (2885 + 5) / 1.2270
# = 2355.34 for the 90 bought that day.
#
# 1 February 2021, 200 GME. Trading 212 states pounds: 32453.25 for shares that
# cost 1106.25 + 6554.80 = 7661.05.
#
# 1 April 2021, 40 GOOG after the 20-for-1 split. Proceeds 2110 x 2 / 1.3721 =
# 3075.58. The 212 vested at 102.25, so 40 cost 102.25 x 40 / 1.4051 = 2910.82,
# and the fee of 0.05 / 1.3721 makes 2910.86.
VUAG_3_JUNE = ("2020-06-03", 1, "VUAG", 254, "5887.53", "5739.08", "148.45")
VUAG_6_JUNE = ("2020-06-06", 2, "VUAG", 90, "2420.54", "2355.34", "65.20")
GME = ("2021-02-01", 3, "GME", 200, "32453.25", "7661.05", "24792.20")
GOOG = ("2021-04-01", 4, "GOOG", 40, "3075.58", "2910.86", "164.72")
# What is left on 5 April 2021:
# - GOOG: 212 - 40 = 172, at 102.25 x 172 / 1.4051;
# - NVDA: one bought for 401.01;
# - VNRG: one bought for 8.07, plus excess reported income of 1.1118 / 1.3303;
# - VUAG: the 30.5 bought back take the pool's place at 2506 / 1.2270 x 0.305, plus
#   excess reported income of 30.5 x 0.8957 / 1.3303.
HELD_GOOG = ("GOOG", "172.00", "12516.55")
HELD_NVDA = ("NVDA", "1.00", "401.01")
HELD_VNRG = ("VNRG", "1.00", "8.91")
HELD_VUAG = ("VUAG", "30.50", "643.46")


def test_the_three_account_example_gives_every_figure(tmp_path: Path) -> None:
    """The figures for 2020/21 with the Schwab, Trading 212 and Morgan Stanley files.

    - The year's totals add up the four disposals above.
    - The exempt amount of 12,300 leaves 25170.57 - 12300 = 12870.57 to tax, which
      is 1287.057 at 10% and 2574.114 at 20%.
    - Dividends: 28.43065 / 1.3303 = 21.3716 of excess reported income (30.5 x
      0.8957 for VUAG and 1.1118 for VNRG). NVDA paid 0.14 dollars, received as
      0.10 pounds, after 0.02 dollars of tax. At the same rate the tax is
      0.02 x 0.10 / 0.14 = 0.0143 pounds. The sum, 21.4859, is rounded once.
    - Interest: (1.2 + 0.2) / 1.3632 = 1.03.
    - With 45,000 of income, 45000 + 21.49 + 1.03 - 12500 = 32522.52 is taxable.
      That leaves 4977.48 of the 37,500 limit, so the tax is 497.748 + 20% of
      7893.09 = 2076.366.
    """
    report = _example(tmp_path, 2020, *THREE_ACCOUNTS)
    view = build_report_view(report)

    assert _disposals(report) == [VUAG_3_JUNE, VUAG_6_JUNE, GME, GOOG]
    assert view.summary.disposal_count == 4
    assert view.summary.disposal_proceeds == Decimal("43836.90")
    assert view.summary.allowable_costs == Decimal("18666.33")
    assert view.summary.total_gain == Decimal("25170.57")
    assert view.summary.total_loss == 0
    assert report.capital_gain_allowance == 12300
    assert report.tax_free_gain() == 12300
    assert report.taxable_gain() == Decimal("12870.57")
    assert estimate_tax(report) == TaxRange(Decimal("1287.06"), Decimal("2574.11"))
    assert estimate_tax(report, Decimal(45000)) == Decimal("2076.37")
    assert _holdings(report) == [HELD_GOOG, HELD_NVDA, HELD_VNRG, HELD_VUAG]
    income = view.income_summary
    assert income.total_dividends == Decimal("21.49")
    assert income.eri_dividends == Decimal("21.37")
    assert income.dividend_allowance == 2000
    assert income.taxable_dividends == 0
    assert income.foreign_interest == Decimal("1.03")
    assert income.uk_interest == 0
    assert income.interest_tax == 0


def test_the_example_without_trading_212_owes_no_tax(tmp_path: Path) -> None:
    """GME, NVDA and VNRG go, and the exempt amount covers what is left.

    - Gain: 148.45 + 65.20 + 164.72 = 378.37, all of it tax-free.
    - Proceeds: 5887.53 + 2420.54 + 3075.58 = 11383.65.
    - Costs: 5739.08 + 2355.34 + 2910.86 = 11005.28.
    - Dividends: 30.5 x 0.8957 / 1.3303 = 20.54, all excess reported income.
    """
    report = _example(tmp_path, 2020, SCHWAB, MORGAN_STANLEY)
    view = build_report_view(report)

    third = (GOOG[0], 3, *GOOG[2:])
    assert _disposals(report) == [VUAG_3_JUNE, VUAG_6_JUNE, third]
    assert view.summary.disposal_proceeds == Decimal("11383.65")
    assert view.summary.allowable_costs == Decimal("11005.28")
    assert view.summary.total_gain == Decimal("378.37")
    assert report.tax_free_gain() == Decimal("378.37")
    assert report.taxable_gain() == 0
    assert estimate_tax(report) is None
    assert estimate_tax(report, Decimal(45000)) is None
    assert _holdings(report) == [HELD_GOOG, HELD_VUAG]
    assert view.income_summary.total_dividends == Decimal("20.54")
    assert view.income_summary.eri_dividends == Decimal("20.54")
    assert view.income_summary.foreign_interest == Decimal("1.03")


def test_a_disposal_gives_its_matches(tmp_path: Path) -> None:
    """The three matches of 3 June 2020, as worked out above.

    Each of the 254 units sold for 7224 / 1.2270 / 254 = 23.1793. The gain of a
    match is rounded once, so 3569.605 - 3577.094 shows as -7.49.
    """
    report = _example(tmp_path, 2020, *THREE_ACCOUNTS)
    event = next(
        event
        for day in build_report_view(report).days
        for event in day.events
        if event.is_disposal
    )

    assert [
        (line.rule, line.quantity, str(line.proceeds), str(line.cost), str(line.gain))
        for line in event.lines
    ] == [
        ("SAME DAY", 154, "3569.61", "3577.09", "-7.49"),
        ("BED AND BREAKFAST", Decimal("30.5"), "706.97", "739.19", "-32.22"),
        ("SECTION 104", Decimal("69.5"), "1610.96", "1422.80", "188.16"),
    ]
    assert [line.bnb_date for line in event.lines] == [None, dt.date(2020, 7, 2), None]


def test_each_year_of_the_example_gives_its_disposals_and_gains(tmp_path: Path) -> None:
    """Two of the years the files cover have a disposal.

    In 2022/23 it is 30 GOOG on 7 February 2023, at 1.2392 dollars to the pound:
    30 x 105.70 / 1.2392 = 2558.91, less 102.25 x 30 / 1.4051 + 0.07 / 1.2392 =
    2183.18, is 375.73.
    """
    totals = {}
    for tax_year in range(2015, 2025):
        report = _example(tmp_path, tax_year, *THREE_ACCOUNTS)
        if report.disposal_count:
            totals[tax_year] = (report.disposal_count, str(report.total_gain()))

    assert totals == {2020: (4, "25170.57"), 2022: (1, "375.73")}


def _sale(symbol: str, day: str, cost: str, proceeds: str) -> tuple[str, str]:
    """Buy one share on the first day of the tax year and sell it on another."""
    date = dt.date.fromisoformat(day)
    year = date.year - (date < dt.date(date.year, 4, 6))
    return (
        f"{year}-04-06,BUY,{symbol},1,{cost},0,GBP",
        f"{day},SELL,{symbol},1,{proceeds},0,GBP",
    )


@pytest.mark.parametrize(
    "income", [None, Decimal(45000)], ids=["without income", "with income"]
)
def test_one_rate_for_everyone_gives_one_amount(
    tmp_path: Path, income: Decimal | None
) -> None:
    """In 2009/10 all gains were taxed at 18%.

    The exempt amount was 10,100, so (20100 - 10100) x 18% = 1800.
    """
    report = _report(tmp_path, 2009, *_sale("ACME", "2009-06-03", "1000", "21100"))

    assert estimate_tax(report, income) == 1800


@pytest.mark.parametrize(
    ("income", "tax"),
    [
        (None, TaxRange(Decimal(2682), Decimal(3672))),
        (Decimal(36475), Decimal(2932)),
    ],
    ids=["without income", "with income"],
)
def test_gains_on_both_sides_of_the_june_2010_change(
    tmp_path: Path, income: Decimal | None, tax: TaxRange | Decimal
) -> None:
    """Gains before 23 June 2010 are taxed at 18%, later ones at 18% or 28%.

    The exempt amount of 10,100 comes off the later gain of 20,000 first, which
    leaves 9,900 of it and all 5,000 of the earlier one, taxed at 900.

    - All at the basic rate: 900 + 1782 = 2682. At the higher: 900 + 2772 = 3672.
    - With 36,475 of income, 30,000 is taxable after the allowance of 6,475. That
      leaves 7,400 of the 37,400 limit, none of it used by the earlier gain:
      900 + 7400 x 18% + 2500 x 28% = 2932.
    """
    report = _report(
        tmp_path,
        2010,
        *_sale("EARLY", "2010-06-22", "1000", "6000"),
        *_sale("LATE", "2010-06-23", "1000", "21000"),
    )

    assert estimate_tax(report, income) == tax


@pytest.mark.parametrize(
    ("income", "tax"),
    [
        (None, TaxRange(Decimal(1540), Decimal(2720))),
        (Decimal(0), Decimal(1540)),
        (Decimal(38270), Decimal(1600)),
        (Decimal(999_999_999_999), Decimal(2720)),
    ],
    ids=["without income", "no income", "part of the limit unused", "most income"],
)
def test_gains_on_both_sides_of_the_october_2024_change(
    tmp_path: Path, income: Decimal | None, tax: TaxRange | Decimal
) -> None:
    """Rates rose from 10% and 20% to 18% and 24% on 30 October 2024.

    The exempt amount of 3,000 comes off the later gain of 6,000, so 10,000 is
    taxed at the old rates and 3,000 at the new ones.

    - All at the basic rate: 1000 + 540 = 1540. At the higher: 2000 + 720 = 2720.
    - An income of zero leaves the whole limit unused, so all is at the basic rate.
    - With 38,270 of income, 25,700 is taxable after the allowance of 12,570. That
      leaves 12,000 of the 37,700 limit. It saves most on the earlier gain, so
      10000 x 10% + 2000 x 18% + 1000 x 24% = 1000 + 360 + 240 = 1600.
    """
    report = _report(
        tmp_path,
        2024,
        *_sale("EARLY", "2024-10-29", "1000", "11000"),
        *_sale("LATE", "2024-10-30", "1000", "7000"),
    )

    assert estimate_tax(report, income) == tax


@pytest.mark.parametrize(
    ("proceeds", "tax"),
    [
        # 0.01 at 10% and at 20% are both less than half a penny.
        ("13300.01", TaxRange(Decimal("0.00"), Decimal("0.00"))),
        # 0.25 is 0.025 at 10%, and half a penny rounds up.
        ("13300.25", TaxRange(Decimal("0.03"), Decimal("0.05"))),
    ],
    ids=["less than a penny", "half a penny"],
)
def test_a_tiny_taxable_gain_still_gives_two_amounts(
    tmp_path: Path, proceeds: str, tax: TaxRange
) -> None:
    """Two equal amounts do not mean that one rate applies whatever the income."""
    report = _report(tmp_path, 2020, *_sale("ACME", "2020-06-03", "1000", proceeds))

    assert estimate_tax(report) == tax


def test_there_is_no_estimate_for_part_of_a_tax_year(tmp_path: Path) -> None:
    """The tax depends on the whole year, though the exempt amount is not shared out.

    A gain of 13,000 less the full 12,300 leaves 700 taxable.
    """
    report = _report(
        tmp_path,
        2020,
        *_sale("ACME", "2020-06-03", "1000", "14000"),
        period=DatePeriod(dt.date(2020, 5, 1), dt.date(2020, 7, 31)),
    )

    assert report.tax_free_gain() == 12300
    assert report.taxable_gain() == 700
    assert estimate_tax(report) is None
    assert estimate_tax(report, Decimal(45000)) is None


def test_an_unknown_exempt_amount_gives_no_estimate(tmp_path: Path) -> None:
    """A year newer than the program's table has no estimate and no tax-free gain."""
    known = _report(tmp_path, 2020, *_sale("ACME", "2020-06-03", "1000", "14000"))
    report = replace(known, capital_gain_allowance=None)

    assert estimate_tax(report) is None
    with pytest.raises(
        CalculationError, match="allowance for 2020/2021 is unavailable"
    ):
        report.tax_free_gain()


@pytest.mark.parametrize(
    "income", ["NaN", "sNaN", "Infinity", "-Infinity", "-1", "0.50", "1000000000000"]
)
def test_an_income_the_command_line_refuses_is_refused(
    tmp_path: Path, income: str
) -> None:
    """Even in a year without a taxable gain, where it would change nothing."""
    report = _report(tmp_path, 2020, *_sale("ACME", "2020-06-03", "1000", "900"))

    with pytest.raises(CalculationError) as error:
        estimate_tax(report, Decimal(income))

    assert str(error.value) == (
        "The income for a tax estimate must be whole pounds from 0 to "
        f"999,999,999,999, but it is {income}"
    )


@pytest.mark.parametrize(
    ("proceeds", "tax_free", "taxable"),
    [
        # A gain of 13,000 less a loss of 1,000 uses only 12,000 of it.
        (("14000", "0"), "12000", "0"),
        (("13300", "1000"), "12300", "0"),
        (("13300.01", "1000"), "12300", "0.01"),
        (("1000", "900"), "0", "0"),
    ],
    ids=["a gain and a loss", "exactly covered", "a penny over", "a net loss"],
)
def test_the_exempt_amount_covers_part_of_the_net_gain(
    tmp_path: Path, proceeds: tuple[str, str], tax_free: str, taxable: str
) -> None:
    """Two shares bought for 1,000 each are sold in 2020/21, exempt up to 12,300."""
    report = _report(
        tmp_path,
        2020,
        *_sale("ACME", "2020-06-03", "1000", proceeds[0]),
        *_sale("OTHER", "2020-06-04", "1000", proceeds[1]),
    )

    assert report.tax_free_gain() == Decimal(tax_free)
    assert report.taxable_gain() == Decimal(taxable)


def test_a_holding_too_small_to_show_is_still_listed(tmp_path: Path) -> None:
    """0.004 of a share is held at 0.04, and a share sold whole is not held.

    The holdings are in order of symbol, not of purchase. A half rounds up, so
    3.005 shares bought at 1 pound each show as 3.01 at 3.01.
    """
    report = _report(
        tmp_path,
        2020,
        "2020-05-01,BUY,TINY,1,10,0,GBP",
        "2020-05-01,BUY,GONE,1,10,0,GBP",
        "2020-05-01,BUY,KEPT,3,10,0,GBP",
        "2020-05-01,BUY,HALF,3.005,1,0,GBP",
        "2020-06-03,SELL,TINY,0.996,12,0,GBP",
        "2020-06-03,SELL,GONE,1,12,0,GBP",
    )

    assert _holdings(report) == [
        ("HALF", "3.01", "3.01"),
        ("KEPT", "3.00", "30.00"),
        ("TINY", "0.00", "0.04"),
    ]
    assert report.holdings()[2].quantity == Decimal("0.004")
