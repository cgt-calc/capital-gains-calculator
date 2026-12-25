"""Tests for IsinConverter network behaviour."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
import logging
import os
from pathlib import Path
import re
from typing import NoReturn

import pytest
from requests import exceptions as requests_exceptions

from cgt_calc.core.const import (
    ISIN_TICKER_ALIASES,
    US_MARKET,
    US_SYMBOLS_OF_BUNDLED_TICKERS,
    RuntimeMode,
)
from cgt_calc.core.exceptions import (
    CgtError,
    ExternalApiError,
    InvalidTransactionError,
    IsinTranslationError,
    ParsingError,
    UnexpectedColumnCountError,
)
import cgt_calc.core.isin_converter
from cgt_calc.core.isin_converter import IsinConverter
from cgt_calc.core.model import ActionType, BrokerTransaction, CurrencyCode, Isin
from cgt_calc.core.parsers.vanguard import VanguardTransaction

# Well-formed but unassigned, so it cannot be in the bundled translation data.
UNKNOWN_ISIN = Isin("ZZ0000000008")


class OfflineSession:
    """Session stub that fails every request."""

    def post(
        self,
        url: str,
        json: list[dict[str, str]],
        headers: dict[str, str],
        timeout: int,
    ) -> NoReturn:
        """Simulate a network failure."""
        raise requests_exceptions.ConnectionError(f"offline: {url}")


def test_live_isin_lookup_announces_itself(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live OpenFIGI lookup logs a progress line before the request.

    The error of a request that fails says who was asked, and for what.
    """
    converter = IsinConverter()
    monkeypatch.setattr(converter, "session", OfflineSession())

    with caplog.at_level(logging.INFO), pytest.raises(ExternalApiError) as excinfo:
        converter.get_symbols(UNKNOWN_ISIN)

    assert f"Looking up ISIN {UNKNOWN_ISIN} via OpenFIGI..." in caplog.text
    error = excinfo.value
    assert (error.service, error.isin) == ("OpenFIGI", UNKNOWN_ISIN)
    assert (error.currency, error.date) == (None, None)


# Real, valid ISINs that are not in the bundled translation data.
ISIN_A = Isin("US0378331005")
ISIN_B = Isin("US5949181045")

# ISINs with a curated exchange alias.
NVIDIA_ISIN = Isin("US67066G1040")
BROADCOM_ISIN = Isin("US11135F1012")
# Bundled under its London tickers, SPLG and SPLW. SPLG was also the US
# symbol of the SPDR Portfolio S&P 500 fund until October 2025.
INVESCO_ISIN = Isin("IE00BKW9SX35")
# The SPDR fund itself.
SPDR_ISIN = Isin("US78464A8541")
# A US fund the bundled table lists under its own US symbol, CHIQ.
GLOBAL_X_ISIN = Isin("US37950E4089")
# An Irish fund the bundled table lists under its US over-the-counter symbol,
# ISIBF, and under no London ticker.
IBONDS_ISIN = Isin("IE000JAYMBQ8")

# An ISIN that is in the bundled translation data.
VANGUARD_ISIN = Isin("IE00B3XXRP09")

FigiData = list[dict[str, str | None]]


class FakeResponse:
    """Canned OpenFIGI response."""

    def __init__(self, payload: list[dict[str, FigiData]]) -> None:
        """Store the payload."""
        self._payload = payload
        self.text = str(payload)

    def json(self) -> list[dict[str, FigiData]]:
        """Return the payload."""
        return self._payload


class FakeSession:
    """Session stub returning a canned response."""

    def __init__(self, payload: list[dict[str, FigiData]]) -> None:
        """Store the payload."""
        self._payload = payload
        self.calls = 0

    def post(
        self,
        url: str,
        json: list[dict[str, str]],
        headers: dict[str, str],
        timeout: int,
    ) -> FakeResponse:
        """Return the canned response."""
        self.calls += 1
        return FakeResponse(self._payload)


def _transaction(isin: Isin | None, symbol: str | None) -> BrokerTransaction:
    """Create a minimal transaction with the given ISIN and symbol."""
    return BrokerTransaction(
        date=dt.date(2023, 1, 1),
        action=ActionType.BUY,
        symbol=symbol,
        description="test",
        quantity=Decimal(1),
        price=Decimal(1),
        fees=Decimal(0),
        amount=Decimal(-1),
        currency=CurrencyCode("USD"),
        broker="Test",
        isin=isin,
    )


def _converter_with_session(
    monkeypatch: pytest.MonkeyPatch, payload: list[dict[str, FigiData]]
) -> tuple[IsinConverter, FakeSession]:
    """Create a converter with a canned OpenFIGI session."""
    converter = IsinConverter()
    session = FakeSession(payload)
    monkeypatch.setattr(converter, "session", session)
    return converter, session


