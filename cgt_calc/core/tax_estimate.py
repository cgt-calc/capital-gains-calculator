"""Estimate the Capital Gains Tax on a full year's taxable gain.

`estimate_tax` gives the figures to show. `tax_working` gives the same figures
with the steps behind them, for the notes the command line prints. Do not show
those steps as figures of the report: the dividends and interest added to the
income, for example, can differ from the report's own totals.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from .const import (
    BASIC_RATE_LIMITS,
    CAPITAL_GAINS_TAX_RATES,
    PERSONAL_ALLOWANCES,
    TRADING_ALLOWANCE,
)
from .exceptions import CalculationError
from .util import round_decimal

if TYPE_CHECKING:
    import datetime as dt

    from .model import CapitalGainsReport

# Twelve digits, the most `--income` accepts.
_MAX_INCOME: Final = 999_999_999_999


@dataclass(frozen=True)
class TaxRange:
    """Two estimates: the whole taxable gain at the basic and at the higher rate.

    The estimate for any income falls within them. It may never reach the lower
    one, as the gain can be larger than the basic rate limit.
    """

    at_basic_rate: Decimal
    at_higher_rate: Decimal


@dataclass(frozen=True)
class IncomeWorking:
    """How the tax for the user's income was reached."""

    # What the report adds to the income the user gave.
    dividends: Decimal
    interest: Decimal
    misc_income: Decimal
    # What the trading allowance took off the miscellaneous income.
    trading_allowance: Decimal
    # None when none of the basic rate limit is unused. The Personal Allowance
    # shrinks above £100,000, so the exact figure is not known then.
    taxable_income: Decimal | None
    unused_limit: Decimal
    # The part of the taxable gain charged at each rate, lowest rate first.
    charged: tuple[tuple[int, Decimal], ...]


@dataclass(frozen=True)
class TaxWorking:
    """The estimated tax, and the steps the command line explains."""

    # One amount when one rate applies whatever the income, or for an income.
    tax: TaxRange | Decimal
    # The part of the taxable gain whose rate depends on income.
    banded_gain: Decimal
    # The rate on the rest of the taxable gain, None when there is no rest.
    fixed_rate: int | None
    # None when the tax does not depend on income, or no income was given.
    income: IncomeWorking | None = None


def rates_on(date: dt.date) -> tuple[int, int]:
    """Return the basic and higher Capital Gains Tax rates on a day's disposals."""
    return next(
        (basic, higher)
        for start, basic, higher in reversed(CAPITAL_GAINS_TAX_RATES)
        if start <= date
    )


def estimate_tax(
    report: CapitalGainsReport, income: Decimal | None = None
) -> TaxRange | Decimal | None:
    """Return the estimated tax on the taxable gain, to the penny.

    The rate depends on taxable income. Without the user's income there are two
    estimates, as `TaxRange` describes. With it, or when one rate applies
    whatever the income, there is one. There is none for a custom period, even
    a whole tax year, for a taxable gain of zero, or for a year whose annual
    exempt amount is not known.

    `income` is in whole pounds and before the Personal Allowance. Leave out the
    dividends, interest and miscellaneous income in the report, which are added
    to it here. Two parts of them are not added, so include in `income`:

    - the taxable amount of dividends before 6 April 2016
    - from 2017/18, the miscellaneous income that the trading allowance covers,
      up to 1,000 pounds, if the allowance is used on other income or expenses
      are deducted instead

    docs/tax-estimates.md lists what else to allow for in `income`.
    """
    working = tax_working(report, income)
    return None if working is None else working.tax


def tax_working(
    report: CapitalGainsReport, income: Decimal | None
) -> TaxWorking | None:
    """Return what `estimate_tax` does, with the steps behind it."""
    if income is not None and not (
        income.is_finite()
        and 0 <= income <= _MAX_INCOME
        and income == income.to_integral_value()
    ):
        raise CalculationError(
            f"The income for a tax estimate must be whole pounds from 0 to "
            f"{_MAX_INCOME:,}, but it is {income}"
        )
    if (
        report.capital_gain_allowance is None
        or report.period_start is not None
        or report.taxable_gain() == 0
    ):
        return None
    gains: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    for date, gain in report.gains_by_date.items():
        gains[rates_on(date)] += gain
    taxable = _taxable_by_rates(
        gains, report.capital_gain_allowance - report.capital_loss
    )
    banded_gain = sum(
        (left for (basic, higher), left in taxable.items() if basic != higher),
        Decimal(0),
    )
    fixed_rate = next(
        (
            basic
            for (basic, higher), left in taxable.items()
            if left and basic == higher
        ),
        None,
    )
    # At the higher rates none of the basic rate band is unused.
    no_band = Decimal(0)
    if not banded_gain:
        tax = _tax(_charged_by_rate(taxable, no_band))
        return TaxWorking(tax, banded_gain, fixed_rate)
    if income is None:
        tax_range = TaxRange(
            # At the basic rates all of the taxable gain fits within the band.
            at_basic_rate=_tax(_charged_by_rate(taxable, report.taxable_gain())),
            at_higher_rate=_tax(_charged_by_rate(taxable, no_band)),
        )
        return TaxWorking(tax_range, banded_gain, fixed_rate)
    working = _income_working(report, taxable, income)
    return TaxWorking(_tax(working.charged), banded_gain, fixed_rate, working)


