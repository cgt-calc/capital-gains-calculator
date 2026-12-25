"""Render the report for the terminal."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import sys
from typing import TYPE_CHECKING, Final

from colorama import Style

from cgt_calc.core.const import (
    BASIC_RATE_LIMITS,
    CAPITAL_GAINS_TAX_RATES,
    PERSONAL_ALLOWANCES,
    TRADING_ALLOWANCE,
)
from cgt_calc.core.dates import get_tax_year_end, get_tax_year_start
from cgt_calc.core.exceptions import RAW_HEADER_LINE
from cgt_calc.core.logging import bullet, style_text
from cgt_calc.core.model import RuleType
from cgt_calc.core.report_view import EventKind, Outcome, build_report_view
from cgt_calc.core.util import exact_str, round_decimal, strip_zeros

if TYPE_CHECKING:
    from collections.abc import Mapping
    import datetime as dt

    from cgt_calc.core.ingestion import FirstPassTotals
    from cgt_calc.core.model import CapitalGainsReport, Position
    from cgt_calc.core.report_view import LineView

# How the list of disposals words each kind.
_DISPOSAL_VERBS: Final = {
    EventKind.DISPOSAL: "sold",
    EventKind.OPTION_GRANT: "granted",
    EventKind.GIFT_CONNECTED: "gave away",
    EventKind.GIFT_UNCONNECTED: "gave away",
}


def render_first_pass(
    totals: FirstPassTotals, portfolio: Mapping[str, Position]
) -> str:
    """Return the summary of the whole history, printed before the report."""
    bul = bullet(sys.stdout)
    lines = [style_text("Final portfolio", colour=Style.BRIGHT, emoji="📊")]
    if not portfolio:
        lines.append(f"{bul}(none)")
    lines += [
        f"{bul}{stock}: {position}" for stock, position in sorted(portfolio.items())
    ]
    lines += ["", style_text("Final balance", colour=Style.BRIGHT, emoji="💰")]
    for (broker, currency), amount in totals.balance.items():
        lines.append(f"{bul}{broker}: {round_decimal(amount, 2)} ({currency})")
    # Withholding can arrive without income in the same run, so taxed
    # symbols are listed even when no dividend was paid. A tax-only
    # entry whose withholding rounds to 0.00, or is a net refund, has
    # nothing to display, so it is left out entirely.
    keys = list(totals.dividends)
    keys += [key for key in totals.dividends_tax if key not in totals.dividends]
    dividend_lines = []
    for symbol, currency in keys:
        amount = totals.dividends.get((symbol, currency), Decimal(0))
        tax = round_decimal(
            -totals.dividends_tax.get((symbol, currency), Decimal(0)), 2
        )
        if (symbol, currency) not in totals.dividends and tax <= 0:
            continue
        tax_str = f", excluding {tax} taxed at source" if tax > 0 else ""
        left_out = round_decimal(
            -totals.dividends_tax_left_out.get((symbol, currency), Decimal(0)), 2
        )
        # The warnings say this tax is left out of the report, so a total
        # that counts it names it, or the two would contradict each other.
        if tax_str and left_out > 0:
            tax_str += f"; {left_out} withheld is left out of the report"
        elif tax_str and left_out < 0:
            tax_str += f"; {-left_out} refunded is left out of the report"
        dividend_lines.append(
            f"{bul}{symbol}: {round_decimal(amount, 2)}{tax_str} ({currency})"
        )
    if dividend_lines:
        lines += ["", style_text("Dividends", colour=Style.BRIGHT, emoji="💵")]
        lines += dividend_lines
    if totals.interests:
        lines += ["", style_text("Interest", colour=Style.BRIGHT, emoji="🏦")]
        for (broker, currency), amount in totals.interests.items():
            lines.append(f"{bul}{broker}: {round_decimal(amount, 2)} ({currency})")
    if totals.interest_taxes:
        lines += ["", style_text("Interest taxes", colour=Style.BRIGHT, emoji="🧾")]
        for (broker, currency), amount in totals.interest_taxes.items():
            lines.append(f"{bul}{broker}: {round_decimal(-amount, 2)} ({currency})")
    if totals.misc_incomes:
        lines += [
            "",
            style_text("Miscellaneous income", colour=Style.BRIGHT, emoji="🎁"),
        ]
        for (symbol, currency), amount in totals.misc_incomes.items():
            lines.append(f"{bul}{symbol}: {round_decimal(amount, 2)} ({currency})")
    return "\n".join(lines) + "\n\n"


def render_text(report: CapitalGainsReport, income: Decimal | None = None) -> str:
    """Return the report as printed to the terminal.

    `income` is the year's income before the Personal Allowance, without the
    dividends and interest in the report, when the user gave it.
    """
    return (
        _render_portfolio(report)
        + "\n"
        + _render_disposals(report)
        + _render_tax_summary(report, income)
        + _render_excess_reported_income(report)
        + _render_spouse_transfers(report)
        + _render_gifts(report)
    )


def _render_portfolio(report: CapitalGainsReport) -> str:
    """Render the holdings still open at the end of the reporting period."""
    bul = bullet(sys.stdout)
    portfolio_label = (
        report.period_label() or f"{report.tax_year}/{report.tax_year + 1} tax year"
    )
    out = (
        style_text(
            f"Portfolio at the end of {portfolio_label}",
            colour=Style.BRIGHT,
            emoji="📈",
        )
        + "\n"
    )
    held = [entry for entry in report.portfolio if entry.quantity > 0]
    if not held:
        out += f"{bul}(none)\n"
    for entry in sorted(held, key=lambda entry: entry.symbol):
        unrealized_gains_str = (
            entry.unrealized_gains_str() if report.show_unrealized_gains else ""
        )
        out += f"{bul}{entry!s}{unrealized_gains_str}\n"
    return out


def _render_disposals(report: CapitalGainsReport) -> str:
    """Render each disposal and the matches that priced it.

    The figures are the PDF's: proceeds are gross and each cost includes the
    line's share of the sale fees, so every line reads proceeds - cost = gain.
    """
    disposals = [
        (day.date, event)
        for day in build_report_view(report).days
        for event in day.events
        if event.is_disposal
    ]
    if not disposals:
        return ""
    rows = {
        event.number: [_match_row(line) for line in event.lines]
        for _, event in disposals
    }
    # One shared column per figure across the whole list, like the summary.
    widths = [
        max(len(row[column]) for event_rows in rows.values() for row in event_rows)
        for column in range(5)
    ]
    out = (
        style_text(
            f"Disposals in {_period(report)} (costs include sale fees)",
            colour=Style.BRIGHT,
            emoji="🧾",
        )
        + "\n"
    )
    for date, event in disposals:
        assert event.gain is not None
        outcome = f"{'loss' if event.gain < 0 else 'gain'} {_pounds(abs(event.gain))}"
        if event.outcome is Outcome.CLOGGED_LOSS:
            # Kept out of Loss in the summary, as the Gifts section explains.
            outcome += " (clogged)"
        out += (
            f"  {event.number}. {date} {event.symbol}: "
            f"{_DISPOSAL_VERBS[event.kind]} {exact_str(event.quantity)}, "
            f"{outcome}\n"
        )
        for rule, units, proceeds, cost, gain in rows[event.number]:
            out += (
                f"       {rule:<{widths[0]}}   {units:>{widths[1]}}   "
                f"{proceeds:>{widths[2]}} - {cost:>{widths[3]}} = "
                f"{gain:>{widths[4]}}\n"
            )
    return out + "\n"


def _match_row(line: LineView) -> tuple[str, str, str, str, str]:
    """Return one match's label, units, proceeds, cost and gain."""
    assert line.proceeds is not None
    assert line.cost is not None
    assert line.gain is not None
    rule = line.rule.capitalize()
    if line.bnb_date is not None:
        rule += f" {line.bnb_date}"
    elif line.pool_average is not None:
        rule += f" at {_pounds(line.pool_average)}/unit"
    return (
        rule,
        exact_str(line.quantity),
        _pounds(line.proceeds),
        _pounds(line.cost),
        # A loss under half a penny rounds to a negative zero.
        _pounds(line.gain or Decimal(0)),
    )