def test_fetch_live_prefers_london_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prefer LN tickers and cache the result."""
    converter, session = _converter_with_session(
        monkeypatch,
        [
            {
                "data": [
                    {"ticker": "FOO", "exchCode": "LN"},
                    {"ticker": "FOOL", "exchCode": "LI"},
                    {"ticker": "FOOUS", "exchCode": "UN"},
                ]
            }
        ],
    )

    assert converter.get_symbols(ISIN_A) == {"FOO"}
    # The second lookup is served from the cache.
    assert converter.get_symbols(ISIN_A) == {"FOO"}
    assert session.calls == 1


def test_fetch_live_falls_back_to_uk_exchanges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fall back to other UK exchanges when LN is missing."""
    converter, _ = _converter_with_session(
        monkeypatch,
        [
            {
                "data": [
                    {"ticker": "FOOL", "exchCode": "LI"},
                    {"ticker": "FOOUS", "exchCode": "UN"},
                ]
            }
        ],
    )

    assert converter.get_symbols(ISIN_A) == {"FOOL"}


def test_fetch_live_falls_back_to_shortest_ticker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Use the shortest ticker when no UK exchange is available."""
    converter, _ = _converter_with_session(
        monkeypatch,
        [
            {
                "data": [
                    {"ticker": "FOOLONG", "exchCode": "UN"},
                    {"ticker": "FOO", "exchCode": "UW"},
                ]
            }
        ],
    )

    assert converter.get_symbols(ISIN_A) == {"FOO"}


def test_fetch_live_invalid_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return no symbols on unexpected responses."""
    converter, _ = _converter_with_session(monkeypatch, [{}])

    assert converter.get_symbols(ISIN_A) == set()


def test_fetch_live_no_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """Return no symbols when the response has no tickers."""
    converter, _ = _converter_with_session(monkeypatch, [{"data": []}])

    assert converter.get_symbols(ISIN_A) == set()


def test_add_from_transaction_rejects_two_transaction_symbols() -> None:
    """Reject a second, unrecognised ticker for an ISIN this run has seen.

    Both tickers come from transactions, so the holding really would be
    pooled and matched as two.
    """
    converter = IsinConverter()
    converter.add_from_transaction(_transaction(ISIN_A, "FOO"))

    with pytest.raises(InvalidTransactionError, match="does not match FOO"):
        converter.add_from_transaction(_transaction(ISIN_A, "BAR"))


def test_add_from_transaction_accepts_reference_only_conflict() -> None:
    """Accept a ticker that only disagrees with stored reference data.

    A cache row left by an earlier run says FOO; this run's transactions all
    say BAR. Nothing splits, so the run has to go through with BAR recorded
    as another name for the ISIN.
    """
    converter = IsinConverter()
    converter.data[ISIN_A] = {"FOO"}

    transaction = _transaction(ISIN_A, "BAR")
    converter.add_from_transaction(transaction)

    assert transaction.symbol == "BAR"
    assert converter.get_symbols(ISIN_A) == {"FOO", "BAR"}


@pytest.mark.parametrize(
    ("isin", "alias", "canonical"),
    [(NVIDIA_ISIN, "NVD", "NVDA"), (BROADCOM_ISIN, "1YD", "AVGO")],
)
def test_add_from_transaction_normalises_exchange_alias(
    isin: Isin, alias: str, canonical: str
) -> None:
    """Rewrite a known exchange alias, on the transaction itself."""
    converter = IsinConverter()

    aliased = _transaction(isin, alias)
    converter.add_from_transaction(aliased)
    converter.add_from_transaction(_transaction(isin, canonical))

    assert aliased.symbol == canonical
    assert converter.get_symbols(isin) == {canonical}


def test_add_from_transaction_normalises_alias_resolved_from_reference() -> None:
    """Rewrite a known alias on a row with no ISIN of its own, too.

    docs/extra-data-and-options.md documents listing every verified ticker
    for an ISIN on one cache row, such as ``US67066G1040,NVD,NVDA``. A broker
    that never reports an ISIN still has its ISIN resolved from that row, so
    the alias must be applied there as well - resolving the ISIN without
    then normalising the ticker would leave NVD and NVDA pooling separately
    exactly as before.
    """
    converter = IsinConverter()
    converter.data[NVIDIA_ISIN] = {"NVD", "NVDA"}

    aliased = _transaction(None, "NVD")
    converter.add_from_transaction(aliased)
    converter.add_from_transaction(_transaction(None, "NVDA"))

    assert aliased.symbol == "NVDA"
    assert converter.transaction_symbols[NVIDIA_ISIN] == {"NVDA"}


def test_add_from_transaction_alias_is_scoped_to_its_isin() -> None:
    """The same ticker code under another ISIN is left alone.

    Ticker codes belong to an exchange, not to a security, so NVD is only
    NVDA for the ISIN it was confirmed against.
    """
    converter = IsinConverter()

    unrelated = _transaction(ISIN_A, "NVD")
    converter.add_from_transaction(unrelated)

    assert unrelated.symbol == "NVD"


def test_add_from_transaction_rejects_one_ticker_under_two_isins() -> None:
    """Reject a ticker this run has already tied to a different ISIN.

    Both claims come from transactions, so the two securities would be pooled
    and matched as one holding. Reference data cannot excuse this one:
    validate_data already forbids a ticker linked to two ISINs there.
    """
    converter = IsinConverter()
    converter.add_from_transaction(_transaction(ISIN_A, "SAME"))

    with pytest.raises(InvalidTransactionError, match="already used for"):
        converter.add_from_transaction(_transaction(ISIN_B, "SAME"))


