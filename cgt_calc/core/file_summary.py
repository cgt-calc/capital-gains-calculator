"""Say what each file is and what it holds, before anything is calculated."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from pdfplumber.utils.exceptions import MalformedPDFException

from .const import STDIN_PATH
from .exceptions import CgtError, ParsingError
from .model import ActionType
from .parsers.broker_registry import BrokerRegistry
from .parsers.hl import HargreavesLansdownParser
from .parsers.raw import RawTransaction
from .parsers.recognise import Rejected, files_of, pdf_rejected, recognise_file, shown
from .parsers.sharesight import SharesightParser
from .request import check_input_path

if TYPE_CHECKING:
    from collections.abc import Sequence
    import datetime as dt
    from pathlib import Path

    from .model import BrokerTransaction
    from .parsers.base_parsers import BaseParser

TRADES: Final = frozenset(
    {
        ActionType.BUY,
        ActionType.SELL,
        ActionType.REINVEST_SHARES,
        ActionType.CASH_MERGER,
        ActionType.FULL_REDEMPTION,
    }
)
# Shares that arrive or leave for no cash, at a value the row has to state.
VALUED_TRANSFERS: Final = frozenset(
    {ActionType.TRANSFER_FROM_SPOUSE, ActionType.GIFT, ActionType.GIFT_UNCONNECTED}
)
# The same, with a value that another file supplies, that the calculation works
# out, or that it does not use.
OTHER_TRANSFERS: Final = frozenset(
    {
        ActionType.STOCK_ACTIVITY,
        ActionType.SPIN_OFF,
        ActionType.TRANSFER_TO_SPOUSE,
        ActionType.UNCLASSIFIED_GIFT,
    }
)
SHARE_INCOME: Final = frozenset(
    {ActionType.DIVIDEND, ActionType.DIVIDEND_TAX, ActionType.CAPITAL_GAIN}
)
SHARE_MOVEMENTS: Final = TRADES | VALUED_TRANSFERS | OTHER_TRANSFERS
CASH_MOVES: Final = frozenset(
    {
        ActionType.INTEREST,
        ActionType.INTEREST_TAX,
        ActionType.TRANSFER,
        ActionType.ADJUSTMENT,
        ActionType.WIRE_FUNDS_RECEIVED,
        ActionType.FEE,
    }
)

# What a reader can raise on a malformed file besides its own refusal. A failed
# assertion is a fault in cgt-calc, so it is not here.
READING_ERRORS: Final = (
    CgtError,
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    LookupError,
    ArithmeticError,
    csv.Error,
    MalformedPDFException,
)


@dataclass(frozen=True)
class InspectedFile:
    """What one file holds, or why cgt-calc cannot describe it.

    Exactly one of `transactions` and `reason` is set. No `reason` means that
    the file could be read, not that a calculation will accept it.
    """

    path: Path
    # The broker's name, or None for a file that is not recognised.
    broker: str | None = None
    # What the file is, such as "a Morgan Stanley Releases Report".
    kind: str | None = None
    # What the broker's reader takes from this file alone. Tax withheld from a
    # dividend is one of its own for some brokers, such as Freetrade, and not for
    # others, such as Trading 212. A calculation can count a different number: it
    # merges, pairs and cancels some, and adds others.
    transactions: int | None = None
    # None when there is no transaction to date.
    first_date: dt.date | None = None
    last_date: dt.date | None = None
    reason: str | None = None


def inspect(inputs: Sequence[Path]) -> tuple[InspectedFile, ...]:
    """Describe each file on its own, in the order given.

    A folder gives one answer for each CSV and JSON file directly inside it. A
    path given twice gives two. Nothing is calculated or looked up online, and
    files are not compared: `load` decides whether they can be used together.

    Run one `inspect` or `load` at a time in a process, because the parsers keep
    what they are reading on their classes. For several files, make one call
    with all of them.

    Two blank cells leave a row out without a reason, as they do in a
    calculation: a Hargreaves Lansdown `Reference`, which marks a footer, and a
    Sharesight `Foreign Tax Deducted`. A vest in a Schwab transaction history has
    the date it was posted, up to six days after the one a calculation takes from
    an award export.
    """
    found = [item for argument in inputs for item in _describe_input(argument)]
    # A PDF waits for every other file, because a summary can come after it.
    summary_folders = {
        path.parent
        for path, described in found
        if described and described.broker == HargreavesLansdownParser.pretty_name
    }
    return tuple(
        described or _describe_pdf(path, summary_folders) for path, described in found
    )


def _describe_input(argument: Path) -> list[tuple[Path, InspectedFile | None]]:
    """Describe the files one input stands for, with None for each PDF."""
    try:
        # Neither can be read twice, and opening a pipe waits for its writer.
        if argument == STDIN_PATH or argument.is_fifo():
            reason = (
                f"cgt-calc cannot describe {shown(argument)}, which can be read "
                "only once: save it to a file and pass that."
            )
            return [(argument, InspectedFile(argument, reason=reason))]
        check_input_path(argument, str(argument), folder=argument.is_dir())
        files = files_of(argument)
    except (CgtError, OSError) as err:
        return [(argument, InspectedFile(argument, reason=_reason(err, argument)))]
    return [
        (
            file,
            InspectedFile(file, reason=problem)
            if problem
            else _describe_file(file, argument),
        )
        for file, problem in files
    ]


def _describe_file(file: Path, argument: Path) -> InspectedFile | None:
    """Recognise one file and read it, or return None for a PDF."""
    try:
        found = recognise_file(file, argument, BrokerRegistry.brokers())
    except OSError as err:
        return InspectedFile(file, reason=_reason(err, file))
    if found is None:
        return None
    if isinstance(found, Rejected):
        return InspectedFile(file, reason=found.reason)
    broker, kind = found.broker, found.kind
    if kind in broker.skipped_kinds:
        reason = f"{shown(file)} is {kind}."
        return InspectedFile(file, broker.pretty_name, kind, reason=reason)
    try:
        contents = broker.read_alone(file, kind)
    except READING_ERRORS as err:
        return InspectedFile(
            file, broker.pretty_name, kind, reason=_reason(err, file, kind)
        )
    for transaction in contents.transactions:
        if missing := _missing_value(transaction, broker):
            source = transaction.source
            problem = ParsingError(
                file,
                f"The {transaction.action} of {transaction.date} has no {missing}.",
                row_index=source.row if source else None,
            )
            return InspectedFile(file, broker.pretty_name, kind, reason=str(problem))
    return InspectedFile(
        file,
        broker.pretty_name,
        contents.kind,
        len(contents.dates),
        min(contents.dates, default=None),
        max(contents.dates, default=None),
    )


def _describe_pdf(pdf: Path, summary_folders: set[Path]) -> InspectedFile:
    """Describe a PDF by the files beside it; nothing in it is checked."""
    if pdf.parent not in summary_folders:
        return InspectedFile(pdf, reason=pdf_rejected(pdf))
    return InspectedFile(
        pdf,
        HargreavesLansdownParser.pretty_name,
        "a possible Hargreaves Lansdown contract note",
        transactions=0,
    )


def _reason(err: Exception, file: Path, kind: str | None = None) -> str:
    """Give cgt-calc's own refusal, or a sentence in place of Python's error."""
    if isinstance(err, CgtError):
        return str(err)
    if kind is None:
        return f"cgt-calc cannot read {shown(file)}."
    return f"{shown(file)} is {kind}, but cgt-calc cannot read what it holds."


def _missing_value(
    transaction: BrokerTransaction, broker: type[BaseParser]
) -> str | None:
    """Name the first value the transaction lacks and no other file can supply.

    A calculation refuses most of these too, but only after every file is
    loaded. It can accept a symbol of spaces, a blank symbol in an award export
    or a blank market or code in a Sharesight report, and hold the shares under
    an incomplete name. Zero is a value: shares given away can be worth nothing.
    """
    action = transaction.action
    moves_shares = action in SHARE_MOVEMENTS
    splits = action is ActionType.STOCK_SPLIT
    # A fee names the holding whose cost it adds to.
    names_shares = moves_shares or splits or action is ActionType.FEE
    if names_shares or action in SHARE_INCOME:
        # An award JSON can hold a number here, which its reader keeps as one.
        symbol = str(transaction.symbol or "")
        # A Sharesight trade joins its Market and Code cells with a colon.
        parts = symbol.split(":") if broker is SharesightParser else [symbol]
        if not all(part.strip() for part in parts):
            return "symbol"
    # An award export's blank quantity is read as 0.
    if moves_shares and (transaction.quantity is None or transaction.quantity <= 0):
        return "quantity above 0"
    # A consolidation takes shares away, so its quantity is negative.
    if splits and transaction.quantity is None:
        return "quantity"
    if action in TRADES | SHARE_INCOME | CASH_MOVES and transaction.amount is None:
        # A RAW file has no amount column: name the blank cell it comes from.
        if not isinstance(transaction, RawTransaction):
            return "amount"
        return "price" if transaction.price is None else "quantity"
    if action in TRADES | VALUED_TRANSFERS and transaction.price is None:
        return "price"
    return None