def _period(report: CapitalGainsReport) -> str:
    """Return the reporting period as the section headings name it."""
    return report.period_label() or f"{report.tax_year}/{report.tax_year + 1}"


def _render_tax_summary(report: CapitalGainsReport, income: Decimal | None) -> str:
    """Render the capital gains, dividends and interest summary."""
    out = (
        style_text(
            f"Tax summary for {_period(report)}",
            colour=Style.BRIGHT,
            emoji="🧮",
        )
        + "\n"
    )
    groups = _summary_rows(report, income)
    # Right-align values on one shared column across the whole summary so
    # the decimal points line up.
    label_width = max(len(label) for _, rows, _ in groups for label, _ in rows) + 1
    value_width = max(len(value) for _, rows, _ in groups for _, value in rows)
    for title, rows, notes in groups:
        out += f"\n{style_text(title, colour=Style.BRIGHT)}\n"
        for label, value in rows:
            line = f"  {label + ':':<{label_width}} {value:>{value_width}}"
            if label in {"Total gain", "Taxable gain"}:
                # The headline figures of the whole report.
                line = style_text(line, colour=Style.BRIGHT)
            out += f"{line}\n"
        for note in notes:
            out += f"{note}\n"
    return out


def _summary_rows(
    report: CapitalGainsReport, income: Decimal | None
) -> list[tuple[str, list[tuple[str, str]], list[str]]]:
    """Return the tax summary as (title, label/value rows, notes) groups."""
    capital: list[tuple[str, str]] = [
        ("Disposals", str(report.disposal_count)),
        ("Disposal proceeds", _pounds(report.disposal_proceeds)),
        ("Allowable costs", _pounds(report.allowable_costs)),
        ("Gain", _pounds(report.capital_gain)),
        ("Loss", _pounds(-report.capital_loss)),
        *(
            [("Losses on gifts", _pounds(-report.gift_loss))]
            if report.gift_loss
            else []
        ),
        *(
            [
                ("Exempt disposals", str(report.exempt_disposal_count)),
                (
                    "Exempt disposal proceeds",
                    _pounds(report.exempt_disposal_proceeds),
                ),
            ]
            if report.exempt_disposal_count
            else []
        ),
        ("Total gain", _pounds(report.total_gain())),
    ]
    capital_notes: list[str] = []
    if report.capital_gain_allowance is not None:
        capital.append(("Taxable gain", _pounds(report.taxable_gain())))
        tax_rows, tax_notes = _capital_gains_tax(
            report, report.capital_gain_allowance, income
        )
        capital += tax_rows
        capital_notes += tax_notes
    else:
        capital_notes.append(
            "WARNING: cgt-calc does not know the annual exempt amount for "
            f"{report.tax_year}/{report.tax_year + 1}, so Taxable gain and any tax "
            "estimate are left out. Update cgt-calc, or take the amount from "
            "GOV.UK and work out the taxable gain yourself."
        )
    if report.costs_include_estimated_eri():
        capital_notes.append(
            "Allowable costs include excess reported income estimated at the "
            "period-end rate. Run cgt-calc again on or after its distribution date "
            "for the final figures."
        )
    if report.show_unrealized_gains:
        capital.append(("Unrealized gains", _pounds(report.total_unrealized_gains())))
        if any(h.unrealized_gains is None for h in report.portfolio):
            capital_notes.append(
                "WARNING: Some unrealized gains couldn't be calculated."
                " Take a look at the symbols with unknown unrealized gains"
                " above and factor in their prices."
            )

    dividends: list[tuple[str, str]] = [
        ("Proceeds", _pounds(report.total_dividends_amount())),
    ]
    if report.dividend_allowance is not None:
        dividends.append(("Tax-free allowance", _pounds(report.dividend_allowance)))
    taxable_dividends = report.taxable_dividends()
    if taxable_dividends is not None:
        dividends.append(("Taxable proceeds", _pounds(taxable_dividends)))
    dividend_notes: list[str] = []
    if report.explains_dividend_tax_credit():
        dividend_notes.append(
            "Most dividends before 6 April 2016 carried a tax credit, so cgt-calc "
            "does not work out the taxable amount. Use your dividend vouchers and "
            "HMRC's guidance on tax credits."
        )
    if report.eri_income_is_estimated(is_interest=False):
        dividend_notes.append(_ESTIMATED_ERI_INCOME.format("Proceeds"))

    interest: list[tuple[str, str]] = [
        ("UK proceeds", _pounds(report.total_uk_interest)),
        ("Foreign proceeds", _pounds(report.total_foreign_interest)),
        ("Tax paid", _pounds(report.total_interest_tax)),
    ]
    interest_notes: list[str] = (
        [_ESTIMATED_ERI_INCOME.format("Foreign proceeds")]
        if report.eri_income_is_estimated(is_interest=True)
        else []
    )

    groups = [
        ("Capital gains", capital, capital_notes),
        ("Dividends", dividends, dividend_notes),
        ("Interest", interest, interest_notes),
    ]
    if report.total_misc_income:
        groups.append(
            (
                "Miscellaneous income",
                [("Proceeds", _pounds(report.total_misc_income))],
                [_TRADING_ALLOWANCE_NOTE]
                if report.explains_trading_allowance()
                else [],
            )
        )
    return groups