def test_add_from_transaction_rejects_reference_owned_ticker_reassignment() -> None:
    """A stored row giving the ticker to another ISIN is still a conflict.

    Unlike a same-ISIN mismatch, this direction cannot be a stale cache row:
    validate_data() already guarantees one ISIN per reference ticker, so a
    transaction reusing one reference gave to a different security is the
    real thing this check exists to catch, not a false positive to excuse.
    """
    converter = IsinConverter()
    converter.data[ISIN_B] = {"SAME"}

    with pytest.raises(InvalidTransactionError, match="already used for"):
        converter.add_from_transaction(_transaction(ISIN_A, "SAME"))


def test_add_from_transaction_checks_isin_less_rows_against_reference() -> None:
    """A row with no ISIN is still checked when reference data names one.

    A broker that never reports an ISIN would otherwise let its rows split a
    holding past every check above just by leaving the field blank: the
    ticker alone is enough to find the ISIN reference already links it to.
    """
    converter = IsinConverter()
    converter.data[ISIN_A] = {"FOO"}
    converter.add_from_transaction(_transaction(ISIN_A, "BAR"))

    with pytest.raises(InvalidTransactionError, match="does not match BAR"):
        converter.add_from_transaction(_transaction(None, "FOO"))


def test_add_from_transaction_links_isin_less_row_without_conflict() -> None:
    """A row with no ISIN is recorded once reference data resolves one."""
    converter = IsinConverter()
    converter.data[ISIN_A] = {"FOO"}

    converter.add_from_transaction(_transaction(None, "FOO"))

    assert converter.transaction_symbols[ISIN_A] == {"FOO"}


def test_add_from_transactions_reads_identities_before_normalising() -> None:
    """A row with no ISIN is named by a later row that carries one.

    IBKR puts the ISIN in a dividend description but not in a trade one, and
    the trades come first. Taking each row as it arrives leaves the earlier
    ones unresolved, so the export is read for identities first.
    """
    converter = IsinConverter()

    trade = _transaction(None, "NVD")
    converter.add_from_transactions([trade, _transaction(NVIDIA_ISIN, "NVD")])

    assert trade.symbol == "NVDA"
    assert converter.transaction_symbols[NVIDIA_ISIN] == {"NVDA"}


@pytest.mark.parametrize("reverse", [False, True], ids=["alias-first", "alias-last"])
def test_add_from_transactions_rejects_one_exported_ticker_for_two_isins(
    reverse: bool,
) -> None:
    """Refuse a ticker the export gives to two securities, in either order.

    The ownership check below cannot catch this one: the alias rewrite moves
    the NVD row that belongs to Nvidia to NVDA before the check runs, so the
    two NVD rows never collide there. Left to go through, the trade that
    names no ISIN of its own joins whichever listing the export stated first,
    which is the holding it lands in decided by row order.
    """
    converter = IsinConverter()
    identities = [_transaction(NVIDIA_ISIN, "NVD"), _transaction(ISIN_A, "NVD")]
    if reverse:
        identities.reverse()
    first, second = (identity.isin for identity in identities)

    with pytest.raises(
        InvalidTransactionError,
        match=re.escape(
            f"Ticker NVD is exported for ISIN {first} and for ISIN {second}. Two "
            "securities under one ticker cannot be told apart, and a row naming "
            "no ISIN of its own would be pooled with whichever listing the "
            "export stated first. Check the exports and calculate the two "
            "securities in separate runs; to split the files and combine the "
            "reports, see https://cgt-calc.uk/extra-data-and-options/"
            "#two-securities-in-separate-runs\n"
        ),
    ):
        converter.add_from_transactions([_transaction(None, "NVD"), *identities])


def test_add_from_transaction_ignores_isin_less_unknown_ticker() -> None:
    """A row with no ISIN and no reference match records nothing."""
    converter = IsinConverter()

    converter.add_from_transaction(_transaction(None, "UNKNOWN"))

    assert converter.transaction_symbols == {}


def test_add_from_transaction_accepts_a_multi_ticker_reference_row() -> None:
    """Accept every ticker of a reference row listing a security under several.

    The bundled list has such rows, and those holdings pool separately today.
    That silent split predates the exchange-alias work and is not what this
    check is for, so both tickers go through as they always have. A pair the
    alias table names is rewritten before it gets here.
    """
    converter = IsinConverter()
    converter.data[ISIN_A] = {"FOO", "BAR"}

    converter.add_from_transaction(_transaction(ISIN_A, "FOO"))
    converter.add_from_transaction(_transaction(ISIN_A, "BAR"))

    assert converter.transaction_symbols[ISIN_A] == {"FOO", "BAR"}


def test_a_row_without_an_isin_takes_an_alias_through_the_bundled_list() -> None:
    """A fund another broker exports without an ISIN is reported under one ticker.

    The docs give this example: `CSPX` in an Interactive Brokers or RAW file
    is reported as `CSP1`. The row has no ISIN, so it is identified by the
    bundled row that lists `CSPX`, and then rewritten.
    """
    converter = IsinConverter()

    bought = _transaction(None, "CSPX")
    converter.add_from_transaction(bought)

    assert bought.symbol == "CSP1"


