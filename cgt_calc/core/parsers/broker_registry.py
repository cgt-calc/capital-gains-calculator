"""Registry for all broker parsers."""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING, ClassVar

from colorama import Fore

from cgt_calc.core.const import RENAME_DESCRIPTION_PREFIX
from cgt_calc.core.logging import style_text
from cgt_calc.core.model import ActionType
from cgt_calc.core.parsers.eri.raw import ERIRawParser
from cgt_calc.core.parsers.freetrade import FreetradeParser
from cgt_calc.core.parsers.hl import HargreavesLansdownParser
from cgt_calc.core.parsers.interactive_brokers import InteractiveBrokersParser
from cgt_calc.core.parsers.mssb import MSSBParser
from cgt_calc.core.parsers.raw import RawParser
from cgt_calc.core.parsers.recognise import recognise_inputs
from cgt_calc.core.parsers.revolut import RevolutParser
from cgt_calc.core.parsers.schwab import SchwabParser
from cgt_calc.core.parsers.sharesight import SharesightParser
from cgt_calc.core.parsers.trading212 import Trading212Parser
from cgt_calc.core.parsers.vanguard import VanguardParser, VanguardTransaction
from cgt_calc.core.rename_planning import connected_names
from cgt_calc.core.ticker_renames import market_rename_evidence, rename_unmarked_rows
from cgt_calc.core.util import csv_fields

if TYPE_CHECKING:
    import datetime as dt

    from cgt_calc.core.isin_converter import IsinConverter
    from cgt_calc.core.model import BrokerTransaction, Isin
    from cgt_calc.core.request import CalculationRequest

    from .base_parsers import BaseParser, InputOption

LOGGER = logging.getLogger(__name__)


def _resolve_isins(
    transactions: list[BrokerTransaction], isin_map: dict[str, Isin]
) -> tuple[set[Isin], list[str]]:
    """Resolve the run's ISINs and list Vanguard symbols that have none.

    Both answers come from one pass, so the warning cannot drift from the ERI
    filter it describes.

    A symbol is matchable when any row carries its ISIN or the cache maps it,
    even a row from another broker: warning about the Vanguard rows for it
    would send the user after a mapping that changes nothing. A renamed
    holding is one fund under two symbols, so a mapping for either covers the
    rows carrying the other.
    """
    isins: set[Isin] = set()
    resolved: set[str] = set()
    renamed_to: dict[str, str] = {}
    vanguard_symbols: set[str] = set()

    for transaction in transactions:
        symbol = transaction.symbol
        isin = transaction.isin or (isin_map.get(symbol) if symbol else None)
        if isin is not None:
            isins.add(isin)
            if symbol:
                resolved.add(symbol)
        if (
            transaction.action is ActionType.RENAME
            and symbol
            and transaction.description.startswith(RENAME_DESCRIPTION_PREFIX)
        ):
            old_symbol = transaction.description[len(RENAME_DESCRIPTION_PREFIX) :]
            if old_symbol:
                renamed_to[old_symbol] = symbol
        if isinstance(transaction, VanguardTransaction) and symbol and symbol.strip():
            vanguard_symbols.add(symbol)

    unmapped = sorted(
        symbol
        for symbol in vanguard_symbols
        if not connected_names(renamed_to, symbol) & resolved
    )
    return isins, unmapped


def _transaction_sort_key(
    transaction: BrokerTransaction,
) -> tuple[dt.date, int]:
    """Sort by date, with share vests first and transfers to a spouse last.

    A broker export can list the sale of vested shares before the vest itself
    (e.g. Schwab or Morgan Stanley equity awards). A disposal is validated
    against the current holding as soon as it is read, so the unsorted order
    fails with "Tried to sell ..., but no ... is held". Vesting (``STOCK_ACTIVITY``)
    does not move the cash balance, so ordering it first cannot introduce a
    negative balance.

    Shares received from a spouse are written by hand too, and like a vest
    they cost nothing in cash, so they go first as well.

    Transfers to a spouse and gifts go last for the same reason from the
    other end. They are recorded by hand in a RAW file while the shares they
    move were acquired through a broker export, and parsers are merged in
    registry order, so such a row would otherwise be validated before the
    same-day acquisition that makes it possible. No consideration changes
    hands, so ordering them last cannot introduce a negative balance either.

    Everything else keeps its relative order, so the order each parser gives
    a day's rows, such as reading its sales after its purchases, is preserved.
    """
    if transaction.action in {
        ActionType.STOCK_ACTIVITY,
        ActionType.TRANSFER_FROM_SPOUSE,
    }:
        order = 0
    elif transaction.action in {
        ActionType.TRANSFER_TO_SPOUSE,
        ActionType.GIFT,
        ActionType.GIFT_UNCONNECTED,
    }:
        order = 2
    else:
        order = 1
    return (transaction.date, order)