# A note under the miscellaneous income, which the PDF template repeats.
_TRADING_ALLOWANCE_NOTE = (
    f"The £{TRADING_ALLOWANCE:,} trading allowance covers trading and miscellaneous "
    f"income together. If that income is £{TRADING_ALLOWANCE:,} or less in all, it "
    "does not need to be reported."
)

# A note under a total that includes ERI income at a stand-in rate.
_ESTIMATED_ERI_INCOME = (
    "{} include excess reported income estimated at the period-end rate, marked below."
)


def _rates_on(date: dt.date) -> tuple[int, int]:
    """Return the basic and higher Capital Gains Tax rates on a day's disposals."""
    return next(
        (basic, higher)
        for start, basic, higher in reversed(CAPITAL_GAINS_TAX_RATES)
        if start <= date
    )


_HIGHEST_RATE_FIRST = (
    "Losses and the annual exempt amount are deducted from the gains taxed at the "
    "highest rate first."
)


def _pounds(amount: Decimal) -> str:
    """Return an amount as the terminal report prints it."""
    return f"£{round_decimal(amount, 2):,}"


def _charged_by_rate(
    taxable: dict[tuple[int, int], Decimal], band: Decimal
) -> dict[int, Decimal]:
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
    return {rate: amount for rate, amount in charged.items() if amount}


