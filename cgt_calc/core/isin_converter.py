"""Convert ISIN to tickers using transaction data or manual mappings."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from importlib import resources
import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Final

from pyrate_limiter import Duration, InMemoryBucket, Limiter, Rate, SingleBucketFactory
from pyrate_limiter.extras.requests_limiter import RateLimitedRequestsSession
from requests import exceptions as requests_exceptions

from cgt_calc.resources import RESOURCES_PACKAGE

from .const import (
    ALIASES_THAT_ARE_US_SYMBOLS,
    CGT_MODE,
    INITIAL_ISIN_TRANSLATION_RESOURCE,
    ISIN_TICKER_ALIASES,
    LSE_MARKET,
    US_MARKET,
    US_SYMBOLS_OF_BUNDLED_TICKERS,
    RuntimeMode,
)
from .csv_columns import CsvColumns
from .exceptions import (
    ExternalApiError,
    InvalidTransactionError,
    IsinTranslationError,
    ParsingError,
    UnexpectedColumnCountError,
    reading_as,
    saving,
    without_file,
)
from .model import Isin
from .parsers.vanguard import VanguardTransaction
from .stock_split_planning import KNOWN_TRADING212_SPLITS, isins_joined_at_known_splits
from .util import csv_fields, indent_entry, is_blank_row, save_csv

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable

    from .model import BrokerTransaction

ISIN_TRANSLATION_HEADER: Final = ["ISIN", "symbol"]
ISIN_TRANSLATION_COLUMNS_NUM: Final = len(ISIN_TRANSLATION_HEADER)
# Read skipping spaces after commas. A row holds any number of tickers after
# its ISIN, so the ISIN keeps its place first rather than being found by name.
ISIN_TRANSLATION_COLUMNS: Final = CsvColumns(
    tuple(ISIN_TRANSLATION_HEADER), in_order=True
)


# The symbol US over-the-counter markets give a security from outside the US.
_US_OVER_THE_COUNTER_SYMBOL: Final = re.compile(r"[A-Z]{4}F")
# One literal, so that the link check reads the whole address.
_SEPARATE_RUNS_DOCS: Final = (
    "https://cgt-calc.uk/extra-data-and-options/#two-securities-in-separate-runs"
)
_SPLIT_ISIN_CHANGE_DOCS: Final = (
    "https://cgt-calc.uk/brokers/trading212/#super-micro-computer-and-lam-research"
)
LOGGER = logging.getLogger(__name__)


def _is_london_ticker(isin: Isin, ticker: str) -> bool:
    """Tell whether a bundled entry's ticker is a London one.

    The bundled list gives a fund from outside the US its London tickers.
    Two kinds of ticker in it are the fund's own US symbol instead: any
    ticker of a fund with a US ISIN, which is listed in the US, and five
    letters ending in F, the symbol US over-the-counter markets give a fund
    from outside the US.
    """
    return not isin.startswith("US") and not _US_OVER_THE_COUNTER_SYMBOL.fullmatch(
        ticker
    )


@dataclass
class IsinTranslationEntry:
    """Entry from ISIN Translation file."""

    isin: Isin
    symbols: set[str]

    def __init__(self, row: list[str], file: Path):
        """Create entry from CSV row."""
        if len(row) < ISIN_TRANSLATION_COLUMNS_NUM:
            raise UnexpectedColumnCountError(row, ISIN_TRANSLATION_COLUMNS_NUM, file)
        isin = Isin.parse(row[0])
        if isin is None:
            raise ParsingError(file, f"Row contains invalid ISIN '{row[0]}'")
        self.isin = isin
        # Spaces typed beside the comma are not part of a ticker.
        self.symbols = {symbol.strip() for symbol in row[1:]}
        if "" in self.symbols and len(self.symbols) > 1:
            raise ParsingError(
                file,
                "This row has an empty ticker beside a real one. Remove the extra "
                "comma.",
            )


class IsinConverter:
    """Converter which holds ISIN-to-ticker mappings."""

    def __init__(
        self,
        isin_translation_file: Path | None = None,
    ):
        """Create the IsinConverter."""
        # https://www.openfigi.com/api/documentation#rate-limits
        # Without schedule_leak=False the limiter starts a thread that holds an
        # event loop and its descriptors open for as long as the limiter
        # exists. The bucket counts only the requests inside the window, so the
        # limit holds without it.
        limiter = Limiter(
            SingleBucketFactory(
                InMemoryBucket([Rate(24, Duration.MINUTE)]), schedule_leak=False
            )
        )
        self.session = RateLimitedRequestsSession(limiter)
        self.isin_translation_file = isin_translation_file
        # Reference data: the bundled table, the user's cache file and live
        # OpenFIGI results. One consistent set of mappings, which is what
        # validate_data checks, so the tickers this run's transactions carry
        # are kept out of it and tracked below instead.
        self.data: dict[Isin, set[str]] = {}
        # The subset written back to the cache file. That file caches OpenFIGI
        # lookups; a ticker learned from a transaction stored there is what
        # makes one run's holding conflict with the next run's.
        self.write_data: dict[Isin, set[str]] = {}
        # The ISINs whose row is the bundled table's own, which gives a fund
        # from outside the US its London tickers. A row in the user's file
        # replaces the bundled one and is theirs to stand by, whatever market
        # its tickers are from.
        self.bundled_isins: set[Isin] = set()
        # The tickers a row of this run gives the London market, which says
        # which of two securities sharing the ticker its holding is.
        self.london_symbols: set[str] = set()
        # The market a row of this run gives each ticker, which its rows
        # with a blank market share.
        self.markets: dict[str, str | None] = {}
        # The tickers this run's transactions carry, and the reverse index.
        # Two transactions disagreeing about a security is the one case where
        # a pool really splits, and the only one refused here.
        self.transaction_symbols: dict[Isin, set[str]] = {}
        self.transaction_isins: dict[str, Isin] = {}
        # The ISIN each ticker was exported under, before any alias rewrite.
        # A broker that names the security only on some of its rows - IBKR
        # puts the ISIN in a dividend description but not in a trade one -
        # identifies the rest of them through this.
        self.exported_isins: dict[str, Isin] = {}
        # The first row that exported each ticker with an ISIN, to show it.
        self.exporters: dict[str, BrokerTransaction] = {}
        # Every fund with an excess reported income row in the data the run
        # read, bundled or the user's, before only the funds the transactions
        # name are kept. A row says a report exists, not what it adds.
        self.isins_with_eri: set[Isin] = set()
        # The new ISIN each old one continues as, for each known split that
        # changed it and that this run's rows cross as that split, with a
        # purchase or sale under the new ISIN. The checks below read the old
        # ISIN as the new one, whether a row or reference data gives it.
        self.joined_isins: dict[Isin, Isin] = {}
        self.validate_data(self._read_isin_translation_data())

    def validate_data(self, file_rows: dict[Isin, int] | None = None) -> None:
        """Refuse a ticker that two ISINs claim.

        ``file_rows`` holds the row of each ISIN in the user's file, so that the
        error can name it. The check after a lookup passes none: a looked-up
        ISIN has no row.
        """
        rows = file_rows or {}
        file = self.isin_translation_file
        reverse_cache: dict[str, Isin] = {}
        for isin, symbols in self.data.items():
            if symbols == {""}:
                continue
            # Only a lookup can bring this: a row of a file that has it is
            # refused where it is read. Checked before the sort, which cannot
            # order a null ticker.
            if not all(symbols):
                raise IsinTranslationError(
                    f"Ticker list for ISIN {isin} contains an empty value"
                )
            # In order, so that a row clashing on two tickers names the same
            # one on every run.
            for symbol in sorted(symbols):
                existing_isin = reverse_cache.setdefault(symbol, isin)
                if existing_isin == isin:
                    continue
                # Whichever of the two was met first, report at the user's row,
                # and at the later of two: the bundled list counts as row 0.
                first, second = sorted(
                    (existing_isin, isin), key=lambda one: rows.get(one, 0)
                )
                # The file is never None where there are rows: that half is
                # for the type checker.
                if file is None or second not in rows:
                    raise IsinTranslationError(
                        f"Ticker {symbol} already linked to ISIN {first}; "
                        f"cannot also link to {second}"
                    )
                where = (
                    f"on row {rows[first]}" if first in rows else "in the bundled list"
                )
                raise ParsingError(
                    file,
                    f"Ticker {symbol} already linked to ISIN {first} {where}; "
                    f"cannot also link to {second}.",
                    row_index=rows[second],
                )

    def _isin_for_symbol(self, symbol: str) -> Isin | None:
        """Return the one reference ISIN a ticker is known under, if any.

        validate_data() guarantees at most one, so a match is unambiguous.
        """
        return next(
            (isin for isin, symbols in self.data.items() if symbol in symbols),
            None,
        )

    def set_aside_london_tickers(self, transactions: list[BrokerTransaction]) -> None:
        """Stop reading a US symbol as the London ticker the bundled table lists.

        The bundled table gives a fund from outside the US its London
        tickers, and a row known to be US cannot be one of them: Schwab's
        `OPEN` is Opendoor, not the iShares fund London lists under that
        code. Left in, the entry would give the US holding that fund's excess
        reported income and its source country.

        Two kinds of bundled ticker are the fund's own US symbol, and stay.
        A fund with a US ISIN is listed in the US. And a fund from outside
        the US is traded there over the counter under five letters ending in
        F, which is the symbol a US row for that very fund carries.

        A row's market is its parser's to give: every Schwab row is US, and a
        RAW row is US or LSE when its market column says so. One ticker given
        two markets in one run is refused first, as two securities under one
        ticker that would pool as one holding. A ticker a row gives the
        London market keeps its bundled fund, and `ticker_only_rows()` then
        has no warning to give for it.

        Decided for the run rather than row by row, because every row under
        one ticker is one holding. The fund keeps its other tickers.

        A row carrying that ISIN under the same ticker is the London fund
        itself, and so is a Vanguard row under that ticker, as Vanguard sells
        only its own funds. The run then has two securities under one ticker,
        which would pool as one holding, so it is refused.

        A ticker a row exports with an ISIN of its own is set aside from
        every bundled fund with another ISIN, with no exception: that ISIN
        names the row's security, whatever market the bundled entry is from.
        The rows of the run without an ISIN under that ticker then take the
        exported one. One of them could be the bundled fund's, held at a
        broker that names no ISIN; that is two securities in one run, and is
        not looked for. Except at Vanguard, which sells only its own funds:
        a Vanguard row under the ticker is the fund, and the run is refused
        as two securities under one ticker. And except for a row giving a
        bundled London ticker the London market: the only London security
        cgt-calc knows by that ticker is the bundled fund, and the exported
        ISIN is another, so nothing says which of the two the row is. The run
        is refused rather than pool them.
        """
        markets: dict[str, BrokerTransaction] = {}
        for transaction in transactions:
            if not transaction.symbol or transaction.market is None:
                continue
            first = markets.setdefault(transaction.symbol, transaction)
            if first.market != transaction.market:
                raise InvalidTransactionError(
                    transaction,
                    f"Ticker {transaction.symbol} is from market "
                    f"{transaction.market} on this row and from market "
                    f"{first.market} on another row of this run:\n"
                    f"{indent_entry(first)}\n"
                    "Two securities under one ticker would be pooled and matched "
                    "as one holding. If a market is wrong, correct it. If they are "
                    "two securities, calculate them in separate runs; to split the "
                    f"files and combine the reports, see {_SEPARATE_RUNS_DOCS}",
                )
        self.markets = {symbol: row.market for symbol, row in markets.items()}
        us_symbols = {
            symbol for symbol, row in markets.items() if row.market == US_MARKET
        }
        self.london_symbols = {
            symbol for symbol, row in markets.items() if row.market == LSE_MARKET
        }
        set_aside: dict[str, Isin] = {}
        for isin in self.bundled_isins:
            london = {
                ticker
                for ticker in self.data[isin] & us_symbols
                if _is_london_ticker(isin, ticker)
            }
            for ticker in london:
                set_aside[ticker] = isin
            self.data[isin] -= london
        for transaction in transactions:
            symbol = transaction.symbol
            if symbol in set_aside and isinstance(transaction, VanguardTransaction):
                raise InvalidTransactionError(
                    transaction,
                    f"Ticker {symbol} is a Vanguard fund's on this row, which the "
                    f"bundled list gives ISIN {set_aside[symbol]}, and a US symbol "
                    "on another row of this run. Two securities under one ticker "
                    "would be pooled and matched as one holding. Calculate them in "
                    "separate runs; to split the files and combine the reports, "
                    f"see {_SEPARATE_RUNS_DOCS}",
                )
            if (transaction.symbol, transaction.isin) in set_aside.items():
                raise InvalidTransactionError(
                    transaction,
                    f"Ticker {transaction.symbol} is a US symbol on another row "
                    f"of this run and the London ticker of ISIN {transaction.isin} "
                    "on this one. Two securities under one ticker would be pooled "
                    "and matched as one holding. Calculate them in separate runs; "
                    "to split the files and combine the reports, see "
                    f"{_SEPARATE_RUNS_DOCS}",
                )
        exported: dict[str, set[Isin]] = {}
        for transaction in transactions:
            if transaction.symbol and transaction.isin:
                exported.setdefault(transaction.symbol, set()).add(transaction.isin)
        taken: dict[str, Isin] = {}
        for isin in self.bundled_isins:
            mismatched = {
                ticker
                for ticker in self.data[isin]
                if exported.get(ticker, set()) - {isin}
            }
            self.data[isin] -= mismatched
            taken.update(dict.fromkeys(mismatched, isin))
        for transaction in transactions:
            symbol = transaction.symbol
            if symbol is None or symbol not in taken:
                continue
            other = min(exported[symbol] - {taken[symbol]})
            if isinstance(transaction, VanguardTransaction):
                raise InvalidTransactionError(
                    transaction,
                    f"Ticker {symbol} is a Vanguard fund's on this row, which the "
                    f"bundled list gives ISIN {taken[symbol]}, and another row of "
                    f"this run exports it with ISIN {other}. Two securities under "
                    "one ticker would be pooled and matched as one holding. "
                    "Calculate them in separate runs; to split the files and "
                    f"combine the reports, see {_SEPARATE_RUNS_DOCS}",
                )
            if transaction.market == LSE_MARKET and _is_london_ticker(
                taken[symbol], symbol
            ):
                raise InvalidTransactionError(
                    transaction,
                    f"Ticker {symbol} is a London ticker on this row, which the "
                    f"bundled list gives ISIN {taken[symbol]}, and another row of "
                    f"this run exports it with ISIN {other}, so cgt-calc cannot "
                    "tell whether they are one security. Pooled, two securities "
                    "would be matched as one holding. If they are two securities, "
                    "calculate them in separate runs; to split the files and "
                    f"combine the reports, see {_SEPARATE_RUNS_DOCS}. If this row "
                    f"is the security exported with ISIN {other}, leave its "
                    "market blank.",
                )

    def ticker_only_rows(
        self, isin: Isin, symbol: str
    ) -> tuple[str, str, list[str]] | None:
        """Return the mapping rows that settle a fund matched by a US symbol.

        ``symbol`` is one of the tickers the ISIN is known by. None unless the
        link is the bundled list's, the symbol is also a US one, and no row of
        the run exported it with an ISIN or gave it the London market: a
        holding of either security would match. The rows are the one that
        takes the symbol away from the fund, keeping its other tickers, and
        the one that confirms it.

        Either row replaces the fund's bundled entry, so none of the tickers
        it keeps is warned about again. The fund's other tickers that are US
        symbols too are returned last, for the warning to name them.
        """
        if (
            isin not in self.bundled_isins
            or symbol not in US_SYMBOLS_OF_BUNDLED_TICKERS
            or symbol in self.exported_isins
            or symbol in self.london_symbols
        ):
            return None
        tickers = sorted(self.data[isin])
        others = [ticker for ticker in tickers if ticker != symbol]
        return (
            csv_fields([isin, *(others or [""])]),
            csv_fields([isin, *tickers]),
            [ticker for ticker in others if ticker in US_SYMBOLS_OF_BUNDLED_TICKERS],
        )

    def unlinked_london_fund(self, name: str) -> tuple[Isin, str, str] | None:
        """Return the fund a London holding with no ISIN may be, with its row.

        ``name`` is a holding's name. None unless it is ``LSE:<code>``, as the
        Sharesight parser names a London holding, nothing in the run gives it
        an ISIN, this run's ISIN data gives the code to a fund as a London
        ticker, after the tickers set aside for another security, and the run
        read an excess reported income row for that fund.

        Returns the fund, the code and the translation row to start from: the
        fund's tickers in this run with ``name`` added, so that adding the
        name drops none of them.
        """
        market, _, code = name.partition(":")
        if market != LSE_MARKET:
            return None
        owners = self.get_symbol_to_isin_map()
        isin = owners.get(code)
        if (
            name in owners
            or isin is None
            or isin not in self.isins_with_eri
            or not _is_london_ticker(isin, code)
        ):
            return None
        tickers = self.data.get(isin, set()) | {code, name}
        return isin, code, csv_fields([isin, *sorted(tickers)])

    def add_from_transaction(self, transaction: BrokerTransaction) -> None:
        """Normalise the transaction's ticker and record what it links to.

        A known exchange alias is rewritten in place, on the transaction the
        rest of the calculation reads, so the holding pools, matches and
        prices under one ticker instead of one per listing.

        A row without an ISIN is resolved from what the rest of the export
        says its ticker stands for, or failing that from reference data, and
        then treated exactly like a row that carried that ISIN - alias
        rewriting included. A broker that never reports an ISIN would
        otherwise let a holding split past every check below, and past the
        alias table, just by leaving the field blank. Resolving from the
        export needs add_from_transactions(), which reads every row's
        identity before the first is normalised, so a trade is not left
        split by arriving ahead of the dividend that names its security.
        The exception is an alias that is also another security's US symbol:
        its market says whether the row is the exported listing, and with no
        market the row is refused.

        Anything else is recorded as this run's name for the ISIN. Two
        transactions disagreeing is refused, in either direction: one ISIN
        arriving under two tickers, which splits its pool, and one ticker
        arriving under two ISINs, which pools two securities as one. A ticker
        that merely differs from reference data for the SAME ISIN does
        neither, and refusing it turned a stale cache row from an earlier run
        into a failure of an otherwise correct one - so only that direction
        excuses a reference-only mismatch. The other direction stays refused
        even against reference data: validate_data() already guarantees one
        ISIN per ticker there, so a transaction reusing a ticker reference
        already gave to a different security is exactly the case this check
        exists for, not a stale row to look past. The bundled list is the
        exception, and never reaches this check: ``set_aside_london_tickers()``
        has already taken the ticker from its fund. What is left to refuse is
        the user's own file and the lookups it caches.
        """
        if not transaction.symbol:
            return

        isin = transaction.isin
        if isin is None:
            isin = self._exported_isin(
                transaction, transaction.symbol
            ) or self._isin_for_symbol(transaction.symbol)
            if isin is None:
                return

        canonical = ISIN_TICKER_ALIASES.get((isin, transaction.symbol))
        if canonical is not None:
            LOGGER.debug(
                "ISIN %s: reporting exchange alias %s as %s",
                isin,
                transaction.symbol,
                canonical,
            )
            transaction.symbol = canonical

        isin = self.joined_isins.get(isin, isin)
        symbol = transaction.symbol
        recorded = self.transaction_symbols.get(isin) or set()
        known = self.data.get(isin) or set()
        # Reference data listing all of them on one row is a security known by
        # several names rather than two exports disagreeing. Those holdings
        # pool separately, as they always have: that is a wider problem than
        # this check, and failing here would not choose a ticker for them.
        if recorded and symbol not in recorded and not recorded | {symbol} <= known:
            raise InvalidTransactionError(
                transaction,
                f"Ticker {symbol} does not match "
                f"{', '.join(sorted(recorded))}, used by another transaction for "
                f"ISIN {isin}. One security under two tickers would "
                "be pooled and matched as two holdings. Check the exports; if "
                "both are listings of the same security, report the ISIN and "
                "both tickers so the pair can be added.",
            )

        owner = self.transaction_isins.get(symbol) or self._isin_for_symbol(symbol)
        if owner is not None and self.joined_isins.get(owner, owner) != isin:
            raise InvalidTransactionError(
                transaction,
                f"Ticker {symbol} is already used for ISIN {owner}, so it "
                f"cannot also stand for ISIN {isin}. Two securities under one "
                "ticker would be pooled and matched as one holding.",
            )

        self.transaction_symbols.setdefault(isin, set()).add(symbol)
        self.transaction_isins[symbol] = isin

    def _exported_isin(
        self, transaction: BrokerTransaction, symbol: str
    ) -> Isin | None:
        """Return the ISIN another row of the run exported a row's ticker with.

        An alias in ALIASES_THAT_ARE_US_SYMBOLS, exported with the ISIN its
        table entry names, is also another security's US symbol. A row
        without an ISIN under it is that listing only when the run gives the
        ticker the listing's market, and is another security under any other
        market. With no market it could be either, so it is refused.
        """
        isin = self.exported_isins.get(symbol)
        if isin is None or symbol not in ALIASES_THAT_ARE_US_SYMBOLS:
            return isin
        reported = ISIN_TICKER_ALIASES.get((isin, symbol))
        if reported is None:
            return isin
        market = transaction.market or self.markets.get(symbol)
        if market is None:
            raise InvalidTransactionError(
                transaction,
                f"Ticker {symbol} has no ISIN on this row and no market in this "
                f"run, and another row of this run exports {symbol} with ISIN "
                f"{isin}, reported as {reported}:\n"
                f"{indent_entry(self.exporters[symbol])}\n"
                f"{symbol} is also the US symbol of another security, so cgt-calc "
                "cannot tell which of the two this row is. Pooled, two securities "
                "would be matched as one holding. If this row is in your RAW file, "
                "write in its market column where its security is listed. If they "
                "are two securities and their rows cannot say so, calculate them "
                "in separate runs; to split the files and combine the reports, see "
                f"{_SEPARATE_RUNS_DOCS}",
            )
        return isin if market == ALIASES_THAT_ARE_US_SYMBOLS[symbol] else None

    def add_from_transactions(self, transactions: list[BrokerTransaction]) -> None:
        """Normalise a whole run's tickers, reading their identities first.

        Which security a ticker stands for is settled across the input before
        any row is normalised, so the answer does not depend on the order the
        broker exported its rows in.

        One exported ticker standing for two ISINs is refused here, and has to
        be: the alias rewrite below moves an aliased row to its canonical
        ticker before the ownership check can see the collision, so `NVD`
        under Nvidia and `NVD` under anything else would both go through, and
        a row naming no ISIN of its own would join whichever the export listed
        first. A ticker code belongs to an exchange, so two brokers really can
        export one code for two securities; which of them a trade belongs to
        is not in the file, so cgt-calc refuses rather than pick one.

        The exception is a known split that changed the ISIN, crossed by
        this run's rows as that split: see isins_joined_at_known_splits().
        Otherwise, a ticker exported for both of that split's ISINs is still
        refused, but as one holding: separate runs would split it.
        """
        self.joined_isins = isins_joined_at_known_splits(transactions)
        for transaction in transactions:
            if not transaction.symbol or not transaction.isin:
                continue
            isin = self.joined_isins.get(transaction.isin, transaction.isin)
            known = self.exported_isins.setdefault(transaction.symbol, isin)
            self.exporters.setdefault(transaction.symbol, transaction)
            if known == isin:
                continue
            split = next(
                (
                    split
                    for split in KNOWN_TRADING212_SPLITS
                    if split.new_isin is not None
                    and split.isins == {known, transaction.isin}
                ),
                None,
            )
            if split is None:
                advice = (
                    "Two securities under one ticker cannot be told apart, and a "
                    "row naming no ISIN of its own would be pooled with whichever "
                    "listing the export stated first. Check the exports and "
                    "calculate the two securities in separate runs; to split the "
                    f"files and combine the reports, see {_SEPARATE_RUNS_DOCS}"
                )
            else:
                advice = (
                    f"{split.symbol}'s ISIN changed from {split.old_isin} to "
                    f"{split.new_isin} at its {split.ratio}-for-1 split on "
                    f"{split.date}, so rows under either ISIN are one holding. "
                    "cgt-calc joins them only when every row with either ISIN, "
                    "not only the row shown below, is a Trading 212 row under "
                    f"{split.symbol}, with the old ISIN dated before that day and "
                    "the new one from it, and at least one Trading 212 purchase "
                    "or sale has the new ISIN. Do not calculate the two ISINs in "
                    "separate runs: that would split the holding and give the "
                    "wrong cost. Work the holding out by hand (consider "
                    "professional advice), and calculate everything else without "
                    f"that holding's rows; see {_SPLIT_ISIN_CHANGE_DOCS}"
                )
            raise InvalidTransactionError(
                transaction,
                f"Ticker {transaction.symbol} is exported for ISIN {known} "
                f"and for ISIN {transaction.isin}. {advice}",
            )
        for transaction in transactions:
            self.add_from_transaction(transaction)

    def get_symbols(self, isin: Isin) -> set[str]:
        """Return the set of symbols associated with the input ISIN (may be empty).

        A ticker this run's transactions carry answers for the ISIN as well as
        a stored one does, and spares the lookup.
        """
        recorded = self.transaction_symbols.get(isin) or set()
        result = self.data.get(isin)
        if result is None and not recorded:
            result = self._fetch_live(isin)
            self.data[isin] = result
            if result:
                self.write_data[isin] = result
                self._write_isin_translation_file()
        return (result or set()) | recorded

    def get_symbol_to_isin_map(self) -> dict[str, Isin]:
        """Return a map from symbols to ISINs.

        An ISIN whose ticker is unknown is recorded with an empty symbol, so
        empty entries are skipped here. Keeping them would put an "" key in the
        map, and every transaction without a symbol - interest, transfers, fees
        - would then resolve to whichever ISIN happened to own that key.
        """
        symbol_to_isin = {}
        for isin, symbols in self.data.items():
            for symbol in symbols:
                if symbol:
                    symbol_to_isin[symbol] = isin
        # Last, so that a ticker this run's transactions carry outranks a
        # stored row that gives it to another ISIN.
        symbol_to_isin.update(self.transaction_isins)
        return symbol_to_isin

    def _read_isin_translation_data(self) -> dict[Isin, int]:
        """Read the bundled list, then the user's file on top of it.

        Returns the row of each ISIN in the user's file.
        """

        def load(
            source: Traversable | Path,
        ) -> tuple[dict[Isin, set[str]], dict[Isin, int]]:
            """Load a CSV source: its mappings, and the row of each ISIN."""
            file_label = (
                source if isinstance(source, Path) else Path("resources") / source.name
            )
            with (
                reading_as("utf-8-sig", file_label),
                source.open(encoding="utf-8-sig") as csv_file,
            ):
                # A space after a comma is skipped here, not left to the trim
                # below: a name in quotes is only read as quoted when the
                # quote is the first thing in its cell.
                lines = list(csv.reader(csv_file, skipinitialspace=True))
            if not lines:
                return {}, {}
            # Checked only: the rows are read by place, the ISIN first.
            ISIN_TRANSLATION_COLUMNS.positions(lines[0], file_label)
            entries: dict[Isin, set[str]] = {}
            # The row each ISIN was first read from, to name it in the error.
            first_rows: dict[Isin, int] = {}
            for index, row in enumerate(lines[1:], start=2):
                # Skip harmless blank rows left by editors or tooling.
                if is_blank_row(row):
                    continue
                # No ticker spans lines: a cell that does is a quoted name
                # left open, which has taken the following rows into itself.
                if any("\n" in cell for cell in row):
                    raise ParsingError(
                        file_label,
                        "This row has a double quote that is never closed, so the "
                        "lines after it were read as part of one name. Add the "
                        "closing quote.",
                        row_index=index,
                    )
                try:
                    entry = IsinTranslationEntry(row, file_label)
                except ParsingError as err:
                    err.add_row_context(index)
                    raise
                # Keeping the later row would drop the earlier one's tickers
                # without a word. The same tickers twice say nothing new.
                earlier = entries.get(entry.isin)
                if earlier is not None and earlier != entry.symbols:
                    raise ParsingError(
                        file_label,
                        f"ISIN {entry.isin} is also on row "
                        f"{first_rows[entry.isin]}, and the two rows do not list "
                        "the same tickers. Keep one row for it, with every ticker "
                        "that is right.",
                        row_index=index,
                    )
                entries[entry.isin] = entry.symbols
                first_rows.setdefault(entry.isin, index)
            return entries, first_rows

        bundled_source = resources.files(RESOURCES_PACKAGE).joinpath(
            INITIAL_ISIN_TRANSLATION_RESOURCE
        )
        self.data.update(load(bundled_source)[0])
        self.bundled_isins = set(self.data)

        file_rows: dict[Isin, int] = {}
        if (
            self.isin_translation_file is not None
            and self.isin_translation_file.is_file()
        ):
            self.write_data, file_rows = load(self.isin_translation_file)
            self.data.update(self.write_data)
            self.bundled_isins -= set(self.write_data)
        return file_rows

    def _write_isin_translation_file(self) -> None:
        # Over every reference source, not just the rows about to be written:
        # the next run reads this file alongside the bundled table, so a
        # looked-up ticker that another ISIN already owns has to be refused
        # here rather than break that run's construction.
        self.validate_data()
        if self.isin_translation_file is None or CGT_MODE != RuntimeMode.PROD:
            return
        data_rows = [
            [isin, *sorted(symbols)] for isin, symbols in self.write_data.items()
        ]
        with saving(
            "ISIN translations",
            self.isin_translation_file,
            without_file("--isin-translation-file"),
        ):
            save_csv(self.isin_translation_file, [ISIN_TRANSLATION_HEADER, *data_rows])

    def _fetch_live(self, isin: Isin) -> set[str]:
        LOGGER.info("Looking up ISIN %s via OpenFIGI...", isin)
        url = "https://api.openfigi.com/v3/mapping"
        headers = {"Content-type": "application/json"}
        data = [{"idType": "ID_ISIN", "idValue": isin}]
        response_text = ""
        try:
            response = self.session.post(url, json=data, headers=headers, timeout=10)
            response_text = response.text
            json_response = response.json()
        except (requests_exceptions.RequestException, ValueError) as err:
            msg = f"Failed to fetch ISIN information for {isin}. "
            if response_text:
                msg += f"Server response: {response_text}. "
            msg += "Try again later or, if you're confident about the ticker, add it "
            msg += f"manually to {self.isin_translation_file}. Error: {err}"
            raise ExternalApiError(url, msg, service="OpenFIGI", isin=isin) from err

        if not json_response or "data" not in json_response[0]:
            LOGGER.warning(
                "Couldn't translate ISIN %s: Invalid Response: %s", isin, json_response
            )
            return set()

        json_data = json_response[0]["data"]

        # https://www.openfigi.com/assets/content/OpenFIGI_Exchange_Codes-3d3e5936ba.csv
        # Get London exchange first
        result = {data["ticker"] for data in json_data if data["exchCode"] == "LN"}

        if result:
            return result

        # Get all the other UK exchanges
        result = {
            data["ticker"]
            for data in json_data
            if data["exchCode"] in {"LC", "LT", "LI", "LO"}
        }

        if result:
            return result

        # Get the shorter ticker as final fallback
        all_tickers = [data["ticker"] for data in json_data if data]
        if all_tickers:
            return {min(all_tickers, key=len)}

        LOGGER.warning(
            "Couldn't translate ISIN %s: Match not found in %s", isin, json_data
        )
        return set()