class BrokerRegistry:
    """Registry for all broker parsers."""

    # Ordered by pretty name, matching the docs, with the generic RAW format
    # last. Add new brokers in their sorted place.
    _BROKERS: ClassVar[list[type[BaseParser]]] = [
        SchwabParser,
        FreetradeParser,
        HargreavesLansdownParser,
        InteractiveBrokersParser,
        MSSBParser,
        RevolutParser,
        SharesightParser,
        Trading212Parser,
        VanguardParser,
        RawParser,
    ]

    @staticmethod
    def brokers() -> list[type[BaseParser]]:
        """List every broker's parser."""
        return BrokerRegistry._BROKERS

    @staticmethod
    def broker_options() -> list[InputOption]:
        """List the options of all brokers."""
        return [
            option
            for broker_class in BrokerRegistry._BROKERS
            for option in broker_class.options()
        ]

    @staticmethod
    def input_options() -> list[InputOption]:
        """List every option `CalculationRequest.input_files` may name."""
        return [*BrokerRegistry.broker_options(), *ERIRawParser.options()]

    @staticmethod
    def load_all_transactions(
        request: CalculationRequest, isin_converter: IsinConverter
    ) -> list[BrokerTransaction]:
        """Load transactions from all brokers."""
        # Before any file is read, so a problem with one INPUT stops the run
        # with every problem named and nothing loaded.
        plain_inputs = recognise_inputs(request, BrokerRegistry._BROKERS)
        all_transactions: list[BrokerTransaction] = []
        with market_rename_evidence() as evidence:
            for broker_class in BrokerRegistry._BROKERS:
                transactions = broker_class.load_inputs(
                    request.input_files, plain_inputs.get(broker_class, [])
                )
                if transactions:
                    LOGGER.info(
                        "Loaded %d transactions from %s",
                        len(transactions),
                        broker_class.pretty_name,
                    )
                    all_transactions += transactions
            # Once every input is read, and before anything asks which
            # security a ticker is.
            rename_unmarked_rows(all_transactions, evidence)

        # ERI transactions are appended after this count, so scope the wording.
        msg = f"Found {len(all_transactions)} broker transactions"
        if len(all_transactions) == 0:
            LOGGER.warning(msg)
        else:
            LOGGER.info(
                "\n%s",
                style_text(msg, colour=Fore.CYAN, emoji="📄", stream=sys.stderr),
            )

        # Before anything asks which fund a ticker is: the ERI choice just
        # below, and later the dividend source country and the pooling checks.
        isin_converter.set_aside_london_tickers(all_transactions)

        # ERI Raw is not a broker but is close enough to one to be here
        # Only add ERI for funds that show up in the portfolio
        isin_map = isin_converter.get_symbol_to_isin_map()
        isins, unmapped_vanguard_symbols = _resolve_isins(all_transactions, isin_map)
        if unmapped_vanguard_symbols:
            # Name the cache the converter actually read; the flag can be
            # cleared, leaving no location to point the user to.
            cache_path = isin_converter.isin_translation_file
            location = f" at {cache_path}" if cache_path is not None else ""
            LOGGER.warning(
                "Vanguard transactions do not contain ISINs, and no ISIN mapping "
                "was found for: %s. cgt-calc cannot match Excess Reported "
                "Income for these holdings if it applies; add verified mappings "
                "to the --isin-translation-file cache%s. Give each ISIN a single "
                "row listing every symbol it is known by: a row that leaves one "
                "out replaces the existing mapping and can stop a later run. "
                "See https://cgt-calc.uk/extra-data-and-options/#isin-to-ticker-translation",
                csv_fields(unmapped_vanguard_symbols),
                location,
            )
        eri_transactions = ERIRawParser.load_inputs(request.input_files, [])
        # Before the filter: a holding no ISIN links to a fund has none of its
        # reports kept, and the calculator warns about it only if the fund has
        # reports at all.
        isin_converter.isins_with_eri = {
            trx.isin for trx in eri_transactions if trx.isin is not None
        }
        all_transactions += [trx for trx in eri_transactions if trx.isin in isins]

        all_transactions.sort(key=_transaction_sort_key)
        return all_transactions
