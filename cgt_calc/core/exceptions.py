"""Exception types for the various error conditions."""

from __future__ import annotations

from contextlib import contextmanager
import csv
import io
from typing import TYPE_CHECKING, Final, NamedTuple

from .util import display_str, is_row_detail_shown, strip_zeros

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    import datetime as dt
    from decimal import Decimal
    from pathlib import Path

    from .model import BrokerTransaction, CurrencyCode, Isin


class RejectedInput(NamedTuple):
    """A plain INPUT that cannot be read as an export, and the reason printed."""

    path: Path
    reason: str


class Shortfall(NamedTuple):
    """What a disposal was refused for: the units available and those wanted.

    `wanted` is None where the refusal comes before the row's quantity is
    checked, as it does for a share never held. `available` can include
    purchases later in the day on a day that renames the holding, so it is not
    always what was held.
    """

    available: Decimal
    wanted: Decimal | None


class CgtError(Exception):
    """Base class for exceptions."""

    def __init__(
        self,
        *args: object,
        needs_update: bool = False,
        rejected_inputs: Sequence[RejectedInput] = (),
    ) -> None:
        """Initialise; `needs_update` marks a failure that may need a cgt-calc update.

        The CLI follows such a failure with the advice on upgrading and
        reporting it. It suits an unchanged broker export cgt-calc does not
        recognise, or a failed check of cgt-calc's own workings.
        `rejected_inputs` names the files that cannot be read as exports, in
        the order the message lists them.
        """
        super().__init__(*args)
        self.needs_update = needs_update
        self.rejected_inputs = tuple(rejected_inputs)


class ParsingError(CgtError):
    """Parsing error."""

    def __init__(
        self,
        file: Path,
        message: str,
        *,
        row_index: int | None = None,
        needs_update: bool = False,
    ) -> None:
        """Initialise."""
        self.file = file
        self.detail = message
        self.row_index = row_index
        self._update_message()
        super().__init__(self.message, needs_update=needs_update)

    def _update_message(self) -> None:
        location = f"While parsing {self.file}"
        if self.row_index is not None:
            location += f", row {self.row_index}"
        self.message = f"{location}: {self.detail}"
        self.args = (self.message,)

    def add_row_context(self, row_index: int) -> None:
        """Attach the row number to the error context."""
        self.row_index = row_index
        self._update_message()


def not_text_in(encoding: str, file: Path) -> ParsingError:
    """Say that ``file`` is not text in ``encoding``, and how to put it right."""
    name = "UTF-8" if encoding.lower().startswith("utf") else encoding.title()
    # The stdin marker, const.STDIN_PATH, which cannot be imported here
    # without a cycle.
    if str(file) == "-":
        detail = (
            f"standard input is not {name} text. What is piped or redirected "
            f"into it must be {name}."
        )
    else:
        detail = (
            f"this file is not {name} text. Save it as {name}, or use the "
            "original file if another program re-saved it."
        )
    return ParsingError(file, detail)


@contextmanager
def reading_as(encoding: str, file: Path) -> Generator[None]:
    """Report text that is not in ``encoding`` as a parsing error naming the file.

    Text is decoded as it is read, not when the file is opened, so this wraps
    the reading rather than the ``open`` call.
    """
    try:
        yield
    except UnicodeDecodeError as err:
        raise not_text_in(encoding, file) from err


@contextmanager
def saving(what: str, file: Path, instead: str) -> Generator[None]:
    """Report a failure to write `file` as a message; `instead` is the way round it."""
    try:
        yield
    except OSError as err:
        raise CgtError(
            f"Cannot save {what} to {file}: {err.strerror}. Close the file if "
            "another program has it open, and check that it and its folder can be "
            f"written to. {instead}"
        ) from err


def without_file(option: str) -> str:
    """Say how to run without a file that `option` names and cgt-calc saves."""
    return (
        f"To run without reading or saving this file, pass {option}= with nothing "
        "after the = sign."
    )


class UnsupportedBrokerCurrencyError(ParsingError):
    """Raised when a broker export uses an unsupported account currency."""

    def __init__(self, file: Path, broker: str, currency: str):
        """Initialise."""
        super().__init__(
            file,
            f"{broker} parser does not support the provided account currency: {currency}.",
        )


