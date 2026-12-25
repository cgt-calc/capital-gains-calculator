"""The calculation as any program runs it, with no command line around it.

`load` reads the exports, `prepare` runs the first pass over the transactions
and `calculate` the second, which gives the report. Give `load` and `prepare`
the same request, and do not run two loads at once in one process: the Schwab
parser keeps the award prices it read on its class. `inspect` describes files
without calculating, before there is a request.

Nothing here prints a result: progress and warnings go to the log. The one
question is the original ticker of a spin-off with no known source, asked only
when standard input is a terminal. A refusal is a `CgtError`; a file that fails
after its check, such as one deleted meanwhile, can still raise an `OSError`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from .calculator import CapitalGainsCalculator
from .currency_converter import CurrencyConverter
from .current_price_fetcher import CurrentPriceFetcher
from .file_summary import InspectedFile, inspect
from .isin_converter import IsinConverter
from .parsers.broker_registry import BrokerRegistry
from .request import CalculationRequest, check_paths
from .share_prices import SharePrices
from .spin_off_handler import SpinOffHandler

if TYPE_CHECKING:
    from .ingestion import FirstPassTotals
    from .model import BrokerTransaction, CapitalGainsReport, Position

__all__ = [
    "CalculationRequest",
    "InspectedFile",
    "LoadedInputs",
    "PreparedCalculation",
    "calculate",
    "inspect",
    "load",
    "prepare",
]


@dataclass(frozen=True)
class LoadedInputs:
    """The transactions of every input file, in the order they are processed."""

    transactions: list[BrokerTransaction]
    # Holds what loading learned about the ISINs, which the calculation needs.
    isin_converter: IsinConverter


@dataclass(frozen=True)
class PreparedCalculation:
    """The first pass's figures, and the calculator ready for the second pass."""

    calculator: CapitalGainsCalculator
    totals: FirstPassTotals
    # The holdings after the whole history, not only up to the tax year's end.
    portfolio: dict[str, Position]


def load(request: CalculationRequest) -> LoadedInputs:
    """Check every path of the request, then read its exports."""
    check_paths(request, BrokerRegistry.input_options())
    isin_converter = IsinConverter(request.isin_translation_file)
    return LoadedInputs(
        BrokerRegistry.load_all_transactions(request, isin_converter), isin_converter
    )


def prepare(request: CalculationRequest, loaded: LoadedInputs) -> PreparedCalculation:
    """Run the first pass on what `load` returned for this same request.

    Only `load` checks the request's paths. The prices, exchange rates and
    spin-offs are read here, so their files must still be in place.

    The pass converts broker transactions to HMRC transactions, collapsing all
    transactions with the same type within the same day. It also converts
    prices to GBP, validates the data, plans share reorganisations, and
    records dividends, taxes on dividends and interest for the second pass to
    process.
    """
    currency_converter = CurrencyConverter.create(request.exchange_rates_file)
    share_prices = SharePrices(request.prices_file)
    price_fetcher = CurrentPriceFetcher(
        currency_converter, historical_prices_data=share_prices.closing_prices()
    )
    spin_off_handler = SpinOffHandler(request.spin_offs_file)
    period_start, period_end = request.period or (None, None)
    calculator = CapitalGainsCalculator(
        request.tax_year,
        currency_converter,
        loaded.isin_converter,
        price_fetcher,
        spin_off_handler,
        share_prices,
        list(request.interest_fund_tickers),
        cgt_exempt_tickers=list(request.cgt_exempt_tickers),
        balance_check=request.balance_check,
        autoconvert_currency=request.autoconvert_currency,
        calc_unrealized_gains=request.calc_unrealized_gains,
        gifts_to_spouse=request.gifts_to_spouse,
        non_uk_resident_periods=list(request.non_uk_resident_periods),
        period_start=period_start,
        period_end=period_end,
    )
    totals = calculator.prepare_history(loaded.transactions)
    # The second pass starts by giving the calculator an empty portfolio, so
    # this one stays as the first pass left it.
    return PreparedCalculation(calculator, totals, calculator.portfolio)


def calculate(prepared: PreparedCalculation) -> CapitalGainsReport:
    """Run the second pass, which calculates the tax year's capital gains."""
    return prepared.calculator.calculate_capital_gain()
