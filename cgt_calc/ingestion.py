"""First pass: turning broker transactions into HMRC transactions."""

from __future__ import annotations

from collections import Counter, defaultdict
import copy
from dataclasses import dataclass, replace
import datetime as dt
from decimal import Decimal
import logging
import sys
from typing import TYPE_CHECKING

from colorama import Fore, Style

from .const import (
    BALANCE_CHECK_CONTEXT_ROWS,
    ERI_TAX_DATE_DELTA,
    INCOME_IN_TWO_CURRENCIES_DOCS,
    POOLING_RULES_START_DATE,
    PRE_POOLING_REFUSED_ACTIONS,
    REBASING_DATE,
    UK_CURRENCY,
)
from .exceptions import (
    AmountMissingError,
    CalculatedAmountDiscrepancyError,
    CalculationError,
    CurrencyMismatchError,
    InvalidTransactionError,
    IsinMissingError,
    PriceMissingError,
    QuantityMissingError,
    QuantityNotPositiveError,
    SymbolMissingError,
    UnclassifiedGiftError,
    raw_file_to_add_to,
)
from .exchanges import expand_to_legs
from .logging import bullet, style_text
from .model import (
    ActionType,
    BrokerTransaction,
    CalculationType,
    CurrencyCode,
    ExcessReportedIncome,
    ForeignCurrencyAmount,
    HmrcTransactionData,
    OptionDisposalData,
    Position,
    SpinOff,
)
from .parsers.raw import RawTransaction, raw_file_of
from .parsers.vanguard import VanguardTransaction
from .raw_replacements import refuse_unpriced_vests, resolve_raw_brokers
from .rename_planning import (
    connected_names,
    end_name,
    plan_renames,
    reconcile_rename_day,
    rename_day_units,
    rename_pair,
)
from .stock_split_planning import (
    check_known_split,
    known_splits_crossed,
    known_splits_traded,
    plan_stock_splits,
    source_account,
)
from .stock_splits import quantity_sign
from .transaction_log import add_to_list, day_acquisitions
from .util import (
    approx_equal,
    display_str,
    indent_entry,
    normalize_amount,
    round_decimal,
    strip_zeros,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from .calculator_state import CalculatorState
    from .currency_converter import CurrencyConverter
    from .current_price_fetcher import CurrentPriceFetcher
    from .income import IncomeProcessor
    from .isin_converter import IsinConverter
    from .model import DatePeriod, ForeignAmountLog, Isin
    from .share_prices import SharePrices
    from .spin_off_handler import SpinOffHandler
    from .stock_split_planning import KnownSplit

LOGGER = logging.getLogger(__name__)


def _shortfall_cause(raw_file: Path | None) -> str:
    """Say where a history that fails a share-count check usually goes wrong.

    The troubleshooting sections of the broker guides already say so. A
    missing acquisition is the commonest, not the only one: a duplicated
    disposal or a missing split or rename fails the same way, and adding a
    purchase would hide it. Only what a RAW row can state is offered as
    something to add, in the run's RAW file if it reads one. A rename has no
    RAW action, so it is reported instead, for the built-in rename table.
    """
    return (
        "Check that the history includes the purchase, vest or transfer that "
        "acquired the shares and any split or rename since, and that no "
        "disposal appears twice. A purchase, vest or split the exports cannot "
        f"supply can go in {raw_file_to_add_to(raw_file)}, using an action "
        "listed at https://cgt-calc.uk/brokers/raw/#actions-to-use; a rename "
        "cannot: report the old and new tickers so the pair can be added."
    )


def get_amount_or_fail(transaction: BrokerTransaction) -> Decimal:
    """Return the transaction amount or raise an error if missing."""
    amount = transaction.amount
    if amount is None:
        # A RAW file has no amount column: name the blank cell it comes from.
        if isinstance(transaction, RawTransaction):
            if transaction.price is None:
                raise PriceMissingError(transaction)
            raise QuantityMissingError(transaction)
        raise AmountMissingError(transaction)
    return amount


def get_symbol_or_fail(transaction: BrokerTransaction) -> str:
    """Return the transaction symbol or raise an error if missing."""
    symbol = transaction.symbol
    if symbol is None:
        raise SymbolMissingError(transaction)
    return symbol


def get_quantity_or_fail(transaction: BrokerTransaction) -> Decimal:
    """Return the transaction quantity or raise an error if missing."""
    quantity = transaction.quantity
    if quantity is None:
        raise QuantityMissingError(transaction)
    return quantity


# Amount difference can be caused by rounding errors in the price.
# Schwab rounds down the price to 4 decimal places
#  so that the error in amount can be more than $0.01.
# For example:
# 500 shares of FOO sold at $100.00016 with $1.23 fees.
# "01/01/2024,"Sell","FOO","FOO","500","$100.0001","$1.23","$49,998.85"
# calculated_amount = 500 * 100.0001 - 1.23 = 49998.82
# amount_on_record = 49998.85 vs calculated_amount = 49998.82
def _approx_equal_price_rounding(
    amount_on_record: Decimal,
    quantity_on_record: Decimal,
    price_on_record: Decimal,
    fees_on_record: Decimal,
    calculation_type: CalculationType,
) -> bool:
    calculated_amount = Decimal(0)
    calculated_price = Decimal(0)
    if calculation_type is CalculationType.ACQUISITION:
        calculated_amount = Decimal(-1) * (
            quantity_on_record * price_on_record + fees_on_record
        )
        calculated_price = (
            Decimal(-1) * amount_on_record - fees_on_record
        ) / quantity_on_record
    elif calculation_type is CalculationType.DISPOSAL:
        calculated_amount = quantity_on_record * price_on_record - fees_on_record
        calculated_price = (amount_on_record + fees_on_record) / quantity_on_record
    in_acceptable_range = abs(calculated_price - price_on_record) < Decimal("0.0001")
    LOGGER.debug(
        "Price calculated_price %.6f vs price_on_record %s in %s",
        calculated_price,
        price_on_record,
        "acceptable range" if in_acceptable_range else "error",
    )
    if in_acceptable_range:
        return True
    accptable_amount = approx_equal(amount_on_record, calculated_amount)
    LOGGER.debug(
        "Amount amount_on_record %.6f vs calculated_amount %s in %s",
        amount_on_record,
        calculated_amount,
        "acceptable range" if accptable_amount else "error",
    )
    return accptable_amount


def _refuse_unsupported_history(transaction: BrokerTransaction) -> None:
    """Refuse a row the share pooling rules from 6 April 2008 cannot price."""
    if transaction.date < REBASING_DATE:
        raise CalculationError(
            f"Cannot use the transaction on {transaction.date}: shares held on "
            "6 April 1982 are pooled at their 31 March 1982 market value, which "
            "this calculator cannot know, so a history reaching that far back "
            f"is not supported.\n{transaction}"
        )
    if (
        transaction.date < POOLING_RULES_START_DATE
        and transaction.action in PRE_POOLING_REFUSED_ACTIONS
    ):
        raise CalculationError(
            f"Cannot use the {transaction.action} on {transaction.date}: it "
            "disposes of shares or changes their cost before 6 April 2008, when "
            "different share matching rules applied, and those rules decide "
            "which shares were left. This calculator does not implement them. "
            f"Replace the rows for {transaction.symbol or 'this holding'} before "
            "that date with one GBP BUY dated 5 April 2008 for the shares you "
            "still held, at their total allowable cost in sterling without "
            "indexation, each purchase converted at its own date's exchange "
            f"rate.\n{transaction}"
        )


def _first_history_date(
    transactions: list[BrokerTransaction],
) -> dt.date | None:
    """Return the earliest date, refusing a row the pooling rules cannot price."""
    for transaction in transactions:
        _refuse_unsupported_history(transaction)
    return min((t.date for t in transactions), default=None)


def _dividend_in_two_currencies(
    symbol: str, first: BrokerTransaction, second: BrokerTransaction
) -> CalculationError:
    """Name a dividend whose two rows are in currencies that cannot be added.

    With GBP one of them, only the option being off refuses, so passing it is
    the fix. Between two foreign currencies the option does not help.
    """
    if UK_CURRENCY in {first.currency, second.currency}:
        advice = (
            "If they are separate payments of this dividend, such as one to "
            "each of two accounts, pass --autoconvert-currency to add them "
            "together in pounds."
        )
    else:
        advice = (
            "--autoconvert-currency combines GBP with one foreign currency; it "
            "does not convert between foreign currencies. Report these rows in "
            "one currency."
        )
    return CalculationError(
        "Cannot combine amounts in different currencies: "
        f"{first.currency} and {second.currency}. The {symbol} dividend on "
        f"{second.date} is reported in both:\n{first}\n{second}\n"
        f"{advice} See {INCOME_IN_TWO_CURRENCIES_DOCS}"
    )


def _refuse_negative_price(transaction: BrokerTransaction) -> None:
    """Refuse a purchase or sale whose price per share is below zero.

    No export can mean one; it is a sign typed the wrong way round, and it
    would turn proceeds or a cost negative. Zero stays allowed for free
    shares, spin-off rows and some vests.
    """
    if transaction.price is not None and transaction.price < 0:
        raise InvalidTransactionError(
            transaction,
            "A share price cannot be negative. Enter the price per share as a "
            "positive number.",
        )


def _match_gifts_to_rows(
    gifts: list[tuple[int, list[Decimal]]],
    available: Counter[Decimal],
    position: int = 0,
) -> bool:
    """Give every gift one of its readings without overdrawing any row count.

    First come, first served strands a gift whose only remaining reading
    another gift took, when the other could have read differently and both
    would have fitted. So try the alternatives: depth-first over the gifts,
    at most two readings each, undoing a choice that leads nowhere. Returns
    whether every gift found a row; on failure `available` is left as it was.
    """
    if position == len(gifts):
        return True
    _, readings = gifts[position]
    for reading in readings:
        if available[reading] > 0:
            available[reading] -= 1
            if _match_gifts_to_rows(gifts, available, position + 1):
                return True
            available[reading] += 1
    return False


@dataclass(frozen=True)
class FirstPassTotals:
    """Running totals the first pass reports at the end.

    `dividends`, `dividends_tax`, `dividends_tax_left_out` and `misc_incomes`
    are keyed by (symbol, currency); the rest by (broker, currency).
    `dividends_tax_left_out` is the part of `dividends_tax` that no dividend
    could claim, which the report leaves out.
    """

    balance: dict[tuple[str, CurrencyCode], Decimal]
    dividends: dict[tuple[str, CurrencyCode], Decimal]
    dividends_tax: dict[tuple[str, CurrencyCode], Decimal]
    dividends_tax_left_out: dict[tuple[str, CurrencyCode], Decimal]
    interests: dict[tuple[str, CurrencyCode], Decimal]
    interest_taxes: dict[tuple[str, CurrencyCode], Decimal]
    misc_incomes: dict[tuple[str, CurrencyCode], Decimal]


class TransactionIngester:
    """Records broker transactions as HMRC acquisitions, disposals and income."""

    def __init__(
        self,
        state: CalculatorState,
        income: IncomeProcessor,
        currency_converter: CurrencyConverter,
        isin_converter: IsinConverter,
        price_fetcher: CurrentPriceFetcher,
        spin_off_handler: SpinOffHandler,
        share_prices: SharePrices,
        interest_fund_tickers: list[str],
        *,
        balance_check: bool,
        autoconvert_currency: bool = False,
        gifts_to_spouse: bool = False,
        non_uk_resident_periods: list[DatePeriod] | None = None,
        date_in_tax_year: Callable[[dt.date], bool],
    ):
        """Create transaction ingester object."""
        self.history = state.history
        self.run = state.run
        # Kept whole only to hand on to plan_stock_splits().
        self.state = state
        self.income = income
        self.currency_converter = currency_converter
        self.isin_converter = isin_converter
        self.price_fetcher = price_fetcher
        self.spin_off_handler = spin_off_handler
        self.share_prices = share_prices
        self.interest_fund_tickers = interest_fund_tickers
        self.balance_check = balance_check
        self.autoconvert_currency = autoconvert_currency
        self.gifts_to_spouse = gifts_to_spouse
        self.non_uk_resident_periods = non_uk_resident_periods or []
        self.date_in_tax_year = date_in_tax_year
        # The day of the run, which decides whether the distribution date of
        # excess reported income has come and so which rate converts it.
        self.today = dt.datetime.now().date()
        # The RAW file the run reads, named by errors that say where to add a
        # row. Set from the history by prepare_history().
        self.raw_file: Path | None = None
        # The tickers of rows from any input but Vanguard. Set by
        # prepare_history().
        self.non_vanguard_symbols: set[str] = set()
        # The run's rows by date, which a refused sale reads to find the
        # purchases written below it. Set by prepare_history().
        self.days: dict[dt.date, list[BrokerTransaction]] = {}

    def _nothing_held(
        self,
        action: str,
        symbol: str,
        transaction: BrokerTransaction,
        cover: str = "",
    ) -> str:
        """Say that a disposal found no holding, and the usual cause.

        ``action`` places the shares in its verb phrase, as in
        ``"transfer {} to a spouse"``. No count is stated: the check runs
        before the quantity is validated. ``cover`` is what
        `_covered_lower_down` says about the sale, if anything.
        """
        return (
            f"Tried to {action.format(symbol)} on {transaction.date}, but no "
            f"{symbol} is held. {cover}{_shortfall_cause(self.raw_file)}"
        )

    def _shortfall(
        self,
        action: str,
        symbol: str,
        transaction: BrokerTransaction,
        wanted: Decimal,
        held: Decimal,
        cover: str = "",
    ) -> str:
        """Say what a disposal asked for, what was held, and the usual cause."""
        shares = f"{display_str(wanted)} {symbol}"
        return (
            f"Tried to {action.format(shares)} on {transaction.date}, but the "
            f"holding is {display_str(held)}. {cover}"
            f"{_shortfall_cause(self.raw_file)}"
        )

    def _covered_lower_down(
        self, symbol: str, transaction: BrokerTransaction, held: Decimal
    ) -> str:
        """Point out purchases written below a sale that would cover it.

        A RAW file's rows on one date are the order the trades happened, and
        the holding is checked after each row, so a sale written above the
        purchase that covers it is refused, although the same-day rule would
        match the two (TCGA 1992 s105(1)). The file cannot say whether the
        order is wrong or the sale really came first, so the user is asked to
        check rather than told to move the purchase. Only the sale's own file
        is searched: no other input records the order of a day's rows. On a
        rename day the sale was checked against everything the day acquires,
        as `_available_units` says, so the order is not the cause. A split
        day never gets here: its planning refuses a day that sells more than
        it has.
        """
        source = transaction.source
        if (
            source is None
            or not source.rows_in_time_order
            or source.index is None
            or transaction.quantity is None
            or rename_day_units(self.history, transaction.date, symbol) is not None
        ):
            return ""
        below = [
            (row.source.row, row.quantity)
            for row in self.days[transaction.date]
            if row.action is ActionType.BUY
            and row.symbol == symbol
            and row.quantity is not None
            and row.source is not None
            and row.source.file == source.file
            and row.source.index is not None
            and row.source.index > source.index
        ]
        bought = sum((quantity for _, quantity in below), Decimal(0))
        if not 0 < transaction.quantity <= held + bought:
            return ""
        rows = ", ".join(str(row) for row, _ in below)
        return (
            f"The same file buys {display_str(bought)} {symbol} lower down the "
            f"same date (row{'s' if len(below) > 1 else ''} {rows}), enough to "
            "cover this sale. A RAW file's rows on one date are read in the order "
            "written, as the order the trades happened, and the holding is "
            "checked after each row. Check the order these trades really happened "
            "in. If the purchase came first, write it above the sale. If the sale "
            "came first, keep that order: unless it was a short sale, of shares "
            "not yet held, which cgt-calc does not support, the shares it sold "
            "were already held. "
        )

    def add_acquisition(
        self,
        transaction: BrokerTransaction,
    ) -> None:
        """Record an acquisition in the portfolio and the acquisition list.

        Every figure in money comes from the row's own quantity, price and
        fees. A row that a later reorganisation on the same day has restated
        pools a different number of units for the same money, so only the
        count changes.
        """
        symbol = get_symbol_or_fail(transaction)
        quantity = transaction.quantity
        price = transaction.price

        if quantity is None or quantity <= 0:
            raise QuantityNotPositiveError(transaction)
        _refuse_negative_price(transaction)

        # Add to acquisition_list to apply same day rule
        if transaction.action in {ActionType.STOCK_ACTIVITY, ActionType.REWARD}:
            if price is None:
                price = self.share_prices.get(
                    transaction.date, symbol, transaction.currency
                )
            # The row's fee is taken as an incidental cost of acquisition, such
            # as a cost of transferring the shares (TCGA 1992 s38(1)(a),
            # s38(2), CG15250; for a legatee, s64(1)). Like the fee on a GIFT
            # row, it moves no cash.
            amount = round_decimal(quantity * price + transaction.fees, 2)
        elif transaction.action is ActionType.TRANSFER_FROM_SPOUSE:
            # Shares received from a spouse arrive at the base cost they left
            # with (TCGA 1992 s58, CG22200), which the row states as the price.
            # The recipient's separate incidental acquisition costs are added
            # under s38(1)(a), s38(2).
            # No money moves, so it is pooled the way a vest is.
            if price is None:
                raise PriceMissingError(transaction)
            amount = round_decimal(quantity * price + transaction.fees, 2)
        elif transaction.action is ActionType.SPIN_OFF:
            price, amount = self.handle_spin_off(transaction)
        else:
            if price is None:
                raise PriceMissingError(transaction)

            amount = get_amount_or_fail(transaction)
            calculated_amount = quantity * price + transaction.fees
            if not _approx_equal_price_rounding(
                amount,
                quantity,
                price,
                transaction.fees,
                CalculationType.ACQUISITION,
            ):
                raise CalculatedAmountDiscrepancyError(
                    transaction, -calculated_amount, amount
                )
            amount = -amount

        capital_adjustment, capital_fee_adjustment = self._capital_adjustments_gbp(
            transaction
        )
        source_adjustment = self._capital_adjustments_in_transaction_currency(
            transaction
        )
        quantity = self._pooled_quantity(transaction)
        self.run.portfolio[symbol] += Position(quantity, amount - source_adjustment)

        gbp_amount = (
            self.currency_converter.to_gbp_for(amount, transaction) - capital_adjustment
        )
        added = HmrcTransactionData(
            quantity,
            gbp_amount,
            self.currency_converter.to_gbp_for(transaction.fees, transaction)
            + capital_fee_adjustment,
        )
        record = day_acquisitions(
            self.history.acquisition_list, transaction.date, symbol
        )
        if transaction.action is ActionType.SPIN_OFF:
            # Shares a reorganisation creates are not acquired (TCGA 1992
            # s127), and what they cost is a share of the source pool this
            # pass can only estimate. Kept apart from what the day genuinely
            # acquired, rather than added in for the walk to take back out.
            record.reorganised += added
        else:
            record.purchased += added

    def _available_units(self, symbol: str, date_index: dt.date) -> Decimal | None:
        """Units a decrease may take now, or None when nothing is held.

        On an ordinary day this is the running count. On the day of a share
        reorganisation it is not: the recorded replay puts the day's increases
        and its reconciliation ahead of its decreases, while the merged
        history reaches this pass interleaved. Checking a running count there
        refuses valid histories on both sides — a positive reconciliation
        drains the count before the day's last sale, a negative one holds it
        below zero until the day's purchases land — so the day's whole
        capacity answers instead, which its decreases cannot exceed because
        planning refused a day that closes below zero.

        A day that renames the holding answers the same way, for a reason of
        the same shape: the pool moves where the RENAME row sits, so the name
        a row states holds the shares only on one side of it. What the whole
        holding can give up, across every name the day's renames connect, is
        what its decreases draw on there.
        """
        capacity = self.history.split_day_capacity.get((symbol, date_index))
        if capacity is not None:
            return capacity
        renamed = rename_day_units(self.history, date_index, symbol)
        if renamed is not None:
            return renamed
        if symbol not in self.run.portfolio:
            return None
        return self.run.portfolio[symbol].quantity

    def _provisional_cost(self, symbol: str, quantity: Decimal) -> Decimal:
        """Cost to take out of the first-pass pool for shares leaving it.

        Only bookkeeping, so that later same-symbol rows validate; the second
        pass works the real figure out from the rebuilt pool. On a
        reorganisation day the running count can sit at or below zero here,
        and there is then nothing to apportion.
        """
        position = self.run.portfolio[symbol]
        if position.quantity <= 0:
            return Decimal(0)
        return normalize_amount(position.amount * quantity / position.quantity)

    def _drop_empty_holding(self, symbol: str) -> None:
        """Drop a holding whose running count has just reached zero.

        Which accounts the units came from is deliberately not forgotten
        here. The merged stream's order within a day is not chronology: a
        parser that keeps its export's order within a day can read an
        account's sale ahead of the same-day purchase it drew on, so a running
        count can touch zero on a day the holding never emptied. Forgetting
        the other accounts then lets one account's later split row restate a
        pool that still holds their units. The sources are cleared when a day
        closes with nothing held, in ``_open_transaction_day``.
        """
        if self.run.portfolio[symbol].quantity == 0:
            del self.run.portfolio[symbol]

    @staticmethod
    def _source_is_the_destination_message(
        recorded: str, symbol: str, date_index: dt.date, *, renamed: bool
    ) -> str:
        """Say why a holding cannot be spun off from itself."""
        cause = (
            f"the day renames {recorded} to {symbol} as well, so {symbol} names"
            if renamed
            else f"the spin-offs file gives {symbol} itself as the holding the "
            f"shares came from, so {symbol} would name"
        )
        return (
            f"Cannot compute the spin-off of {symbol} on {date_index}: {cause} "
            "both the holding the shares came from and the one they arrived "
            "in. What a holding was worth that day is read from its ticker, "
            "and that ticker would have to stand for both at once, so there is "
            "no price to read. "
            + (
                "Put the rename on the day it happened, or work "
                if renamed
                else "Name the holding the shares came from in the spin-offs "
                "file, or work "
            )
            + f"{symbol} out by hand (consider professional advice)."
        )

    def _given_price(
        self, symbol: str, date_index: dt.date, *, other_end: str
    ) -> Decimal | None:
        """Return the price this run was given for one end of a reorganisation.

        A day may rename this end, so the price the run was given can sit
        under its other name. The two are one security with one market value,
        so either name answers. Asking only under the spelling this end is
        recorded by would send the run looking the price up instead, under a
        ticker the market need not carry at all - or worse, one it carries for
        somebody else's holding.

        The other end's names are not this end's, the same exclusion
        `_refuse_disagreeing_alias` makes. Where the day's renames leave both
        ends under one name, this end has no other name of its own: every one
        of them is claimed by both ends, which is what
        `_refuse_unattributable_price` refuses. Only the end's own spelling
        answers there.

        Two names disagreeing is still refused, not resolved here. That
        check measures the end's other names against the price this returns,
        so the end's own name answers first: return another's and the end's
        own price becomes the one nothing reads, and the disagreement passes.
        A holding none of whose names was priced gets None, and
        `handle_spin_off` decides whether to look it up.
        """
        renames = self.history.rename_list.get(date_index, {})
        own = connected_names(renames, symbol)
        aliases = () if other_end in own else sorted(own - {symbol})
        for name in (symbol, *aliases):
            known = self.price_fetcher.known_closing_price(name, date_index)
            if known is not None:
                return known
        return None

    def _refuse_disagreeing_alias(
        self,
        symbol: str,
        date_index: dt.date,
        price: Decimal,
        *,
        other_end: str,
    ) -> None:
        """Refuse a second, different price under this end's own other name.

        A day may rename that end, so it has a second name of its own, and the
        two are the same security and should carry one price. Two different
        ones would each give a different answer with nothing to choose
        between them, so a disagreement is refused.

        Every name the day's renames connect to this end is its own, except
        the other end's: a merge back reaches that one, and its price is not
        this end's to be measured against. Sibling names that meet only
        through the other end are its own too - nothing in the rename graph
        tells a second spelling of this holding from a third holding joining
        it, so a price under either contradicts this end's just the same.

        Only prices this run was already given take part. A name the market
        never carried is not looked up, so asking cannot slow a run down or
        fail it.
        """
        renames = self.history.rename_list.get(date_index, {})
        own = connected_names(renames, symbol)
        for alias in sorted(own - {symbol, other_end}):
            known = self.price_fetcher.known_closing_price(alias, date_index)
            if known is not None and known != price:
                raise CalculationError(
                    f"Cannot compute the spin-off of {symbol} on {date_index}: "
                    f"the day's renames make {symbol} and {alias} one holding, "
                    f"and they are priced differently "
                    f"({strip_zeros(price)} and {strip_zeros(known)}). One "
                    "holding has one market value on a day, and that value "
                    "decides how much of the cost the reorganisation carries "
                    "across, so there is no telling what it should be. Correct "
                    f"whichever price is wrong, or work {symbol} out by hand "
                    "(consider professional advice)."
                )

    def _refuse_unattributable_price(
        self,
        recorded: str,
        symbol: str,
        date_index: dt.date,
        src_price: Decimal,
        dst_price: Decimal,
    ) -> None:
        """Refuse a price that could belong to either end of a reorganisation.

        The day's renames can leave the holding the shares came from and the
        one they arrived in ending under a single name. Where they do, a name
        in that group which is neither end's own is claimed by both: a price
        given for it is a third figure for the day, and nothing says which end
        it belongs to. Picking one would let the spin-offs file's spelling
        decide how the cost is split.

        Unless there is nothing to decide. Where the two ends are worth the
        same and the name is priced at that figure too, the day has one
        market value and no reading of it splits the cost differently. That is
        the whole of the exception: matching just one end of two that differ
        proves nothing, because the name may belong to the other, and the
        price it contradicts is the one that would then be used.
        """
        renames = self.history.rename_list.get(date_index, {})
        merged = connected_names(renames, symbol)
        if recorded not in merged:
            return
        settled = src_price == dst_price
        for name in sorted(merged - {recorded, symbol}):
            known = self.price_fetcher.known_closing_price(name, date_index)
            if known is None or (settled and known == src_price):
                continue
            raise CalculationError(
                f"Cannot compute the spin-off of {symbol} on {date_index}: "
                f"the day's renames leave {recorded} and {symbol} under one "
                f"name, and {name} is priced at {strip_zeros(known)} in the "
                "same group. That figure is neither holding's own, so "
                "whether it prices the shares the reorganisation came from "
                "or the ones it created cannot be told, and the two split "
                f"the cost differently. Price {recorded} and {symbol} "
                "themselves, or work this day out by hand (consider "
                "professional advice)."
            )

    def _source_holding_name(self, ticker: str, date_index: dt.date) -> str:
        """Return the name a spin-off's source holding is under right now.

        The spin-offs file records one spelling, and a day that renames the
        source has two. The pool moves where the RENAME row sits, so which of
        them holds it here depends on where the export put that row, which is
        not something the file's author knew. Every name the day's renames
        connect is checked, and the one holding shares answers.

        The recorded spelling stands when nothing is found, so a source that
        really is missing, or one spun off later the same day out of order,
        still reaches the refusal below.
        """
        renames = self.history.rename_list.get(date_index, {})
        reached = connected_names(renames, ticker)
        held = sorted(
            name
            for name in reached
            if self.run.portfolio.get(name, Position()).quantity > 0
        )
        # One name holding shares is the holding. Two means the day merges
        # two of them, which ``_spin_off_pool`` refuses in the second pass
        # with the reason; nothing is gained by guessing between them here.
        return held[0] if len(held) == 1 else ticker

    def _pooled_quantity(self, transaction: BrokerTransaction) -> Decimal:
        """Return the count to pool, in the units in force at the day's end."""
        quantity = transaction.pool_quantity
        if quantity is None:
            raise QuantityMissingError(transaction)
        return quantity

    def handle_spin_off(
        self,
        transaction: BrokerTransaction,
    ) -> tuple[Decimal, Decimal]:
        """Handle spin off transaction.

        Documentation based on the SOLV spin-off from MMM.

        # 1. Determine the Cost Basis (Acquisition Cost) of the SOLV Shares
        In the UK, the cost basis (or acquisition cost) of the new SOLV shares
        received from the spin-off needs to be determined. This is usually done
        by apportioning part of the original cost basis of the MMM shares to
        the new SOLV shares based on their market values at the time of the
        spin-off.

        ## Step-by-Step Allocation
        * Find the Market Values:

        Determine the market value of MMM shares and SOLV shares immediately
        after the spin-off.

        * Calculate the Apportionment:

        Divide the market value of the MMM shares by the total market value of
        both MMM and SOLV shares to find the percentage allocated to MMM.
        Do the same for SOLV shares to find the percentage allocated to SOLV.

        * Allocate the Original Cost Basis:

        Multiply the original cost basis of your MMM shares by the respective
        percentages to allocate the cost basis between the MMM and SOLV shares.

        ## Example Allocation
        * Original Investment:

        Assume you bought 100 shares of MMM at £100 per share, so your total
        cost basis is £10,000.

        * Market Values Post Spin-off:

        Assume the market value of MMM shares is £90 per share and SOLV shares
        is £10 per share immediately after the spin-off.
        The total market value is £90 + £10 = £100.

        * Allocation Percentages:

        Percentage allocated to MMM: 90/100 = 90%
        Percentage allocated to SOLV: 10/100 = 10%

        * Allocate Cost Basis:

        Cost basis of MMM: £10,000 * 0.90 = £9,000
        Cost basis of SOLV: £10,000 * 0.10 = £1,000

        # 2. Determine the Holding Period
        The holding period for the SOLV shares typically includes the holding
        period of the original MMM shares. This means the date you acquired the
        MMM shares will be used as the acquisition date for the SOLV shares.
        """
        symbol = get_symbol_or_fail(transaction)
        quantity = self._pooled_quantity(transaction)

        recorded = self.spin_off_handler.get_spin_off_source(
            symbol, transaction.date, self.run.portfolio
        )
        renames = self.history.rename_list.get(transaction.date, {})
        # Which holding a row is about, rather than which spelling it used.
        holding = end_name(renames, symbol)
        # Only the source's own ticker becoming the destination's overloads
        # it. A destination renamed *into* the source merges after the
        # reorganisation, by which time both have been priced.
        if symbol in {recorded, renames.get(recorded)}:
            raise CalculationError(
                self._source_is_the_destination_message(
                    recorded, symbol, transaction.date, renamed=recorded != symbol
                )
            )
        # One event's shares must all reach the same acquisition record, and
        # that record is kept under the ticker each row states. Rows of one
        # spin-off spelled two ways would be pooled apart and apportioned
        # twice, each from a source the other had already reduced.
        #
        # Only rows of the same event: two holdings can each spin something
        # off into what the day's renames make one holding, and those are two
        # reorganisations, settled separately and pooled together at the day's
        # close.
        split = next(
            (
                spin_off
                for spin_off in self.history.spin_offs[transaction.date]
                if end_name(renames, spin_off.dest) == holding
                and spin_off.dest != symbol
                and end_name(renames, spin_off.source) == end_name(renames, recorded)
            ),
            None,
        )
        if split is not None:
            raise CalculationError(
                f"Cannot compute the spin-off of {symbol} on {transaction.date}: "
                f"the day already spins shares from {recorded} into "
                f"{split.dest}, which its renames make the same holding as "
                f"{symbol}. One reorganisation splits the value of everything "
                "it hands over at once, and these rows are recorded under two "
                "names, so what each is worth cannot be settled separately. "
                "Record the day's spin-off rows for this holding under one "
                f"name, or work {symbol} out by hand (consider professional "
                "advice)."
            )
        ticker = self._source_holding_name(recorded, transaction.date)
        # Nothing to apportion from an empty holding, and no proportion of
        # value to work out either. On a day the source is itself created by
        # a spin-off, this is the first sign the rows are out of order, and
        # it comes before any price is asked for.
        if self.run.portfolio[ticker].quantity == 0:
            raise CalculationError(
                f"{ticker} holds no shares on {transaction.date} when {symbol} "
                f"is spun off from it. If {ticker} is itself spun off that day, "
                f"the input lists the rows out of order: list the spin-off that "
                f"creates {ticker} first. Otherwise the history is missing "
                f"{ticker}'s shares. Do not change the dates."
            )
        # If this holding has already spun something off today, that spin-off
        # was worked out on it before it received these shares, so both its
        # split of value and its estimate are wrong. The order the input
        # lists same-day rows in is all the first pass has to go on.
        already_spun_from = next(
            (
                spin_off
                for spin_off in self.history.spin_offs[transaction.date]
                if end_name(renames, spin_off.source) == holding
            ),
            None,
        )
        if already_spun_from is not None:
            raise CalculationError(
                f"On {transaction.date} {symbol} spins off "
                f"{already_spun_from.dest} and is itself spun off from {ticker}, "
                f"but the input lists the {already_spun_from.dest} spin-off "
                f"first, so it was worked out on {symbol} before {symbol} "
                f"received {ticker}'s shares. List the spin-off that creates "
                f"{symbol} before the one it makes, or work this day out by "
                "hand (consider professional advice). Do not change the dates."
            )
        # Each end is priced under the name that does not move with the
        # RENAME row: the file's name for the source, the row's own for the
        # holding it creates. Reading a price under a name that depends on
        # where the RENAME row landed would let the export's layout decide
        # how much cost carries across.
        dst_price = self._given_price(symbol, transaction.date, other_end=recorded)
        src_price = self._given_price(recorded, transaction.date, other_end=symbol)
        # Both prices given, or both looked up. The cost is split by what the
        # two holdings are worth at these prices, and a looked-up price is in
        # pounds while a given one is in whatever currency it was written in.
        if dst_price is None and src_price is None:
            dst_price = self.price_fetcher.get_closing_price(symbol, transaction.date)
            src_price = self.price_fetcher.get_closing_price(recorded, transaction.date)
        elif dst_price is None or src_price is None:
            priced, unpriced = (
                (recorded, symbol) if dst_price is None else (symbol, recorded)
            )
            raise CalculationError(
                f"Cannot compute the spin-off of {symbol} on {transaction.date}: "
                f"--prices-file gives a price for {priced} but not for "
                f"{unpriced}. The cost is divided in proportion to what the two "
                "holdings were worth at these prices, so both must be in the same "
                "currency, and a price from Yahoo Finance is converted to pounds "
                "while one you enter is not. Add "
                f"{unpriced}'s closing price on {transaction.date} to that file, "
                f"in the same currency as {priced}'s."
            )
        # The wider question first, so that a day whose two ends close under
        # one name is refused for that rather than for whichever of its names
        # happened to be compared.
        self._refuse_unattributable_price(
            recorded, symbol, transaction.date, src_price, dst_price
        )
        self._refuse_disagreeing_alias(
            symbol, transaction.date, dst_price, other_end=recorded
        )
        self._refuse_disagreeing_alias(
            recorded, transaction.date, src_price, other_end=symbol
        )
        dst_amount = quantity * dst_price
        src_amount = self.run.portfolio[ticker].quantity * src_price
        original_src_amount = self.run.portfolio[ticker].amount

        share_of_original_cost = src_amount / (dst_amount + src_amount)
        self.history.spin_offs[transaction.date].append(
            SpinOff(
                dest=symbol,
                source=ticker,
                date=transaction.date,
                quantity=quantity,
                source_price=src_price,
                dest_price=dst_price,
            )
        )

        # What the first pass records for the new holding. It comes from the
        # first-pass pool, which is only an estimate, so the second pass
        # replaces it from the real pool (see process_acquisition). The
        # proportion recorded above is what actually carries the cost across.
        amount = (1 - share_of_original_cost) * original_src_amount
        return amount / quantity, round_decimal(amount, 2)

    def add_disposal(
        self,
        transaction: BrokerTransaction,
    ) -> None:
        """Record a disposal in the portfolio and the disposal list.

        The proceeds are the row's own, worked out from the count and price it
        states. Only the count leaving the pool follows a same-day
        reorganisation.
        """
        symbol = get_symbol_or_fail(transaction)
        quantity = transaction.quantity
        available = self._available_units(symbol, transaction.date)
        if available is None:
            raise InvalidTransactionError(
                transaction,
                self._nothing_held(
                    "sell {}",
                    symbol,
                    transaction,
                    self._covered_lower_down(symbol, transaction, Decimal(0)),
                ),
            )
        if quantity is None or quantity <= 0:
            raise QuantityNotPositiveError(transaction)
        _refuse_negative_price(transaction)
        pooled_quantity = self._pooled_quantity(transaction)
        if available < pooled_quantity:
            raise InvalidTransactionError(
                transaction,
                self._shortfall(
                    "sell {}",
                    symbol,
                    transaction,
                    pooled_quantity,
                    available,
                    self._covered_lower_down(symbol, transaction, available),
                ),
            )

        amount = get_amount_or_fail(transaction)
        price = transaction.price

        self.run.portfolio[symbol] -= Position(pooled_quantity, amount)

        self._drop_empty_holding(symbol)

        if price is None:
            raise PriceMissingError(transaction)
        # A gift to a connected person on the same day is refused (see
        # add_gift); a gift to anyone else folds into this ordinary disposal.
        if self.history.gift_disposals.get((transaction.date, symbol)):
            raise CalculationError(
                self._sale_and_gift_message(symbol, transaction.date)
            )
        calculated_amount = quantity * price - transaction.fees
        if not _approx_equal_price_rounding(
            amount,
            quantity,
            price,
            transaction.fees,
            CalculationType.DISPOSAL,
        ):
            raise CalculatedAmountDiscrepancyError(
                transaction, calculated_amount, amount
            )
        capital_adjustment, capital_fee_adjustment = self._capital_adjustments_gbp(
            transaction
        )
        add_to_list(
            self.history.disposal_list,
            transaction.date,
            symbol,
            pooled_quantity,
            self.currency_converter.to_gbp_for(amount, transaction)
            + capital_adjustment,
            self.currency_converter.to_gbp_for(transaction.fees, transaction)
            + capital_fee_adjustment,
        )
        self.history.sale_days.add((transaction.date, symbol))

    def _capital_adjustments_gbp(
        self, transaction: BrokerTransaction
    ) -> tuple[Decimal, Decimal]:
        """Convert assigned-option adjustments at each premium's own date."""
        amount = Decimal(0)
        fees = Decimal(0)
        for adjustment in transaction.capital_adjustments:
            amount += self.currency_converter.to_gbp(
                adjustment.net_amount,
                adjustment.currency,
                adjustment.date,
            )
            fees += self.currency_converter.to_gbp(
                adjustment.fees,
                adjustment.currency,
                adjustment.date,
            )
        return amount, fees

    @staticmethod
    def _capital_adjustments_in_transaction_currency(
        transaction: BrokerTransaction,
    ) -> Decimal:
        """Return adjustments for first-pass bookkeeping in broker currency."""
        if any(
            adjustment.currency != transaction.currency
            for adjustment in transaction.capital_adjustments
        ):
            raise InvalidTransactionError(
                transaction,
                "Assigned option and underlying share use different currencies.",
            )
        return sum(
            (adjustment.net_amount for adjustment in transaction.capital_adjustments),
            Decimal(0),
        )

    def add_written_option_grant(self, transaction: BrokerTransaction) -> None:
        """Record the taxable part of a written option grant."""
        contract = transaction.option_contract
        tax_data = transaction.written_option_tax
        quantity = get_quantity_or_fail(transaction)
        amount = get_amount_or_fail(transaction)
        if contract is None or tax_data is None:
            raise InvalidTransactionError(
                transaction, "Written option is missing its reconciled tax details."
            )
        if quantity <= 0 or tax_data.taxable_quantity < 0:
            raise QuantityNotPositiveError(transaction)
        if tax_data.taxable_quantity == 0:
            return

        proportion = tax_data.taxable_quantity / quantity
        proceeds = self.currency_converter.to_gbp_for(
            (amount + transaction.fees) * proportion,
            transaction,
        )
        allowable_cost = self.currency_converter.to_gbp_for(
            transaction.fees * proportion,
            transaction,
        )
        allowable_cost += sum(
            (
                self.currency_converter.to_gbp(
                    cost.amount,
                    cost.currency,
                    cost.date,
                )
                for cost in tax_data.close_costs
            ),
            Decimal(0),
        )
        option_name = str(contract)
        current = self.history.option_disposal_list[transaction.date].setdefault(
            option_name, OptionDisposalData()
        )
        self.history.option_disposal_list[transaction.date][option_name] = (
            current
            + OptionDisposalData(
                quantity=tax_data.taxable_quantity,
                proceeds=proceeds,
                allowable_cost=allowable_cost,
            )
        )

    def process_written_option_transaction(
        self, transaction: BrokerTransaction
    ) -> Decimal:
        """Record a written-option row and return its cash movement."""
        amount = get_amount_or_fail(transaction)
        if transaction.action is ActionType.OPTION_GRANT:
            self.add_written_option_grant(transaction)
        return amount

    def add_transfer_to_spouse(
        self,
        transaction: BrokerTransaction,
    ) -> None:
        """Record a no gain/no loss transfer of shares to a spouse/civil partner.

        The shares leave the holding at their base cost with a nil gain (TCGA
        1992 s58). Identification against the transferor's own same-day/30-day
        acquisitions and the Section 104 pool happens in the second pass, so
        only validation and first-pass bookkeeping happen here.
        """
        symbol = get_symbol_or_fail(transaction)
        quantity = transaction.quantity
        available = self._available_units(symbol, transaction.date)
        if available is None:
            raise InvalidTransactionError(
                transaction,
                self._nothing_held("transfer {} to a spouse", symbol, transaction),
            )
        if quantity is None or quantity <= 0:
            raise QuantityNotPositiveError(transaction)
        quantity = self._pooled_quantity(transaction)
        if available < quantity:
            raise InvalidTransactionError(
                transaction,
                self._shortfall(
                    "transfer {} to a spouse", symbol, transaction, quantity, available
                ),
            )
        # A gift has no consideration, so whatever is in the price column
        # cannot affect the result. Say so rather than dropping it silently.
        if transaction.price:
            LOGGER.warning(
                "Ignoring the price on the transfer of %s to spouse on %s: "
                "a no gain/no loss transfer has no consideration",
                symbol,
                transaction.date,
            )
        # Fees are kept. They are an incidental cost of the disposal (TCGA 1992
        # s38(2), CG15250), so the consideration that gives neither gain nor
        # loss has to cover them, which passes them on to the recipient's base
        # cost. Reduce the first-pass holding so later same-symbol transactions
        # validate correctly; the actual pool cost is recomputed in the second
        # pass.
        self.run.portfolio[symbol] -= Position(
            quantity, self._provisional_cost(symbol, quantity)
        )
        self._drop_empty_holding(symbol)
        add_to_list(
            self.history.transfer_to_spouse_list,
            transaction.date,
            symbol,
            quantity,
            Decimal(0),
            self.currency_converter.to_gbp_for(transaction.fees, transaction),
        )

    def add_gift(
        self,
        transaction: BrokerTransaction,
    ) -> None:
        """Record shares given to someone other than a spouse.

        A gift is a disposal otherwise than by way of a bargain at arm's
        length, so its consideration is the market value of the shares on the
        day (TCGA 1992 s17, CG14530). GIFT says the recipient is a connected
        person, GIFT_UNCONNECTED that they are not; that only matters to a
        loss. The row states that value divided by its
        units as the price, which is the share price of the day unless the
        count has been restated for a later split. The disposal is then
        identified exactly like a sale. No money changes hands, so the balance
        is left alone.
        """
        symbol = get_symbol_or_fail(transaction)
        quantity = transaction.quantity
        available = self._available_units(symbol, transaction.date)
        if available is None:
            raise InvalidTransactionError(
                transaction, self._nothing_held("give away {}", symbol, transaction)
            )
        if quantity is None or quantity <= 0:
            raise QuantityNotPositiveError(transaction)
        if transaction.price is None:
            raise PriceMissingError(transaction)
        # Zero is a real market value: a holding can become worthless, and
        # giving it away disposes of it for nothing, leaving the cost as a
        # loss. Only a negative value is nonsense.
        if transaction.price < 0:
            raise InvalidTransactionError(
                transaction, "A gift cannot have a negative market value."
            )
        # The market value is what the row states, for the count it states.
        # Only the count leaving the pool follows a same-day reorganisation.
        market_value = quantity * transaction.price
        quantity = self._pooled_quantity(transaction)
        if available < quantity:
            raise InvalidTransactionError(
                transaction,
                self._shortfall(
                    "give away {}", symbol, transaction, quantity, available
                ),
            )
        connected = transaction.action is ActionType.GIFT
        key = (transaction.date, symbol)
        # Everything disposed of on one day is one disposal (TCGA 1992
        # s105(1)). Gifts to the same kind of recipient accumulate, and a sale
        # folds into a gift to someone unconnected as one ordinary disposal. A
        # sale, or such a gift, alongside a gift to a connected person is
        # refused: a loss on the single disposal could not then be split for
        # the s18(3) restriction.
        if connected and key in self.history.sale_days:
            raise CalculationError(
                self._sale_and_gift_message(symbol, transaction.date)
            )
        if self.history.gift_disposals.get(key, connected) != connected:
            raise CalculationError(self._mixed_gifts_message(symbol, transaction.date))
        # Connected gifts must also agree on the value per unit. One holding
        # of one class has one market value on a day, so a second value means
        # separately valued gifts to different recipients (CG59562), and the
        # day's gain or loss could not be split between them for s18(3).
        # Everything at one value is treated as one gift to one person.
        if connected:
            value = (transaction.price, transaction.currency)
            if self.history.gift_prices.setdefault(key, value) != value:
                raise CalculationError(
                    self._gift_values_differ_message(symbol, transaction.date)
                )
        # Reduce the first-pass holding so later same-symbol transactions
        # validate; the pool cost is recomputed in the second pass.
        self.run.portfolio[symbol] -= Position(
            quantity, self._provisional_cost(symbol, quantity)
        )
        self._drop_empty_holding(symbol)
        # Recorded like a sale: the amount net of fees, the fees alongside, so
        # that proceeds come to the market value and the fees are allowed as
        # a cost of the disposal.
        add_to_list(
            self.history.disposal_list,
            transaction.date,
            symbol,
            quantity,
            self.currency_converter.to_gbp_for(
                market_value - transaction.fees, transaction
            ),
            self.currency_converter.to_gbp_for(transaction.fees, transaction),
        )
        self.history.gift_disposals[transaction.date, symbol] = connected

    @staticmethod
    def _gift_values_differ_message(symbol: str, date_index: dt.date) -> str:
        return (
            f"Cannot compute gifts of {symbol} at different values per unit on "
            f"the same day ({date_index}): one holding has one market value on "
            "a day, so different values mean separately valued gifts to "
            "different recipients (CG59562), while TCGA 1992 s105(1) makes the "
            "day a single disposal whose gain or loss could not be split "
            "between them for the s18(3) restriction. Work this day out by "
            "hand (consider professional advice). Do not change the dates."
        )

    @staticmethod
    def _mixed_gifts_message(symbol: str, date_index: dt.date) -> str:
        return (
            f"Cannot compute a gift to a connected person and a gift to someone "
            f"unconnected of {symbol} on the same day ({date_index}): TCGA 1992 "
            "s105(1) treats everything disposed of on one day as a single "
            "disposal, and a loss on it could not then be split between the two "
            "for the s18(3) restriction. Work this day out by hand (consider "
            "professional advice). Do not change the dates."
        )

    @staticmethod
    def _sale_and_gift_message(symbol: str, date_index: dt.date) -> str:
        return (
            f"Cannot compute a sale and a gift to a connected person of {symbol} "
            f"on the same day ({date_index}): TCGA 1992 s105(1) treats everything disposed of "
            "on one day as a single disposal, and a loss on it could not then "
            "be attributed to the gift for the s18(3) restriction. Work this "
            "day out by hand (consider professional advice). Do not change the "
            "dates."
        )

    def _resolve_gifts(
        self,
        transactions: list[BrokerTransaction],
    ) -> list[BrokerTransaction]:
        """Drop broker-reported gifts the user classified; promote or refuse the rest.

        A gift to a spouse or civil partner is no gain/no loss; a gift to
        anyone else is a disposal at market value. Broker exports record only
        that the shares left, so the user says which it was by adding a RAW
        ``TRANSFER_TO_SPOUSE``, ``GIFT`` or ``GIFT_UNCONNECTED`` row for the
        same date, symbol and quantity. That row carries everything needed, so
        the broker's own row is then redundant and is dropped here.

        ``--gifts-to-spouse`` says who received the gifts and nothing more. A
        gift left without a row then becomes a ``TRANSFER_TO_SPOUSE`` where it
        stood, while a gift that a row accounts for is still dropped, so neither
        leaves the pool twice. The option cannot say how many shares left, so
        two refusals stay: a gift that could state either of two counts, and
        a gift left without a row on a day when a row for the same symbol is
        left without a gift, which is more likely that gift's count typed
        wrongly than a second transfer.
        """
        if not any(
            transaction.action is ActionType.UNCLASSIFIED_GIFT
            for transaction in transactions
        ):
            return transactions
        # Every classifying row of a day and symbol, whatever count it states.
        rows_on_day: defaultdict[
            tuple[dt.date, str | None], list[BrokerTransaction]
        ] = defaultdict(list)
        for transaction in transactions:
            if transaction.action in {
                ActionType.TRANSFER_TO_SPOUSE,
                ActionType.GIFT,
                ActionType.GIFT_UNCONNECTED,
            }:
                rows_on_day[transaction.date, transaction.symbol].append(transaction)
        # Counted, not a set: two gifts of the same shares on the same day need
        # two classifications, or one row would silently account for both.
        classified = Counter(
            (day, symbol, row.quantity)
            for (day, symbol), rows in rows_on_day.items()
            for row in rows
        )
        # Gifts of one symbol on one day all draw on the same rows, and a gift
        # printed before a split can state either of two counts, so which row
        # each takes has to be settled for the day as a whole.
        groups: dict[tuple[dt.date, str | None], list[tuple[int, list[Decimal]]]] = (
            defaultdict(list)
        )
        for index, transaction in enumerate(transactions):
            if transaction.action is not ActionType.UNCLASSIFIED_GIFT:
                continue
            get_symbol_or_fail(transaction)
            quantity = transaction.quantity
            if quantity is None or quantity <= 0:
                raise QuantityNotPositiveError(transaction)
            readings = [quantity]
            if transaction.ambiguous_quantity is not None:
                readings.append(transaction.ambiguous_quantity)
            groups[transaction.date, transaction.symbol].append((index, readings))

        settled: set[int] = set()
        # Indices of unclassified gifts to promote to TRANSFER_TO_SPOUSE.
        auto_classified: set[int] = set()
        for (day, symbol), gifts in groups.items():
            available = Counter(
                {
                    reading: classified[day, symbol, reading]
                    for _, readings in gifts
                    for reading in readings
                }
            )
            # Gifts with one possible count go first. They have no choice, so
            # they prune the search, and when nothing fits they are the right
            # ones to blame.
            gifts.sort(key=lambda gift: len(gift[1]))
            if _match_gifts_to_rows(gifts, available):
                for index, _ in gifts:
                    settled.add(index)
                    LOGGER.debug(
                        "Gift of %s on %s is accounted for by a classifying row",
                        symbol,
                        day,
                    )
                continue
            # Walk the same order first come, first served to name the gift
            # that is left without a row. With --gifts-to-spouse a gift of one
            # possible count is not refused for that: it waits to be promoted.
            # The walk takes every row it can before refusing, so the rows the
            # refusal names as left over are none that a later gift takes.
            left_over = list(rows_on_day[day, symbol])
            without_row: list[tuple[int, list[Decimal]]] = []
            refused: tuple[int, list[Decimal]] | None = None
            for index, readings in gifts:
                taken = next((r for r in readings if available[r] > 0), None)
                if taken is not None:
                    available[taken] -= 1
                    left_over.remove(
                        next(row for row in left_over if row.quantity == taken)
                    )
                    settled.add(index)
                elif self.gifts_to_spouse and len(readings) == 1:
                    without_row.append((index, readings))
                elif refused is None:
                    refused = (index, readings)
            if refused is None:
                if not without_row:
                    # That order is one the search already rejected, so it
                    # cannot have placed every gift.
                    raise AssertionError("every gift found a row after all")
                if left_over:
                    # A row for this day and symbol is left without a gift
                    # while a gift has no row, so they disagree about how
                    # many shares left.
                    refused = without_row[0]
            if refused is not None:
                index, readings = refused
                raise UnclassifiedGiftError(
                    transactions[index],
                    readings,
                    self.raw_file,
                    left_over,
                    gifts_to_spouse=self.gifts_to_spouse,
                )
            for index, _ in without_row:
                auto_classified.add(index)
                LOGGER.debug(
                    "Gift of %s on %s promoted to TRANSFER_TO_SPOUSE "
                    "by --gifts-to-spouse",
                    symbol,
                    day,
                )
        result = []
        for index, transaction in enumerate(transactions):
            if index in settled:
                continue
            if index in auto_classified:
                # A copy keeps every field the broker's row carries, and
                # leaves the caller's own row an unclassified gift.
                transfer = copy.copy(transaction)
                transfer.action = ActionType.TRANSFER_TO_SPOUSE
                result.append(transfer)
            else:
                result.append(transaction)
        return result

    def add_eri(
        self,
        transaction: BrokerTransaction,
        renames: Mapping[str, str],
    ) -> None:
        """Add an Excess Reported Income to the list.

        UK has a specific tax regime which applies to UK investors in offshore
        funds.

        https://www.gov.uk/government/publications/offshore-funds-self-assessment-helpsheet-hs265/hs265-offshore-funds

        Example of UK offshore funds are the most common UCITS ETFs (Vanguard,
        BlackRock, Xtrackers) that are normally located in Ireland.

        When those funds are "reporting" funds, that is, enlisted in HMRC
        official list of reporting funds:
        https://www.gov.uk/government/publications/approved-offshore-reporting-funds
        We need to declare the excess income periodically (yearly) from these
        funds.

        Excess Reported Income (ERI) is all the income reported by the fund
        not distributed to you (normally through dividends).
        Note that both Accumulating and Distributing funds can have reportable
        income and require reporting.

        The ERI is calculated based on the number shares owned at the end of
        the fund end reporting day for each fund.
        You multiply number of shares times the Reportable income amount per
        share as reported by each fund.

        Fund reports are directly provided in the fund website (i.e. BlackRock,
        Vanguard, Xtrackers, etc) on a yearly fashion.

        The ERI has two consequences:

        1) It increases your share cost basis at the time it materializes.
        2) It represents taxable income (either as dividend or interest
           depending on the fund type) at a future date, exactly 6 calendar
           months since the reporting day.

        Both use one sterling figure, converted at the rate for the fund
        distribution date, when the income is treated as received (Offshore
        Funds (Tax) Regulations 2009, reg 94(3)). The cost added is the income
        charged to tax (reg 99(3)), so it is converted at the same rate.
        Until the distribution date comes, the period-end rate is used
        provisionally.

        A disposal between the period end and the distribution date is not
        settled. Reg 99(5) treats the income as received just before that
        disposal, and the regulations do not say whether its cost should then
        be converted at the rate for the disposal date instead. cgt-calc
        assumes the income's figure there too, and the matcher flags each such
        disposal. Given one figure, adding it at the period end gives the same
        pool cost at every later disposal as adding it on the dates reg 99(4)
        and (5) give; under the other reading it would not.

        Note that ERI also takes into account Bed and Breakfast so you're due
        ERI even if you sell before the reporting day and buy within 30 days.
        See https://www.rawknowledge.ltd/eri-explained-four-tricky-questions-answered/

        For some calculation example beside HMRC website you can use Vanguard
        FAQ:
        https://www.vanguardinvestor.co.uk/content/dam/intl/uk-retail-direct/general/uk-reporting-fund-faq.pdf

        Note that the current implementation doesn't take into account
        equalisation strategy which is an optional fund reporting feature that
        allows for pro rata reporting when you buy the fund shares within a
        reporting period.

        A report names an ISIN, and is applied to the ticker holding the shares
        on its date. ``renames`` is every rename of the run, so that a fund
        whose ISIN is known by one of its tickers is still found on the dates
        it was held under another.

        A report whose fund distribution date falls in a period the user was
        not UK resident is left out, both as income and as an addition to
        cost: only income charged to UK tax is added to the
        acquisition cost (Offshore Funds (Tax) Regulations 2009, reg 99(3)),
        so ERI distributed while not UK resident is neither.
        """
        distribution_date = transaction.date + ERI_TAX_DATE_DELTA

        if transaction.isin is None:
            raise IsinMissingError(transaction)
        if transaction.price is None:
            raise PriceMissingError(transaction)
        if not transaction.price.is_finite() or transaction.price < 0:
            raise InvalidTransactionError(
                transaction,
                "Excess reported income price must be finite and non-negative.",
            )

        known = self.isin_converter.get_symbols(transaction.isin)
        # A name with an ISIN of its own keeps that fund's reports: what the
        # ISIN data states outranks what a rename row implies.
        owners = self.isin_converter.get_symbol_to_isin_map()
        renamed = {
            name
            for symbol in known
            for name in connected_names(renames, symbol)
            if name not in owners
        }
        # Before the filters below: a 30-day match across two period ends is
        # refused whatever either report's amount (reg 94(3A)).
        self.history.eri_period_ends.update(
            (transaction.date, symbol) for symbol in known | renamed if symbol
        )
        # Also before them: a nil report or one for a period of non-residence
        # is still a report, so its period end is not missing.
        ends = self.history.eri_fund_period_ends[transaction.isin]
        # The first row for a period is the one kept: a later one is a
        # duplicate or refused below.
        if not transaction.price and transaction.date not in ends:
            self.history.eri_fund_nil_ends[transaction.isin].add(transaction.date)
        ends.add(transaction.date)
        self.history.eri_fund_holdings[transaction.isin].update(
            symbol for symbol in known | renamed if symbol
        )
        # Before them too: a holding that a fund's reports reach only by a
        # ticker that is also a US symbol is not checked for missing periods,
        # even when every report is nil. Its warning prints only where a
        # report changes the holding's cost.
        self._note_ticker_only_reports(transaction.isin, known, renamed, renames)

        if any(
            period.includes(distribution_date)
            for period in self.non_uk_resident_periods
        ):
            LOGGER.info(
                "Leaving out the ERI of %s for the period ending %s: its fund "
                "distribution date %s falls in a period of non-residence",
                transaction.isin,
                transaction.date,
                distribution_date,
            )
            return

        for symbol in sorted(known | renamed):
            # For some funds we don't have symbol translation
            if not symbol:
                continue

            kept = self.history.eri_reports.get((transaction.date, symbol))
            if kept is not None:
                previous, source = kept
                if self._same_eri(previous, transaction.price, transaction.currency):
                    LOGGER.warning(
                        "Skipping duplicated ERI transaction: %s", transaction
                    )
                    return
                # The bundled data is read first and never conflicts with
                # itself, and one user file is read after it, so this row is
                # the user's and an earlier row from another file is bundled.
                if (
                    source is not None
                    and transaction.source is not None
                    and source.file == transaction.source.file
                ):
                    where = f"on row {source.row} of your --eri-raw-file"
                else:
                    where = "in cgt-calc's bundled data"
                raise InvalidTransactionError(
                    transaction,
                    "Two different excess reported income figures for "
                    f"{symbol} for the period ending {transaction.date}: "
                    f"{transaction.price} {transaction.currency} a unit on the "
                    f"row below, and {previous.price} {previous.currency} a unit "
                    f"{where}. cgt-calc cannot tell which is right. Check the "
                    "fund's report, then correct or remove the row below.",
                )

            # Kept in the fund's currency: the matcher converts it when it
            # first uses it, so a report never used needs no exchange rate.
            report = ExcessReportedIncome(
                price=transaction.price,
                symbol=symbol,
                date=transaction.date,
                distribution_date=distribution_date,
                is_interest=symbol.upper() in self.interest_fund_tickers,
                currency=transaction.currency,
            )
            self.history.eri_reports[transaction.date, symbol] = (
                report,
                transaction.source,
            )
            # A nil report is kept only to compare a later one with.
            if transaction.price:
                self.history.eris[transaction.date][symbol] = report

    def _note_ticker_only_reports(
        self,
        isin: Isin,
        known: set[str],
        renamed: set[str],
        renames: Mapping[str, str],
    ) -> None:
        """Prepare a warning for each holding a report reaches by a US symbol.

        The bundled list gives a fund a ticker that is also a US symbol, and
        nothing in the run says which of the two securities a holding under
        it is. The report then reaches the holding by its ticker alone, and
        reaches the names a rename joins to it too: the warning names both,
        and the mapping row that settles it. A renamed name with an ISIN of its
        own is not in ``renamed``, so the report never reaches it.

        Vanguard sells only its own funds, so a holding seen in nothing but
        Vanguard exports is the fund.
        """
        for ticker in sorted(known):
            rows = self.isin_converter.ticker_only_rows(isin, ticker)
            holding = connected_names(renames, ticker)
            if rows is None or not holding & self.non_vanguard_symbols:
                continue
            remove, confirm, kept_us_symbols = rows
            # Either row stops cgt-calc warning about every ticker it keeps.
            kept = "".join(
                f"Either row also gives that fund {other}, which is a US symbol "
                f"too: leave {other} out if your {other} is not that fund.\n"
                for other in kept_us_symbols
            )
            for name in sorted(holding & ({ticker} | renamed)):
                via = "" if name == ticker else f" (renamed to or from {ticker})"
                self.history.ticker_only_eri_warnings.setdefault(
                    name,
                    f"Excess reported income of fund {isin} was added to {name}"
                    f"{via} because cgt-calc's bundled ISIN list gives that fund "
                    f"the ticker {ticker}, which is also a US symbol, and no row "
                    f"in your files says which security {ticker} is.\n"
                    f"If your {ticker} is not that fund, add this row to your ISIN "
                    f"translation file:\n    {remove}\n"
                    f"If it is that fund, add this row instead:\n    {confirm}\n"
                    f"{kept}"
                    "See https://cgt-calc.uk/extra-data-and-options/#tickers-that-are-also-us-symbols",
                )

    def _same_eri(
        self, previous: ExcessReportedIncome, price: Decimal, currency: CurrencyCode
    ) -> bool:
        """Tell whether a second report gives the same ERI per unit as `previous`.

        Reports in one currency are compared as they are. Reports in two are
        compared in pounds, at the rate the ERI is converted at, unless either
        is nil: nil is nil in any currency, so it needs no exchange rate.
        """
        tolerance = Decimal("0.0001")
        if previous.currency == currency or not (previous.price and price):
            return approx_equal(previous.price, price, tolerance)
        second = replace(previous, price=price, currency=currency)
        return approx_equal(
            self.eri_in_pounds(previous).price,
            self.eri_in_pounds(second).price,
            tolerance,
        )

    def eri_in_pounds(self, eri: ExcessReportedIncome) -> ExcessReportedIncome:
        """Return the report with its price per unit converted to pounds.

        The rate is the one for the fund distribution date, when the ERI is
        treated as received. Until that date comes, the period-end rate is
        used and the result is marked provisional. The switch is made on the
        date itself, not when HMRC publishes that month's rate a little
        earlier, so a run never asks for a rate HMRC may not have published.
        """
        if eri.currency == UK_CURRENCY:
            return eri
        provisional = eri.distribution_date > self.today
        price = self.currency_converter.to_gbp(
            eri.price,
            eri.currency,
            eri.date if provisional else eri.distribution_date,
        )
        return replace(
            eri,
            price=price,
            currency=CurrencyCode(UK_CURRENCY),
            provisional_rate=provisional,
        )

    def add_rename(self, transaction: BrokerTransaction) -> None:
        """Apply a ticker rename during the first calculation pass.

        Where the pool moves, which is what the day's other rows read. Which
        names the day makes one holding is settled before any of them runs,
        by ``plan_renames``.
        """
        old_symbol, new_symbol = rename_pair(transaction)
        position = self.run.portfolio.pop(old_symbol, Position())
        self.run.portfolio[new_symbol] += position
        # The units keep the accounts that put them there; only the name
        # changes. Nothing is forgotten here, whatever the count says. The
        # merged stream's order within a day is not chronology, so a count of
        # zero at this row is not the old name emptying, and a rename is no
        # better placed to read it than the disposal that took it there. That
        # question is settled where every earlier day has closed, in
        # ``_open_transaction_day``, which is the only place a holding's
        # accounts are dropped.
        moved = self.history.holding_sources.pop(old_symbol, set())
        if moved:
            self.history.holding_sources[new_symbol] |= moved

    def add_management_fee(self, transaction: BrokerTransaction) -> Decimal:
        """Record a fee that increases the holding's pooled cost."""
        amount = get_amount_or_fail(transaction)
        if not amount.is_finite():
            raise InvalidTransactionError(
                transaction,
                "Fee amount must be a finite number.",
            )
        if amount > 0:
            raise InvalidTransactionError(
                transaction,
                "Fee amount must not be positive: a positive fee would reduce "
                "the pooled cost. Enter the charge as a negative price.",
            )
        transaction.fees = -amount
        transaction.quantity = Decimal(0)
        gbp_fees = self.currency_converter.to_gbp_for(transaction.fees, transaction)
        symbol = get_symbol_or_fail(transaction)
        self.history.fee_days.add((transaction.date, symbol))
        # Cost with no shares behind it. `fee_days` still records that a fee
        # row was read at all, which a fee of nothing leaves no figure for.
        day_acquisitions(
            self.history.acquisition_list, transaction.date, symbol
        ).cost_only += HmrcTransactionData(transaction.quantity, gbp_fees, gbp_fees)
        return amount

    def _convert_foreign_fees(self, transaction: BrokerTransaction) -> None:
        """Fold fees paid in other currencies into the transaction's fees.

        Parsers store fees whose currency differs from the transaction
        currency in `foreign_fees` since they cannot do currency conversion
        themselves.
        """
        if not transaction.foreign_fees:
            return
        converted = Decimal(0)
        for currency, fee in transaction.foreign_fees.items():
            fee_gbp = self.currency_converter.to_gbp(fee, currency, transaction.date)
            if transaction.currency == "GBP":
                converted += fee_gbp
            else:
                converted += fee_gbp * self.currency_converter.currency_to_gbp_rate(
                    transaction.currency, transaction.date
                )
        transaction.foreign_fees = {}
        transaction.fees += converted
        # The parser derived the price without the foreign fees; re-derive it
        # so that amount, price and fees stay mutually consistent.
        if (
            transaction.action in {ActionType.BUY, ActionType.SELL}
            and transaction.quantity
            and transaction.amount is not None
        ):
            transaction.price = (
                abs(transaction.amount + transaction.fees) / transaction.quantity
            )

    @staticmethod
    def _group_by_date(
        transactions: list[BrokerTransaction],
    ) -> dict[dt.date, list[BrokerTransaction]]:
        """Group the history by date, so a day can be planned before it runs."""
        days: dict[dt.date, list[BrokerTransaction]] = defaultdict(list)
        for transaction in transactions:
            days[transaction.date].append(transaction)
        return days

    def _open_transaction_day(
        self,
        transaction: BrokerTransaction,
        days: dict[dt.date, list[BrokerTransaction]],
        planned: set[dt.date],
        known_splits: list[KnownSplit],
        crossed: list[KnownSplit],
    ) -> None:
        """Plan the day's reorganisations, and note where units came from.

        ``known_splits`` is what `known_splits_traded` found and this run
        has not reached yet. Each is read on the first date on or after it,
        against the pool as that day opens, and then dropped. No row dated
        from the split up to that date has been read, so that pool is the
        holding going into the split day. A split entered empty is recorded
        for the 30-day match, and one in ``crossed`` is checked for its
        split row.
        """
        if transaction.date not in planned:
            planned.add(transaction.date)
            due = [split for split in known_splits if split.date <= transaction.date]
            # Read before planning: a split row on this date restates the pool.
            held_at_open = [
                self.run.portfolio.get(split.symbol, Position()).quantity
                for split in due
            ]
            # Every earlier day has closed, so a holding absent from the
            # portfolio now is one that really emptied rather than one whose
            # running count touched zero between a same-day sale and buy. A
            # zero-quantity entry is the same thing under a key that outlived
            # its units: renaming a sold-out holding creates the new name with
            # nothing in it, and its sources must not outlive the units either.
            for symbol in [
                held
                for held in self.history.holding_sources
                if held not in self.run.portfolio
                or self.run.portfolio[held].quantity == 0
            ]:
                del self.history.holding_sources[symbol]
            # Renames first: reorganisation planning reads the day's rename
            # graph to find its holding's other names, and reads it after it
            # has been checked, so a chain is refused rather than walked.
            #
            # Nothing here needs the other order. Rename planning works out a
            # component's capacity from counts a reorganisation restates, but
            # never for a component carrying one: STOCK_SPLIT is in
            # RENAME_DAY_UNSUPPORTED_ACTIONS, which excludes that component
            # from capacity planning altogether. Taking STOCK_SPLIT out of
            # that set would make this order wrong.
            plan_renames(self.state, transaction.date, days[transaction.date])
            plan_stock_splits(self.state, transaction.date, days, self.raw_file)
            for split, quantity in zip(due, held_at_open, strict=True):
                known_splits.remove(split)
                if quantity <= 0:
                    self.history.empty_known_splits[split.date][split.symbol] = split
                if split in crossed:
                    check_known_split(self.state, split, quantity, days)
        if quantity_sign(transaction.action) > 0 and transaction.symbol:
            self.history.holding_sources[transaction.symbol].add(
                source_account(transaction)
            )

    def _record_interest(
        self,
        transaction: BrokerTransaction,
        interests: dict[tuple[str, CurrencyCode], Decimal],
        interest_taxes: dict[tuple[str, CurrencyCode], Decimal],
    ) -> Decimal:
        """Record interest, or tax withheld from it, and return its cash move."""
        amount = get_amount_or_fail(transaction)
        key = (transaction.broker, transaction.currency, transaction.date)
        if transaction.action is ActionType.INTEREST:
            log, year_totals = self.history.interest_list, interests
        else:
            log, year_totals = self.history.interest_tax_list, interest_taxes
        log[key] += ForeignCurrencyAmount(amount, transaction.currency)
        if self.date_in_tax_year(transaction.date):
            year_totals[transaction.broker, transaction.currency] += amount
        return amount

    def _record_cash_move(self, transaction: BrokerTransaction) -> Decimal:
        """Check the units a transfer of an asset moves, and return its cash move.

        A TRANSFER naming an asset moves it between accounts or wallets of
        your own, which is neither a disposal nor an acquisition (TCGA 1992
        s60), so the holding is left as it is. The units moved must still be
        held: the holding is one pool across every file in the run (s104).
        """
        if transaction.action is ActionType.TRANSFER and transaction.symbol:
            symbol = transaction.symbol
            available = self._available_units(symbol, transaction.date)
            if available is None:
                raise InvalidTransactionError(
                    transaction,
                    self._nothing_held("move {}", symbol, transaction),
                )
            quantity = self._pooled_quantity(transaction)
            if quantity <= 0:
                raise QuantityNotPositiveError(transaction)
            if available < quantity:
                raise InvalidTransactionError(
                    transaction,
                    self._shortfall(
                        "move {}", symbol, transaction, quantity, available
                    ),
                )
        return get_amount_or_fail(transaction)

    def _acquire_without_cash(
        self,
        transaction: BrokerTransaction,
        misc_incomes: dict[tuple[str, CurrencyCode], Decimal],
    ) -> None:
        """Record an acquisition no cash was paid for, and a reward's income.

        The value of an asset received as income is both the income and its
        cost.
        """
        self.add_acquisition(transaction)
        if transaction.action is not ActionType.REWARD:
            return
        amount = get_amount_or_fail(transaction)
        symbol = get_symbol_or_fail(transaction)
        key = (symbol, transaction.currency, transaction.date)
        self.history.misc_income_list[key] += ForeignCurrencyAmount(
            amount, transaction.currency
        )
        if self.date_in_tax_year(transaction.date):
            misc_incomes[symbol, transaction.currency] += amount

    def prepare_history(
        self,
        transactions: list[BrokerTransaction],
    ) -> None:
        """Run the first pass over the broker transactions."""
        self.raw_file = raw_file_of(transactions)
        transactions = expand_to_legs(transactions)
        self.history.first_date = _first_history_date(transactions)
        # We keep a balance per broker,currency pair
        balance: dict[tuple[str, CurrencyCode], Decimal] = defaultdict(
            lambda: Decimal(0)
        )
        dividends: dict[tuple[str, CurrencyCode], Decimal] = defaultdict(Decimal)
        # The first dividend row of each symbol, day and currency, to name
        # beside a row in another currency that cannot be added to it.
        first_dividend_rows: dict[
            tuple[str, dt.date, CurrencyCode], BrokerTransaction
        ] = {}
        interests: dict[tuple[str, CurrencyCode], Decimal] = defaultdict(Decimal)
        interest_taxes: dict[tuple[str, CurrencyCode], Decimal] = defaultdict(Decimal)
        misc_incomes: dict[tuple[str, CurrencyCode], Decimal] = defaultdict(Decimal)
        balance_history: list[Decimal] = []

        self.isin_converter.add_from_transactions(transactions)
        # After add_from_transactions, which rewrites an alias to the ticker
        # the holding and its reports go under.
        self.non_vanguard_symbols = {
            transaction.symbol
            for transaction in transactions
            if transaction.symbol and not isinstance(transaction, VanguardTransaction)
        }

        # After add_from_transactions, so RAW rows match symbols as the rest
        # of the calculation reads them.
        transactions = resolve_raw_brokers(transactions)
        refuse_unpriced_vests(transactions)
        transactions = self._resolve_gifts(transactions)
        # After add_from_transactions, so that a row exported under an alias
        # such as NVD is read under the ticker the pool and RAW rows use.
        known_splits = known_splits_traded(transactions)
        crossed = known_splits_crossed(transactions)
        # The cash balance is judged once a day is complete rather than after
        # every row. Within one day the row order is not consistently reliable
        # for sequencing cash: a RAW file records it deliberately, a broker
        # export often does not, and several write the newest row first. So a
        # purchase read before the same-day deposit that funds it is not
        # evidence of an overdraft. Cash is still posted after every row;
        # each pool keeps the index of its own last row of the day, a later
        # row simply overwriting the earlier one. Excess reported income never
        # reaches the check, so an ERI row landing last would silence the
        # whole day for that pool.
        day_close = {
            (transaction.broker, transaction.currency, transaction.date): index
            for index, transaction in enumerate(transactions)
            if transaction.action is not ActionType.EXCESS_REPORTED_INCOME
        }
        # Reorganisations are planned a day at a time, before any of that
        # day's rows is processed: what a row's count means depends on
        # whether a reorganisation followed it that day, and the pool has to
        # be in the day's closing units before the first of them is pooled.
        days = self.days = self._group_by_date(transactions)
        planned: set[dt.date] = set()
        # A rename moves the pool where its row sits, so a purchase or sale
        # of the same holding written under the name the day is retiring is
        # left behind under it. Each date's last row gathers those in, once
        # every row that could add to them has been read. Excess reported
        # income is left out because its rows leave the loop early, and it
        # adds nothing to a holding for this to collect.
        day_last_row = {
            transaction.date: index
            for index, transaction in enumerate(transactions)
            if transaction.action is not ActionType.EXCESS_REPORTED_INCOME
        }

        # Read from the whole run, not a day at a time: a report dated before
        # its fund's rename is read before the day of the rename opens.
        run_renames = dict(
            rename_pair(transaction)
            for transaction in transactions
            if transaction.action is ActionType.RENAME
        )

        for i, transaction in enumerate(transactions):
            self._open_transaction_day(
                transaction, days, planned, known_splits, crossed
            )
            self._convert_foreign_fees(transaction)
            if transaction.action == ActionType.EXCESS_REPORTED_INCOME:
                self.add_eri(transaction, run_renames)
                balance_history.append(
                    Decimal(0)
                )  # dummy value, this will get filtered out
                continue
            opening_balance = balance[transaction.broker, transaction.currency]
            new_balance = opening_balance
            if transaction.action in {
                ActionType.BUY,
                ActionType.REINVEST_SHARES,
            }:
                new_balance += get_amount_or_fail(transaction)
                self.add_acquisition(transaction)
            elif transaction.action in {
                ActionType.SELL,
                ActionType.CASH_MERGER,
                ActionType.FULL_REDEMPTION,
            }:
                amount = get_amount_or_fail(transaction)
                new_balance += amount
                self.add_disposal(transaction)
            elif transaction.action in {
                ActionType.OPTION_GRANT,
                ActionType.OPTION_CLOSE,
            }:
                # TCGA 1992 s148 makes this an allowable cost of the original
                # grant. The Schwab parser has already attached that cost to
                # the grant; the closing row only moves the cash balance.
                new_balance += self.process_written_option_transaction(transaction)
            elif transaction.action is ActionType.FEE:
                new_balance += self.add_management_fee(transaction)
            elif transaction.action in {
                ActionType.STOCK_ACTIVITY,
                ActionType.SPIN_OFF,
                # Shares arriving from a spouse: a cost, but no cash paid.
                ActionType.TRANSFER_FROM_SPOUSE,
                ActionType.REWARD,
            }:
                self._acquire_without_cash(transaction, misc_incomes)
            elif transaction.action is ActionType.STOCK_SPLIT:
                # Already applied, to the day-opening pool, by
                # plan_stock_splits. No cash moves and no shares are acquired
                # or disposed of (TCGA 1992 s127).
                pass
            elif transaction.action in {ActionType.DIVIDEND, ActionType.CAPITAL_GAIN}:
                amount = get_amount_or_fail(transaction)
                symbol = get_symbol_or_fail(transaction)
                currency = transaction.currency
                new_balance += amount
                total = self.history.dividend_list[symbol, transaction.date]
                first_dividend_rows.setdefault(
                    (symbol, transaction.date, currency), transaction
                )
                try:
                    self.history.dividend_list[symbol, transaction.date] = (
                        self.currency_converter.combine_amounts(
                            total,
                            ForeignCurrencyAmount(amount, currency),
                            transaction.date,
                            autoconvert=self.autoconvert_currency,
                        )
                    )
                except CurrencyMismatchError as err:
                    # The total is stated in the currency of a row already
                    # read: with the option, a GBP row joins a foreign total.
                    assert total.currency is not None
                    raise _dividend_in_two_currencies(
                        symbol,
                        first_dividend_rows[symbol, transaction.date, total.currency],
                        transaction,
                    ) from err
                self.history.dividend_dates[transaction.broker, symbol].add(
                    transaction.date
                )
                if self.date_in_tax_year(transaction.date):
                    dividends[symbol, currency] += amount
            elif transaction.action is ActionType.DIVIDEND_TAX:
                amount = get_amount_or_fail(transaction)
                symbol = get_symbol_or_fail(transaction)
                currency = transaction.currency
                new_balance += amount
                tax_key = (transaction.broker, symbol, transaction.date, currency)
                self.history.dividend_tax_list[tax_key] += ForeignCurrencyAmount(
                    amount, currency
                )
            # Cash moves and nothing else: a deposit or withdrawal, a
            # correction, or an incoming wire. No shares change hands.
            elif transaction.action in {
                ActionType.ADJUSTMENT,
                ActionType.TRANSFER,
                ActionType.WIRE_FUNDS_RECEIVED,
            }:
                new_balance += self._record_cash_move(transaction)
            elif transaction.action in {
                ActionType.INTEREST,
                ActionType.INTEREST_TAX,
            }:
                new_balance += self._record_interest(
                    transaction, interests, interest_taxes
                )
            elif transaction.action is ActionType.RENAME:
                self.add_rename(transaction)
            elif transaction.action in {
                ActionType.TRANSFER_TO_SPOUSE,
                ActionType.GIFT,
                ActionType.GIFT_UNCONNECTED,
            }:
                # Shares leave for no money, so the balance is left alone. A fee
                # on the row is real money, but these rows are written by hand
                # in a RAW file, usually its own unfunded "Unknown" ledger, so
                # charging the fee there only ever drives that balance negative.
                # The fee still counts as a cost; it is the cash check it cannot
                # take part in.
                if transaction.action is ActionType.TRANSFER_TO_SPOUSE:
                    self.add_transfer_to_spouse(transaction)
                else:
                    self.add_gift(transaction)
            elif transaction.action is ActionType.REINVEST_DIVIDENDS:
                # Neither income, an acquisition nor cash: nothing is recorded.
                LOGGER.warning(
                    "Ignored the reinvested dividend row for %s on %s, so any "
                    "dividend or share purchase it records is left out of the "
                    "report. Check your broker statement that other rows record "
                    "the dividend and the shares bought with it.",
                    transaction.symbol,
                    transaction.date,
                )
            else:
                raise InvalidTransactionError(
                    transaction,
                    f"cgt-calc does not process {transaction.action.name} rows. "
                    "In a RAW file, use one of the actions listed at "
                    "https://cgt-calc.uk/brokers/raw/#actions-to-use",
                )
            if not transaction.affects_cash_balance:
                # The shares are pooled here, but the money moves on a row of
                # its own, at the date it really left or reached the account.
                new_balance = opening_balance
            balance_history.append(new_balance)
            key = (transaction.broker, transaction.currency, transaction.date)
            if self.balance_check and new_balance < 0 and day_close[key] == i:
                entries = [
                    f"{trx}\nBalance after transaction={balance_after}"
                    for trx, balance_after in zip(
                        transactions[: i + 1], balance_history, strict=True
                    )
                    # Only same-pool transactions that moved the cash balance
                    # are relevant (skips other currencies, ERI entries,
                    # renames, splits, and rows whose cash is carried by
                    # another row)
                    if trx.broker == transaction.broker
                    and trx.currency == transaction.currency
                    and trx.amount
                    and trx.affects_cash_balance
                ]
                omitted = len(entries) - BALANCE_CHECK_CONTEXT_ROWS
                if omitted > 0:
                    entries = [
                        f"... {omitted} earlier transaction(s) omitted ...",
                        *entries[-BALANCE_CHECK_CONTEXT_ROWS:],
                    ]
                msg = (
                    f"Reached a negative balance of {new_balance} "
                    f"{transaction.currency} for broker {transaction.broker}"
                )
                # The row that raises is the day's last, which is often not the
                # row that spent the money, so the day is what to name here.
                msg += f" at the end of {transaction.date}"
                msg += " after processing the following transactions:\n"
                msg += "\n".join(indent_entry(entry) for entry in entries) + "\n"
                msg += (
                    "A negative balance usually means deposits or other transactions "
                    "are missing from your input files, so check that they cover each "
                    "account's whole history. Use --no-balance-check only if the "
                    "guide for your broker says to, or after you understand why the "
                    "history cannot reconcile. "
                    "See https://cgt-calc.uk/usage/#check-the-result"
                )
                raise CalculationError(msg)
            balance[transaction.broker, transaction.currency] = new_balance
            if day_last_row[transaction.date] == i:
                reconcile_rename_day(self.state, transaction.date)

        # Withholding belongs to the year of the dividend it was taken from,
        # which is not always the year it was posted in, so the summary reads
        # it from the same attribution the report is built from. Tax that
        # matched no dividend is counted under its own date: no dividend row
        # can carry it, but the broker took it and the summary says so. The
        # warning raised for it explains why the report does not show it, and
        # the summary names that part so that its total agrees with the warning.
        attribution = self.income.dividend_tax_attribution()
        dividends_tax = self._dividend_tax_in_year(attribution.matched)
        dividends_tax_left_out = self._dividend_tax_in_year(attribution.unmatched)
        for symbol_and_currency, tax in dividends_tax_left_out.items():
            dividends_tax[symbol_and_currency] += tax

        self.first_pass_report(
            FirstPassTotals(
                balance=balance,
                dividends=dividends,
                dividends_tax=dividends_tax,
                dividends_tax_left_out=dividends_tax_left_out,
                interests=interests,
                interest_taxes=interest_taxes,
                misc_incomes=misc_incomes,
            )
        )

    def _dividend_tax_in_year(
        self, log: ForeignAmountLog
    ) -> dict[tuple[str, CurrencyCode], Decimal]:
        """Sum the withholding dated in the tax year, by symbol and currency."""
        totals: dict[tuple[str, CurrencyCode], Decimal] = defaultdict(Decimal)
        for (symbol, date), tax in log.items():
            if self.date_in_tax_year(date) and tax.currency is not None:
                totals[symbol, tax.currency] += tax.amount
        return totals

    def first_pass_report(self, totals: FirstPassTotals) -> None:
        """Print the results of the first pass."""
        LOGGER.info(
            "\n%s\n",
            style_text(
                "First pass complete", colour=Fore.GREEN, emoji="✅", stream=sys.stderr
            ),
        )
        bul = bullet(sys.stdout)
        print(style_text("Final portfolio", colour=Style.BRIGHT, emoji="📊"))
        if not self.run.portfolio:
            print(f"{bul}(none)")
        for stock, position in sorted(self.run.portfolio.items()):
            print(f"{bul}{stock}: {position}")
        print()
        print(style_text("Final balance", colour=Style.BRIGHT, emoji="💰"))
        for (broker, currency), amount in totals.balance.items():
            print(f"{bul}{broker}: {round_decimal(amount, 2)} ({currency})")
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
            print()
            print(style_text("Dividends", colour=Style.BRIGHT, emoji="💵"))
            for line in dividend_lines:
                print(line)
        if totals.interests:
            print()
            print(style_text("Interest", colour=Style.BRIGHT, emoji="🏦"))
            for (broker, currency), amount in totals.interests.items():
                print(f"{bul}{broker}: {round_decimal(amount, 2)} ({currency})")
        if totals.interest_taxes:
            print()
            print(style_text("Interest taxes", colour=Style.BRIGHT, emoji="🧾"))
            for (broker, currency), amount in totals.interest_taxes.items():
                print(f"{bul}{broker}: {round_decimal(-amount, 2)} ({currency})")
        if totals.misc_incomes:
            print()
            print(style_text("Miscellaneous income", colour=Style.BRIGHT, emoji="🎁"))
            for (symbol, currency), amount in totals.misc_incomes.items():
                print(f"{bul}{symbol}: {round_decimal(amount, 2)} ({currency})")
        print()