class InvalidTransactionError(CgtError):
    """Invalid transaction error."""

    def __init__(
        self,
        transaction: BrokerTransaction,
        message: str,
        *,
        shortfall: Shortfall | None = None,
    ):
        """Initialise with a message that is a complete sentence.

        The transaction is printed on the lines beneath it. A fixed connecting
        phrase used to be appended instead, so every message had to end
        mid-sentence, and a message of several sentences had the phrase
        joined onto its last instruction. `shortfall` is set only where a
        disposal finds no holding or too few units, and not for a gift or a
        transfer.
        """
        self.transaction = transaction
        self.shortfall = shortfall
        self.message = f"{message}\n{transaction}"
        super().__init__(self.message)


# The seven RAW columns, in the order the lines cgt-calc prints give their
# values. parsers.raw, which declares them, cannot be imported here without
# a cycle.
RAW_HEADER_LINE: Final = "date,action,symbol,quantity,price,fees,currency"


def raw_file_to_add_to(raw_file: Path | None) -> str:
    """Say which file a RAW row goes in: the run's RAW file, or a new one.

    cgt-calc reads one --raw-file, so a run that already reads one has the
    row added to it, named as it was passed. Standard input has no name to
    give. The stdin marker is const.STDIN_PATH, which cannot be imported here
    without a cycle.
    """
    if raw_file is None:
        return "a file passed with --raw-file"
    if str(raw_file) == "-":
        return "your RAW file"
    return f"your RAW file ({raw_file})"