def test_the_alias_table_names_every_bundled_ticker_of_its_securities() -> None:
    """A security in the table has no bundled ticker that the table leaves out.

    Two tickers on one bundled row are let through as two holdings. So once
    one of them is the ticker a pair is reported under, the other arrives as
    a second holding, where without the pair the run was refused.
    """
    converter = IsinConverter()
    named: dict[Isin, set[str]] = {}
    for (isin, alias), ticker in ISIN_TICKER_ALIASES.items():
        named.setdefault(isin, set()).update({alias, ticker})

    left_out = {
        isin: sorted(converter.data.get(isin, set()) - tickers)
        for isin, tickers in named.items()
        if converter.data.get(isin, set()) - tickers
    }

    assert left_out == {}


def test_each_security_is_reported_under_one_ticker() -> None:
    """Every alias of one ISIN names the same ticker.

    A fund can have several aliases. Two that named different tickers, or one
    that named another alias, would leave the security as two holdings.
    """
    reported: dict[Isin, set[str]] = {}
    for (isin, _alias), ticker in ISIN_TICKER_ALIASES.items():
        reported.setdefault(isin, set()).add(ticker)

    assert [isin for isin, tickers in reported.items() if len(tickers) > 1] == []


def _us(symbol: str) -> BrokerTransaction:
    """Create a row without an ISIN whose symbol is known to be a US one."""
    transaction = _transaction(None, symbol)
    transaction.market = US_MARKET
    return transaction


def test_a_us_symbol_set_aside_leaves_the_fund_its_other_tickers() -> None:
    """Only the ticker a US row uses is taken off the bundled fund."""
    converter = IsinConverter()
    assert converter.data[INVESCO_ISIN] == {"SPLG", "SPLW"}

    converter.set_aside_london_tickers([_us("SPLG")])

    symbols = converter.get_symbol_to_isin_map()
    assert "SPLG" not in symbols
    assert symbols["SPLW"] == INVESCO_ISIN


def test_a_us_symbol_keeps_the_fund_the_users_own_file_gives_it(
    tmp_path: Path,
) -> None:
    """A row in the user's file is theirs to stand by, whatever the market.

    ZZZZ has the shape of a London ticker, not of an over-the-counter
    symbol, so only the row being the user's own keeps it for a US row.
    """
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(
        f"ISIN,symbol\n{INVESCO_ISIN},SPLW,ZZZZ\n", encoding="utf-8"
    )
    converter = IsinConverter(translation_file)

    converter.set_aside_london_tickers([_us("ZZZZ")])

    assert converter.get_symbol_to_isin_map()["ZZZZ"] == INVESCO_ISIN


def test_a_us_symbol_keeps_a_bundled_fund_with_a_us_isin() -> None:
    """A fund with a US ISIN is bundled under its US symbol, not a London one."""
    converter = IsinConverter()

    converter.set_aside_london_tickers([_us("CHIQ")])

    assert converter.get_symbol_to_isin_map()["CHIQ"] == GLOBAL_X_ISIN


def test_a_us_symbol_keeps_a_fund_bundled_under_its_over_the_counter_symbol() -> None:
    """Five letters ending in F is the US symbol of a fund from outside the US.

    A Schwab row under it is that fund, as the same holding was before any
    London ticker was set aside.
    """
    converter = IsinConverter()

    converter.set_aside_london_tickers([_us("ISIBF")])

    assert converter.get_symbol_to_isin_map()["ISIBF"] == IBONDS_ISIN


def test_a_us_symbol_and_a_row_with_its_own_us_isin_are_one_security() -> None:
    """A Schwab SPLG row and a row carrying the SPDR fund's ISIN are accepted.

    With the London fund's entry left in, the second row was refused as a
    ticker the bundled table had already given to another ISIN.
    """
    converter = IsinConverter()
    rows = [_us("SPLG"), _transaction(SPDR_ISIN, "SPLG")]

    converter.set_aside_london_tickers(rows)
    converter.add_from_transactions(rows)

    assert converter.get_symbol_to_isin_map()["SPLG"] == SPDR_ISIN


def test_a_us_symbol_beside_the_london_fund_under_the_same_ticker_is_refused() -> None:
    """A US SPLG row and a row carrying the London fund's ISIN are two securities."""
    converter = IsinConverter()

    with pytest.raises(
        InvalidTransactionError,
        match=re.escape(
            "Ticker SPLG is a US symbol on another row of this run and the "
            f"London ticker of ISIN {INVESCO_ISIN} on this one. Two securities "
            "under one ticker would be pooled and matched as one holding. "
            "Calculate them in separate runs; to split the files and combine the "
            "reports, see https://cgt-calc.uk/extra-data-and-options/"
            "#two-securities-in-separate-runs\n"
        ),
    ):
        converter.set_aside_london_tickers(
            [_us("SPLG"), _transaction(INVESCO_ISIN, "SPLG")]
        )


def test_an_exported_isin_takes_a_ticker_even_from_a_bundled_us_fund() -> None:
    """A row's own ISIN outranks every bundled entry, a US fund's included.

    CHIQ is kept for a US row, being the bundled fund's own US symbol. A row
    exporting CHIQ under another ISIN says which security it is, so the
    bundled entry is set aside for it as for any other.
    """
    converter = IsinConverter()
    rows = [_transaction(ISIN_A, "CHIQ")]

    converter.set_aside_london_tickers(rows)
    converter.add_from_transactions(rows)

    assert converter.get_symbol_to_isin_map()["CHIQ"] == ISIN_A