def _income_working(
    report: CapitalGainsReport,
    taxable: dict[tuple[int, int], Decimal],
    income: Decimal,
) -> IncomeWorking:
    """Work out how much of the gain is charged at each rate for an income."""
    # Dividends that carried a tax credit are not taxed as the amount received.
    # A total below zero is a reversal of an earlier year's payment.
    dividends = (
        Decimal(0)
        if report.dividends_carry_tax_credit
        else max(Decimal(0), round_decimal(report.total_dividends_amount(), 2))
    )
    interest = max(Decimal(0), report.total_uk_interest + report.total_foreign_interest)
    # The trading allowance is taken against miscellaneous income first, as
    # it comes off that income before the Personal Allowance does.
    misc_income = max(Decimal(0), report.total_misc_income)
    trading_allowance = (
        min(misc_income, Decimal(TRADING_ALLOWANCE))
        if report.has_trading_allowance
        else Decimal(0)
    )
    misc_income -= trading_allowance
    taxable_income = max(
        Decimal(0),
        income
        + dividends
        + interest
        + misc_income
        - PERSONAL_ALLOWANCES[report.tax_year],
    )
    unused_limit = max(Decimal(0), BASIC_RATE_LIMITS[report.tax_year] - taxable_income)
    return IncomeWorking(
        dividends=dividends,
        interest=interest,
        misc_income=misc_income,
        trading_allowance=trading_allowance,
        taxable_income=taxable_income if unused_limit else None,
        unused_limit=unused_limit,
        charged=_charged_by_rate(taxable, unused_limit),
    )


def _taxable_by_rates(
    gains: dict[tuple[int, int], Decimal], deductions: Decimal
) -> dict[tuple[int, int], Decimal]:
    """Return what is left to tax of the gains under each pair of rates.

    Losses and the annual exempt amount may be deducted in whichever way is
    most beneficial (TCGA 1992 s1F and s1K(5), s4B before 2019/20). While one
    pair of rates is at least the other in both rates, which a test holds the
    rate table to, that is from the gains with the highest higher rate, then
    the highest basic rate, first, whatever the unused basic rate band.
    """
    taxable = {}
    for rates, gain in sorted(
        gains.items(), key=lambda item: (item[0][1], item[0][0]), reverse=True
    ):
        deducted = min(gain, deductions)
        deductions -= deducted
        taxable[rates] = gain - deducted
    return taxable


def _charged_by_rate(
    taxable: dict[tuple[int, int], Decimal], band: Decimal
) -> tuple[tuple[int, Decimal], ...]:
    """Return how much of what is left to tax is charged at each rate.

    `band` is the unused part of the basic rate band. The individual chooses
    which gains it goes to (TCGA 1992 s1I(7)), so it goes where the two rates
    are furthest apart. Gains taxed at one rate whatever the income come last
    and so leave it to the others (F(No. 2)A 2010 Sch 1 para 18).
    """
    charged: dict[int, Decimal] = defaultdict(Decimal)
    for (basic, higher), amount in sorted(
        taxable.items(), key=lambda item: item[0][1] - item[0][0], reverse=True
    ):
        in_band = min(amount, band)
        band -= in_band
        charged[basic] += in_band
        charged[higher] += amount - in_band
    return tuple(sorted((rate, amount) for rate, amount in charged.items() if amount))


def _tax(charged: tuple[tuple[int, Decimal], ...]) -> Decimal:
    """Return the tax on amounts charged at each rate, to the penny."""
    tax = sum((amount * rate for rate, amount in charged), Decimal(0)) / 100
    return round_decimal(tax, 2)