class UnclassifiedGiftError(CgtError):
    """Raised when a broker reports a gift of shares without saying who got them.

    Deliberately not an InvalidTransactionError: the transaction is perfectly
    valid and the message already names it, so dumping the row on the end only
    buries the instructions.
    """

    def __init__(
        self,
        transaction: BrokerTransaction,
        readings: list[Decimal],
        raw_file: Path | None,
        left_over: Sequence[BrokerTransaction],
        *,
        gifts_to_spouse: bool,
    ):
        """Initialise.

        `readings` holds every share count the row could be stating. There is
        normally one; a count printed before a stock split can be two, where
        the export does not say whether it was restated. `raw_file` is the
        RAW file the run reads, if it reads one. `left_over` holds the RAW
        rows of the gift's day and symbol that no gift took, which are more
        likely this gift with its count typed wrongly than a second transfer.
        `gifts_to_spouse` says whether the run passed --gifts-to-spouse.
        """
        self.transaction = transaction
        rows = "\n".join(
            f"  {transaction.date},TRANSFER_TO_SPOUSE,{transaction.symbol},"
            f"{strip_zeros(reading)},0.00,0.00,{transaction.currency}"
            for reading in readings
        )
        gift_rows = "\n".join(
            f"  {transaction.date},GIFT,{transaction.symbol},"
            f"{strip_zeros(reading)},<value per unit>,0.00,"
            f"{transaction.currency}"
            for reading in readings
        )
        gift = (
            f"{strip_zeros(readings[0])} units of {transaction.symbol}"
            if len(readings) == 1
            else f"{transaction.symbol} shares"
        )
        spouse = (
            "If you gave them to a spouse or civil partner and the transfer "
            "qualifies under TCGA 1992 s58 (normally living together in that "
            "tax year, or within the window after separating), it is a no "
            "gain/no loss transfer."
        )
        if raw_file is None:
            # No comma after the header: copied with it, it would add a column.
            add_this_line = (
                f"Put this line in a CSV under the header line {RAW_HEADER_LINE} "
                "and pass it with --raw-file alongside the file you already use"
            )
            adding_a_line = (
                f"putting a line in a CSV under the header line {RAW_HEADER_LINE} "
                "and passing it with --raw-file alongside the file you already use"
            )
            # Nothing was read from a RAW file, so no row there can be meant
            # for this gift.
            mistyped = ""
        else:
            add_this_line = f"Add this line to {raw_file_to_add_to(raw_file)}"
            adding_a_line = f"adding a line to {raw_file_to_add_to(raw_file)}"
            # A row typed with the wrong date or count leaves the gift
            # unclassified, and adding the printed line beside it would take
            # the shares out twice.
            mistyped = (
                "If your RAW file already has a row meant for this gift with "
                "another date or quantity, correct that row instead of adding "
                "one, or cgt-calc counts both.\n"
                "\n"
            )
        counts = " or ".join(strip_zeros(reading) for reading in readings)
        # The row to correct is named before the lines to add, so the user
        # does not add one beside it first.
        named_row = ""
        if left_over:
            rows_named = " and ".join(
                f"a {row.action.name} row with "
                + (
                    "no quantity"
                    if row.quantity is None
                    else f"quantity {strip_zeros(row.quantity)}"
                )
                for row in left_over
            )
            option_note = (
                " --gifts-to-spouse says who received the shares, not how many "
                "left, so it cannot settle which count is right."
                if gifts_to_spouse
                else ""
            )
            which = "that row" if len(left_over) == 1 else "one of those rows"
            named_row = (
                f"Your RAW file has {rows_named} for {transaction.symbol} on "
                f"{transaction.date} that no reported gift accounts for."
                f"{option_note} If {which} is meant for this gift, correct its "
                f"quantity to {counts} instead of adding a line, or cgt-calc "
                "counts both. Add a line below only if this gift is a separate "
                "transfer.\n"
                "\n"
            )
            # The general warning would only repeat the row named above.
            mistyped = ""
        if len(readings) == 1:
            how = (
                f"{spouse} {add_this_line}, and the gift is then taken as "
                f"accounted for:\n{rows}"
            )
        else:
            how = (
                f"{spouse} You record that by {adding_a_line}.\n"
                "\n"
                f"{transaction.symbol} split after this date and the export does "
                "not say whether it restated the count, so the gift was either "
                f"{counts} shares. Check a statement to see which, and add that "
                f"line:\n{rows}"
            )
        self.message = (
            f"{transaction.broker} reported a gift of {gift} on "
            f"{transaction.date}, but not who received them, and that decides "
            "the tax.\n"
            "\n"
            f"{named_row}"
            f"{how}\n"
            "\n"
            "If they went to anyone else, it is a disposal at market value. Use "
            "this line instead, with the market value of the gift divided by "
            f"its units as the price:\n{gift_rows}\n"
            "Market value has its own rules (TCGA 1992 s272): for quoted "
            "shares it follows the day's quoted prices, and unquoted shares "
            "need an open-market valuation of the holding given away. If the "
            "count has been restated for a later split, as Schwab's export "
            "does, divide the value of the whole gift by the restated count.\n"
            "A loss on it is clogged, since a loss on a gift to a connected "
            "person can only be set against gains on disposals to the same "
            "person while still connected (TCGA 1992 s18(3)). If the recipient "
            "is not a connected person, write GIFT_UNCONNECTED instead and the "
            "loss counts like any other.\n"
            "\n"
            # A RAW header can list its columns in any order, and a line
            # pasted in this one under it would be read wrongly without error.
            f"The lines above give their values in the order {RAW_HEADER_LINE}. "
            "If your RAW file's header lists its columns in another order, or "
            "also has broker or replaces, put each value under its column in "
            "that order, with a blank cell for each column a line does not use.\n"
            "\n"
            f"{mistyped}"
            "See https://cgt-calc.uk/transfers-gifts-and-fund-income/#transfers-to-a-spouse-or-civil-partner"
        )
        super().__init__(self.message)


class AmountMissingError(InvalidTransactionError):
    """Amount is missing error."""

    def __init__(self, transaction: BrokerTransaction):
        """Initialise."""
        super().__init__(transaction, "Amount missing.")


class SymbolMissingError(InvalidTransactionError):
    """Symbol is missing error."""

    def __init__(self, transaction: BrokerTransaction):
        """Initialise."""
        super().__init__(transaction, "Symbol missing.")


class PriceMissingError(InvalidTransactionError):
    """Price is missing error."""

    def __init__(self, transaction: BrokerTransaction):
        """Initialise."""
        super().__init__(transaction, "Price missing.")


class IsinMissingError(InvalidTransactionError):
    """ISIN is missing error."""

    def __init__(self, transaction: BrokerTransaction):
        """Initialise."""
        super().__init__(transaction, "ISIN missing.")


class QuantityMissingError(InvalidTransactionError):
    """Quantity is missing error."""

    def __init__(self, transaction: BrokerTransaction):
        """Initialise."""
        super().__init__(transaction, "Quantity missing.")