def test_an_exported_isin_beside_a_vanguard_fund_under_its_ticker_is_refused() -> None:
    """A Vanguard VERX row and a row exporting VERX with another ISIN are two securities.

    Vanguard sells only its own funds, so its VERX is the fund the bundled
    list gives VERX. The other row's ISIN, Vertex's here, says it is not, so
    the two cannot be pooled as the security that ISIN names.
    """
    converter = IsinConverter()
    vanguard = VanguardTransaction.from_fields(
        dt.date(2023, 1, 1),
        ActionType.BUY,
        "VERX",
        Decimal(1),
        Decimal(1),
        Decimal(-1),
        CurrencyCode("GBP"),
        is_reversal=False,
    )

    with pytest.raises(
        InvalidTransactionError,
        match=re.escape(
            "Ticker VERX is a Vanguard fund's on this row, which the bundled list "
            f"gives ISIN IE00BKX55S42, and another row of this run exports it with "
            f"ISIN {ISIN_A}. Two securities under one ticker would be pooled and "
            "matched as one holding. Calculate them in separate runs; to split the "
            "files and combine the reports, see "
            "https://cgt-calc.uk/extra-data-and-options/"
            "#two-securities-in-separate-runs\n"
        ),
    ):
        converter.set_aside_london_tickers([vanguard, _transaction(ISIN_A, "VERX")])


def test_a_us_symbol_beside_a_vanguard_fund_under_its_ticker_is_refused() -> None:
    """A Vanguard VERX row and a US VERX row without an ISIN are two securities.

    The US row's VERX is Vertex, Inc. Vanguard sells only its own funds, so
    its VERX is the fund the bundled list gives VERX: Vanguard FTSE Developed
    Europe ex UK, IE00BKX55S42. Setting VERX aside for the US row alone would
    pool the fund with Vertex under no ISIN.
    """
    converter = IsinConverter()
    vanguard = VanguardTransaction.from_fields(
        dt.date(2023, 1, 1),
        ActionType.BUY,
        "VERX",
        Decimal(1),
        Decimal(1),
        Decimal(-1),
        CurrencyCode("GBP"),
        is_reversal=False,
    )

    with pytest.raises(
        InvalidTransactionError,
        match=re.escape(
            "Ticker VERX is a Vanguard fund's on this row, which the bundled list "
            "gives ISIN IE00BKX55S42, and a US symbol on another row of this run. "
            "Two securities under one ticker would be pooled and matched as one "
            "holding. Calculate them in separate runs; to split the files and "
            "combine the reports, see https://cgt-calc.uk/extra-data-and-options/"
            "#two-securities-in-separate-runs\n"
        ),
    ) as excinfo:
        converter.set_aside_london_tickers([_us("VERX"), vanguard])
    # The row printed beneath the message, which it calls the Vanguard fund's.
    assert excinfo.value.transaction is vanguard


def test_an_exported_isin_leaves_the_users_own_row_to_refuse_it(
    tmp_path: Path,
) -> None:
    """Only the bundled list gives way to an exported ISIN, not the user's file."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(
        f"ISIN,symbol\n{INVESCO_ISIN},SPLW,ZZZZ\n", encoding="utf-8"
    )
    converter = IsinConverter(translation_file)
    rows = [_transaction(ISIN_A, "ZZZZ")]

    converter.set_aside_london_tickers(rows)
    with pytest.raises(
        InvalidTransactionError,
        match=re.escape(
            f"Ticker ZZZZ is already used for ISIN {INVESCO_ISIN}, so it cannot "
            f"also stand for ISIN {ISIN_A}."
        ),
    ):
        converter.add_from_transactions(rows)


def test_each_us_symbol_of_a_bundled_ticker_is_one_the_bundled_list_has() -> None:
    """Every symbol the warning watches is a bundled ticker of a non-US fund.

    One that is not, misspelt or since removed from the list, would be
    watched for nothing.
    """
    converter = IsinConverter()
    bundled = {
        ticker
        for isin, tickers in converter.data.items()
        if not isin.startswith("US")
        for ticker in tickers
    }

    assert sorted(US_SYMBOLS_OF_BUNDLED_TICKERS - bundled) == []


def test_add_from_transaction_ignores_rows_without_both_fields() -> None:
    """A row missing a ticker or an ISIN records nothing."""
    converter = IsinConverter()

    converter.add_from_transaction(_transaction(ISIN_A, None))

    assert converter.transaction_symbols == {}


def test_add_from_transaction_adds_mapping() -> None:
    """Add new mappings and expose them in the symbol map."""
    converter = IsinConverter()

    converter.add_from_transaction(_transaction(ISIN_A, "FOO"))

    assert converter.get_symbols(ISIN_A) == {"FOO"}
    assert converter.get_symbol_to_isin_map()["FOO"] == ISIN_A


def test_symbol_map_skips_unknown_tickers() -> None:
    """An ISIN recorded without a ticker must not claim the empty symbol.

    validate_data deliberately allows an ISIN whose ticker is unknown to be
    stored with an empty symbol. Letting that into the symbol map gives it an
    "" key, and callers resolving a transaction with no symbol - interest, a
    transfer, a fee - would then match that ISIN by accident.
    """
    converter = IsinConverter()
    converter.data[ISIN_A] = {""}
    converter.data[ISIN_B] = {"FOO"}

    symbol_map = converter.get_symbol_to_isin_map()

    assert "" not in symbol_map
    assert ISIN_A not in symbol_map.values()
    assert symbol_map["FOO"] == ISIN_B


def test_translation_file_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write looked-up mappings to the translation file and read them back."""
    monkeypatch.setattr(cgt_calc.core.isin_converter, "CGT_MODE", RuntimeMode.PROD)
    translation_file = tmp_path / "isin_translation.csv"

    converter = IsinConverter(isin_translation_file=translation_file)
    monkeypatch.setattr(
        converter,
        "session",
        FakeSession([{"data": [{"ticker": "FOO", "exchCode": "LN"}]}]),
    )
    assert converter.get_symbols(ISIN_A) == {"FOO"}

    assert (
        translation_file.read_text(encoding="utf-8") == f"ISIN,symbol\n{ISIN_A},FOO\n"
    )

    restored = IsinConverter(isin_translation_file=translation_file)
    assert restored.get_symbols(ISIN_A) == {"FOO"}