def _tax(charged: dict[int, Decimal]) -> Decimal:
    """Return the tax on amounts charged at each rate."""
    return sum((amount * rate for rate, amount in charged.items()), Decimal(0)) / 100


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


def _estimated_tax(
    report: CapitalGainsReport,
    taxable: dict[tuple[int, int], Decimal],
    income: Decimal,
    *,
    rates_changed: bool,
) -> tuple[str, list[str]]:
    """Return the tax for the user's income, and the notes on how it was reached."""
    allowance = PERSONAL_ALLOWANCES[report.tax_year]
    limit = BASIC_RATE_LIMITS[report.tax_year]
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
        Decimal(0), income + dividends + interest + misc_income - allowance
    )
    band = max(Decimal(0), limit - taxable_income)
    charged = _charged_by_rate(taxable, band)

    added = [
        f"{_pounds(amount)} {name}"
        for name, amount in (
            ("dividends", dividends),
            ("interest", interest),
            ("miscellaneous income", misc_income),
        )
        if amount
    ]
    source = f"Income {_pounds(income)}"
    if added:
        listed = (
            f"{', '.join(added[:-1])} and {added[-1]}" if len(added) > 1 else added[0]
        )
        source += f", plus {listed} from these files,"
    if band:
        notes = [
            (
                f"{source.removesuffix(',')}, less the £{allowance:,} Personal "
                f"Allowance: taxable income {_pounds(taxable_income)}, which leaves "
                f"{_pounds(band)} of the £{limit:,} basic rate limit unused."
            )
        ]
    else:
        # The allowance shrinks above £100,000, so only its most is stated.
        notes = [
            (
                f"{source} less the Personal Allowance (£{allowance:,} at most) is "
                f"£{limit:,} or more, so none of the basic rate limit is unused."
            )
        ]
    if trading_allowance:
        notes.append(
            f"{_pounds(trading_allowance)} of miscellaneous income is not added, "
            f"as the £{TRADING_ALLOWANCE:,} trading allowance covers it. If you use "
            "the allowance on other income, or deduct expenses instead, add it to "
            "--income."
        )
    if report.explains_dividend_tax_credit():
        notes.append(
            "Dividends before 6 April 2016 are not added: include their taxable "
            "amount in --income."
        )
    (rate, amount), *rest = sorted(charged.items())
    parts = [
        f"{_pounds(amount)} is taxed at {rate}%",
        *(f"{_pounds(amount)} at {rate}%" for rate, amount in rest),
    ]
    listed = f"{', '.join(parts[:-1])} and {parts[-1]}" if rest else parts[0]
    notes.append(f"Of the taxable gain, {listed}.")
    if rates_changed:
        notes.append(
            "Losses, the annual exempt amount and the unused part of the limit are "
            "set against the gains where they save the most tax."
            if band
            else _HIGHEST_RATE_FIRST
        )
    return _pounds(_tax(charged)), notes