class QuantityNotPositiveError(InvalidTransactionError):
    """Quantity is not positive error."""

    def __init__(self, transaction: BrokerTransaction):
        """Initialise."""
        super().__init__(transaction, "Positive quantity required.")


def _as_csv(row: Sequence[str]) -> str:
    """Print the row as a CSV line, not as a Python list."""
    line = io.StringIO()
    csv.writer(line).writerow(row)
    return line.getvalue().rstrip("\r\n")


class UnexpectedColumnCountError(ParsingError):
    """Unexpected column error."""

    def __init__(
        self, row: list[str], count: int, file: Path, *, row_index: int | None = None
    ):
        """Initialise."""
        cells = f":\n  {_as_csv(row)}" if is_row_detail_shown() else "."
        super().__init__(
            file,
            f"This row has {len(row)} columns, not {count}{cells}",
            row_index=row_index,
        )


class UnexpectedRowCountError(ParsingError):
    """An award-price CSV whose rows do not come in pairs."""

    def __init__(self, count: int, file: Path):
        """Initialise with the number of rows found after the header."""
        rows = "row" if count == 1 else "rows"
        super().__init__(
            file,
            f"This file has {count} {rows} after its header, an odd number. The "
            "award-price CSV layout cgt-calc supports stores each activity across "
            "two rows, the second continuing the first, so a row is missing or "
            "extra, or the file is in a layout cgt-calc does not support. Export "
            "the file from Schwab again and pass it unchanged.",
        )


class CalculatedAmountDiscrepancyError(InvalidTransactionError):
    """Calculated amount discrepancy error."""

    def __init__(
        self,
        transaction: BrokerTransaction,
        calculated_amount: Decimal,
        supplied_amount: Decimal,
    ):
        """Initialise."""
        super().__init__(
            transaction,
            f"The calculated amount {display_str(calculated_amount)} differs from "
            f"the supplied amount {display_str(supplied_amount)}.",
        )


class CalculationError(CgtError):
    """Calculation error."""


class CurrencyMismatchError(CalculationError):
    """Two amounts in different currencies that cannot be added."""


class ExchangeRateMissingError(CalculationError):
    """Exchange rate is missing error."""

    def __init__(self, symbol: str, date: dt.date):
        """Initialise."""
        self.message = f"No GBP/{symbol} price for {date}"
        super().__init__(self.message)


def rates_file_row(currency: str, date: dt.date, rates_file: Path | None) -> str:
    """Say which file a rate goes in, what its row looks like and where to read more.

    The row is written with <rate> in it, so that pasting it unchanged is
    refused rather than read as a rate.
    """
    where = rates_file or "a file passed with --exchange-rates-file"
    return (
        f"{where}: a CSV file with the header 'month,currency,rate' and a row "
        f"'{date},{currency},<rate>', the rate being units of {currency} per £1. "
        "See https://cgt-calc.uk/extra-data-and-options/#exchange-rates"
    )


class HmrcRateMissingError(CalculationError):
    """HMRC gives no rate cgt-calc can use for a currency on a date."""

    def __init__(self, currency: str, date: dt.date, rates_file: Path | None):
        """Initialise with the rates file the row should go in, if there is one."""
        super().__init__(
            f"cgt-calc has no HMRC exchange rate for {currency} on {date}. Add it to "
            f"{rates_file_row(currency, date, rates_file)}"
        )


# What a prices file has to start with, said wherever one is asked for.
_PRICES_FILE = "--prices-file (header 'date,symbol,price')"


class SharePriceMissingError(CalculationError):
    """No share price is given for a vest without one."""

    def __init__(self, symbol: str, date: dt.date):
        """Initialise."""
        self.message = (
            f"No share price for {symbol} on {date}: add it to a file passed with "
            f"{_PRICES_FILE}"
        )
        super().__init__(self.message)


class BundledPriceCurrencyError(CalculationError):
    """A bundled USD price was asked for a transaction in another currency."""

    def __init__(self, symbol: str, date: dt.date, currency: str):
        """Initialise."""
        super().__init__(
            f"The bundled price for {symbol} on {date} is in USD, but the "
            f"transaction is in {currency}. Enter the vest's price in the row, or "
            "give it in the transaction's currency in a file passed with "
            f"{_PRICES_FILE}."
        )