@pytest.mark.parametrize(
    "locked",
    [
        pytest.param("out/isin_translation.csv", id="the file is read-only"),
        pytest.param("out", id="the file can be written but its folder cannot"),
    ],
)
def test_a_translation_file_that_cannot_be_saved_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: str
) -> None:
    """A translation file that cannot be saved stops the run with the reason.

    `locked` is made read-only. The new rows are written beside the file and
    moved into its place, so a folder that cannot be written to stops the save
    even where the file itself could be written.
    """
    monkeypatch.setattr(cgt_calc.core.isin_converter, "CGT_MODE", RuntimeMode.PROD)
    monkeypatch.chdir(tmp_path)
    translation_file = Path("out/isin_translation.csv")
    translation_file.parent.mkdir()
    translation_file.write_bytes(f"ISIN,symbol\r\n{ISIN_B},BAR\r\n".encode())
    blocked = Path(locked)
    blocked.chmod(0o444 if blocked.is_file() else 0o555)
    converter = IsinConverter(isin_translation_file=translation_file)
    monkeypatch.setattr(
        converter,
        "session",
        FakeSession([{"data": [{"ticker": "FOO", "exchCode": "LN"}]}]),
    )
    try:
        if os.access(blocked, os.W_OK):
            pytest.skip("this user may write there all the same")

        with pytest.raises(CgtError) as raised:
            converter.get_symbols(ISIN_A)
    finally:
        blocked.chmod(0o755)

    assert str(raised.value) == (
        f"Cannot save ISIN translations to {translation_file}: Permission denied. "
        "Close the file if another program has it open, and check that it and its "
        "folder can be written to. To run without reading or saving this file, pass "
        "--isin-translation-file= with nothing after the = sign."
    )


def test_translation_file_excludes_transaction_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never cache a ticker learned from a transaction.

    The file caches OpenFIGI lookups. A transaction ticker stored there is
    read back as reference data by the next run, which is how a history
    holding one listing of a security used to fail a later run holding the
    other.
    """
    monkeypatch.setattr(cgt_calc.core.isin_converter, "CGT_MODE", RuntimeMode.PROD)
    translation_file = tmp_path / "isin_translation.csv"

    converter = IsinConverter(isin_translation_file=translation_file)
    converter.add_from_transaction(_transaction(ISIN_A, "FOO"))

    assert converter.write_data == {}
    assert not translation_file.exists()


def test_live_lookup_refuses_a_ticker_another_isin_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refuse to cache a looked-up ticker the bundled table already assigns.

    The cache is read back alongside the bundled table, so writing the row
    would leave a file that fails the next run's construction.
    """
    monkeypatch.setattr(cgt_calc.core.isin_converter, "CGT_MODE", RuntimeMode.PROD)
    translation_file = tmp_path / "isin_translation.csv"
    converter = IsinConverter(isin_translation_file=translation_file)
    monkeypatch.setattr(
        converter,
        "session",
        FakeSession([{"data": [{"ticker": "VUSA", "exchCode": "LN"}]}]),
    )

    with pytest.raises(
        IsinTranslationError,
        match=f"Ticker VUSA already linked to ISIN {VANGUARD_ISIN}; "
        f"cannot also link to {UNKNOWN_ISIN}$",
    ):
        converter.get_symbols(UNKNOWN_ISIN)

    assert not translation_file.exists()


def test_live_lookup_clash_with_a_row_of_the_file_names_no_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The looked-up ISIN has no row, and the file's ISIN is not a bundled one."""
    monkeypatch.setattr(cgt_calc.core.isin_converter, "CGT_MODE", RuntimeMode.PROD)
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{ISIN_A},FOO\n")
    converter = IsinConverter(isin_translation_file=translation_file)
    monkeypatch.setattr(
        converter,
        "session",
        FakeSession([{"data": [{"ticker": "FOO", "exchCode": "LN"}]}]),
    )

    with pytest.raises(
        IsinTranslationError,
        match=f"^Ticker FOO already linked to ISIN {ISIN_A}; "
        f"cannot also link to {UNKNOWN_ISIN}$",
    ):
        converter.get_symbols(UNKNOWN_ISIN)

    assert translation_file.read_text() == f"ISIN,symbol\n{ISIN_A},FOO\n"


