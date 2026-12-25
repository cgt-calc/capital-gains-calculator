"""Tests for the dividend section of the first pass report."""

from decimal import Decimal

import pytest

from cgt_calc.cli.render_text import render_first_pass
from cgt_calc.core.ingestion import FirstPassTotals
from cgt_calc.core.model import CurrencyCode

GBP = CurrencyCode("GBP")


def _dividend_lines(
    dividends: dict[tuple[str, CurrencyCode], Decimal],
    dividends_tax: dict[tuple[str, CurrencyCode], Decimal],
) -> list[str]:
    """Render the summary and return its dividend lines."""
    totals = FirstPassTotals(
        balance={},
        dividends=dividends,
        dividends_tax=dividends_tax,
        dividends_tax_left_out={},
        interests={},
        interest_taxes={},
        misc_incomes={},
    )
    lines = render_first_pass(totals, {}).splitlines()
    header = next((i for i, line in enumerate(lines) if "Dividends" in line), None)
    if header is None:
        return []
    section = lines[header + 1 :]
    return section[: section.index("")] if "" in section else section


def test_withholding_without_dividend_is_reported() -> None:
    """Tax withheld on a symbol that paid no dividend still shows up."""
    dividends = {("NDAQ", GBP): Decimal("1.10")}
    dividends_tax = {("NDAQ", GBP): Decimal("-0.17"), ("AAPL", GBP): Decimal("-0.30")}

    lines = _dividend_lines(dividends, dividends_tax)

    assert lines == [
        "  NDAQ: 1.10, excluding 0.17 taxed at source (GBP)",
        "  AAPL: 0.00, excluding 0.30 taxed at source (GBP)",
    ]


def test_sub_half_penny_withholding_is_not_reported() -> None:
    """A withholding that rounds to 0.00 does not produce an empty note."""
    dividends = {("NDAQ", GBP): Decimal("1.10")}
    dividends_tax = {("NDAQ", GBP): Decimal("-0.004")}

    lines = _dividend_lines(dividends, dividends_tax)

    assert lines == ["  NDAQ: 1.10 (GBP)"]


@pytest.mark.parametrize(
    "tax",
    [
        pytest.param(Decimal("-0.004"), id="rounds-to-zero"),
        pytest.param(Decimal("0.30"), id="net-refund"),
        pytest.param(Decimal(0), id="zero"),
    ],
)
def test_undisplayable_tax_without_dividend_prints_no_section(tax: Decimal) -> None:
    """A tax-only entry with nothing to show prints no dividend section."""
    lines = _dividend_lines({}, {("AAPL", GBP): tax})

    assert lines == []