class TransactionDumpError(CgtError):
    """Raised when the parsed-transaction CSV cannot be written."""

    def __init__(self, message: str):
        """Initialise."""
        self.message = message
        super().__init__(self.message)


class IsinTranslationError(CgtError):
    """Raised when invalid ISIN translation data is encountered."""

    def __init__(self, message: str):
        """Initialise."""
        self.message = message
        super().__init__(self.message)


class ExternalApiError(CgtError):
    """Raised when an external API request fails or returns invalid data."""

    def __init__(
        self,
        url: str,
        message: str,
        advice: str = "",
        *,
        service: str | None = None,
        currency: CurrencyCode | None = None,
        date: dt.date | None = None,
        isin: Isin | None = None,
    ):
        """Initialise; `advice`, what the user can do next, goes on its own line.

        `service` names who was asked, and the rest is what for: an exchange
        rate has a currency and a date, a ticker an ISIN.
        """
        self.service = service
        self.currency = currency
        self.date = date
        self.isin = isin
        text = f"{message} (source: {url})"
        super().__init__(f"{text}\n{advice}" if advice else text)


class InteractiveInputRequiredError(CgtError):
    """Raised when a prompt is needed but cannot be answered.

    Either stdin is not a terminal, or input ended at the prompt.
    """

    def __init__(
        self,
        symbol: str,
        date: dt.date,
        spin_offs_file: Path | None,
        *,
        held: Sequence[str] = (),
        input_ended: bool = False,
    ):
        """Initialise; `input_ended` means the prompt was shown and read EOF.

        `held` names every holding with shares at the spin-off's row. That can
        include `symbol` itself, which is not a possible source. The row is
        `transaction`, set by the caller that has it.
        """
        self.symbol = symbol
        self.date = date
        self.held = tuple(held)
        self.transaction: BrokerTransaction | None = None
        if spin_offs_file is None:
            # An empty --spin-offs-file disables the cache, so there is no file
            # to add the row to: naming one would send the user in a circle.
            hint = (
                "Pass a non-empty --spin-offs-file path containing a "
                f"'{symbol},<source>' row (header 'dst,src') and rerun."
            )
        else:
            hint = (
                f"Add a '{symbol},<source>' row to {spin_offs_file} "
                "(header 'dst,src') and rerun."
            )
        if input_ended:
            problem = (
                f"Input ended while asking which stock {symbol} was spun off "
                f"from on {date}."
            )
        else:
            problem = (
                f"Cannot ask which stock {symbol} was spun off from on {date}: "
                "standard input is not a terminal (this also applies when "
                "piping transactions via '-')."
            )
        super().__init__(f"{problem} {hint}")


class MarketDataMissingError(CgtError):
    """Raised when the market data provider has no data for a symbol and date."""

    def __init__(self, symbol: str, date: dt.date):
        """Initialise."""
        super().__init__(
            f"No market data found for {symbol} around {date}. Yahoo Finance "
            "may list it under a different ticker, or it may have been renamed "
            "or delisted. Give the closing prices of both holdings in the "
            "spin-off on that day, in the same currency, in a file passed with "
            f"{_PRICES_FILE}, or work out the spin-off outside cgt-calc."
        )


class ClosingPriceRequestError(CgtError):
    """Raised when a request to Yahoo Finance for a spin-off's closing price fails."""

    def __init__(self, symbol: str, date: dt.date):
        """Initialise."""
        self.symbol = symbol
        self.date = date
        super().__init__(
            f"Could not get the closing price of {symbol} on {date} from Yahoo "
            "Finance: the request failed. Check your connection and try again, or "
            "give the closing prices of both holdings in the spin-off on that day, "
            f"in the same currency, in a file passed with {_PRICES_FILE}."
        )


class CurrentPriceRequestError(CgtError):
    """Raised when a request to Yahoo Finance for today's price fails.

    The calculator catches it, looks the holding up once more, and if that
    fails too, stops asking and names it with the holdings left unasked.
    """

    def __init__(self, name: str):
        """Initialise with the symbol or ISIN asked for."""
        super().__init__(
            f"Could not get today's price of {name} from Yahoo Finance: the request "
            "failed."
        )