@pytest.mark.parametrize("empty", ["", None], ids=["empty", "null"])
def test_live_lookup_refuses_an_empty_ticker_beside_a_real_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty: str | None
) -> None:
    """Refuse to cache a looked-up row that the next run would refuse to read."""
    monkeypatch.setattr(cgt_calc.core.isin_converter, "CGT_MODE", RuntimeMode.PROD)
    translation_file = tmp_path / "isin_translation.csv"
    converter = IsinConverter(isin_translation_file=translation_file)
    answer: FigiData = [
        {"ticker": empty, "exchCode": "LN"},
        {"ticker": "FOO", "exchCode": "LN"},
    ]
    monkeypatch.setattr(converter, "session", FakeSession([{"data": answer}]))

    with pytest.raises(IsinTranslationError, match="contains an empty value"):
        converter.get_symbols(UNKNOWN_ISIN)

    assert not translation_file.exists()


def test_translation_file_empty(tmp_path: Path) -> None:
    """Treat an empty translation file as no data."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text("")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {}


def test_translation_file_with_a_byte_order_mark(tmp_path: Path) -> None:
    """A translation file saved as Excel's "CSV UTF-8" keeps its header."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"\ufeffISIN,symbol\n{ISIN_A},FOO\n", encoding="utf8")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {ISIN_A: {"FOO"}}


def test_translation_file_header_in_any_letter_case(tmp_path: Path) -> None:
    """The header names are matched in any letter case, spaces around them aside.

    Every cell after the ISIN is a ticker, however many a row holds.
    """
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"isin, SYMBOL \n{ISIN_A},FOO,BAR\n")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {ISIN_A: {"FOO", "BAR"}}


@pytest.mark.parametrize(
    ("header", "message"),
    [
        pytest.param(
            "Wrong,Header",
            "This line must be the header, but it names none of the columns:\n"
            "  'Wrong,Header'\n"
            "If it is a row of data, add this header line above it, with the "
            "names in the order of its values. If it is the header, correct each "
            "name where it stands:\n  ISIN,symbol",
            id="no name it uses",
        ),
        # A row holds any number of tickers after its ISIN, so the columns
        # cannot be swapped like those of the other files.
        pytest.param(
            "symbol,ISIN",
            "This line must be the header, but its columns are in another order:\n"
            "  'symbol,ISIN'\n"
            "Every cell after the ISIN is a ticker, so the ISIN comes first. Use "
            "this header line, and move each row's ISIN to the start of the "
            "row:\n  ISIN,symbol",
            id="ISIN not first",
        ),
    ],
)
def test_translation_file_bad_header(tmp_path: Path, header: str, message: str) -> None:
    """Raise on translation files with an unexpected header."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"{header}\n")

    with pytest.raises(ParsingError) as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert str(excinfo.value) == f"While parsing {translation_file}, row 1: {message}"


@pytest.mark.parametrize(
    "blank", ["", "   ", ","], ids=["empty line", "only spaces", "only a comma"]
)
def test_translation_file_skips_a_blank_row(tmp_path: Path, blank: str) -> None:
    """A row with nothing in it is ignored, not read as a translation."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{ISIN_A},FOO\n{blank}\n{ISIN_B},BAR\n")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {ISIN_A: {"FOO"}, ISIN_B: {"BAR"}}


def test_translation_row_with_no_isin_is_reported_at_its_line(tmp_path: Path) -> None:
    """A row with any cell filled is not blank, and blank rows above it still count."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text("ISIN,symbol\n\n,FOO\n")

    with pytest.raises(ParsingError, match="invalid ISIN") as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.row_index == 3


def test_translation_row_with_an_empty_ticker_is_not_a_blank_row(
    tmp_path: Path,
) -> None:
    """An ISIN recorded with no ticker is kept, so that it is not looked up again."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{ISIN_A},\n")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {ISIN_A: {""}}


@pytest.mark.parametrize(
    ("row", "symbols"),
    [
        pytest.param(f"{ISIN_A}, FOO, BAR", {"FOO", "BAR"}, id="space after a comma"),
        pytest.param(f"{ISIN_A},FOO ,BAR", {"FOO", "BAR"}, id="space before a comma"),
        # Still the empty ticker that records an ISIN as known without one.
        pytest.param(f"{ISIN_A},  ", {""}, id="ticker of only spaces"),
        # Only the ends are trimmed: a fund name has spaces of its own.
        pytest.param(
            f"{ISIN_A}, Foo Fund ,BAR", {"Foo Fund", "BAR"}, id="space inside a name"
        ),
        pytest.param(
            f'{ISIN_A}, "Foo Fund, Acc"',
            {"Foo Fund, Acc"},
            id="space before a quoted name",
        ),
        # The reader's strict mode would refuse this one.
        pytest.param(
            f'{ISIN_A},"Foo Fund, Acc" ,BAR',
            {"Foo Fund, Acc", "BAR"},
            id="space after a quoted name",
        ),
    ],
)
def test_translation_file_ignores_spaces_around_a_ticker(
    tmp_path: Path, row: str, symbols: set[str]
) -> None:
    """Spaces typed beside a comma are not part of a ticker."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{row}\n")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {ISIN_A: symbols}


@pytest.mark.parametrize("ending", [",", ", "], ids=["comma", "comma and space"])
def test_translation_row_with_an_empty_ticker_beside_a_real_one_names_its_row(
    tmp_path: Path, ending: str
) -> None:
    """A ticker left empty beside a real one is refused at its row."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{ISIN_B},BAZ\n{ISIN_A},FOO{ending}\n")

    with pytest.raises(ParsingError, match="empty ticker beside a real one") as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.row_index == 3