def _capital_gains_tax(
    report: CapitalGainsReport, allowance: Decimal, income: Decimal | None
) -> tuple[list[tuple[str, str]], list[str]]:
    """Return the rows and notes for the tax on a full year's taxable gain.

    The rate depends on taxable income. Without the user's income the tax is
    given at the basic and at the higher rate, with who pays each; the tax due
    lies between the two. With it, one figure is given.
    """
    if report.period_start is not None or report.taxable_gain() == 0:
        return [], []
    gains: dict[tuple[int, int], Decimal] = defaultdict(Decimal)
    for date, gain in report.gains_by_date.items():
        gains[_rates_on(date)] += gain
    taxable = _taxable_by_rates(gains, allowance - report.capital_loss)
    # At the higher rates none of the basic rate band is unused.
    higher_tax = _pounds(_tax(_charged_by_rate(taxable, Decimal(0))))
    left_out = (
        "gains that are not in the files you supplied, losses brought forward and "
        "reliefs. See "
    )
    estimate = (
        f"The tax is an estimate: it leaves out {left_out}"
        "https://cgt-calc.uk/tax-estimates/#what-the-estimates-leave-out"
    )
    # The part of the taxable gain whose rate depends on income.
    banded = sum(
        (left for (basic, higher), left in taxable.items() if basic != higher),
        Decimal(0),
    )
    if not banded:
        # All of it is taxed at one rate whatever the income.
        rate = next(basic for (basic, _), left in taxable.items() if left)
        return [(f"Tax at {rate}%", higher_tax)], [estimate]

    year_end = get_tax_year_end(report.tax_year)
    opening = _rates_on(get_tax_year_start(report.tax_year))
    closing = _rates_on(year_end)
    change = next(
        f"{start.day} {start:%B %Y}"
        for start, _, _ in reversed(CAPITAL_GAINS_TAX_RATES)
        if start <= year_end
    )
    limit = f"£{BASIC_RATE_LIMITS[report.tax_year]:,}"
    # Gains taxed at one rate whatever the income do not use the limit
    # (F(No. 2)A 2010 Sch 1 para 18), so only the rest is set against it.
    single_rate = any(
        left for (basic, higher), left in taxable.items() if basic == higher
    )
    before_change = (
        f"Gains before {change} are taxed at {opening[0]}% whatever your income "
        f"and do not count towards the {limit}."
    )
    if income is not None:
        tax, notes = _estimated_tax(
            report, taxable, income, rates_changed=opening != closing
        )
        if single_rate:
            notes.append(before_change)
        notes.append(
            f"The tax leaves out {left_out}"
            "https://cgt-calc.uk/tax-estimates/#estimate-the-tax-from-your-income"
        )
        return [("Estimated tax", tax)], notes

    # At the basic rates all of the taxable gain fits within the band.
    basic_tax = _pounds(_tax(_charged_by_rate(taxable, report.taxable_gain())))
    basic, higher = (
        f"{before}%" if before == after else f"{before}%, or {after}% from {change}"
        for before, after in zip(opening, closing, strict=True)
    )
    tax_year = f"{report.tax_year}/{report.tax_year + 1}"
    counted = that = "the taxable gain"
    if single_rate:
        that = f"that {_pounds(banded)}"
        counted = f"the {_pounds(banded)} of taxable gain made from {change}"
    notes = [
        (
            f"Basic rate ({basic}): your taxable income for {tax_year} plus {counted} "
            f"is {limit} or less."
        ),
        f"Higher rate ({higher}): your taxable income for {tax_year} is {limit} or more.",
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
    if opening != closing:
        notes.append(_HIGHEST_RATE_FIRST)
    if single_rate:
        notes.append(before_change)
    added = (
        "the interest"
        if report.dividends_carry_tax_credit
        else "the dividends and interest"
    )
    notes += [
        (
            f"To get a single figure, add --income with your income for {tax_year} "
            "before the Personal Allowance, such as the pay on your P60. cgt-calc "
            f"adds {added} in these files."
        ),
        estimate,
    ]
    return [("Tax at basic rate", basic_tax), ("Tax at higher rate", higher_tax)], notes


def _render_excess_reported_income(report: CapitalGainsReport) -> str:
    """Render the excess reported income section, empty when there is none."""
    eris = list(
        report._filter_calculation_log(  # noqa: SLF001
            report.calculation_log_yields,
            RuleType.EXCESS_REPORTED_INCOME_DISTRIBUTION,
        )
    )
    if not eris:
        return ""
    bul = bullet(sys.stdout)
    out = "\n" + style_text("Excess Reported Income", colour=Style.BRIGHT) + "\n"
    for item in eris:
        assert item.eris
        assert len(item.eris) == 1
        eri = item.eris[0]
        dist_type = "interest" if eri.is_interest else "dividend"
        estimated = (
            f", estimated at the period-end rate until {eri.distribution_date}"
            if eri.provisional_rate
            else ""
        )
        out += f"{bul}{eri.symbol}: {_pounds(item.amount)} "
        out += f"(included as {dist_type}{estimated})\n"
    return out


def _render_spouse_transfers(report: CapitalGainsReport) -> str:
    """Render the no gain/no loss transfers, empty when there are none."""
    transfer_prefix = "transfer-to-spouse$"
    transfers = sorted(
        (
            (date_index, key, entry_list)
            for date_index, symbol_dict in report.calculation_log.items()
            for key, entry_list in symbol_dict.items()
            if key.startswith(transfer_prefix)
        ),
        key=lambda transfer: (transfer[0], transfer[1]),
    )
    if not transfers:
        return ""
    bul = bullet(sys.stdout)
    out = "\n" + style_text("Transferred to spouse", colour=Style.BRIGHT) + "\n"
    out += (
        "  No gain/no loss; the base cost below passes to the recipient"
        " (TCGA 1992 s58).\n"
        "  Give them the RAW row shown under each transfer: it records the"
        " shares arriving at that cost in their own report.\n"
        # A RAW header can list its columns in any order, and a row pasted in
        # this one under it would be read wrongly without error.
        "  In an existing RAW file, put each value under its column in the order"
        " of that file's header, with a blank cell for any other column. A new"
        " RAW file starts with this header line:\n"
        f"    {RAW_HEADER_LINE}\n"
    )
    for date_index, key, entry_list in transfers:
        symbol = key[len(transfer_prefix) :]
        quantity = sum((e.quantity for e in entry_list), Decimal(0))
        base_cost = sum((e.allowable_cost for e in entry_list), Decimal(0))
        out += (
            f"{bul}{date_index}: {symbol} "
            f"{strip_zeros(quantity)} units, base cost {_pounds(base_cost)}\n"
            f"    {date_index},TRANSFER_FROM_SPOUSE,{symbol},"
            f"{exact_str(quantity)},{exact_str(base_cost / quantity)},"
            "0.00,GBP\n"
        )
    return out


def _render_gifts(report: CapitalGainsReport) -> str:
    """Render the disposals made as gifts, empty when there are none."""
    gift_prefixes = ("gift$", "gift-unconnected$")
    gifts = sorted(
        (
            (date_index, key, entry_list)
            for date_index, symbol_dict in report.calculation_log.items()
            for key, entry_list in symbol_dict.items()
            if key.startswith(gift_prefixes)
        ),
        key=lambda gift: (gift[0], gift[1]),
    )
    if not gifts:
        return ""
    bul = bullet(sys.stdout)
    out = "\n" + style_text("Gifts at market value", colour=Style.BRIGHT) + "\n"
    out += (
        "  Disposals at market value (TCGA 1992 s17), before any relief."
        " A loss on a gift to a connected\n"
        "  person (GIFT) is clogged: kept out of Loss and Total gain, usable"
        " only against gains on disposals\n"
        "  to the same person while still connected (s18(3)). Keep a"
        " separate record of it. A loss on a gift\n"
        "  to anyone else (GIFT_UNCONNECTED) counts in Loss.\n"
    )
    for date_index, key, entry_list in gifts:
        clogged = key.startswith("gift$")
        symbol = key.split("$", 1)[1]
        quantity = sum((e.quantity for e in entry_list), Decimal(0))
        market_value = sum((e.amount + e.fees for e in entry_list), Decimal(0))
        gain = sum((e.gain for e in entry_list), Decimal(0))
        if gain < 0:
            outcome = f"loss {_pounds(-gain)}"
            if clogged:
                outcome += " (clogged)"
        else:
            outcome = f"gain {_pounds(gain)}"
        out += (
            f"{bul}{date_index}: {symbol} {strip_zeros(quantity)} units, "
            f"market value {_pounds(market_value)}, {outcome}\n"
        )
    return out
