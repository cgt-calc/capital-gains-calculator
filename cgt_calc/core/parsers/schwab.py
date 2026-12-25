"""Charles Schwab parser."""

from __future__ import annotations

from collections import OrderedDict, defaultdict
import csv
from dataclasses import dataclass, field, replace
import datetime as dt
from decimal import Decimal
from enum import StrEnum
import io
import itertools
import logging
from typing import TYPE_CHECKING, ClassVar, Final, TextIO, override

from cgt_calc.core.const import STDIN_PATH, US_MARKET
from cgt_calc.core.exceptions import (
    CgtError,
    ParsingError,
    SymbolMissingError,
    UnexpectedColumnCountError,
    UnexpectedRowCountError,
    reading_as,
)
from cgt_calc.core.logging import parsing_msg
from cgt_calc.core.model import (
    ActionType,
    BrokerTransaction,
    CurrencyCode,
    TransactionSource,
)
from cgt_calc.core.parsers.schwab_cusip_bonds import adjust_cusip_bond_price
from cgt_calc.core.parsers.schwab_equity_award_json import (
    COMPLETE_CSV_COLUMNS,
    COMPLETE_EXPORT_CAVEAT,
    LAPSE_ACTION,
    SchwabEquityAwardsParser,
    lapse_award_prices,
    lapse_only_rows,
    price_only_alone_message,
    read_json_transactions,
)
from cgt_calc.core.parsers.schwab_options import (
    parse_option_contract,
    reconcile_written_options,
)
from cgt_calc.core.ticker_renames import current_ticker
from cgt_calc.core.util import is_blank_row, parse_decimal