# The bundled list is read first, so the check meets a bundled ISIN before one
# that is only in the file, whichever row of the file it is on.
@pytest.mark.parametrize(
    ("rows", "row_index", "message"),
    [
        pytest.param(
            f"{ISIN_A},FOO\n{ISIN_B},FOO",
            3,
            f"Ticker FOO already linked to ISIN {ISIN_A} on row 2; "
            f"cannot also link to {ISIN_B}.",
            id="two rows",
        ),
        pytest.param(
            f"{ISIN_A},FOO\n{VANGUARD_ISIN},FOO",
            3,
            f"Ticker FOO already linked to ISIN {ISIN_A} on row 2; "
            f"cannot also link to {VANGUARD_ISIN}.",
            id="two rows, the later one for a bundled ISIN",
        ),
        pytest.param(
            f"{ISIN_A},VUSA",
            2,
            f"Ticker VUSA already linked to ISIN {VANGUARD_ISIN} in the bundled "
            f"list; cannot also link to {ISIN_A}.",
            id="a bundled ticker given to a new ISIN",
        ),
        # The bundled list has this ISIN above the one that owns VDJP.
        pytest.param(
            f"{VANGUARD_ISIN},VDJP",
            2,
            "Ticker VDJP already linked to ISIN IE00B95PGT31 in the bundled "
            f"list; cannot also link to {VANGUARD_ISIN}.",
            id="a bundled ISIN given the ticker of a later bundled one",
        ),
        # Tickers are read into a set, whose order changes from run to run.
        pytest.param(
            f"{ISIN_A},VUSD,VMID,VUSA,VGOV,VETY",
            2,
            "Ticker VETY already linked to ISIN IE00BZ163H91 in the bundled "
            f"list; cannot also link to {ISIN_A}.",
            id="several clashing tickers: the first in alphabetical order",
        ),
    ],
)
def test_translation_file_ticker_under_two_isins_is_reported_at_its_row(
    tmp_path: Path, rows: str, row_index: int, message: str
) -> None:
    """The error names the user's row, and says where the other ISIN is."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{rows}\n")

    with pytest.raises(ParsingError, match=re.escape(message)) as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.file == translation_file
    assert excinfo.value.row_index == row_index


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param("FOO", "FOO,BAR", id="later row adds a ticker"),
        pytest.param("FOO,BAR", "FOO", id="later row drops a ticker"),
    ],
)
def test_translation_file_refuses_two_rows_that_disagree_about_an_isin(
    tmp_path: Path, first: str, second: str
) -> None:
    """The first row's tickers are not dropped for the second's without a word."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(
        f"ISIN,symbol\n{ISIN_A},{first}\n{ISIN_B},BAZ\n{ISIN_A},{second}\n"
    )

    with pytest.raises(
        ParsingError,
        match=f"ISIN {ISIN_A} is also on row 2, and the two rows do not list",
    ) as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.row_index == 4


@pytest.mark.parametrize(
    "opening", [',"', ', "'], ids=["quote after the comma", "quote after a space"]
)
def test_translation_row_with_an_unclosed_quote_is_refused(
    tmp_path: Path, opening: str
) -> None:
    """A name whose closing quote is missing does not take in the rows after it."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(
        f"ISIN,symbol\n{ISIN_A}{opening}Foo Fund\n{ISIN_B},BAZ\n"
    )

    with pytest.raises(
        ParsingError, match="double quote that is never closed"
    ) as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.row_index == 2


def test_translation_file_row_replaces_the_bundled_tickers(tmp_path: Path) -> None:
    """A row for an ISIN the bundled list has is not a repeat of it."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{VANGUARD_ISIN},FOO\n")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.data[VANGUARD_ISIN] == {"FOO"}


def test_translation_file_accepts_a_row_repeated_with_the_same_tickers(
    tmp_path: Path,
) -> None:
    """A second row that says what the first did is not an error."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{ISIN_A},FOO,BAR\n{ISIN_A},BAR,FOO\n")

    converter = IsinConverter(isin_translation_file=translation_file)

    assert converter.write_data == {ISIN_A: {"FOO", "BAR"}}


def test_translation_file_invalid_row(tmp_path: Path) -> None:
    """Raise with row context on invalid translation rows."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text("ISIN,symbol\nNOTANISIN,FOO\n")

    with pytest.raises(ParsingError, match="invalid ISIN") as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.row_index == 2


def test_translation_file_row_without_a_symbol(tmp_path: Path) -> None:
    """Refuse a translation row that names no symbol, with its row number."""
    translation_file = tmp_path / "isin_translation.csv"
    translation_file.write_text(f"ISIN,symbol\n{ISIN_A}\n")

    with pytest.raises(UnexpectedColumnCountError) as excinfo:
        IsinConverter(isin_translation_file=translation_file)

    assert excinfo.value.row_index == 2