from .base_parsers import (
    BaseSingleFileParser,
    FileContents,
    InputOption,
    PlainInput,
    missing_columns,
    next_account_token,
    read_csv_rows,
    read_input,
    read_text,
    use_current_tickers,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from pathlib import Path

OLD_COLUMNS_NUM: Final = 9
NEW_COLUMNS_NUM: Final = 8
LOGGER = logging.getLogger(__name__)

# Cancel Buy search window: Arbitrary time window chosen as a sensible limit for
# how far to search backward from a Cancel Buy to find the original Buy transaction.
# This is not based on any documented Schwab settlement period - just a practical limit.
CANCEL_BUY_SEARCH_DAYS: Final = 5


class RequiredTransactionsColumn(StrEnum):
    """Column names for Schwab transactions file."""

    DATE = "Date"
    ACTION = "Action"
    SYMBOL = "Symbol"
    DESCRIPTION = "Description"
    PRICE = "Price"
    QUANTITY = "Quantity"
    FEES_AND_COMM = "Fees & Comm"
    AMOUNT = "Amount"


MAIN_COLUMNS: Final = frozenset(column.value for column in RequiredTransactionsColumn)
MAIN_HISTORY: Final = "Charles Schwab transaction history"
AWARD_EXPORT: Final = "a Charles Schwab Equity Awards export"
# Labels Schwab writes for shares moving between accounts, with the count in
# Quantity. Without a Quantity, Security Transfer (an ACH cash movement, #597)
# and Journal are cash rows.
SHARE_TRANSFER_ACTIONS: Final = frozenset(
    {"Security Transfer", "Journal", "Journaled Shares"}
)


class RequiredAwardColumn(StrEnum):
    """Column names for Awards transactions file."""

    DATE = "Date"
    SYMBOL = "Symbol"
    FAIR_MARKET_VALUE_PRICE = "FairMarketValuePrice"


@dataclass
class AwardPrices:
    """Class to store initial stock prices."""

    award_prices: dict[dt.date, dict[str, Decimal]]

    lapse_priced_from: dict[str, dt.date] = field(default_factory=dict)
    """Earliest date each symbol is priced at, for prices read from Lapse rows.

    Those prices are stated in one file and the share counts they cost in
    another, so a split on or after one of these dates has to be refused
    rather than guessed at. Empty for the award-price CSV, which is not read
    that way.
    """

    from_complete_export: bool = False
    """Set when the award file was a complete export, which prices nothing.

    It decides two things: a vest the main history cannot price is answered
    with that, not with the claim that no award file was given; and a run
    that also loads a main history warns that nothing reconciles the two.
    """

    given: str = "with --schwab-award-file"
    """How the award file was given, for a message that names it."""

    def __bool__(self) -> bool:
        """Return True if not empty."""
        return bool(self.award_prices)

    def get(self, date: dt.date, symbol: str) -> tuple[dt.date, Decimal]:
        """Return the award's own date and price for a vest posted on `date`."""
        # Award dates may go back a few days, depending on
        # holidays or weekends, so we do a linear search
        # in the past to find the award price
        symbol = current_ticker(symbol, date, market=US_MARKET)
        for i in range(7):
            to_search = date - dt.timedelta(days=i)

            if (
                to_search in self.award_prices
                and symbol in self.award_prices[to_search]
            ):
                return (to_search, self.award_prices[to_search][symbol])
        raise KeyError(f"Award price is not found for symbol {symbol} for date {date}")


def action_from_str(label: str, file: Path) -> ActionType:
    """Convert string label to ActionType."""
    if label == "Buy":
        return ActionType.BUY

    if label == "Cancel Buy":
        # Not a purchase: it is dropped along with the Buy it reverses, and
        # a cancellation with no matching Buy fails the run.
        return ActionType.CANCEL_BUY

    if label == "Sell":
        return ActionType.SELL

    if label == "Sell to Open":
        return ActionType.OPTION_GRANT

    if label == "Buy to Close":
        return ActionType.OPTION_CLOSE

    if label == "Expired":
        return ActionType.OPTION_EXPIRY

    if label == "Assigned":
        return ActionType.OPTION_ASSIGNMENT

    if label in {"Buy to Open", "Sell to Close", "Exercised"}:
        raise ParsingError(
            file,
            f"Schwab action '{label}' is a purchased-option transaction. "
            "Only written equity options (Sell to Open followed by Buy to "
            "Close, Expired or Assigned) are currently supported.",
        )

    if label in {
        "MoneyLink Transfer",
        "Misc Cash Entry",
        "Service Fee",
        "Wire Funds",
        "Wire Sent",
        "Funds Received",
        "Journal",
        "Cash In Lieu",
        "Visa Purchase",
        "MoneyLink Deposit",
        "MoneyLink Adj",  # likely a returned transfer
        "Security Transfer",
    }:
        return ActionType.TRANSFER

    if label == "Stock Plan Activity":
        return ActionType.STOCK_ACTIVITY

    if label in {
        "Qualified Dividend",
        "Cash Dividend",
        "Qual Div Reinvest",
        "Div Adjustment",
        "Special Qual Div",
        "Non-Qualified Div",
    }:
        return ActionType.DIVIDEND

    if label in {
        "NRA Tax Adj",
        "NRA Withholding",
        "NRA Withhold",
        "Foreign Tax Paid",
    }:
        return ActionType.DIVIDEND_TAX

    # A depositary's ADR fee is a charge for holding the shares, not a cost of
    # acquiring or disposing of them (TCGA 1992 s38), so it moves the cash
    # balance and adds to no holding's cost.
    if label in {
        "ADR Mgmt Fee",
        "Adjustment",
        "IRS Withhold Adj",
        "Wire Funds Adj",
    }:
        return ActionType.ADJUSTMENT

    if label in {"Short Term Cap Gain", "Long Term Cap Gain"}:
        return ActionType.CAPITAL_GAIN

    if label == "Spin-off":
        return ActionType.SPIN_OFF

    if label in {"Credit Interest", "Bond Interest"}:
        return ActionType.INTEREST

    if label == "Reinvest Shares":
        return ActionType.REINVEST_SHARES

    if label == "Reinvest Dividend":
        return ActionType.REINVEST_DIVIDENDS

    if label == "Wire Funds Received":
        return ActionType.WIRE_FUNDS_RECEIVED

    if label == "Stock Split":
        return ActionType.STOCK_SPLIT

    if label in {"Cash Merger", "Cash Merger Adj"}:
        return ActionType.CASH_MERGER

    if label in {"Full Redemption", "Full Redemption Adj"}:
        return ActionType.FULL_REDEMPTION

    raise ParsingError(file, f"Unknown action: '{label}'", needs_update=True)


def _parse_decimal(
    row: OrderedDict[str, str],
    column: RequiredTransactionsColumn,
) -> Decimal | None:
    """Convert Schwab CSV column into Decimal, allowing optional blanks."""

    raw_value = row[column]
    if raw_value.strip(" $,") == "":
        return None

    # An option debit is written in accounting notation: (100.65) is -100.65.
    value = raw_value.strip()
    if value.startswith("(") and value.endswith(")"):
        value = f"-{value[1:-1]}"

    return parse_decimal(value, f"column '{column.value}'", strip="$,")


class SchwabTransaction(BrokerTransaction):
    """Represent single Schwab transaction."""

    # Why a vest is left without a price, which stops the run unless a RAW
    # row replaces it. None on every other row.
    unpriced: str | None = None
    # Date after "as of" on a split row; retained as ordering evidence while
    # the transaction date remains the date Schwab posted the row.
    as_of_date: dt.date | None = None

    def __init__(
        self,
        row_dict: OrderedDict[str, str],
        file: Path,
    ):
        """Create transaction from CSV row."""
        if len(row_dict) < NEW_COLUMNS_NUM or len(row_dict) > OLD_COLUMNS_NUM:
            # Old transactions had empty 9th column.
            raise UnexpectedColumnCountError(
                list(row_dict.values()), NEW_COLUMNS_NUM, file
            )
        if len(row_dict) == OLD_COLUMNS_NUM and list(row_dict.values())[-1] != "":
            raise ParsingError(file, f"Column {OLD_COLUMNS_NUM} should be empty")
        as_of_str = " as of "
        date_header = RequiredTransactionsColumn.DATE.value
        posted_date_str, separator, as_of_date_str = row_dict[date_header].partition(
            as_of_str
        )
        date_str = posted_date_str
        try:
            date = dt.datetime.strptime(date_str, "%m/%d/%Y").date()
        except ValueError as exc:
            raise ParsingError(
                file,
                f"Invalid date format: {date_str!r}, expected MM/DD/YYYY, "
                "e.g. '01/15/2023'",
            ) from exc
        # The date the export states. A vest priced from the award file is
        # re-dated to its vest, but the file's own date range and its row
        # order are in these dates.
        self.posted_on = date
        action_header = RequiredTransactionsColumn.ACTION.value
        self.raw_action = row_dict[action_header]
        if self.raw_action in SHARE_TRANSFER_ACTIONS:
            moved = _parse_decimal(row_dict, RequiredTransactionsColumn.QUANTITY)
            if moved is not None:
                shares = row_dict[RequiredTransactionsColumn.SYMBOL.value] or "shares"
                raise ParsingError(
                    file,
                    f"This {self.raw_action} row moves {abs(moved)} {shares} "
                    "into or out of the account, and cgt-calc does not read "
                    "transfers of shares from this export. For shares you moved "
                    "between your own accounts, see "
                    "https://cgt-calc.uk/transfers-gifts-and-fund-income/#shares-you-moved-between-your-own-accounts "
                    "for what to add, if anything, or "
                    "https://cgt-calc.uk/brokers/schwab/#known-limitations "
                    "if both are Schwab brokerage accounts. For shares that went "
                    "to or came from anyone else, including a spouse or civil "
                    "partner, the first of those pages says what to record. Then "
                    "remove this row from a working copy of the export.",
                )
        action = action_from_str(self.raw_action, file)
        if action == ActionType.STOCK_SPLIT and separator:
            # Retain the as-of date as evidence for placing trades relative to
            # the split; the transaction date stays the posted date.
            try:
                self.as_of_date = dt.datetime.strptime(
                    as_of_date_str, "%m/%d/%Y"
                ).date()
            except ValueError as exc:
                raise ParsingError(
                    file,
                    f"Invalid stock split as-of date format: {as_of_date_str!r}, "
                    "expected MM/DD/YYYY, e.g. '01/15/2023'",
                ) from exc
        symbol_header = RequiredTransactionsColumn.SYMBOL.value
        symbol = row_dict[symbol_header] if row_dict[symbol_header] != "" else None
        # A share transfer stopped above, so a TRANSFER left moves cash only.
        # A Cash In Lieu or Service Fee row can still name the share it was
        # paid for. Clear it, or the row reads as a move of that share.
        if action == ActionType.TRANSFER:
            symbol = None
        option_contract = None
        if action in {
            ActionType.OPTION_GRANT,
            ActionType.OPTION_CLOSE,
            ActionType.OPTION_EXPIRY,
            ActionType.OPTION_ASSIGNMENT,
        }:
            if (
                symbol is None
                or (option_contract := parse_option_contract(symbol, date)) is None
            ):
                raise ParsingError(
                    file,
                    f"Cannot parse the option contract symbol {symbol!r} for "
                    f"Schwab action '{self.raw_action}'",
                )
            symbol = str(option_contract)
        description = row_dict[RequiredTransactionsColumn.DESCRIPTION.value]
        if (
            action == ActionType.DIVIDEND_TAX
            and symbol is None
            and "SCHWAB1 INT" in description
        ):
            # Withholding on account-level cash interest, not tied to a security.
            action = ActionType.INTEREST_TAX
        price = _parse_decimal(row_dict, RequiredTransactionsColumn.PRICE)
        # Schwab can populate Price on a Stock Split row with an informational
        # share-price quote. It is not consideration paid or received.
        # Do not pass that quote as transaction money; fees and amount remain
        # intact and are still rejected by share-reorganisation validation.
        if action == ActionType.STOCK_SPLIT:
            price = None
        quantity = _parse_decimal(row_dict, RequiredTransactionsColumn.QUANTITY)
        fees = _parse_decimal(
            row_dict, RequiredTransactionsColumn.FEES_AND_COMM
        ) or Decimal(0)
        amount = _parse_decimal(row_dict, RequiredTransactionsColumn.AMOUNT)

        # Handle bonds/notes: CUSIP symbols have price per $100 face value
        price, fees = adjust_cusip_bond_price(symbol, price, quantity, amount, fees)

        currency = CurrencyCode("USD")
        broker = "Charles Schwab"
        super().__init__(
            date,
            action,
            symbol,
            description,
            quantity,
            price,
            fees,
            amount,
            currency,
            broker,
            option_contract=option_contract,
            # From the start, so that a rename held to the US applies while
            # the parser still compares tickers.
            market=US_MARKET,
        )

    @staticmethod
    def create(
        row_dict: OrderedDict[str, str], file: Path, awards_prices: AwardPrices
    ) -> SchwabTransaction:
        """Create and post process a SchwabTransaction."""
        transaction = SchwabTransaction(row_dict, file)
        if (
            transaction.price is None
            and transaction.action == ActionType.STOCK_ACTIVITY
        ):
            symbol = transaction.symbol
            if symbol is None:
                raise SymbolMissingError(transaction)
            # The transaction list dates a vest by when Schwab posted it, a few
            # days after the vest itself. The shares are acquired at the vest,
            # when the employee becomes beneficially entitled to them, not when
            # they are transferred (ERSM20420), and the award file's price is
            # the market value on that day, so the date is taken from the award
            # file along with the price.
            try:
                transaction.date, transaction.price = awards_prices.get(
                    transaction.date, symbol
                )
            except KeyError as err:
                context = (
                    f"the {symbol} stock activity of {transaction.quantity} "
                    f"on {transaction.date} has no price of its own"
                )
                if not awards_prices and not awards_prices.from_complete_export:
                    # A RAW row can still replace the vest with its own date
                    # and price, so the refusal waits for the replacements:
                    # refuse_unpriced_vests() raises it for a vest left.
                    transaction.unpriced = (
                        f"Cannot price a vest: {context}, and no Schwab Award "
                        "file was provided. Pass the Equity Awards transaction "
                        "history with --schwab-award-file."
                    )
                    return transaction
                if awards_prices.from_complete_export:
                    reason = (
                        f"the file given {awards_prices.given} is a complete "
                        "Equity Awards export, which prices no vest in a main "
                        "history. Pass the award-price CSV with "
                        "--schwab-award-file instead, or import the complete "
                        "export on its own if it holds everything the "
                        "calculation needs."
                    )
                else:
                    reason = (
                        "the Schwab Award file has no award price for it. Pass "
                        "the Equity Awards transaction history with "
                        "--schwab-award-file."
                    )
                raise ParsingError(
                    file, f"Cannot price a vest: {context}, and {reason}"
                ) from err
        return transaction


def _combine_cash_merger_pair(
    cash_merger: SchwabTransaction,
    cash_merger_adj: SchwabTransaction,
    transactions_file: Path,
) -> SchwabTransaction:
    """Combine Cash Merger + Cash Merger Adj into single transaction.

    Cash Merger: Has Amount (proceeds), No Quantity/Price
    Cash Merger Adj: Has Quantity (shares), No Amount

    Returns: Unified transaction with calculated price
    """
    if (
        cash_merger.description != cash_merger_adj.description
        or cash_merger.symbol != cash_merger_adj.symbol
        or cash_merger.date != cash_merger_adj.date
    ):
        raise ParsingError(
            transactions_file,
            f"Invalid Cash Merger format for {cash_merger.symbol} on "
            f"{cash_merger.date}: the Cash Merger and adjustment rows must "
            "have the same date, symbol and description",
        )

    amount = cash_merger.amount
    adjustment_quantity = cash_merger_adj.quantity
    if (
        amount is None
        or amount < 0
        or cash_merger.quantity is not None
        or cash_merger.price is not None
        or adjustment_quantity is None
        or adjustment_quantity >= 0
        or cash_merger_adj.amount is not None
        or cash_merger_adj.price is not None
    ):
        raise ParsingError(
            transactions_file,
            f"Invalid Cash Merger format for {cash_merger.symbol} on "
            f"{cash_merger.date}: expected non-negative proceeds only on the "
            "Cash Merger row and a negative share quantity only on the "
            "adjustment row",
        )

    # Create unified transaction
    unified = cash_merger
    # Quantity is negative (shares leaving), convert to positive for SELL
    unified.quantity = -adjustment_quantity
    unified.price = amount / unified.quantity
    unified.fees += cash_merger_adj.fees

    return unified


def _combine_full_redemption_pair(
    full_redemption_adj: SchwabTransaction,
    full_redemption: SchwabTransaction,
    transactions_file: Path,
) -> SchwabTransaction:
    """Combine Full Redemption Adj + Full Redemption into single transaction.

    Actual Schwab CSV format:
    Full Redemption Adj: Has Amount (proceeds), No Price/Quantity
    Full Redemption: Has Quantity (shares), No Price/Amount

    Returns: Unified transaction with calculated price
    """
    if (
        full_redemption_adj.description != full_redemption.description
        or full_redemption_adj.symbol != full_redemption.symbol
        or full_redemption_adj.date != full_redemption.date
    ):
        raise ParsingError(
            transactions_file,
            f"Invalid Full Redemption format for {full_redemption.symbol} on "
            f"{full_redemption.date}: the adjustment and redemption rows must "
            "have the same date, symbol and description",
        )

    amount = full_redemption_adj.amount
    redemption_quantity = full_redemption.quantity
    if (
        amount is None
        or amount < 0
        or full_redemption_adj.quantity is not None
        or full_redemption_adj.price is not None
        or redemption_quantity is None
        or redemption_quantity >= 0
        or full_redemption.price is not None
        or full_redemption.amount is not None
    ):
        raise ParsingError(
            transactions_file,
            f"Invalid Full Redemption format for {full_redemption.symbol} on "
            f"{full_redemption.date}: expected non-negative proceeds only on "
            "the adjustment row and a negative share quantity only on the "
            "redemption row",
        )

    # Create unified transaction (use Full Redemption as base for action type)
    unified = full_redemption
    # Quantity is negative (shares leaving), convert to positive
    unified.quantity = -redemption_quantity
    unified.amount = amount
    unified.price = amount / unified.quantity
    unified.fees += full_redemption_adj.fees

    return unified


def _unify_schwab_paired_transactions(
    transactions: list[SchwabTransaction],
    transactions_file: Path,
) -> list[SchwabTransaction]:
    """Unify paired transactions (Cash Merger and Full Redemption).

    Both follow a similar pattern where transactions are split into two rows:
    1. One row has the amount (proceeds)
    2. Other row has the quantity (shares)
    We combine them to calculate the price per share.

    Cash Merger pattern:
        Row 1: "Cash Merger" - Has Amount ($1000), No Quantity/Price
        Row 2: "Cash Merger Adj" - Has Quantity (-100 shares), No Amount
        Result: Sell 100 shares at $10/share

    Full Redemption pattern:
        Row 1: "Full Redemption Adj" - Has Quantity (-100 shares), No Amount
        Row 2: "Full Redemption" - Has Amount ($1000), No Quantity/Price
        Result: Sell 100 shares at $10/share
    """
    filtered: list[SchwabTransaction] = []
    i = 0
    while i < len(transactions):
        transaction = transactions[i]

        if transaction.raw_action == "Cash Merger Adj":
            # Cash Merger Adj comes AFTER Cash Merger
            if len(filtered) == 0:
                raise ParsingError(
                    transactions_file,
                    "Cash Merger Adj must be preceded by a Cash Merger transaction",
                )
            main_transaction = filtered[-1]
            adj_transaction = transaction

            if main_transaction.raw_action != "Cash Merger":
                raise ParsingError(
                    transactions_file,
                    "Cash Merger Adj must immediately follow a Cash Merger transaction",
                )

            unified = _combine_cash_merger_pair(
                main_transaction, adj_transaction, transactions_file
            )

            # Replace the previous Cash Merger with unified transaction
            filtered[-1] = unified
            LOGGER.warning(
                "Cash Merger support is not complete and doesn't cover the "
                "cases when shares are received aside from cash, "
                "please review this transaction carefully:\n"
                "    %s: %s units on %s for %s %s (%s)",
                unified.symbol,
                unified.quantity,
                unified.date,
                unified.amount,
                unified.currency,
                unified.broker,
            )

        elif transaction.raw_action == "Full Redemption Adj":
            # Full Redemption Adj comes BEFORE Full Redemption
            if i + 1 >= len(transactions):
                raise ParsingError(
                    transactions_file,
                    "Full Redemption Adj must be followed by a Full Redemption "
                    "transaction",
                )
            adj_transaction = transaction
            main_transaction = transactions[i + 1]

            if main_transaction.raw_action != "Full Redemption":
                raise ParsingError(
                    transactions_file,
                    "Full Redemption Adj must be followed by a Full Redemption "
                    "transaction",
                )

            unified = _combine_full_redemption_pair(
                adj_transaction, main_transaction, transactions_file
            )

            # Add unified transaction and skip next (Full Redemption)
            filtered.append(unified)
            i += 1  # Skip the Full Redemption transaction
            LOGGER.warning(
                "Full Redemption combined with adjustment: %s",
                unified,
            )

        else:
            filtered.append(transaction)

        i += 1

    return filtered


def _is_matching_buy(buy_txn: SchwabTransaction, cancel_txn: SchwabTransaction) -> bool:
    """Whether buy_txn is the purchase that cancel_txn reverses.

    The raw action is compared rather than the action type, so a cancellation
    can never pair with another cancellation.
    """
    return (
        buy_txn.raw_action == "Buy"
        and buy_txn.symbol == cancel_txn.symbol
        and buy_txn.quantity == cancel_txn.quantity
        and buy_txn.price == cancel_txn.price
    )


def _find_matching_buy(
    transactions: list[SchwabTransaction],
    cancel_idx: int,
    consumed: set[int],
) -> int | None:
    """Find the index of the Buy that the Cancel Buy at cancel_idx reverses.

    The list is newest-first, so the purchase being reversed normally sits at
    a higher index than the cancellation. When the two share a date the export
    orders them arbitrarily, so the purchase can equally sit just above it;
    those rows are searched as well. A purchase on a date later than the
    cancellation is never a match, because it had not happened yet when the
    cancellation was recorded.

    Args:
        transactions: Parsed Schwab transactions, newest-first
        cancel_idx: Index of the Cancel Buy to reconcile
        consumed: Indices already claimed by an earlier pair

    Returns:
        Index of the matching Buy, or None when there is none

    """
    cancel_txn = transactions[cancel_idx]

    # Older rows, out to the edge of the search window.
    for buy_idx in range(cancel_idx + 1, len(transactions)):
        buy_txn = transactions[buy_idx]
        if (
            abs((buy_txn.posted_on - cancel_txn.posted_on).days)
            > CANCEL_BUY_SEARCH_DAYS
        ):
            break
        if buy_idx not in consumed and _is_matching_buy(buy_txn, cancel_txn):
            return buy_idx

    # Newer rows, but only the ones sharing the cancellation's own date.
    for buy_idx in range(cancel_idx - 1, -1, -1):
        buy_txn = transactions[buy_idx]
        if buy_txn.posted_on != cancel_txn.posted_on:
            break
        if buy_idx not in consumed and _is_matching_buy(buy_txn, cancel_txn):
            return buy_idx

    return None


def _filter_cancelled_buy_transactions(
    transactions: list[SchwabTransaction],
    file: Path,
) -> list[SchwabTransaction]:
    """Filter out Cancel Buy transactions and their matching Buy transactions.

    Schwab reports both the original Buy and a "Cancel Buy" transaction when a
    purchase is cancelled. Both need to be removed to avoid incorrect capital
    gains calculations.

    This is a Schwab-specific quirk - other brokers may not report cancellations
    at all or may handle them differently.

    Note: this runs on the raw, newest-first ordered list of transactions as
    read from the Schwab export (before ``transactions.reverse()`` is applied
    by the caller). A Cancel Buy row is chronologically *after* the Buy it
    cancels, so in a newest-first list the Cancel Buy normally has a *lower*
    index than its Buy. Same-date rows are the exception, since the export
    orders those arbitrarily; see ``_find_matching_buy`` for how both are
    searched.

    Args:
        transactions: List of parsed Schwab transactions, newest-first
        file: Source file, for error reporting

    Returns:
        Filtered list with Cancel Buy pairs removed

    Raises:
        ParsingError: If a Cancel Buy has no matching Buy

    """
    indices_to_remove: set[int] = set()

    # Find all Cancel Buy transactions
    for cancel_idx, transaction in enumerate(transactions):
        if transaction.raw_action != "Cancel Buy":
            continue

        # Already marked for removal
        if cancel_idx in indices_to_remove:
            continue

        buy_idx = _find_matching_buy(transactions, cancel_idx, indices_to_remove)

        if buy_idx is not None:
            # Found matching pair - mark both for removal
            indices_to_remove.add(cancel_idx)
            indices_to_remove.add(buy_idx)
            buy_txn = transactions[buy_idx]
            LOGGER.debug(
                "Matched Cancel Buy with original Buy: symbol=%s, qty=%s, "
                "price=%s, buy_date=%s, cancel_date=%s",
                buy_txn.symbol,
                buy_txn.quantity,
                buy_txn.price,
                buy_txn.date,
                transaction.date,
            )
        else:
            # A cancellation with nothing to reverse means the export does not
            # reach back to the purchase, or that purchase settled outside the
            # window above. Either way the pair cannot be reconciled and the
            # row cannot be processed, so refuse here, where the row's meaning
            # is still known. Left in place it would reach the calculator,
            # which refuses any action it does not handle but can only report
            # an unprocessed action type, naming neither the cancellation nor
            # what to do about it.
            # A directory load passes the directory, so name the file and line
            # the row records: "remove this row" needs to say which row.
            source = transaction.source
            raise ParsingError(
                source.file if source and source.file else file,
                f"Found a {transaction.raw_action} for {transaction.symbol} on "
                f"{transaction.date} with no Buy to match it in the "
                f"{CANCEL_BUY_SEARCH_DAYS} days before. The purchase may be "
                "missing from the export, older than that window, recorded "
                "with a different quantity or price, or already reversed by "
                "another cancellation. Remove this row; remove the purchase "
                "with it only if the purchase is still in the export and no "
                "other cancellation reverses it.",
                row_index=source.row if source else None,
            )

    if indices_to_remove:
        LOGGER.info(
            "Removed %d cancelled transaction(s) and their originals",
            len(indices_to_remove),
        )

    return [txn for i, txn in enumerate(transactions) if i not in indices_to_remove]


@dataclass(frozen=True)
class _Export:
    """One Schwab CSV from a directory, with the dates it actually covers."""

    rows: list[SchwabTransaction]
    file_path: Path

    @property
    def oldest(self) -> dt.date:
        """Earliest date the file states."""
        return min(row.posted_on for row in self.rows)

    @property
    def newest(self) -> dt.date:
        """Latest date the file states."""
        return max(row.posted_on for row in self.rows)


def _reject_overlapping_exports(exports: list[_Export]) -> None:
    """Refuse two exports whose transaction dates overlap.

    A Schwab CSV carries no transaction id, so a row repeated by an overlap is
    indistinguishable from a genuine repeat of the same trade: two identical
    buys of the same size and price on one day are a real thing. Continuing
    would report a disposal or acquisition that never happened, and would leave
    the order of a shared date decided by the filename.

    The comparison is over the dates present in each file rather than the range
    the user asked Schwab for. That is the stricter reading of what matters: if
    two requested ranges overlap but no transaction falls in the shared window,
    nothing is duplicated and there is nothing to refuse.
    """
    ordered = sorted(exports, key=lambda export: (export.oldest, export.newest))
    for earlier, later in itertools.pairwise(ordered):
        if later.oldest <= earlier.newest:
            raise ParsingError(
                later.file_path,
                f"has transactions from {later.oldest} to {later.newest}, "
                f"overlapping {earlier.file_path.name} ({earlier.oldest} to "
                f"{earlier.newest}). A Schwab CSV has no transaction id, so "
                "cgt-calc cannot tell a row repeated by the overlap from a "
                "genuine repeat of the same trade, and would count both. "
                "Re-export the ranges so they do not overlap, or remove the "
                "redundant file. If these are exports from two different "
                "Schwab accounts, cgt-calc cannot combine them: the CSV does "
                "not say which account a row belongs to.",
            )


def _award_rows(
    lines: list[list[str]],
    schwab_award_transactions_file: Path,
) -> Iterator[tuple[int, dict[str, str]]]:
    """Join the two halves of each award-price CSV row, with the upper one's number.

    Called only for text ``_is_complete_award_export`` classified as the
    award-price CSV, so the first row holds every ``RequiredAwardColumn``.
    """
    header = lines[0]

    # Remove header
    lines = lines[1:]

    if len(lines) % 2:
        raise UnexpectedRowCountError(len(lines), schwab_award_transactions_file)

    for offset in range(0, len(lines), 2):
        upper_row = lines[offset]
        lower_row = lines[offset + 1]
        row_index = offset + 2

        if len(upper_row) != len(header):
            raise UnexpectedColumnCountError(
                upper_row,
                len(header),
                schwab_award_transactions_file,
                row_index=row_index,
            )
        # Some exports append an extra empty column to the lower row.
        if len(lower_row) == len(header) + 1 and lower_row[-1] == "":
            lower_row.pop()
        if len(lower_row) != len(header):
            raise UnexpectedColumnCountError(
                lower_row,
                len(header),
                schwab_award_transactions_file,
                row_index=row_index + 1,
            )

        # in this format each logical row is split into two rows,
        # so we combine them safely below
        row = []
        for column_index, (upper_col, lower_col) in enumerate(
            zip(upper_row, lower_row, strict=True), start=1
        ):
            if upper_col and lower_col:
                raise ParsingError(
                    schwab_award_transactions_file,
                    f"Both halves of the split award row (rows {row_index} and "
                    f"{row_index + 1}) contain data in column {column_index}",
                    row_index=row_index,
                )
            row.append(upper_col + lower_col)

        yield row_index, dict(zip(header, row, strict=True))


def _refuse_incomplete_award_rows(lines: list[list[str]], file_path: Path) -> None:
    """Refuse an award-price CSV with a vest that it cannot price.

    Only a description of the file asks this. A calculation leaves such a row
    out, and stops only if a vest needs its price.
    """
    symbol_column = RequiredAwardColumn.SYMBOL.value
    price_column = RequiredAwardColumn.FAIR_MARKET_VALUE_PRICE.value
    for row_index, row in _award_rows(lines, file_path):
        # The Action column is optional. A cash row, such as a Journal, needs
        # neither value.
        vest = row.get("Action") == LAPSE_ACTION
        if not row[symbol_column].strip() and (vest or row[price_column]):
            raise ParsingError(
                file_path,
                f"This award has no {symbol_column}, so its price cannot be used.",
                row_index=row_index,
            )
        if vest and not row[price_column]:
            raise ParsingError(
                file_path,
                f"This award of {row[symbol_column]} has no {price_column}.",
                row_index=row_index + 1,
            )


def _award_prices_from_lines(
    lines: list[list[str]],
    schwab_award_transactions_file: Path,
) -> AwardPrices:
    """Read initial stock prices from the rows of an award-price CSV."""
    initial_prices: dict[dt.date, dict[str, Decimal]] = defaultdict(dict)

    for row_index, row_dict in _award_rows(lines, schwab_award_transactions_file):
        date_str = row_dict[RequiredAwardColumn.DATE.value]
        try:
            date = dt.datetime.strptime(date_str, "%Y/%m/%d").date()
        except ValueError:
            try:
                date = dt.datetime.strptime(date_str, "%m/%d/%Y").date()
            except ValueError as err:
                # The upper half of the split award row states the date.
                raise ParsingError(
                    schwab_award_transactions_file,
                    f"Invalid date format: {date_str!r}, expected MM/DD/YYYY "
                    "or YYYY/MM/DD, e.g. '01/15/2023'",
                    row_index=row_index,
                ) from err
        symbol_header = RequiredAwardColumn.SYMBOL.value
        symbol = row_dict[symbol_header] if row_dict[symbol_header] != "" else None
        fair_market_value_price_header = (
            RequiredAwardColumn.FAIR_MARKET_VALUE_PRICE.value
        )
        price_str = row_dict[fair_market_value_price_header]
        try:
            price = (
                parse_decimal(
                    price_str, f"column '{fair_market_value_price_header}'", strip="$,"
                )
                if price_str != ""
                else None
            )
        except ValueError as err:
            # This file is read outside StandardCSVParser, so nothing else
            # turns the helper's ValueError into an error naming the row.
            # The format splits each award over two rows and states the price
            # on the lower one, which is the row the reader has to correct.
            raise ParsingError(
                schwab_award_transactions_file, str(err), row_index=row_index + 1
            ) from err
        if symbol is not None and price is not None:
            symbol = current_ticker(symbol, date, market=US_MARKET)
            initial_prices[date][symbol] = price
    return AwardPrices(award_prices=dict(initial_prices))


def _reject_split_of_a_lapse_priced_symbol(
    transactions: list[BrokerTransaction], awards_prices: AwardPrices
) -> None:
    """Refuse a main history that splits a symbol priced from Lapse rows.

    The award export states the price and the main history states the number
    of shares. A split restates the records before it, and neither file says
    whether it restated both, so a cost out by the split factor would pass
    every check the calculator makes. Checked over the whole history rather
    than per row because the split can be exported after the vest it affects.

    A split strictly before every price the award file states for the symbol
    is not a problem, and is the same boundary the split table gets: there is
    no earlier award record for it to have restated. Someone who held the
    share before joining the plan is the ordinary case.

    Only the JSON path fills in `lapse_priced_from`. The award-price CSV is
    untouched: it has always been read this way, and narrowing it now would
    reject histories that work today.
    """
    for transaction in transactions:
        if transaction.action is not ActionType.STOCK_SPLIT or not transaction.symbol:
            continue
        # Already the current ticker: the shared rename step has run.
        symbol = transaction.symbol
        first_priced = awards_prices.lapse_priced_from.get(symbol)
        if first_priced is None or transaction.date < first_priced:
            continue
        message = (
            f"This history records a {symbol} stock split on "
            f"{transaction.date}, and the Equity Awards export prices a "
            f"{symbol} vest on {first_priced}, on or before it. A split "
            "restates the share counts before it, and neither file says "
            "whether the price and the count were restated together, so the "
            "acquisition cost could be out by the split factor with nothing "
            "to show for it. " + COMPLETE_EXPORT_CAVEAT
        )
        source = transaction.source
        if source is None or source.file is None:
            raise CgtError(message)
        raise ParsingError(source.file, message, row_index=source.row)


def _award_content(text: str) -> str:
    """Drop the leading noise the award readers tolerate before classifying.

    A complete export already tolerated it, and a price CSV led by a
    byte-order mark or a blank line is read too.
    """
    return text.lstrip("\ufeff \t\r\n")


def _is_award_export(content: str, file_path: Path) -> bool:
    """Say whether the award readers take this text for an export of theirs."""
    try:
        if _is_complete_award_export(content, file_path) and content.startswith("{"):
            read_json_transactions(content, file_path)
    except ParsingError:
        return False
    return True


def _is_complete_award_export(content: str, file_path: Path) -> bool:
    """Say which Equity Awards export the award input holds.

    The contents decide, not the filename: users rename these exports, and
    ``--schwab-award-file`` takes either kind. The header alone decides, so a
    file holding nothing but a header is still routed to the reader that owns
    its layout and reports the shortage in that layout's own terms.
    """
    if content.startswith("{"):
        return True
    header = next(csv.reader(io.StringIO(content)), [])
    # The complete layout is tested first because a real one also carries
    # FairMarketValuePrice; only the last two columns are unique to it.
    if COMPLETE_CSV_COLUMNS.issubset(header):
        return True
    if {column.value for column in RequiredAwardColumn}.issubset(header):
        return False
    raise ParsingError(
        file_path,
        "This is not a Schwab Equity Awards export cgt-calc reads. The "
        "award-price CSV holds Date, Symbol and FairMarketValuePrice; the "
        "complete CSV holds VestFairMarketValue and PurchaseFairMarketValue; "
        "the JSON export starts with '{'.",
        row_index=1,
    )


class SchwabParser(BaseSingleFileParser[BrokerTransaction]):
    """Parser for Charles Schwab transaction files."""

    arg_name = "schwab"
    pretty_name = "Charles Schwab"
    format_name = "CSV"
    deprecated_flags: ClassVar[list[str]] = ["--schwab"]
    # Schwab cannot inherit BaseDirParser, which would rename --schwab-file to
    # --schwab-dir, so it declares the same directory conventions by hand and
    # reads them through cls in load_from_dir.
    glob_dir: ClassVar[str] = "*.csv"

    awards_prices: AwardPrices = AwardPrices(award_prices={})

    @classmethod
    @override
    def recognise(cls, text: str, file_path: Path) -> list[str]:
        """Name each Schwab input the text is, by the checks its readers make."""
        kinds = []
        header = next(csv.reader(io.StringIO(text)), [])
        if not missing_columns(MAIN_COLUMNS, header):
            kinds.append(MAIN_HISTORY)
        if _is_award_export(_award_content(text), file_path):
            kinds.append(AWARD_EXPORT)
        return kinds

    @classmethod
    @override
    def given_options(cls, input_files: Mapping[str, Path]) -> list[tuple[str, Path]]:
        """List each Schwab option the run gives, with its path.

        The main history comes first: a file two options both give is named by
        the first of them.
        """
        given = super().given_options(input_files)
        main_options = {"--schwab-file": 0, "--schwab-dir": 1}
        return sorted(given, key=lambda pair: main_options.get(pair[0], 2))

    @classmethod
    @override
    def option_fills(cls, option: str, kind: str) -> bool:
        """Say whether `option` gives the input a `kind` file would fill."""
        award_options = {"--schwab-award-file", "--schwab-equity-award-json"}
        return (option in award_options) == (kind == AWARD_EXPORT)

    @classmethod
    @override
    def takes_several(cls, kind: str) -> bool:
        """Read several main-history exports together, as `--schwab-dir` does."""
        return kind == MAIN_HISTORY

    @classmethod
    @override
    def options(cls) -> list[InputOption]:
        """List the options that give Schwab's files."""
        return [
            InputOption(
                "--schwab-award-file",
                "Charles Schwab Equity Awards export as CSV or JSON: the "
                "award account's complete history, or the export that only "
                "prices vests in the main history",
                deprecated_flags=("--schwab-award",),
            ),
            # Named when it read only JSON, and replaced by --schwab-award-file,
            # which reads every layout. It keeps a name of its own rather than
            # being a deprecated flag of that option, so that given both,
            # _load_award_file refuses the pair and says how to choose between
            # the two files.
            InputOption(
                "--schwab-equity-award-json",
                None,
                deprecated_flags=("--schwab_equity_award_json",),
            ),
            # Schwab keeps both forms: `--schwab-file` predates the directory
            # support, so removing it would break every existing command. The
            # other directory brokers replaced their file flag instead.
            InputOption(
                "--schwab-dir",
                "directory with several Charles Schwab transaction history "
                "exports in CSV format (incompatible with --schwab-file)",
                folder=True,
            ),
            *super().options(),
        ]

    @classmethod
    @override
    def load_inputs(
        cls, input_files: Mapping[str, Path], plain_inputs: Sequence[PlainInput]
    ) -> list[BrokerTransaction]:
        """Load the files given by option, then the plain INPUTs."""
        main_file = input_files.get("schwab_file")
        main_dir = input_files.get("schwab_dir")
        if main_dir and main_file:
            # main() rejects this through argparse, for the usage message and
            # exit code 2. Repeated here because this is the layer that knows
            # both flags: taking the directory branch silently would drop
            # every transaction in the file. Checked before any I/O so a bad
            # award file can't mask the real problem.
            raise CgtError(
                "--schwab-file and --schwab-dir cannot be used together. Pass "
                "the directory holding every export, or the single file."
            )
        # Recognition refuses plain main-history files next to an option.
        plain_main = [plain for plain in plain_inputs if plain.kind == MAIN_HISTORY]
        plain_awards = [plain for plain in plain_inputs if plain.kind == AWARD_EXPORT]
        main_given = bool(main_file or main_dir or plain_main)
        award_file = input_files.get("schwab_award_file")
        award_json = input_files.get("schwab_equity_award_json")
        award_transactions = cls._load_award_file(
            award_file, award_json, plain_awards, main_given=main_given
        )
        main_transactions: list[BrokerTransaction] = []
        if main_dir:
            main_transactions += cls.load_from_dir(main_dir)
        elif main_file:
            main_transactions += cls.load_from_file(main_file)
        elif len(plain_main) == 1:
            main_transactions += cls.load_plain(plain_main[0])
        elif plain_main:
            # Several exports of one account, read as the directory is read.
            main_transactions += cls.load_from_files(
                [plain.path for plain in plain_main],
                ", ".join(str(plain.path) for plain in plain_main),
            )
        # Nothing reconciles a complete export with a main history, so the
        # combination is accepted with a warning rather than refused. Only
        # once the main history has loaded: a run that stops on it produces no
        # report to check.
        if cls.awards_prices.from_complete_export and main_given:
            award_path = award_file or award_json or plain_awards[0].path
            LOGGER.warning(
                "%s was imported %s alongside the main "
                "Schwab history. cgt-calc does not check one against the "
                "other, so a vest, sale, dividend or cash movement recorded "
                "in both files is counted twice. Check that none appears in "
                "both before relying on this report.",
                "stdin" if award_path == STDIN_PATH else award_path,
                cls.awards_prices.given,
            )
        # The registry reports both under this parser's name, "Charles
        # Schwab". Only that progress line: each transaction still records
        # the parser that read it.
        transactions = award_transactions + main_transactions
        # Schwab shows every holding under a US symbol. A foreign fund bought
        # through it appears under its over-the-counter symbol, five letters
        # ending in F, not under the ticker of its home listing.
        for transaction in transactions:
            transaction.market = US_MARKET
        return transactions

    @classmethod
    @override
    def read_alone(cls, file_path: Path, kind: str) -> FileContents:
        """Read one recognised file, with no other file's prices, to describe it."""
        cls.awards_prices = AwardPrices(award_prices={})
        try:
            if kind == AWARD_EXPORT:
                return cls._read_award_file_alone(file_path)
            text = read_input(file_path, cls.encoding)
            rows = cls._read_rows(io.StringIO(text), file_path)
            # Before the pairing below, which makes two rows one.
            dates = [row.posted_on for row in rows]
            return FileContents(
                kind, dates, _unify_schwab_paired_transactions(rows, file_path)
            )
        finally:
            cls.awards_prices = AwardPrices(award_prices={})

    @classmethod
    def _read_award_file_alone(cls, file_path: Path) -> FileContents:
        """Read an award export as if beside the history that it may price."""
        text = read_input(file_path, cls.encoding)
        transactions = cls._load_award_file(
            None, None, [PlainInput(file_path, AWARD_EXPORT, text)], main_given=True
        )
        if cls.awards_prices.from_complete_export:
            dates = [transaction.date for transaction in transactions]
            return FileContents(AWARD_EXPORT, dates, transactions)
        content = _award_content(text)
        # The JSON reader has checked each vest itself.
        if not content.startswith("{"):
            _refuse_incomplete_award_rows(
                list(csv.reader(io.StringIO(content))), file_path
            )
        return FileContents(f"{AWARD_EXPORT} that only prices vests", [], [])

    @classmethod
    def _load_award_file(
        cls,
        award_file: Path | None,
        award_json: Path | None,
        plain_awards: Sequence[PlainInput],
        *,
        main_given: bool,
    ) -> list[BrokerTransaction]:
        """Read --schwab-award-file and route it by what it holds.

        An award-price CSV supplies `awards_prices` and imports nothing, and
        so does the JSON export whose every row is a Lapse; a complete export
        imports its own history and prices no vests. Either way
        `awards_prices` is assigned, because it is class-level state and
        leaving it would price this run's vests from the last run's file.

        One export per run. Two would only be needed by an account with some
        vests delivered to the brokerage account and others held in the award
        account, and none is known to exist.
        """
        cls.awards_prices = AwardPrices(award_prices={})
        if award_file and award_json:
            raise CgtError(
                "--schwab-award-file and --schwab-equity-award-json were both "
                "given. cgt-calc reads one Equity Awards export per run: pass "
                "it with --schwab-award-file. --schwab-equity-award-json is "
                "the deprecated name for the same option. To choose between "
                "the files, see "
                # One literal, so that the link check reads the whole address.
                "https://cgt-calc.uk/brokers/schwab/#combining-a-main-history-with-a-complete-export"
            )
        award_path = award_file or award_json
        text = None
        given = AwardPrices.given
        # Recognition refuses an award INPUT next to the option, and a second.
        for plain in plain_awards:
            award_path, text, given = plain.path, plain.text, "as INPUT"
        if award_path is None:
            return []
        # Read once and classify the text: stdin cannot be reopened, and the
        # reader that owns the layout is handed this same content.
        parsing_msg("stdin" if award_path == STDIN_PATH else award_path)
        if text is None:
            text = read_input(award_path, cls.encoding)
        content = _award_content(text)
        if not _is_complete_award_export(content, award_path):
            cls.awards_prices = _award_prices_from_lines(
                list(csv.reader(io.StringIO(content))), award_path
            )
            return []
        # Before the checks below, and for the same reason the price CSV is
        # exempt from them: an export whose every row is a Lapse states vest
        # prices and no transactions, so it can neither duplicate a history
        # nor need reconciling with one.
        #
        # Classified, then checked against the other inputs, and only then
        # read. A file passed without the main history it exists to price has
        # to be answered with the input it is missing, not with the first of
        # its rows cgt-calc declines to use.
        price_only = lapse_only_rows(content, award_path)
        if price_only is not None:
            if not main_given:
                raise CgtError(price_only_alone_message())
            rows, names = price_only
            lapse_prices = lapse_award_prices(rows, award_path, names)
            first_priced: dict[str, dt.date] = {}
            for priced_date, prices in sorted(lapse_prices.items()):
                for symbol in prices:
                    first_priced.setdefault(symbol, priced_date)
            cls.awards_prices = AwardPrices(
                award_prices=lapse_prices, lapse_priced_from=first_priced
            )
            return []
        cls.awards_prices = AwardPrices(
            award_prices={}, from_complete_export=True, given=given
        )
        transactions: list[BrokerTransaction] = list(
            SchwabEquityAwardsParser.load_from_stream(
                io.StringIO(content), award_path, show_parsing_msg=False
            )
        )
        return transactions

    @classmethod
    @override
    def read_transactions(
        cls, file: TextIO, file_path: Path
    ) -> list[BrokerTransaction]:
        """Read Schwab transactions from file."""
        transactions = cls._read_rows(file, file_path)
        transactions = _unify_schwab_paired_transactions(transactions, file_path)
        transactions = _filter_cancelled_buy_transactions(transactions, file_path)
        transactions.reverse()
        return list(transactions)

    @classmethod
    @override
    def finalize_transactions(
        cls, transactions: list[BrokerTransaction]
    ) -> list[BrokerTransaction]:
        """Check and reconcile what only the whole account can answer.

        An opening option row and its outcome can sit in different files of
        one `--schwab-dir` export, so that pairing cannot run per file. A
        split can likewise be exported after the vest whose units it puts in
        doubt. The boundary hook runs exactly once, after every file has been
        read and stamped.
        """
        _reject_split_of_a_lapse_priced_symbol(transactions, cls.awards_prices)
        return reconcile_written_options(
            [row for row in transactions if isinstance(row, SchwabTransaction)]
        )

    @classmethod
    def load_from_dir(cls, dir_path: Path) -> list[BrokerTransaction]:
        """Read every CSV in the directory as one export.

        Schwab limits how much history one export can cover, so a long history
        arrives as several date-range files. They are parsed separately and
        then treated as a single export.

        Corporate-action pairing stays per file: both shapes it recognises are
        same-date by construction, and refusing overlapping exports first
        guarantees one date lives in exactly one file, so a pair can never be
        split. Cancellation matching is the opposite: the Buy a Cancel Buy
        reverses is up to CANCEL_BUY_SEARCH_DAYS away, so it routinely sits in
        the neighbouring file and can only be found once everything is merged.
        """
        files = sorted(dir_path.glob(cls.glob_dir, case_sensitive=False))
        return cls.load_from_files(
            [file_path for file_path in files if cls.file_path_filter(file_path)],
            f"directory {dir_path}",
            from_directory=True,
        )

    @classmethod
    def load_from_files(
        cls, files: list[Path], where: str, *, from_directory: bool = False
    ) -> list[BrokerTransaction]:
        """Read the files as one export, as `load_from_dir` describes.

        A directory and several plain INPUTs both come here, so the refusal
        of overlapping exports applies to both. `where` names the files in the
        warning that none holds a transaction.
        """
        # One directory is one declared account boundary, as it is for the
        # other directory brokers, so every file in it shares a token.
        account = next_account_token(cls.pretty_name)
        exports: list[_Export] = []
        for file_path in files:
            try:
                with (
                    reading_as(cls.encoding, file_path),
                    file_path.open(encoding=cls.encoding) as file,
                ):
                    parsing_msg(file_path)
                    text = read_text(file, file_path, cls.encoding)
                    rows = cls._read_rows(
                        io.StringIO(text), file_path, from_directory=from_directory
                    )
            except OSError as exc:
                advice = (
                    " Remove or move it out of the Schwab directory."
                    if from_directory
                    else ""
                )
                # Branch on what the path is, not on the exception type:
                # opening a directory raises IsADirectoryError on POSIX but
                # PermissionError on Windows. A plain INPUT is never one.
                if file_path.is_dir():
                    raise ParsingError(
                        file_path, f"is not a regular file.{advice}"
                    ) from exc
                raise ParsingError(
                    file_path,
                    f"could not be read ({exc.strerror or exc}).{advice}",
                ) from exc
            if rows:
                exports.append(_Export(rows=rows, file_path=file_path))

        # Before pairing, not after: an overlap is exactly what can put the two
        # halves of a corporate action in different files, and pairing would
        # then report a missing half rather than the overlap behind it. Pairing
        # only ever merges rows sharing a date, so it cannot change the span a
        # file covers and the answer here is the same either way.
        _reject_overlapping_exports(exports)

        exports = [
            replace(
                export,
                rows=_unify_schwab_paired_transactions(export.rows, export.file_path),
            )
            for export in exports
        ]
        for export in exports:
            # Rows are still newest-first here, so stamp a reversed view: index
            # has to rise with time, as it does on the single-file path where
            # stamping happens after the reverse.
            cls.stamp_source(list(reversed(export.rows)), export.file_path, account)

        # Every export is newest-first and no date spans two of them, so
        # ordering whole exports by their newest date makes the concatenation
        # newest-first without disturbing row order inside a file. Sorting the
        # rows themselves would have to break ties between files, and the only
        # tiebreak available is the filename.
        exports.sort(key=lambda export: export.newest, reverse=True)

        transactions = [row for export in exports for row in export.rows]
        if exports:
            # Every row is stamped with its own file, which an error names;
            # the file given here is only the fallback for a row without one.
            transactions = _filter_cancelled_buy_transactions(
                transactions, exports[0].file_path
            )
        transactions.reverse()

        # Checked after filtering, not before: a directory whose only rows are
        # a Buy and the Cancel Buy that reverses it ends up empty, and has to
        # warn like any other empty result.
        if not transactions:
            LOGGER.warning(
                "No transactions detected in %s for broker %s",
                where,
                cls.pretty_name,
            )
        # A directory is one account boundary and does not go through
        # load_from_file, so it finalizes here instead.
        parsed_transactions: list[BrokerTransaction] = list(transactions)
        return cls.finalize_transactions(
            cls.post_process_transactions(parsed_transactions)
        )

    @classmethod
    def _directory_help(cls, file_path: Path) -> str:
        return (
            f" Every {cls.glob_dir} in the directory is parsed as Schwab "
            f"transaction history; remove or move this file ({file_path.name}) "
            "out of the directory."
        )

    @classmethod
    def _read_rows(
        cls, file: TextIO, file_path: Path, *, from_directory: bool = False
    ) -> list[SchwabTransaction]:
        """Parse the rows of one Schwab CSV, without any cross-row pass.

        A ``classmethod`` because pricing a vest needs ``cls.awards_prices``,
        which ``load_inputs`` fills in from ``--schwab-award-file``.
        """
        lines = read_csv_rows(file, file_path)
        if not lines:
            message = "Charles Schwab transactions CSV file is empty."
            if from_directory:
                message += cls._directory_help(file_path)
            raise ParsingError(file_path, message)
        header = lines[0]

        if missing := missing_columns(MAIN_COLUMNS, header):
            directory_help = ""
            if from_directory:
                directory_help = cls._directory_help(file_path)
                award_headers = {column.value for column in RequiredAwardColumn}
                if award_headers.issubset(header):
                    directory_help += " Pass it with --schwab-award-file instead."
            raise ParsingError(
                file_path,
                f"Missing columns in Schwab transaction file: {', '.join(sorted(missing))}."
                f"{directory_help}",
                row_index=1,
            )

        transactions: list[SchwabTransaction] = []
        for index, row in enumerate(lines[1:], start=2):
            if is_blank_row(row):
                continue

            if len(row) != len(header):
                raise UnexpectedColumnCountError(
                    row, len(header), file_path, row_index=index
                )

            try:
                transaction = SchwabTransaction.create(
                    OrderedDict(zip(header, row, strict=True)),
                    file_path,
                    cls.awards_prices,
                )
            except ParsingError as err:
                err.add_row_context(index)
                raise
            except ValueError as err:
                raise ParsingError(file_path, str(err), row_index=index) from err

            transaction.source = TransactionSource(row=index)
            transactions.append(transaction)
        # Cancel Buy matching compares tickers before the shared loader's
        # rename step runs, and the directory path does not reach that step
        # at all, so the rows take their current ticker here.
        use_current_tickers(transactions, file_path)
        return transactions
