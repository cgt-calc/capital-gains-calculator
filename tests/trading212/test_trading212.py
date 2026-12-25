"""Tests for the Trading 212 parser."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from cgt_calc.core.exceptions import ParsingError
from cgt_calc.core.model import ActionType, BrokerTransaction
from cgt_calc.core.parsers.trading212 import (
    Trading212Column,
    Trading212Parser,
    Trading212Transaction,
    datetime_from_str,
)
from tests.general.test_calc import create_calculator
from tests.utils import (
    assert_stdout_matches,
    build_cmd,
    report_path,
    run_cli,
    stderr_alerts,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


HEADER_2020 = [
    "Action",
    "Time",
    "ISIN",
    "Ticker",
    "Name",
    "No. of shares",
    "Price / share",
    "Currency (Price / share)",
    "Exchange rate",
    "Result (GBP)",
    "Total (GBP)",
    "Withholding tax",
    "Currency (Withholding tax)",
    "Charge amount (GBP)",
    "Transaction fee (GBP)",
    "Finra fee",
    "Currency (Finra fee)",
    "Notes",
    "ID",
]


HEADER_2024 = [
    "Action",
    "Time",
    "ISIN",
    "Ticker",
    "Name",
    "No. of shares",
    "Price / share",
    "Currency (Price / share)",
    "Exchange rate",
    "Result",
    "Currency (Result)",
    "Total",
    "Currency (Total)",
    "Withholding tax",
    "Currency (Withholding tax)",
    "Transaction fee",
    "Notes",
    "ID",
    "Currency conversion fee",
    "Currency (Currency conversion fee)",
    "Currency (Transaction fee)",
]

HEADER_2026 = [
    "Action",
    "Time",
    "ISIN",
    "Ticker",
    "Name",
    "Notes",
    "ID",
    "No. of shares",
    "Price / share",
    "Currency (Price / share)",
    "Exchange rate",
    "Result",
    "Currency (Result)",
    "Total",
    "Currency (Total)",
    "Withholding tax",
    "Currency (Withholding tax)",
    "Stamp duty reserve tax",
    "Currency (Stamp duty reserve tax)",
    "Transaction fee",
    "Finra fee",
    "Currency conversion from amount",
    "Currency (Currency conversion from amount)",
    "Currency conversion to amount",
    "Currency (Currency conversion to amount)",
    "Currency conversion fee",
    "Currency (Currency conversion fee)",
    "Currency (Transaction fee)",
    "Currency (Finra fee)",
    "Merchant name",
    "Merchant category",
]

# Trading 212 renamed the Time column to spell out the zone.
HEADER_2026_UTC = [
    "Time (UTC)" if column == "Time" else column for column in HEADER_2026
]

HEADER_CASH_ONLY = [
    "Action",
    "Time (UTC)",
    "Notes",
    "ID",
    "Total",
    "Currency (Total)",
    "Merchant name",
    "Merchant category",
]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    path.write_text("\n".join(",".join(row) for row in rows) + "\n", encoding="utf-8")


def _make_row(
    header: list[str], overrides: Mapping[str | Trading212Column, str]
) -> list[str]:
    row = dict.fromkeys(header, "")
    for column, value in overrides.items():
        column_name = column.value if isinstance(column, Trading212Column) else column
        row[column_name] = value
    return [row[column_name] for column_name in header]


def _prepare_file(tmp_path: Path, rows: list[list[str]]) -> Path:
    folder = tmp_path / "inputs"
    folder.mkdir()
    csv_file = folder / "trading212.csv"
    _write_csv(csv_file, rows)
    return folder


def _cash(
    transactions: Sequence[BrokerTransaction],
) -> list[tuple[Decimal | None, str]]:
    """Return what each transaction does to the cash balance, and in which currency."""
    return [(transaction.amount, transaction.currency) for transaction in transactions]


def test_cash_only_export_reads_every_cash_action(tmp_path: Path) -> None:
    """Recognise and read a cash/card export with no security columns.

    Each row keeps the amount it states, except that a withdrawal takes money
    out however the export signs it. The conversion takes 50.00 GBP, gives
    58.00 EUR and charges the 0.10 EUR in its total.
    """
    header = HEADER_CASH_ONLY + [
        column for column in HEADER_2026 if "Currency conversion" in column
    ]
    stated = [
        ("Deposit", "100.00"),
        ("Withdrawal", "5.00"),
        ("Card debit", "-12.50"),
        ("Card credit", "3.00"),
        ("Card refund", "2.00"),
        ("Interest on cash", "1.20"),
        ("Lending interest", "0.04"),
        ("Result adjustment", "0.75"),
        ("Spending cashback", "0.50"),
    ]
    rows = [
        _make_row(
            header,
            {
                Trading212Column.ACTION: action,
                Trading212Column.TIME_UTC: f"2025-04-08 09:00:0{second}",
                Trading212Column.TOTAL: total,
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: f"cash-{second}",
            },
        )
        for second, (action, total) in enumerate(stated)
    ]
    conversion = _make_conversion_row(
        header,
        "-0.10",
        overrides={
            Trading212Column.TIME_UTC: "2025-04-09 14:00:00",
            Trading212Column.CURRENCY_TOTAL: "EUR",
        },
    )
    folder = _prepare_file(tmp_path, [header, *rows, conversion])
    path = folder / "trading212.csv"
    assert Trading212Parser.recognise(path.read_text(encoding="utf-8"), path) == [
        Trading212Parser.kind
    ]

    transactions = Trading212Parser.load_from_dir(folder)

    assert [(row.action, row.amount, row.currency) for row in transactions] == [
        (ActionType.TRANSFER, Decimal("100.00"), "GBP"),
        (ActionType.TRANSFER, Decimal("-5.00"), "GBP"),
        (ActionType.TRANSFER, Decimal("-12.50"), "GBP"),
        (ActionType.TRANSFER, Decimal("3.00"), "GBP"),
        (ActionType.TRANSFER, Decimal("2.00"), "GBP"),
        (ActionType.INTEREST, Decimal("1.20"), "GBP"),
        (ActionType.INTEREST, Decimal("0.04"), "GBP"),
        (ActionType.ADJUSTMENT, Decimal("0.75"), "GBP"),
        (ActionType.ADJUSTMENT, Decimal("0.50"), "GBP"),
        (ActionType.ADJUSTMENT, Decimal("-0.10"), "EUR"),
        (ActionType.ADJUSTMENT, Decimal("-50.00"), "GBP"),
        (ActionType.ADJUSTMENT, Decimal("58.00"), "EUR"),
    ]
    assert all(transaction.symbol is None for transaction in transactions)


@pytest.mark.parametrize(
    "action",
    ["Market buy", "Market sell", "Dividend (Interest)", "Dividend adjustment"],
)
def test_cash_only_export_refuses_security_rows(tmp_path: Path, action: str) -> None:
    """A security action cannot be interpreted without the stock columns."""
    folder = _prepare_file(
        tmp_path,
        [
            HEADER_CASH_ONLY,
            [action, "2025-04-13 01:00:00", "", "trade-1", "5.00", "GBP", "", ""],
        ],
    )
    message = (
        f"row 2: {action} concerns a security, but this export has none of the "
        "columns that describe one: Ticker, Name, ISIN, Currency (Price / share), "
        "No. of shares, Price / share. Export the history again from Trading 212 "
        "with every data category selected."
    )

    with pytest.raises(ParsingError, match=re.escape(message) + "$"):
        Trading212Parser.load_from_dir(folder)


def test_cash_only_export_beside_a_full_one_counts_each_row_once(
    tmp_path: Path,
) -> None:
    """The rows both exports give are one deposit and one interest payment.

    The cash-only export has the six columns every such file needs and no
    others. Interest has no ID in either export, so only its content can match.
    """
    cash_header = HEADER_CASH_ONLY[:6]
    deposit: dict[str | Trading212Column, str] = {
        Trading212Column.ACTION: "Deposit",
        Trading212Column.TIME_UTC: "2025-04-08 09:00:00",
        Trading212Column.TOTAL: "100.00",
        Trading212Column.CURRENCY_TOTAL: "GBP",
        Trading212Column.TRANSACTION_ID: "deposit-1",
    }
    interest: dict[str | Trading212Column, str] = {
        Trading212Column.ACTION: "Interest on cash",
        Trading212Column.TIME_UTC: "2025-04-09 01:00:00",
        Trading212Column.TOTAL: "1.20",
        Trading212Column.CURRENCY_TOTAL: "GBP",
    }
    folder = _prepare_files(
        tmp_path,
        {
            "cash.csv": [
                cash_header,
                _make_row(cash_header, deposit),
                _make_row(cash_header, interest),
            ],
            "full.csv": [
                HEADER_2026_UTC,
                _make_row(HEADER_2026_UTC, deposit),
                _make_row(HEADER_2026_UTC, interest),
                _trade_row("2025-04-10 10:00:00", "buy-1", header=HEADER_2026_UTC),
            ],
        },
    )

    assert _cash(Trading212Parser.load_from_dir(folder)) == [
        (Decimal("100.00"), "GBP"),
        (Decimal("1.20"), "GBP"),
        (Decimal("-10.00"), "GBP"),
    ]


def test_load_from_dir_accepts_uppercase_csv_extension(tmp_path: Path) -> None:
    """Discover a Trading 212 export whose CSV extension is uppercase."""
    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2024-01-01 00:15:20.149",
                Trading212Column.TOTAL: "100.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "uppercase-extension",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)
    (folder / "trading212.csv").rename(folder / "trading212.CSV")

    transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 1
    assert transactions[0].amount == Decimal("100.00")


def test_read_trading212_transactions_supports_2020_export(tmp_path: Path) -> None:
    """Parse transactions using the legacy 2020 column set."""

    rows = [
        HEADER_2020,
        _make_row(
            HEADER_2020,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2020-06-24 04:06:06",
                Trading212Column.TOTAL_GBP: "5000.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-1",
            },
        ),
        _make_row(
            HEADER_2020,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2020-06-24 14:33:50",
                Trading212Column.ISIN: "US0000000010",
                Trading212Column.TICKER: "FOO",
                Trading212Column.NAME: "Foo Inc",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL_GBP: "16.60",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-1",
            },
        ),
        _make_row(
            HEADER_2020,
            {
                Trading212Column.ACTION: "Dividend (Ordinary)",
                Trading212Column.TIME: "2021-04-02 10:15:07",
                Trading212Column.ISIN: "US0000000002",
                Trading212Column.TICKER: "BAR",
                Trading212Column.NAME: "Bar Inc",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "0.20",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "Not available",
                Trading212Column.TOTAL_GBP: "0.40",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "dividend-1",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    assert [transaction.action for transaction in transactions] == [
        ActionType.TRANSFER,
        ActionType.BUY,
        ActionType.DIVIDEND,
    ]

    deposit = transactions[0]
    assert deposit.amount == Decimal("5000.00")
    assert deposit.currency == "GBP"

    buy = transactions[1]
    assert isinstance(buy, Trading212Transaction)
    assert buy.symbol == "FOO"
    assert buy.quantity == Decimal(2)
    assert buy.amount == Decimal("-16.60")
    assert buy.currency == "GBP"
    assert buy.price == Decimal("8.30")
    assert buy.price_foreign == Decimal("10.50")
    assert buy.exchange_rate == Decimal("1.25")

    dividend = transactions[2]
    assert isinstance(dividend, Trading212Transaction)
    assert dividend.amount == Decimal("0.40")
    assert dividend.currency == "GBP"


def test_read_trading212_transactions_supports_2024_export(tmp_path: Path) -> None:
    """Parse transactions using the modern 2024 column set."""

    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2024-01-01 00:15:20.149",
                Trading212Column.TOTAL: "3000.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-2",
            },
        ),
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2024-01-01 16:10:05.175",
                Trading212Column.ISIN: "US0000000036",
                Trading212Column.TICKER: "BAZ",
                Trading212Column.NAME: "Baz Corp",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "16.60",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_FEE: "0.20",
                Trading212Column.CURRENCY_TRANSACTION_FEE: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-2",
            },
        ),
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Dividend (Dividend)",
                Trading212Column.TIME: "2024-03-23 18:35:26",
                Trading212Column.ISIN: "US0000000036",
                Trading212Column.TICKER: "BAZ",
                Trading212Column.NAME: "Baz Corp",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "0.05",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "Not available",
                Trading212Column.TOTAL: "0.40",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.WITHHOLDING_TAX: "0.05",
                Trading212Column.CURRENCY_WITHHOLDING_TAX: "USD",
                Trading212Column.TRANSACTION_ID: "dividend-2",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    assert [transaction.action for transaction in transactions] == [
        ActionType.TRANSFER,
        ActionType.BUY,
        ActionType.DIVIDEND,
        ActionType.DIVIDEND_TAX,
    ]

    deposit = transactions[0]
    assert deposit.amount == Decimal("3000.00")
    assert deposit.currency == "GBP"

    buy = transactions[1]
    assert isinstance(buy, Trading212Transaction)
    assert buy.amount == Decimal("-16.60")
    assert buy.transaction_fee == Decimal("0.20")
    assert buy.currency == "GBP"
    assert buy.price_foreign == Decimal("10.50")
    assert buy.exchange_rate == Decimal("1.25")

    dividend = transactions[2]
    assert isinstance(dividend, Trading212Transaction)
    # £0.40 received for the $0.10 after tax: the $0.05 withheld is £0.20.
    assert dividend.amount == Decimal("0.60")
    assert dividend.currency == "GBP"
    assert dividend.transaction_fee == Decimal(0)


def test_read_trading212_transactions_supports_2026_export(tmp_path: Path) -> None:
    """Parse transactions using the newer 2026 column set."""

    rows = [
        HEADER_2026,
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2025-04-07 09:15:20.149",
                Trading212Column.TOTAL: "1000.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-3",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-08 10:10:05.175",
                Trading212Column.ISIN: "US0000000044",
                Trading212Column.TICKER: "QUX",
                Trading212Column.NAME: "Qux Ltd",
                Trading212Column.NO_OF_SHARES: "4",
                Trading212Column.PRICE_PER_SHARE: "12.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "41.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.STAMP_DUTY_RESERVE_TAX: "0.50",
                Trading212Column.CURRENCY_STAMP_DUTY_RESERVE_TAX: "GBP",
                Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "50.00",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FROM_AMOUNT: "USD",
                Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT: "41.00",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_TO_AMOUNT: "GBP",
                Trading212Column.CURRENCY_CONVERSION_FEE: "1.00",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FEE: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-3",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Market sell",
                Trading212Column.TIME: "2025-04-08 15:05:00",
                Trading212Column.ISIN: "US0000000044",
                Trading212Column.TICKER: "QUX",
                Trading212Column.NAME: "Qux Ltd",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "16.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "sell-1",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Card debit",
                Trading212Column.TIME: "2025-04-09 12:00:00",
                Trading212Column.TOTAL: "20.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.NOTES: "Latte",
                Trading212Column.MERCHANT_NAME: "Cafe 212",
                Trading212Column.MERCHANT_CATEGORY: "Food & Drink",
                Trading212Column.TRANSACTION_ID: "debit-1",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Currency conversion",
                Trading212Column.TIME: "2025-04-09 14:00:00",
                Trading212Column.TOTAL: "-0.10",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "10.00",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FROM_AMOUNT: "USD",
                Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT: "8.00",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_TO_AMOUNT: "GBP",
                Trading212Column.CURRENCY_CONVERSION_FEE: "0.10",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FEE: "GBP",
                Trading212Column.TRANSACTION_ID: "conversion-1",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Card refund",
                Trading212Column.TIME: "2025-04-10 09:30:00",
                Trading212Column.TOTAL: "5.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.NOTES: "Latte refund",
                Trading212Column.MERCHANT_NAME: "Cafe 212",
                Trading212Column.MERCHANT_CATEGORY: "Food & Drink",
                Trading212Column.TRANSACTION_ID: "refund-1",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Spending cashback",
                Trading212Column.TIME: "2025-04-11 08:00:00",
                Trading212Column.TOTAL: "0.50",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.NOTES: "Cashback",
                Trading212Column.TRANSACTION_ID: "cashback-1",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    assert [transaction.action for transaction in transactions] == [
        ActionType.TRANSFER,
        ActionType.BUY,
        ActionType.SELL,
        ActionType.TRANSFER,
        ActionType.ADJUSTMENT,
        ActionType.ADJUSTMENT,
        ActionType.ADJUSTMENT,
        ActionType.TRANSFER,
        ActionType.ADJUSTMENT,
    ]

    deposit = transactions[0]
    assert deposit.action == ActionType.TRANSFER
    assert deposit.amount == Decimal("1000.00")
    assert deposit.currency == "GBP"

    buy = transactions[1]
    assert isinstance(buy, Trading212Transaction)
    assert buy.action == ActionType.BUY
    assert buy.amount == Decimal("-41.00")
    assert buy.currency == "GBP"
    assert buy.conversion_fee == Decimal("1.00")
    assert buy.price_foreign == Decimal("12.50")
    assert buy.exchange_rate == Decimal("1.25")
    assert buy.stamp_duty == Decimal("0.50")

    sell = transactions[2]
    assert isinstance(sell, Trading212Transaction)
    assert sell.action == ActionType.SELL
    assert sell.amount == Decimal("16.00")
    assert sell.currency == "GBP"
    assert sell.price_foreign == Decimal("10.00")
    assert sell.exchange_rate == Decimal("1.25")

    debit = transactions[3]
    assert isinstance(debit, Trading212Transaction)
    assert debit.action == ActionType.TRANSFER
    assert debit.amount == Decimal("20.00")
    assert debit.currency == "GBP"
    assert debit.notes == "Latte"

    conversion = transactions[4]
    assert isinstance(conversion, Trading212Transaction)
    assert conversion.action == ActionType.ADJUSTMENT
    assert conversion.amount == Decimal("-0.10")
    assert conversion.currency == "GBP"
    assert conversion.conversion_fee == Decimal("0.10")
    # The fee is followed by the cash converted: 10.00 USD out, 8.00 GBP in.
    assert _cash(transactions[5:7]) == [
        (Decimal("-10.00"), "USD"),
        (Decimal("8.00"), "GBP"),
    ]

    refund = transactions[7]
    assert isinstance(refund, Trading212Transaction)
    assert refund.action == ActionType.TRANSFER
    assert refund.amount == Decimal("5.00")
    assert refund.currency == "GBP"
    assert refund.notes == "Latte refund"

    cashback = transactions[8]
    assert isinstance(cashback, Trading212Transaction)
    assert cashback.action == ActionType.ADJUSTMENT
    assert cashback.amount == Decimal("0.50")
    assert cashback.currency == "GBP"
    assert cashback.notes == "Cashback"


HEADER_2025_BARE = [
    "Action",
    "Time",
    "ISIN",
    "Ticker",
    "Name",
    "Notes",
    "ID",
    "No. of shares",
    "Price / share",
    "Currency (Price / share)",
    "Exchange rate",
    "Result",
    "Currency (Result)",
    "Total",
    "Currency (Total)",
    "Withholding tax",
    "Currency (Withholding tax)",
    "Charge amount",
    "Currency (Charge amount)",
    "Deposit fee",
    "Currency (Deposit fee)",
    "Stamp duty",
    "Currency (Stamp duty)",
    "Stamp duty reserve tax",
    "Currency (Stamp duty reserve tax)",
    "Currency conversion fee",
    "Currency (Currency conversion fee)",
    "French transaction tax",
    "Currency (French transaction tax)",
]


def test_read_trading212_transactions_supports_2025_bare_columns(
    tmp_path: Path,
) -> None:
    """Parse exports with bare tax columns and 2025 action labels."""

    rows = [
        HEADER_2025_BARE,
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2025-04-01 08:00:00",
                Trading212Column.TOTAL: "1000.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.DEPOSIT_FEE: "0.70",
                Trading212Column.CURRENCY_DEPOSIT_FEE: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-1",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-02 10:30:00",
                Trading212Column.ISIN: "GB0000000017",
                Trading212Column.TICKER: "WID",
                Trading212Column.NAME: "Widget plc",
                Trading212Column.NO_OF_SHARES: "50",
                Trading212Column.PRICE_PER_SHARE: "6.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                Trading212Column.TOTAL: "301.50",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.STAMP_DUTY: "1.50",
                Trading212Column.CURRENCY_STAMP_DUTY: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-1",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-03 11:00:00",
                Trading212Column.ISIN: "FR0000000002",
                Trading212Column.TICKER: "FRA",
                Trading212Column.NAME: "Frenchie SA",
                Trading212Column.NO_OF_SHARES: "10",
                Trading212Column.PRICE_PER_SHARE: "20.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "EUR",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "161.36",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.FRENCH_TRANSACTION_TAX: "0.51",
                Trading212Column.CURRENCY_FRENCH_TRANSACTION_TAX: "GBP",
                Trading212Column.CURRENCY_CONVERSION_FEE: "0.85",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FEE: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-2",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Card credit",
                Trading212Column.TIME: "2025-04-04 09:00:00",
                Trading212Column.TOTAL: "25.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "card-credit-1",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Dividend (Interest)",
                Trading212Column.TIME: "2025-04-05 12:00:00",
                Trading212Column.ISIN: "IE0000000038",
                Trading212Column.TICKER: "BOND",
                Trading212Column.NAME: "Bond Fund",
                Trading212Column.TOTAL: "0.08",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "interest-1",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Dividend (Property income distribution)",
                Trading212Column.TIME: "2025-04-06 12:00:00",
                Trading212Column.ISIN: "GB0000000041",
                Trading212Column.TICKER: "REIT",
                Trading212Column.NAME: "Property Trust",
                Trading212Column.TOTAL: "3.20",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "pid-1",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Dividend adjustment",
                Trading212Column.TIME: "2025-04-07 12:00:00",
                Trading212Column.ISIN: "GB0000000041",
                Trading212Column.TICKER: "REIT",
                Trading212Column.NAME: "Property Trust",
                Trading212Column.TOTAL: "-0.02",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "div-adj-1",
            },
        ),
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Spin off",
                Trading212Column.TIME: "2025-04-08 06:00:00",
                Trading212Column.ISIN: "US0000000051",
                Trading212Column.TICKER: "NEWCO",
                Trading212Column.NAME: "NewCo Inc",
                Trading212Column.NO_OF_SHARES: "5",
                Trading212Column.TOTAL: "0.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "spin-off-1",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    assert [transaction.action for transaction in transactions] == [
        ActionType.TRANSFER,
        ActionType.BUY,
        ActionType.BUY,
        ActionType.TRANSFER,
        ActionType.INTEREST,
        ActionType.DIVIDEND,
        ActionType.DIVIDEND,
        ActionType.SPIN_OFF,
    ]

    deposit = transactions[0]
    assert deposit.action == ActionType.TRANSFER
    assert deposit.amount == Decimal("1000.00")

    buy = transactions[1]
    assert isinstance(buy, Trading212Transaction)
    assert buy.amount == Decimal("-301.50")
    assert buy.stamp_duty == Decimal("1.50")
    assert buy.fees == Decimal("1.50")
    assert buy.price == Decimal("6.00")

    buy_french = transactions[2]
    assert isinstance(buy_french, Trading212Transaction)
    assert buy_french.amount == Decimal("-161.36")
    assert buy_french.stamp_duty == Decimal("0.51")
    assert buy_french.conversion_fee == Decimal("0.85")
    assert buy_french.fees == Decimal("1.36")
    assert buy_french.price == Decimal("16.00")

    card_credit = transactions[3]
    assert card_credit.action == ActionType.TRANSFER
    assert card_credit.amount == Decimal("25.00")

    interest = transactions[4]
    assert interest.action == ActionType.INTEREST
    assert interest.amount == Decimal("0.08")
    assert interest.symbol == "BOND"

    pid = transactions[5]
    assert pid.action == ActionType.DIVIDEND
    assert pid.amount == Decimal("3.20")
    assert pid.symbol == "REIT"

    dividend_adjustment = transactions[6]
    assert dividend_adjustment.action == ActionType.DIVIDEND
    assert dividend_adjustment.amount == Decimal("-0.02")

    spin_off = transactions[7]
    assert spin_off.action == ActionType.SPIN_OFF
    assert spin_off.symbol == "NEWCO"
    assert spin_off.quantity == Decimal(5)


def test_an_older_export_names_stamp_duty_reserve_tax_in_pounds(
    tmp_path: Path,
) -> None:
    """Some older exports head the stamp duty column `Stamp duty reserve tax (GBP)`.

    It is the same tax as in the columns named before and after it, and part
    of what the purchase cost.
    """
    header = [*HEADER_2020, "Stamp duty reserve tax (GBP)"]
    rows = [
        header,
        _make_row(
            header,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2021-09-02 08:00:00",
                Trading212Column.ISIN: "GB0000000017",
                Trading212Column.TICKER: "WID",
                Trading212Column.NAME: "Widget plc",
                Trading212Column.NO_OF_SHARES: "50",
                Trading212Column.PRICE_PER_SHARE: "6.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                Trading212Column.EXCHANGE_RATE: "1.00000",
                Trading212Column.TOTAL_GBP: "301.50",
                "Stamp duty reserve tax (GBP)": "1.50",
                Trading212Column.TRANSACTION_ID: "buy-1",
            },
        ),
    ]

    transactions = Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))

    buy = transactions[0]
    assert isinstance(buy, Trading212Transaction)
    assert buy.amount == Decimal("-301.50")
    assert buy.stamp_duty == Decimal("1.50")
    assert buy.fees == Decimal("1.50")
    assert buy.price == Decimal("6.00")


def test_read_trading212_transactions_non_gbp_french_tax(tmp_path: Path) -> None:
    """Store non-GBP French transaction tax in foreign_fees."""

    rows = [
        HEADER_2025_BARE,
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-03 11:00:00",
                Trading212Column.ISIN: "FR0000000002",
                Trading212Column.TICKER: "FRA",
                Trading212Column.NAME: "Frenchie SA",
                Trading212Column.NO_OF_SHARES: "10",
                Trading212Column.PRICE_PER_SHARE: "20.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "EUR",
                Trading212Column.TOTAL: "170.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.FRENCH_TRANSACTION_TAX: "0.60",
                Trading212Column.CURRENCY_FRENCH_TRANSACTION_TAX: "EUR",
                Trading212Column.TRANSACTION_ID: "buy-fr-tax",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    buy = transactions[0]
    assert isinstance(buy, Trading212Transaction)
    assert buy.foreign_fees == {"EUR": Decimal("0.60")}
    assert buy.stamp_duty == Decimal(0)
    assert buy.fees == Decimal(0)
    assert buy.amount == Decimal("-170.00")


def test_read_trading212_transactions_non_gbp_stamp_duty(tmp_path: Path) -> None:
    """Store non-GBP stamp duty in foreign_fees."""

    rows = [
        HEADER_2025_BARE,
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-02 10:30:00",
                Trading212Column.ISIN: "GB0000000017",
                Trading212Column.TICKER: "WID",
                Trading212Column.NAME: "Widget plc",
                Trading212Column.NO_OF_SHARES: "50",
                Trading212Column.PRICE_PER_SHARE: "6.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                Trading212Column.TOTAL: "301.50",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.STAMP_DUTY: "1.50",
                Trading212Column.CURRENCY_STAMP_DUTY: "EUR",
                Trading212Column.TRANSACTION_ID: "buy-1",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    buy = transactions[0]
    assert isinstance(buy, Trading212Transaction)
    assert buy.foreign_fees == {"EUR": Decimal("1.50")}
    assert buy.stamp_duty == Decimal(0)
    assert buy.fees == Decimal(0)


def test_read_trading212_transactions_mixed_fee_currencies(tmp_path: Path) -> None:
    """Split fees between the account currency and foreign_fees."""

    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2024-01-01 16:10:05",
                Trading212Column.ISIN: "US0000000036",
                Trading212Column.TICKER: "BAZ",
                Trading212Column.NAME: "Baz Corp",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "17.11",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_FEE: "0.20",
                Trading212Column.CURRENCY_TRANSACTION_FEE: "USD",
                Trading212Column.CURRENCY_CONVERSION_FEE: "0.15",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FEE: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-mixed",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    buy = transactions[0]
    assert isinstance(buy, Trading212Transaction)
    assert buy.foreign_fees == {"USD": Decimal("0.20")}
    assert buy.transaction_fee == Decimal(0)
    assert buy.conversion_fee == Decimal("0.15")
    assert buy.fees == Decimal("0.15")


def test_read_trading212_transactions_missing_fee_currency(tmp_path: Path) -> None:
    """Raise ParsingError when a broker fee has no currency."""

    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2024-01-01 16:10:05",
                Trading212Column.ISIN: "US0000000036",
                Trading212Column.TICKER: "BAZ",
                Trading212Column.NAME: "Baz Corp",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "16.96",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_FEE: "0.20",
                Trading212Column.TRANSACTION_ID: "buy-no-fee-currency",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    with pytest.raises(ParsingError) as exc:
        Trading212Parser().load_from_dir(folder)

    message = str(exc.value)
    assert "row 2" in message
    assert "Missing currency for Transaction fee" in message


def test_read_trading212_transactions_blank_tax_currency(tmp_path: Path) -> None:
    """Fold a tax with a blank currency into the transaction currency."""

    rows = [
        HEADER_2025_BARE,
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-02 10:30:00",
                Trading212Column.ISIN: "IE0000000095",
                Trading212Column.TICKER: "EURX",
                Trading212Column.NAME: "Euro plc",
                Trading212Column.NO_OF_SHARES: "50",
                Trading212Column.PRICE_PER_SHARE: "6.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "EUR",
                Trading212Column.TOTAL: "301.50",
                Trading212Column.CURRENCY_TOTAL: "EUR",
                Trading212Column.STAMP_DUTY: "1.50",
                Trading212Column.TRANSACTION_ID: "buy-blank-tax-currency",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    buy = transactions[0]
    assert isinstance(buy, Trading212Transaction)
    assert buy.stamp_duty == Decimal("1.50")
    assert buy.fees == Decimal("1.50")
    assert buy.foreign_fees == {}
    assert buy.price == Decimal("6.00")


def _make_usd_fee_buy_row(total: str) -> list[str]:
    """Build a GBP-account buy of a USD stock with a USD transaction fee."""
    return _make_row(
        HEADER_2024,
        {
            Trading212Column.ACTION: "Market buy",
            Trading212Column.TIME: "2024-01-01 16:10:05",
            Trading212Column.ISIN: "US0000000036",
            Trading212Column.TICKER: "BAZ",
            Trading212Column.NAME: "Baz Corp",
            Trading212Column.NO_OF_SHARES: "2",
            Trading212Column.PRICE_PER_SHARE: "10.50",
            Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
            Trading212Column.EXCHANGE_RATE: "1.25",
            Trading212Column.TOTAL: total,
            Trading212Column.CURRENCY_TOTAL: "GBP",
            Trading212Column.TRANSACTION_FEE: "0.20",
            Trading212Column.CURRENCY_TRANSACTION_FEE: "USD",
            Trading212Column.TRANSACTION_ID: "buy-usd-fee",
        },
    )


def test_read_trading212_transactions_foreign_fee_price_discrepancy(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Warn when the total is not what the row's other figures give.

    Two shares at $10.50 and a $0.20 fee, at 1.25 dollars to the pound, come
    to 16.96 GBP. The warning names the transaction and gives both totals.
    """

    folder = _prepare_file(tmp_path, [HEADER_2024, _make_usd_fee_buy_row("17.50")])

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        Trading212Parser().load_from_dir(folder)

    assert (
        "The total of the BAZ Market buy on 2024-01-01 is 17.50 GBP, but its "
        "shares, price, exchange rate and fees come to 16.96 GBP. Check the "
        "transaction in Trading 212 before relying on the report." in caplog.text
    )


def _make_trade_row(
    shares: str,
    price: str,
    currency: str,
    exchange_rate: str,
    total: str,
    overrides: Mapping[str | Trading212Column, str] | None = None,
) -> list[str]:
    """Build a pound-account buy from the figures the check reads."""
    row: dict[str | Trading212Column, str] = {
        Trading212Column.ACTION: "Market buy",
        Trading212Column.TIME: "2024-01-01 16:10:05",
        Trading212Column.ISIN: "GB0000000017",
        Trading212Column.TICKER: "WID",
        Trading212Column.NAME: "Widget plc",
        Trading212Column.NO_OF_SHARES: shares,
        Trading212Column.PRICE_PER_SHARE: price,
        Trading212Column.CURRENCY_PRICE_PER_SHARE: currency,
        Trading212Column.EXCHANGE_RATE: exchange_rate,
        Trading212Column.TOTAL: total,
        Trading212Column.CURRENCY_TOTAL: "GBP",
        Trading212Column.TRANSACTION_ID: "trade-1",
    }
    row.update(overrides or {})
    return _make_row(HEADER_2026, row)


@pytest.mark.parametrize(
    ("figures", "overrides"),
    [
        pytest.param(
            ("3.0000000000", "512.3000000000", "GBX", "100.00000000", "15.37"),
            {},
            id="the total rounded to a penny",
        ),
        pytest.param(
            ("7", "31.27", "GBP", "1.00000", "218.92"),
            {},
            id="the price printed to two places",
        ),
        pytest.param(
            ("1000.0000000000", "150.0000000000", "USD", "1.25123", "119881.44"),
            {},
            id="the exchange rate out by most of its last digit",
        ),
        pytest.param(
            ("383.0000000000", "10.3900000000", "USD", "1.25123456", "3180.20"),
            {
                Trading212Column.ACTION: "Market sell",
                Trading212Column.FINRA_FEE: "0.07",
                Trading212Column.CURRENCY_FINRA_FEE: "USD",
                Trading212Column.TRANSACTION_FEE: "0.11",
                Trading212Column.CURRENCY_TRANSACTION_FEE: "USD",
            },
            id="two fees in the price's currency",
        ),
    ],
)
def test_a_gap_the_printed_figures_allow_does_not_warn(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    figures: tuple[str, str, str, str, str],
    overrides: Mapping[str | Trading212Column, str],
) -> None:
    """Rounding in the total, the price, the exchange rate or a fee is no discrepancy.

    Three shares at 512.3p are 15.369 GBP, exported as 15.37: a thirtieth of
    a penny a share, which a fixed allowance per share took for a wrong
    price. Seven shares at a price printed as 31.27 may have cost 31.274
    each. A thousand shares at $150 are 119,882.04 GBP at 1.25123, but a
    rate that is cut off puts the total up to 96p below. Two dollar fees may
    each have been rounded to a penny before they reached the total, and the
    check converts them unrounded.
    """
    folder = _prepare_file(
        tmp_path, [HEADER_2026, _make_trade_row(*figures, overrides)]
    )

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        Trading212Parser().load_from_dir(folder)

    assert not caplog.text


@pytest.mark.parametrize(
    ("figures", "overrides", "action", "stated", "implied"),
    [
        pytest.param(
            ("100.0000000000", "5.0000000000", "GBP", "1.00000000", "499.98"),
            {},
            "Market buy",
            "499.98",
            "500.00",
            id="two pence short on a hundred shares",
        ),
        pytest.param(
            ("20000.0000000000", "6.0000000000", "GBP", "1.00000", "120000.50"),
            {},
            "Market buy",
            "120000.50",
            "120000.00",
            id="a rate of one is exact, however few places it is printed to",
        ),
        pytest.param(
            ("100", "5", "GBP", "1", "590"),
            {},
            "Market buy",
            "590",
            "500.00",
            id="figures that lost their trailing zeros",
        ),
        pytest.param(
            ("1000.0000000000", "150.0000000000", "USD", "1.25123456", "119881.10"),
            {},
            "Market buy",
            "119881.10",
            "119881.60",
            id="an eight-place exchange rate is read to eight places",
        ),
        pytest.param(
            ("10", "150.00", "USD", "1.25", "1205.00"),
            {},
            "Market buy",
            "1205.00",
            "1200.00",
            id="an exchange rate that lost its trailing zeros",
        ),
        pytest.param(
            ("1000", "512.30", "GBX", "100.00000", "5123.14"),
            {},
            "Market buy",
            "5123.14",
            "5123.00",
            id="a price in pence is allowed pence, not pounds",
        ),
        pytest.param(
            ("10.0000000000", "15.0000000000", "USD", "1.25000000", "119.80"),
            {
                Trading212Column.ACTION: "Market sell",
                Trading212Column.CURRENCY_CONVERSION_FEE: "0.18",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FEE: "GBP",
            },
            "Market sell",
            "119.80",
            "119.82",
            id="a sale two pence short after a fee in pounds",
        ),
    ],
)
def test_a_total_out_by_more_than_the_figures_allow_warns(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    figures: tuple[str, str, str, str, str],
    overrides: Mapping[str | Trading212Column, str],
    action: str,
    stated: str,
    implied: str,
) -> None:
    """A gap that rounding cannot explain warns, however small it is a share.

    Two pence on 100 shares is a fiftieth of a penny a share, far under the
    old fixed allowance, and still wrong when the price is printed to ten
    places. A fee in pounds earns no more allowance than that. The warning
    gives the total in the row and the total its other figures come to,
    after fees.
    """
    folder = _prepare_file(
        tmp_path, [HEADER_2026, _make_trade_row(*figures, overrides)]
    )

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        Trading212Parser().load_from_dir(folder)

    assert (
        f"The total of the WID {action} on 2024-01-01 is {stated} GBP, but its "
        f"shares, price, exchange rate and fees come to {implied} GBP." in caplog.text
    )


def test_read_trading212_transactions_unconvertible_fee_skips_price_check(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Skip the price check when a fee cannot be converted from the export."""

    rows = [
        HEADER_2025_BARE,
        _make_row(
            HEADER_2025_BARE,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2025-04-03 11:00:00",
                Trading212Column.ISIN: "US0000000036",
                Trading212Column.TICKER: "BAZ",
                Trading212Column.NAME: "Baz Corp",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "17.50",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.FRENCH_TRANSACTION_TAX: "0.60",
                Trading212Column.CURRENCY_FRENCH_TRANSACTION_TAX: "EUR",
                Trading212Column.TRANSACTION_ID: "buy-eur-tax",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        Trading212Parser().load_from_dir(folder)

    assert not caplog.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2024-01-01 16:10:05", datetime(2024, 1, 1, 16, 10, 5, tzinfo=UTC)),
        (
            "2024-01-01 16:10:05.175",
            datetime(2024, 1, 1, 16, 10, 5, 175000, tzinfo=UTC),
        ),
        ("2024-01-01T16:10:05Z", datetime(2024, 1, 1, 16, 10, 5, tzinfo=UTC)),
        (
            "2024-01-01 16:10:05.175+00:00",
            datetime(2024, 1, 1, 16, 10, 5, 175000, tzinfo=UTC),
        ),
        ("2024-01-01 17:10:05+01:00", datetime(2024, 1, 1, 16, 10, 5, tzinfo=UTC)),
    ],
)
def test_datetime_from_str(value: str, expected: datetime) -> None:
    """Parse every timestamp shape the exports use, normalised to UTC."""

    assert datetime_from_str(value, "Time") == expected


@pytest.mark.parametrize(
    ("time_str", "expected"),
    [
        # The tax year boundary always falls inside BST, so the last hour
        # of 5 April in UTC already belongs to the next tax year.
        ("2025-04-05 22:59:59+00:00", date(2025, 4, 5)),
        ("2025-04-05 23:00:00+00:00", date(2025, 4, 6)),
        ("2025-04-05 23:30:00", date(2025, 4, 6)),
        # Outside summer time UK dates and UTC dates agree.
        ("2026-01-15 23:30:00+00:00", date(2026, 1, 15)),
        ("2026-11-01 23:30:00+00:00", date(2026, 11, 1)),
    ],
)
def test_read_trading212_transactions_uses_uk_dates(
    tmp_path: Path, time_str: str, expected: date
) -> None:
    """Take the tax date from the UK calendar, not the UTC one."""

    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: time_str,
                Trading212Column.TOTAL: "100.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-boundary",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    assert transactions[0].date == expected


def test_read_trading212_transactions_supports_time_utc_column(
    tmp_path: Path,
) -> None:
    """Parse an export whose Time column spells out the zone."""

    rows = [
        HEADER_2026_UTC,
        _make_row(
            HEADER_2026_UTC,
            {
                Trading212Column.TIME_UTC: "2026-05-02 14:30:05.123",
                Trading212Column.ACTION: "Market buy",
                Trading212Column.ISIN: "US0000000200",
                Trading212Column.TICKER: "ACME",
                Trading212Column.NAME: "Acme Corp",
                Trading212Column.NO_OF_SHARES: "10",
                Trading212Column.PRICE_PER_SHARE: "150.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "1200.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-utc",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    transactions = Trading212Parser().load_from_dir(folder)

    assert len(transactions) == 1
    transaction = transactions[0]
    assert isinstance(transaction, Trading212Transaction)
    assert transaction.datetime == datetime(2026, 5, 2, 14, 30, 5, 123000, tzinfo=UTC)
    assert transaction.amount == Decimal("-1200.00")


def test_read_trading212_transactions_mixes_time_column_spellings(
    tmp_path: Path,
) -> None:
    """Read old and new exports from the same directory."""

    folder = tmp_path / "inputs"
    folder.mkdir()
    _write_csv(
        folder / "old.csv",
        [
            HEADER_2026,
            _make_row(
                HEADER_2026,
                {
                    Trading212Column.ACTION: "Deposit",
                    Trading212Column.TIME: "2026-05-01 00:10:00.000",
                    Trading212Column.TOTAL: "100.00",
                    Trading212Column.CURRENCY_TOTAL: "GBP",
                    Trading212Column.TRANSACTION_ID: "deposit-old",
                },
            ),
        ],
    )
    _write_csv(
        folder / "new.csv",
        [
            HEADER_2026_UTC,
            _make_row(
                HEADER_2026_UTC,
                {
                    Trading212Column.ACTION: "Deposit",
                    Trading212Column.TIME_UTC: "2026-05-02 00:10:00.000",
                    Trading212Column.TOTAL: "200.00",
                    Trading212Column.CURRENCY_TOTAL: "GBP",
                    Trading212Column.TRANSACTION_ID: "deposit-new",
                },
            ),
        ],
    )

    transactions = Trading212Parser().load_from_dir(folder)

    assert [transaction.amount for transaction in transactions] == [
        Decimal("100.00"),
        Decimal("200.00"),
    ]


def test_load_from_dir_deduplicates_overlapping_exports(tmp_path: Path) -> None:
    """Collapse a transaction that two overlapping exports both report.

    Exports are requested by date range, so consecutive downloads routinely
    cover the same days. Rows are merged on the content the export recorded
    and the number of copies each file carries, so any field that varies with
    the source file rather than with the transaction would keep both copies
    and double the holding.
    """

    folder = tmp_path / "inputs"
    folder.mkdir()

    def buy(transaction_id: str, day: str, shares: str, total: str) -> list[str]:
        return _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: f"{day} 09:30:00",
                Trading212Column.ISIN: "US0000000002",
                Trading212Column.TICKER: "FOO",
                Trading212Column.NAME: "Foo Inc",
                Trading212Column.NO_OF_SHARES: shares,
                Trading212Column.PRICE_PER_SHARE: "100.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                Trading212Column.TOTAL: total,
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: transaction_id,
            },
        )

    overlapping = buy("buy-overlapping", "2026-02-10", "2", "200.00")
    _write_csv(
        folder / "2026-01.csv",
        [HEADER_2026, buy("buy-january", "2026-01-05", "1", "100.00"), overlapping],
    )
    _write_csv(
        folder / "2026-02.csv",
        [HEADER_2026, overlapping, buy("buy-february", "2026-02-20", "3", "300.00")],
    )

    transactions = Trading212Parser().load_from_dir(folder)

    assert [transaction.date for transaction in transactions] == [
        date(2026, 1, 5),
        date(2026, 2, 10),
        date(2026, 2, 20),
    ]
    assert sum(
        transaction.quantity or Decimal(0) for transaction in transactions
    ) == Decimal(6)


def test_load_from_dir_records_where_each_row_came_from(tmp_path: Path) -> None:
    """Every row keeps its file, line, read order and exported instant.

    The line is what an error points at; the read order is what says which
    of two rows on one day came first, and the export's own instant settles
    it here without needing either.
    """
    folder = tmp_path / "inputs"
    folder.mkdir()

    def buy(transaction_id: str, day: str) -> list[str]:
        return _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: f"{day} 09:30:00",
                Trading212Column.ISIN: "US0000000002",
                Trading212Column.TICKER: "FOO",
                Trading212Column.NAME: "Foo Inc",
                Trading212Column.NO_OF_SHARES: "1",
                Trading212Column.PRICE_PER_SHARE: "100.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                Trading212Column.TOTAL: "100.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: transaction_id,
            },
        )

    _write_csv(
        folder / "2026-01.csv",
        [HEADER_2026, buy("buy-a", "2026-01-05"), buy("buy-b", "2026-01-06")],
    )
    _write_csv(folder / "2026-02.csv", [HEADER_2026, buy("buy-c", "2026-02-10")])

    transactions = Trading212Parser().load_from_dir(folder)

    sources = [transaction.source for transaction in transactions]
    assert [source.file.name for source in sources if source and source.file] == [
        "2026-01.csv",
        "2026-01.csv",
        "2026-02.csv",
    ]
    assert [source.row for source in sources if source] == [2, 3, 2]
    assert [source.index for source in sources if source] == [0, 1, 0]
    assert [source.parser for source in sources if source] == ["Trading 212"] * 3
    assert [source.timestamp for source in sources if source] == [
        datetime(2026, 1, 5, 9, 30, tzinfo=UTC),
        datetime(2026, 1, 6, 9, 30, tzinfo=UTC),
        datetime(2026, 2, 10, 9, 30, tzinfo=UTC),
    ]


def test_one_directory_is_one_account_boundary(tmp_path: Path) -> None:
    """Files in one directory share a boundary; two loads never do.

    Passing a directory is the user's declaration that its exports are one
    account. Two separately configured inputs are two accounts, whatever the
    export says, because nothing in the CSV identifies the account.
    """
    rows = [
        HEADER_2026,
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2026-01-05 09:30:00",
                Trading212Column.ISIN: "US0000000002",
                Trading212Column.TICKER: "FOO",
                Trading212Column.NAME: "Foo Inc",
                Trading212Column.NO_OF_SHARES: "1",
                Trading212Column.PRICE_PER_SHARE: "100.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                Trading212Column.TOTAL: "100.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "buy-a",
            },
        ),
    ]
    first = tmp_path / "first"
    first.mkdir()
    _write_csv(first / "a.csv", rows)
    _write_csv(first / "b.csv", rows)
    second = tmp_path / "second"
    second.mkdir()
    _write_csv(second / "a.csv", rows)

    together = Trading212Parser().load_from_dir(first)
    apart = Trading212Parser().load_from_dir(second)

    accounts = {
        transaction.source.account
        for transaction in together
        if transaction.source is not None
    }
    assert len(accounts) == 1
    assert apart[0].source is not None
    assert apart[0].source.account not in accounts


def test_read_trading212_transactions_missing_time(tmp_path: Path) -> None:
    """Raise ParsingError for a row whose time is blank.

    The header has the column, so this is the row's own check, not the
    header's.
    """

    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TOTAL: "100.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-no-time",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    with pytest.raises(ParsingError) as exc:
        Trading212Parser().load_from_dir(folder)

    message = str(exc.value)
    assert "row 2" in message
    assert "Missing Time or Time (UTC)" in message


@pytest.mark.parametrize(
    ("header", "column"),
    [
        pytest.param(HEADER_2024, Trading212Column.TIME, id="Time"),
        pytest.param(HEADER_2026_UTC, Trading212Column.TIME_UTC, id="Time (UTC)"),
    ],
)
def test_read_trading212_transactions_invalid_time(
    tmp_path: Path, header: list[str], column: Trading212Column
) -> None:
    """A time in another form names the column the export used for it."""

    rows = [
        header,
        _make_row(
            header,
            {
                Trading212Column.ACTION: "Deposit",
                column: "01/01/2024 10:00",
                Trading212Column.TOTAL: "100.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-bad-time",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    with pytest.raises(ParsingError) as exc:
        Trading212Parser().load_from_dir(folder)

    assert str(exc.value) == (
        f"While parsing {folder / 'trading212.csv'}, row 2: Invalid date and time "
        f"in column '{column.value}': '01/01/2024 10:00', expected the form "
        "Trading 212 exports, e.g. '2024-01-01 16:10:05'"
    )


def _make_dividend_row(
    total: str, overrides: Mapping[str | Trading212Column, str] | None = None
) -> list[str]:
    """Build a GBP-account dividend of a USD stock with USD withholding tax.

    A dividend of $1.00 a share on 10 shares, with 15% withheld: Trading 212
    states the price per share after that tax, $0.85. As in an export made
    since late 2025, the row gives an exchange rate, in pounds per dollar.
    """
    row: dict[str | Trading212Column, str] = {
        Trading212Column.ACTION: "Dividend (Ordinary)",
        Trading212Column.TIME: "2024-06-01 12:00:00",
        Trading212Column.ISIN: "US0000000036",
        Trading212Column.TICKER: "BAZ",
        Trading212Column.NAME: "Baz Corp",
        Trading212Column.NO_OF_SHARES: "10",
        Trading212Column.PRICE_PER_SHARE: "0.85",
        Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
        Trading212Column.EXCHANGE_RATE: "0.80",
        Trading212Column.TOTAL: total,
        Trading212Column.CURRENCY_TOTAL: "GBP",
        Trading212Column.WITHHOLDING_TAX: "1.50",
        Trading212Column.CURRENCY_WITHHOLDING_TAX: "USD",
        Trading212Column.TRANSACTION_ID: "dividend-withholding",
    }
    row.update(overrides or {})
    return _make_row(HEADER_2024, row)


@pytest.mark.parametrize(
    ("price_currency", "tax_currency"),
    [("GBP", "GBP"), ("GBP", ""), ("GBX", "GBX")],
)
def test_tax_in_pounds_or_pence_is_left_in_the_amount_received(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    price_currency: str,
    tax_currency: str,
) -> None:
    """Tax in pounds or pence may be UK tax, so it gets no tax row and no warning.

    Some exports leave the tax currency blank, which means the currency of
    the transaction. A share priced in pence has its tax in pence.
    """

    row = _make_dividend_row(
        "8.50",
        {
            Trading212Column.CURRENCY_PRICE_PER_SHARE: price_currency,
            Trading212Column.EXCHANGE_RATE: "",
            Trading212Column.CURRENCY_WITHHOLDING_TAX: tax_currency,
        },
    )
    folder = _prepare_file(tmp_path, [HEADER_2024, row])

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser().load_from_dir(folder)

    assert not caplog.text
    assert [(t.action, t.amount) for t in transactions] == [
        (ActionType.DIVIDEND, Decimal("8.50"))
    ]


def _dividend_and_tax(
    transactions: Sequence[BrokerTransaction],
) -> list[tuple[ActionType, str | None, Decimal | None, str]]:
    """Return what the calculation reads from dividend rows."""
    return [(t.action, t.symbol, t.amount, t.currency) for t in transactions]


@pytest.mark.parametrize("exchange_rate", ["0.80", "Not available"])
def test_a_dividend_is_recorded_before_foreign_tax(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, exchange_rate: str
) -> None:
    """The dividend before tax and the tax withheld become two rows in GBP.

    Trading 212 states the amount received and the price per share after
    foreign tax, so the tax is the same share of the one as of the other:
    $1.50 of the $8.50 received is £1.20 of the £6.80. The two rows still add
    up to the cash received.

    An export made before late 2025 gives no exchange rate on a dividend, and
    a later one gives it in pounds per dollar. Neither is needed, and neither
    trips the price check, which reads a rate the other way round.
    """
    row = _make_dividend_row("6.80", {Trading212Column.EXCHANGE_RATE: exchange_rate})
    folder = _prepare_file(tmp_path, [HEADER_2024, row])

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser().load_from_dir(folder)

    assert not caplog.text
    assert _dividend_and_tax(transactions) == [
        (ActionType.DIVIDEND, "BAZ", Decimal("8.00"), "GBP"),
        (ActionType.DIVIDEND_TAX, "BAZ", Decimal("-1.20"), "GBP"),
    ]
    assert transactions[0].price == Decimal("0.80")
    # Withholding tax is not a dealing cost.
    assert transactions[0].fees == Decimal(0)
    assert transactions[1].isin == transactions[0].isin
    assert transactions[1].date == transactions[0].date
    assert transactions[1].source == transactions[0].source


def test_a_dividend_row_from_a_current_export(tmp_path: Path) -> None:
    """A real row: the exchange rate it gives is not needed, and not used.

    From the export in #709. LifeVantage paid $0.04 a share; the price is that
    less 15%. Exports made since late 2025 give a rate on dividend rows, in
    pounds per dollar, the other way round from a buy row. The row's own
    figures give the same result with or without it: $0.04 is the same share
    of £0.19 as of 7.138051 shares at $0.034.
    """
    row = _make_dividend_row(
        "0.19",
        {
            Trading212Column.ACTION: "Dividend (Dividend manufactured payment)",
            Trading212Column.TICKER: "LFVN",
            Trading212Column.NO_OF_SHARES: "7.1380510000",
            Trading212Column.PRICE_PER_SHARE: "0.034000",
            Trading212Column.EXCHANGE_RATE: "0.78287970",
            Trading212Column.WITHHOLDING_TAX: "0.04",
        },
    )

    transactions = Trading212Parser().load_from_dir(
        _prepare_file(tmp_path, [HEADER_2024, row])
    )

    assert _dividend_and_tax(transactions) == [
        (ActionType.DIVIDEND, "LFVN", Decimal("0.2213151884"), "GBP"),
        (ActionType.DIVIDEND_TAX, "LFVN", Decimal("-0.0313151884"), "GBP"),
    ]


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(
            {
                Trading212Column.ACTION: (
                    "Dividend (Dividends paid by foreign corporations)"
                )
            },
            [
                (ActionType.DIVIDEND, "BAZ", Decimal("8.00"), "GBP"),
                (ActionType.DIVIDEND_TAX, "BAZ", Decimal("-1.20"), "GBP"),
            ],
            id="tax withheld",
        ),
        pytest.param(
            {
                Trading212Column.ACTION: "Dividend (Tax exempted)",
                Trading212Column.WITHHOLDING_TAX: "0.00",
            },
            [(ActionType.DIVIDEND, "BAZ", Decimal("6.80"), "GBP")],
            id="no tax withheld",
        ),
    ],
)
def test_a_dividend_under_another_label_is_a_dividend(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    overrides: Mapping[str | Trading212Column, str],
    expected: list[tuple[ActionType, str, Decimal, str]],
) -> None:
    """Trading 212 names a cash dividend in more ways than `Ordinary`.

    Both labels are on rows of real exports. A `Tax exempted` row records no
    tax withheld, so the amount received is the dividend and no warning is
    due.
    """
    folder = _prepare_file(
        tmp_path, [HEADER_2024, _make_dividend_row("6.80", overrides)]
    )

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser().load_from_dir(folder)

    assert not caplog.text
    assert _dividend_and_tax(transactions) == expected


def test_a_reversed_dividend_keeps_the_amount_received(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An adjustment that takes a taxed dividend back is not converted.

    Treaty relief is worked out per payment, so converting the reversal would
    cancel the dividend but leave the original's relief in the report. Left as
    received, the extra income and the extra relief offset in the taxable
    dividends, and the warning says what was left out.
    """
    reversal: dict[str | Trading212Column, str] = {
        Trading212Column.ACTION: "Dividend adjustment",
        Trading212Column.TIME: "2024-07-01 12:00:00",
        Trading212Column.WITHHOLDING_TAX: "-1.50",
        Trading212Column.TRANSACTION_ID: "dividend-reversal",
    }
    rows = [
        HEADER_2024,
        _make_dividend_row("6.80"),
        _make_dividend_row("-6.80", reversal),
    ]

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))

    assert _dividend_and_tax(transactions) == [
        (ActionType.DIVIDEND, "BAZ", Decimal("8.00"), "GBP"),
        (ActionType.DIVIDEND_TAX, "BAZ", Decimal("-1.20"), "GBP"),
        (ActionType.DIVIDEND, "BAZ", Decimal("-6.80"), "GBP"),
    ]
    assert (
        "The BAZ dividend taken back on 2024-07-01 is recorded at the 6.80 GBP taken "
        "back, and its 1.50 USD of tax is not converted: the original dividend's tax "
        "at source and any treaty relief on it stay in the report" in caplog.text
    )


def test_tax_on_fund_interest_is_left_in_the_amount_received(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Interest distributions are not dividends, and their tax is not converted.

    They are dividend rows all the same, so the price check, which reads the
    exchange rate the other way round, does not run on them either.
    """
    row = _make_dividend_row("6.80", {Trading212Column.ACTION: "Dividend (Interest)"})

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser().load_from_dir(
            _prepare_file(tmp_path, [HEADER_2024, row])
        )

    assert not caplog.text
    assert _dividend_and_tax(transactions) == [
        (ActionType.INTEREST, "BAZ", Decimal("6.80"), "GBP")
    ]


@pytest.mark.parametrize(
    ("account", "tax", "expected"),
    [
        pytest.param(
            {Trading212Column.CURRENCY_TOTAL: "USD"},
            {Trading212Column.CURRENCY_WITHHOLDING_TAX: "USD"},
            [
                (ActionType.DIVIDEND, "BAZ", Decimal("8.00"), "USD"),
                (ActionType.DIVIDEND_TAX, "BAZ", Decimal("-1.50"), "USD"),
            ],
            id="US tax in a dollar account is used as it is",
        ),
        pytest.param(
            {
                Trading212Column.CURRENCY_TOTAL: "EUR",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
            },
            {Trading212Column.CURRENCY_WITHHOLDING_TAX: "GBP"},
            [(ActionType.DIVIDEND, "BAZ", Decimal("6.50"), "EUR")],
            id="tax in pounds stays in a euro account",
        ),
    ],
)
def test_an_account_in_another_currency(
    tmp_path: Path,
    account: Mapping[str | Trading212Column, str],
    tax: Mapping[str | Trading212Column, str],
    expected: list[tuple[ActionType, str, Decimal, str]],
) -> None:
    """Pounds and pence are left as received whatever the account's currency.

    Trading 212 credits dividends in the account's chosen currency. Tax already
    in that currency needs no conversion, and tax in pounds may be UK tax,
    which is not foreign tax.
    """
    row = _make_dividend_row("6.50", {**account, **tax})

    transactions = Trading212Parser().load_from_dir(
        _prepare_file(tmp_path, [HEADER_2024, row])
    )

    assert _dividend_and_tax(transactions) == expected


def test_exports_that_print_the_price_differently_give_one_dividend(
    tmp_path: Path,
) -> None:
    """The dividend is grossed up after overlapping exports are merged.

    The merge ignores the price per share, which two exports may round
    differently, so the amount it compares must not depend on it either.
    """
    folder = tmp_path / "inputs"
    folder.mkdir()
    for name, price in (("2024-05.csv", "0.85"), ("2024-06.csv", "0.86")):
        row = _make_dividend_row("6.80", {Trading212Column.PRICE_PER_SHARE: price})
        _write_csv(folder / name, [HEADER_2024, row])

    transactions = Trading212Parser().load_from_dir(folder)

    assert [t.action for t in transactions] == [
        ActionType.DIVIDEND,
        ActionType.DIVIDEND_TAX,
    ]


@pytest.mark.parametrize(
    ("overrides", "received", "tax"),
    [
        pytest.param(
            {Trading212Column.NO_OF_SHARES: ""}, "6.80", "1.50 USD", id="no shares"
        ),
        pytest.param(
            {Trading212Column.PRICE_PER_SHARE: ""}, "6.80", "1.50 USD", id="no price"
        ),
        pytest.param(
            {Trading212Column.CURRENCY_WITHHOLDING_TAX: "EUR"},
            "6.80",
            "1.50 EUR",
            id="tax in a third currency",
        ),
        pytest.param(
            {Trading212Column.WITHHOLDING_TAX: "-1.50"},
            "6.80",
            "-1.50 USD",
            id="tax refunded on a payment",
        ),
        pytest.param(
            {Trading212Column.TOTAL: "-6.80"},
            "-6.80",
            "1.50 USD",
            id="tax on an amount taken back",
        ),
        pytest.param(
            {Trading212Column.TOTAL: "0"},
            "0",
            "1.50 USD",
            id="nothing received",
        ),
    ],
)
def test_foreign_tax_the_row_cannot_convert_leaves_the_amount_received(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    overrides: Mapping[str | Trading212Column, str],
    received: str,
    tax: str,
) -> None:
    """A row whose figures cannot convert the tax keeps the amount received."""
    row = _make_dividend_row("6.80", overrides)
    folder = _prepare_file(tmp_path, [HEADER_2024, row])

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser().load_from_dir(folder)

    assert _dividend_and_tax(transactions) == [
        (ActionType.DIVIDEND, "BAZ", Decimal(received), "GBP")
    ]
    assert (
        f"The BAZ dividend on 2024-06-01 is recorded at the {received} GBP received, "
        f"without the {tax} of tax withheld, which cannot be converted from this row"
        in caplog.text
    )


@pytest.mark.parametrize(
    ("action", "message", "needs_update"),
    [
        pytest.param(
            "Stock distribution",
            r"Stock distribution rows are not supported\. See "
            r"https://cgt-calc\.uk/brokers/trading212/#known-limitations",
            False,
            id="listed as unsupported",
        ),
        pytest.param("ADR Fee", "Unknown action: ADR Fee", True, id="not known"),
    ],
)
def test_a_refused_action_says_whether_it_is_unsupported_or_unknown(
    tmp_path: Path, action: str, message: str, needs_update: bool
) -> None:
    """A row the Trading 212 page lists as unsupported says so, with the link.

    `Unknown action` would send the reader to report a change of format, for
    a row that is refused on purpose. It is kept for every other label that
    is not read. `ADR Fee` is one: it is on a single real row, too little to
    decide how to read it, so a report of the row is what the page asks for.
    Only that one is marked as needing a cgt-calc update.
    """
    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: action,
                Trading212Column.TIME: "2024-12-02 12:00:00",
                Trading212Column.ISIN: "US0000000036",
                Trading212Column.TICKER: "BAZ",
                Trading212Column.NAME: "Baz Corp",
                Trading212Column.NO_OF_SHARES: "0.5000000000",
                Trading212Column.PRICE_PER_SHARE: "0E-10",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.TOTAL: "0.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "distribution-1",
            },
        ),
    ]

    with pytest.raises(ParsingError, match=rf"row 2: {message}$") as excinfo:
        Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))

    assert excinfo.value.needs_update is needs_update


def _make_sell_row(shares: str, price: str, total: str) -> list[str]:
    """Build a sale of a dollar share in a pound account, at a given price and total."""
    return _make_row(
        HEADER_2024,
        {
            Trading212Column.ACTION: "Market sell",
            Trading212Column.TIME: "2024-06-03 10:00:00",
            Trading212Column.ISIN: "US0000000036",
            Trading212Column.TICKER: "BAZ",
            Trading212Column.NAME: "Baz Corp",
            Trading212Column.NO_OF_SHARES: shares,
            Trading212Column.PRICE_PER_SHARE: price,
            Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
            Trading212Column.TOTAL: total,
            Trading212Column.CURRENCY_TOTAL: "GBP",
            Trading212Column.TRANSACTION_ID: "sell-1",
        },
    )


def test_a_sale_at_a_price_and_a_total_of_zero_is_refused(tmp_path: Path) -> None:
    """The shares given up in a takeover paid in shares are not read as sold.

    Trading 212 exports them as a sell at a price and a total of zero. Read
    as a sale for nothing, the row would report their whole cost as a loss.
    """
    rows = [HEADER_2024, _make_sell_row("40.0000000000", "0E-10", "0.00")]
    message = (
        "row 2: A sale of BAZ at a price and a total of zero cannot be read as a "
        "sale. Trading 212 exports the shares given up in a takeover paid in "
        "shares this way, and reading the row as a sale would report their whole "
        "cost as a loss. See "
        "https://cgt-calc.uk/brokers/trading212/#a-takeover-paid-in-shares"
    )

    with pytest.raises(ParsingError, match=re.escape(message) + "$"):
        Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))


@pytest.mark.parametrize(
    ("shares", "price", "total"),
    [
        pytest.param("5000", "0.00", "12.50", id="a share priced below a cent"),
        pytest.param("0.0001", "6.00", "0.00", id="a tiny fraction of a share"),
    ],
)
def test_a_sale_with_only_a_zero_price_or_a_zero_total_is_a_sale(
    tmp_path: Path, shares: str, price: str, total: str
) -> None:
    """A price or a total can print as zero on a real sale; only both refuse it."""
    rows = [HEADER_2024, _make_sell_row(shares, price, total)]

    transactions = Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))

    assert [(t.action, t.symbol, t.amount) for t in transactions] == [
        (ActionType.SELL, "BAZ", Decimal(total))
    ]


def _make_conversion_row(
    header: list[str],
    total: str,
    action: str = "Currency conversion",
    overrides: Mapping[str | Trading212Column, str] | None = None,
) -> list[str]:
    """Build a conversion of 50.00 GBP into 58.00 EUR whose total names no currency."""
    return _make_row(
        header,
        {
            Trading212Column.ACTION: action,
            Trading212Column.TIME: "2025-04-09 14:00:00",
            Trading212Column.TOTAL: total,
            Trading212Column.NOTES: "50.00 GBP -> 58.00 EUR",
            Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "50.00",
            Trading212Column.CURRENCY_CURRENCY_CONVERSION_FROM_AMOUNT: "GBP",
            Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT: "58.00",
            Trading212Column.CURRENCY_CURRENCY_CONVERSION_TO_AMOUNT: "EUR",
            Trading212Column.TRANSACTION_ID: "conversion-1",
            **(overrides or {}),
        },
    )


def test_a_currency_conversion_that_charged_no_fee_moves_only_the_amounts_converted(
    tmp_path: Path,
) -> None:
    """A conversion's total is its fee, and with no fee it names no currency.

    Trading 212 writes the fee in the currency converted to, so the zero is
    read in that currency, ahead of the 50.00 GBP taken and the 58.00 EUR
    received. The row is stamped half past eleven at night UTC on 1 July,
    which is 2 July in the UK, and its cash is dated with it.
    """
    row = _make_conversion_row(
        HEADER_2026, "0.00", overrides={Trading212Column.TIME: "2025-07-01 23:30:00"}
    )
    rows = [HEADER_2026, row]

    transactions = Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))

    assert {transaction.action for transaction in transactions} == {
        ActionType.ADJUSTMENT
    }
    assert _cash(transactions) == [
        (Decimal(0), "EUR"),
        (Decimal("-50.00"), "GBP"),
        (Decimal("58.00"), "EUR"),
    ]
    assert {transaction.date for transaction in transactions} == {date(2025, 7, 2)}
    # Each says which row of the export it was read from, and the two cash
    # rows say what they are, which a message about the balance then shows.
    assert transactions[0].source is not None
    assert [transaction.source for transaction in transactions[1:]] == [
        transactions[0].source,
        transactions[0].source,
    ]
    assert [transaction.description for transaction in transactions[1:]] == [
        "Currency conversion",
        "Currency conversion",
    ]


def test_a_currency_conversion_too_small_to_show_what_was_received_is_read(
    tmp_path: Path,
) -> None:
    """Converting a little of a currency worth little prints 0.00 received.

    1.00 HUF is taken, 0.00 EUR received and no fee charged.
    """
    row = _make_conversion_row(
        HEADER_2026,
        "0.00",
        overrides={
            Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "1.00",
            Trading212Column.CURRENCY_CURRENCY_CONVERSION_FROM_AMOUNT: "HUF",
            Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT: "0.00",
        },
    )

    transactions = Trading212Parser().load_from_dir(
        _prepare_file(tmp_path, [HEADER_2026, row])
    )

    assert _cash(transactions) == [
        (Decimal(0), "EUR"),
        (Decimal("-1.00"), "HUF"),
        (Decimal(0), "EUR"),
    ]


@pytest.mark.parametrize(
    ("total", "action"),
    [
        pytest.param("-0.10", "Currency conversion", id="a fee"),
        pytest.param("0.00", "Deposit", id="not a conversion"),
    ],
)
def test_a_total_with_no_currency_to_read_is_refused(
    tmp_path: Path, total: str, action: str
) -> None:
    """A fee needs its own currency, and only a conversion's zero takes another."""
    rows = [HEADER_2026, _make_conversion_row(HEADER_2026, total, action)]

    with pytest.raises(ParsingError, match=r"row 2: Invalid currency code: ''$"):
        Trading212Parser().load_from_dir(_prepare_file(tmp_path, rows))


@pytest.mark.parametrize(
    ("header", "overrides"),
    [
        pytest.param(
            HEADER_2026,
            {Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: ""},
            id="no amount converted from",
        ),
        pytest.param(
            HEADER_2026,
            {Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "-50.00"},
            id="an amount below zero",
        ),
        pytest.param(
            HEADER_2026,
            {
                Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FROM_AMOUNT: "",
                Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT: "",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_TO_AMOUNT: "",
            },
            id="neither amount, in an export with columns for them",
        ),
        pytest.param(
            HEADER_2026,
            {Trading212Column.CURRENCY_CURRENCY_CONVERSION_TO_AMOUNT: ""},
            id="no currency for the amount converted to",
        ),
        pytest.param(HEADER_2024, {}, id="an export with no columns for the amounts"),
    ],
)
def test_half_a_currency_conversion_is_refused(
    tmp_path: Path, header: list[str], overrides: Mapping[str | Trading212Column, str]
) -> None:
    """The cash a conversion moved cannot be read from one of its two amounts."""
    row = _make_conversion_row(
        header,
        "-0.10",
        overrides={Trading212Column.CURRENCY_TOTAL: "EUR", **overrides},
    )
    message = (
        "row 2: A currency conversion has to give the amount converted from and "
        "the amount converted to, each with its currency and neither below zero. "
        "Check this row against Trading 212 and export it again."
    )

    with pytest.raises(ParsingError, match=re.escape(message) + "$"):
        Trading212Parser().load_from_dir(_prepare_file(tmp_path, [header, row]))


def test_cash_converted_into_another_currency_can_be_spent(tmp_path: Path) -> None:
    """A conversion funds the currency converted to, so a purchase in it is covered.

    1,000.00 GBP is deposited and 500.00 of it converted into 580.00 EUR for
    a fee of 0.87 EUR, then shares are bought for 500.00 EUR. That leaves
    1,000.00 - 500.00 = 500.00 GBP and 580.00 - 0.87 - 500.00 = 79.13 EUR.
    """
    rows = [
        HEADER_2026,
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2024-08-01 09:00:00",
                Trading212Column.TOTAL: "1000.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-1",
            },
        ),
        _make_conversion_row(
            HEADER_2026,
            "-0.87",
            overrides={
                Trading212Column.TIME: "2024-08-01 10:00:00",
                Trading212Column.CURRENCY_TOTAL: "EUR",
                Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "500.00",
                Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT: "580.00",
                Trading212Column.CURRENCY_CONVERSION_FEE: "-0.87",
                Trading212Column.CURRENCY_CURRENCY_CONVERSION_FEE: "EUR",
            },
        ),
        _make_row(
            HEADER_2026,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2024-08-01 11:00:00",
                Trading212Column.ISIN: "US0000000010",
                Trading212Column.TICKER: "FOO",
                Trading212Column.NAME: "Foo Inc",
                Trading212Column.NO_OF_SHARES: "10",
                Trading212Column.PRICE_PER_SHARE: "50.00",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "EUR",
                Trading212Column.TOTAL: "500.00",
                Trading212Column.CURRENCY_TOTAL: "EUR",
                Trading212Column.TRANSACTION_ID: "buy-1",
            },
        ),
    ]
    cmd = build_cmd(
        "--year",
        "2024",
        "--trading212-dir",
        str(_prepare_file(tmp_path, rows)),
        "--no-report",
    )

    result = run_cli(cmd)

    assert stderr_alerts(result.stderr) == []
    assert (
        "Final balance\n  Trading212: 500.00 (GBP)\n  Trading212: 79.13 (EUR)\n"
        in result.stdout
    )


def test_read_trading212_transactions_invalid_decimal(tmp_path: Path) -> None:
    """Raise ParsingError when a decimal value is invalid."""

    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2024-01-01 10:00:00",
                Trading212Column.ISIN: "US0000000010",
                Trading212Column.TICKER: "FOO",
                Trading212Column.NAME: "Foo Inc",
                Trading212Column.NO_OF_SHARES: "2",
                Trading212Column.PRICE_PER_SHARE: "10.50",
                Trading212Column.CURRENCY_PRICE_PER_SHARE: "USD",
                Trading212Column.EXCHANGE_RATE: "1.25",
                Trading212Column.TOTAL: "invalid",
                Trading212Column.CURRENCY_TOTAL: "GBP",
            },
        ),
    ]
    folder = _prepare_file(tmp_path, rows)

    with pytest.raises(ParsingError) as exc:
        Trading212Parser().load_from_dir(folder)

    message = str(exc.value)
    assert "row 2" in message
    assert "Invalid decimal in Total" in message


def test_a_trade_s_isin_outranks_a_london_fund_s_ticker(tmp_path: Path) -> None:
    """A US security under a bundled London fund's ticker is calculated as itself.

    IGCB is the London ticker the bundled list gives an Irish fund with
    excess reported income, and the NYSE symbol of a US bond fund. Each row
    names its ISIN, a US one, so the holding is the US fund: the run used to
    stop on the ticker being the Irish fund's already, and now leaves that
    fund's income out.

    1,000 shares cost 20,000.00 and sell for 21,000.00: a gain of 1,000.00,
    with no income from the Irish fund's report for 31 December 2024 added.
    """
    trade: dict[str | Trading212Column, str] = {
        Trading212Column.ISIN: "US0000000010",
        Trading212Column.TICKER: "IGCB",
        Trading212Column.NAME: "TCW Corporate Bond ETF",
        Trading212Column.NO_OF_SHARES: "1000",
        Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
        Trading212Column.EXCHANGE_RATE: "1.00",
        Trading212Column.CURRENCY_TOTAL: "GBP",
    }
    rows = [
        HEADER_2024,
        _make_row(
            HEADER_2024,
            {
                Trading212Column.ACTION: "Deposit",
                Trading212Column.TIME: "2024-12-01 10:00:00",
                Trading212Column.TOTAL: "30000.00",
                Trading212Column.CURRENCY_TOTAL: "GBP",
                Trading212Column.TRANSACTION_ID: "deposit-1",
            },
        ),
        _make_row(
            HEADER_2024,
            {
                **trade,
                Trading212Column.ACTION: "Market buy",
                Trading212Column.TIME: "2024-12-02 10:00:00",
                Trading212Column.PRICE_PER_SHARE: "20.00",
                Trading212Column.TOTAL: "20000.00",
                Trading212Column.TRANSACTION_ID: "buy-1",
            },
        ),
        _make_row(
            HEADER_2024,
            {
                **trade,
                Trading212Column.ACTION: "Market sell",
                Trading212Column.TIME: "2025-02-03 10:00:00",
                Trading212Column.PRICE_PER_SHARE: "21.00",
                Trading212Column.RESULT: "1000.00",
                Trading212Column.CURRENCY_RESULT: "GBP",
                Trading212Column.TOTAL: "21000.00",
                Trading212Column.TRANSACTION_ID: "sell-1",
            },
        ),
    ]
    cmd = build_cmd(
        "--year",
        "2024",
        "--trading212-dir",
        str(_prepare_file(tmp_path, rows)),
        "--no-report",
    )

    result = run_cli(cmd)

    assert stderr_alerts(result.stderr) == []
    assert re.search(r"Allowable costs:\s+£20,000\.00\n", result.stdout)
    assert re.search(r"Total gain:\s+£1,000\.00\n", result.stdout)
    assert "Excess Reported Income" not in result.stdout


def test_run_with_trading212_2026_files(request: pytest.FixtureRequest) -> None:
    """Run the script on a 2026-format export with foreign fees.

    Covers a US sell with a USD Finra fee and a French buy with an EUR
    French transaction tax, so the report numbers pin the engine's
    foreign fee conversion end to end.
    """
    cmd = build_cmd(
        "--year",
        "2024",
        "--trading212-dir",
        "tests/trading212/data/2026/inputs/",
        "--output",
        report_path(request),
    )
    result = run_cli(cmd)
    assert stderr_alerts(result.stderr) == [], "Run with example files generated errors"
    expected_file = (
        Path("tests") / "trading212" / "data" / "2026" / "expected_output.txt"
    )
    assert_stdout_matches(result, cmd, expected_file)


def test_run_with_trading212_2024_files(request: pytest.FixtureRequest) -> None:
    """Runs the script and verifies it doesn't fail."""
    cmd = build_cmd(
        "--year",
        "2024",
        "--trading212-dir",
        "tests/trading212/data/2024/inputs/",
        "--output",
        report_path(request),
    )
    result = run_cli(cmd)
    assert stderr_alerts(result.stderr) == [], "Run with example files generated errors"
    expected_file = (
        Path("tests") / "trading212" / "data" / "2024" / "expected_output.txt"
    )
    assert_stdout_matches(result, cmd, expected_file)


def test_the_legacy_single_row_stock_split_still_reaches_the_calculator(
    tmp_path: Path,
) -> None:
    """Trading 212 also exports a reorganisation as one `Stock Split` row.

    That row states the net change to the holding at this account rather than
    the two counts either side of the event, so it takes the calculator's
    legacy-delta path. Pairing must leave it alone: it is not half of
    anything, and there is no partner for it to go looking for.
    """
    folder = _prepare_file(
        tmp_path,
        [
            HEADER_2026,
            _make_row(
                HEADER_2026,
                {
                    Trading212Column.ACTION: "Market buy",
                    Trading212Column.TIME: "2026-01-05 10:00:00",
                    Trading212Column.TICKER: "FOO",
                    Trading212Column.NO_OF_SHARES: "10",
                    Trading212Column.PRICE_PER_SHARE: "10.00",
                    Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
                    Trading212Column.TOTAL: "100.00",
                    Trading212Column.CURRENCY_TOTAL: "GBP",
                    Trading212Column.TRANSACTION_ID: "buy-1",
                },
            ),
            _make_row(
                HEADER_2026,
                {
                    Trading212Column.ACTION: "Stock Split",
                    Trading212Column.TIME: "2026-02-02 07:44:13",
                    Trading212Column.TICKER: "FOO",
                    Trading212Column.NO_OF_SHARES: "10",
                    Trading212Column.CURRENCY_TOTAL: "GBP",
                    Trading212Column.TRANSACTION_ID: "split-1",
                },
            ),
        ],
    )
    buy, split = Trading212Parser().load_from_dir(folder)
    assert buy.action is ActionType.BUY
    # Still the parser's own row, not combined into a paired event.
    assert isinstance(split, Trading212Transaction)
    assert split.action is ActionType.STOCK_SPLIT
    assert split.quantity == Decimal(10)

    calculator = create_calculator(tax_year=2025, balance_check=False)
    calculator.prepare_history([buy, split])
    # A reorganisation, so the pool doubles in units and keeps its cost.
    assert calculator.portfolio["FOO"].quantity == Decimal(20)
    assert calculator.portfolio["FOO"].amount == Decimal(100)


# ===== Overlapping export de-duplication =====
#
# A single export may repeat a row, because Trading 212 can fill one
# order more than once in a second. Two exports covering overlapping
# ranges repeat every row in the overlap. Only the second kind may be
# removed, so these tests always say which file each row came from.


def _trade_row(
    time: str,
    transaction_id: str = "",
    *,
    action: str = "Market buy",
    total: str = "-10.00",
    header: list[str] | None = None,
    overrides: Mapping[str | Trading212Column, str] | None = None,
) -> list[str]:
    """One buy of FOO, identical in every field the merge compares."""
    columns = header if header is not None else HEADER_2024
    # The parser warns when price * quantity does not reach the total, so
    # a row that differs by value has to move both together.
    price = total.lstrip("-")
    time_column = (
        Trading212Column.TIME_UTC
        if Trading212Column.TIME_UTC.value in columns
        else Trading212Column.TIME
    )
    return _make_row(
        columns,
        {
            Trading212Column.ACTION: action,
            time_column: time,
            Trading212Column.TICKER: "FOO",
            Trading212Column.NAME: "Foo Inc",
            Trading212Column.NO_OF_SHARES: "1.0000000000",
            Trading212Column.PRICE_PER_SHARE: price,
            Trading212Column.CURRENCY_PRICE_PER_SHARE: "GBP",
            Trading212Column.TOTAL: total,
            Trading212Column.CURRENCY_TOTAL: "GBP",
            Trading212Column.TRANSACTION_ID: transaction_id,
            **(overrides or {}),
        },
    )


def _prepare_files(tmp_path: Path, files: Mapping[str, list[list[str]]]) -> Path:
    folder = tmp_path / "inputs"
    folder.mkdir(parents=True)
    for name, rows in files.items():
        _write_csv(folder / name, rows)
    return folder


def _export(*rows: list[str], header: list[str] | None = None) -> list[list[str]]:
    return [header if header is not None else HEADER_2024, *rows]


def _fractions(transactions: Sequence[BrokerTransaction]) -> list[int]:
    """Sub-second component of each row, which is what the merge picks between."""
    return [_datetime_of(transaction).microsecond for transaction in transactions]


def _datetime_of(transaction: BrokerTransaction) -> datetime:
    assert isinstance(transaction, Trading212Transaction)
    return transaction.datetime


def _identity(
    transactions: Sequence[BrokerTransaction],
) -> list[tuple[object, ...]]:
    """Everything about a row that distinguishes it from its neighbours.

    `BrokerTransaction` is a data class whose equality covers none of the
    time below the day, the ID, or the file a row came from, so comparing
    transactions directly passes even when the merge picked the wrong
    representative or ordered the result backwards.
    """
    return [
        (
            _datetime_of(transaction),
            _transaction_id_of(transaction),
            transaction.action,
            transaction.amount,
        )
        if isinstance(transaction, Trading212Transaction)
        # A dividend's tax row, which takes the dividend's source.
        else (
            transaction.source and transaction.source.timestamp,
            None,
            transaction.action,
            transaction.amount,
        )
        for transaction in transactions
    ]


def _transaction_id_of(transaction: BrokerTransaction) -> str | None:
    assert isinstance(transaction, Trading212Transaction)
    return transaction.transaction_id


def _source_of(transaction: BrokerTransaction) -> Path:
    assert transaction.source is not None
    assert transaction.source.file is not None
    return transaction.source.file


# An export predating the ID column entirely, as opposed to one that has
# the column and leaves it blank.
HEADER_2024_NO_ID = [column for column in HEADER_2024 if column != "ID"]


# ----- one export is never de-duplicated -----


def test_single_file_keeps_one_row(tmp_path: Path) -> None:
    """One row is one transaction."""
    folder = _prepare_files(
        tmp_path, {"a.csv": _export(_trade_row("2024-01-01 10:00:00"))}
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 1


def test_single_file_keeps_repeated_anonymous_rows(tmp_path: Path) -> None:
    """Two identical rows in one export are two fills, not a duplicate."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00"),
                _trade_row("2024-01-01 10:00:00"),
            )
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_single_file_keeps_repeated_rows_sharing_an_id(tmp_path: Path) -> None:
    """A repeated ID within one export still means two fills.

    This is one of the two cases the superseded prototype got wrong: it
    hashed the ID, so the second row collided with the first and was
    dropped.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row("2024-01-01 10:00:00", "X"),
            )
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_single_file_keeps_rows_at_different_seconds(tmp_path: Path) -> None:
    """Equal tax fields an hour apart are two transactions."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00"),
                _trade_row("2024-01-01 11:00:00"),
            )
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_single_file_keeps_distinct_ids_in_one_second(tmp_path: Path) -> None:
    """Two IDs in one second are two transactions."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row("2024-01-01 10:00:00", "Y"),
            )
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_a_row_that_runs_over_several_lines_is_refused(tmp_path: Path) -> None:
    """A double quote left open takes in the row below it; it is not dropped.

    The 2020 layout quotes some cells itself, so one stray quote is enough:
    the one opened on row 3 is closed by the quote that starts the Notes of
    row 4, and that deposit would be left out.
    """
    export = tmp_path / "open_quote.csv"
    export.write_text(
        ",".join(HEADER_2020) + "\n"
        "Deposit,2020-06-24 04:06:06,,,,,,,,,9000.00,,,9000.00,,,"
        '"Transaction ID: xxxxxxx",,123\n'
        'Market buy,2020-06-24 14:33:50,IE00BK5BQW10,VNRG,"VNRG",1.0000000000,'
        '10.74,USD,1.33080,,8.07,,,,,,"GBP,,124\n'
        "Deposit,2020-11-24 14:33:50,,,,,,,,,8.08,,,8.08,,,"
        '"Free Shares Promotion",,125\n',
        encoding="utf-8",
    )

    with pytest.raises(ParsingError, match=", row 3: This row runs on to row 4,"):
        Trading212Parser.load_from_file(export)


def test_one_file_dir_matches_load_from_file(tmp_path: Path) -> None:
    """The directory phase is a no-op when there is nothing to overlap."""
    rows = _export(
        _trade_row("2024-01-01 10:00:00", "X"),
        _trade_row("2024-01-01 10:00:00", "X"),
        _trade_row("2024-01-01 10:00:00"),
        _trade_row("2024-01-01 10:00:01"),
    )
    folder = _prepare_files(tmp_path, {"a.csv": rows})

    from_dir = Trading212Parser.load_from_dir(folder)
    from_file = Trading212Parser.load_from_file(folder / "a.csv")

    assert len(from_dir) == len(from_file) == 4
    assert _identity(from_dir) == _identity(from_file)
    # The rows differ only below the day and by ID, which data class
    # equality ignores, so this has to be checked on the identities.
    assert _identity(from_dir) != _identity(from_file)[::-1]


def test_one_file_dir_does_not_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A single export can never be a conflict between exports."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row("2024-01-01 10:00:00", "X", total="-11.00"),
            )
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 2
    assert caplog.text == ""


# ----- overlapping exports are de-duplicated -----


def test_identified_transaction_in_two_files_kept_once(tmp_path: Path) -> None:
    """The plain overlap: one transaction, two exports, one row."""
    row = _trade_row("2024-01-01 10:00:00", "X")
    folder = _prepare_files(tmp_path, {"a.csv": _export(row), "b.csv": _export(row)})
    assert len(Trading212Parser.load_from_dir(folder)) == 1


def test_identified_and_anonymous_representation_kept_once(tmp_path: Path) -> None:
    """An older export without the ID column matches a newer one that has it.

    The older file has no `ID` header at all, which is a different thing
    from a file that carries the column and leaves it empty; both must
    read as "no identity" and match the identified row.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00", header=HEADER_2024_NO_ID),
                header=HEADER_2024_NO_ID,
            ),
        },
    )
    transactions = Trading212Parser.load_from_dir(folder)
    assert _identity(transactions) == [
        (
            datetime(2024, 1, 1, 10, 0, tzinfo=UTC),
            "X",
            ActionType.BUY,
            Decimal("-10.00"),
        )
    ]


def test_blank_id_column_matches_a_missing_one(tmp_path: Path) -> None:
    """A blank ID and no ID column are both "no identity"."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00")),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00", header=HEADER_2024_NO_ID),
                header=HEADER_2024_NO_ID,
            ),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 1


def test_anonymous_transaction_in_two_files_kept_once(tmp_path: Path) -> None:
    """Two ID-less exports still de-duplicate on the transaction details."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00")),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00")),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 1


def test_anonymous_multiplicity_takes_the_widest_export(tmp_path: Path) -> None:
    """One export seeing two fills settles it, even if another saw one."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00")),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00"),
                _trade_row("2024-01-01 10:00:00"),
            ),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_distinct_ids_on_one_fingerprint_both_kept(tmp_path: Path) -> None:
    """Two IDs are two transactions however the exports are split."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00", "Y")),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_repeated_id_uses_maximum_per_file_multiplicity(tmp_path: Path) -> None:
    """Not one, and not the sum across files."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row("2024-01-01 10:00:00", "X"),
            ),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_buy_and_sell_reusing_one_id_both_kept(tmp_path: Path) -> None:
    """Trading 212 reuses an ID across a buy and the sell that closes it."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row(
                    "2024-04-29 13:20:03", "X", action="Market sell", total="12.00"
                ),
            ),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_anonymous_rows_at_different_seconds_across_files(tmp_path: Path) -> None:
    """Equal tax fields an hour apart are never one transaction.

    The other case the superseded prototype got wrong: data class
    equality ignored the time, so these two collapsed into one.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00")),
            "b.csv": _export(_trade_row("2024-01-01 11:00:00")),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 2


def test_mixed_precision_merges_and_keeps_the_fraction(tmp_path: Path) -> None:
    """An old whole-second export and a new millisecond one agree."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00")),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00.123")),
        },
    )
    transactions = Trading212Parser.load_from_dir(folder)
    assert _fractions(transactions) == [123000]


def test_time_and_time_utc_columns_merge(tmp_path: Path) -> None:
    """The renamed column describes the same instant, so it must match."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00")),
            "b.csv": _export(
                _trade_row("2024-01-01 11:00:00+01:00", header=HEADER_2026_UTC),
                header=HEADER_2026_UTC,
            ),
        },
    )
    assert len(Trading212Parser.load_from_dir(folder)) == 1


def test_three_overlapping_exports_use_the_widest(tmp_path: Path) -> None:
    """More exports do not add multiplicity; the widest single one decides."""
    one = _export(_trade_row("2024-01-01 10:00:00"))
    two = _export(_trade_row("2024-01-01 10:00:00"), _trade_row("2024-01-01 10:00:00"))
    folder = _prepare_files(tmp_path, {"a.csv": one, "b.csv": two, "c.csv": one})
    assert len(Trading212Parser.load_from_dir(folder)) == 2


# ----- which representative survives -----


def test_wider_id_bucket_wins_whole(tmp_path: Path) -> None:
    """Two fills under one ID come from the export that saw both.

    Assembling the two from the union would take `.100` from each file
    and lose the `.500` fill entirely.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00.100", "X"),
                _trade_row("2024-01-01 10:00:00.500", "X"),
            ),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00.100", "X")),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [100000, 500000]


def test_tied_id_buckets_prefer_distinct_fractions(tmp_path: Path) -> None:
    """A bucket that repeats one fraction loses to one that tells them apart.

    Both exports report the ID twice, so multiplicity cannot separate
    them. Comparing the fractions alone would pick `(.100, .100)`, which
    sorts below `(.100, .500)`, and discard the distinct occurrence.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00.100", "X"),
                _trade_row("2024-01-01 10:00:00.500", "X"),
            ),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00.100", "X"),
                _trade_row("2024-01-01 10:00:00.100", "X"),
            ),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [100000, 500000]


def test_wider_anonymous_bucket_wins_whole(tmp_path: Path) -> None:
    """The same coherence rule applies with no IDs to help."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00.100"),
                _trade_row("2024-01-01 10:00:00.500"),
            ),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00.100")),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [100000, 500000]


def test_anonymous_completion_ranks_with_the_identified_rows(tmp_path: Path) -> None:
    """The anonymous slot is filled against what is already selected.

    Ranking the anonymous rows on their own would prefer the export
    holding two of them, then take its `.100` — duplicating the
    timestamp the identified row already carries and dropping `.500`.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00.100", "X"),
                _trade_row("2024-01-01 10:00:00.500"),
            ),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00.100"),
                _trade_row("2024-01-01 10:00:00.500"),
            ),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [100000, 500000]


def test_anonymous_subset_is_chosen_against_the_identified_rows(
    tmp_path: Path,
) -> None:
    """The subset is picked knowing which timestamps are already taken.

    One export is the widest, so there is no choice between sources to
    mask the decision, and it offers three anonymous rows for two slots.
    Judged alone the cheapest pair is `.100` and `.500`; judged with the
    identified `.100` already selected, `.100` adds nothing and the pair
    `.500`/`.700` is what keeps four distinct timestamps.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00.100", "X"),
                _trade_row("2024-01-01 10:00:00.100"),
                _trade_row("2024-01-01 10:00:00.500"),
                _trade_row("2024-01-01 10:00:00.700"),
            ),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00.900", "Y")),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [
        100000,
        500000,
        700000,
        900000,
    ]


def test_each_id_chooses_its_bucket_independently(tmp_path: Path) -> None:
    """Two IDs may end up at a pairing neither export reports.

    The exports disagree about each ID's fraction and nothing says which
    is right, so each ID independently takes the earliest. IDs already
    establish that these are two occurrences, so nothing is lost.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00.100", "X"),
                _trade_row("2024-01-01 10:00:00.500", "Y"),
            ),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00.500", "X"),
                _trade_row("2024-01-01 10:00:00.100", "Y"),
            ),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [100000, 100000]


def test_conflicting_fractions_take_the_earliest(tmp_path: Path) -> None:
    """An arbitrary but deterministic choice, not a claim about accuracy."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00.500")),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00.100")),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(folder)) == [100000]
    # The same pair with the file names swapped resolves the same way.
    other = _prepare_files(
        tmp_path / "swapped",
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00.100")),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00.500")),
        },
    )
    assert _fractions(Trading212Parser.load_from_dir(other)) == [100000]


def test_a_transaction_named_differently_by_two_exports_counts_once(
    tmp_path: Path,
) -> None:
    """Two exports of one purchase, with one ID, label the security differently.

    Facebook took the name Meta Platforms in October 2021 and changed its
    ticker from FB to META in June 2022. Here the first export has the old
    name and ticker and the second the new ones. Both report the purchase of
    September 2021.

    Counted once, the holding is 10 shares for 1,000.00 and 10 for 2,000.00:
    20 for 3,000.00. Selling 10 for 2,500.00 uses 10 / 20 x 3,000.00 =
    1,500.00 of cost, a gain of 1,000.00, and leaves 10. Counted twice, it
    would be 30 shares for 4,000.00 and a gain of 2,500.00 - 1,333.33 =
    1,166.67, leaving 20.
    """
    before: Mapping[str | Trading212Column, str] = {
        Trading212Column.TICKER: "FB",
        Trading212Column.NAME: "Facebook",
    }
    after: Mapping[str | Trading212Column, str] = {
        Trading212Column.TICKER: "META",
        Trading212Column.NAME: "Meta Platforms",
    }

    def trade(
        name: Mapping[str | Trading212Column, str],
        time: str,
        transaction_id: str,
        price: str,
        total: str,
        action: str = "Market buy",
    ) -> list[str]:
        return _trade_row(
            time,
            transaction_id,
            action=action,
            total=total,
            overrides={
                **name,
                Trading212Column.ISIN: "US30303M1027",
                Trading212Column.NO_OF_SHARES: "10",
                Trading212Column.PRICE_PER_SHARE: price,
            },
        )

    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                trade(before, "2021-09-03 10:00:00", "buy-1", "100.00", "1000.00")
            ),
            "b.csv": _export(
                trade(after, "2021-09-03 10:00:00", "buy-1", "100.00", "1000.00"),
                trade(after, "2022-07-01 10:00:00", "buy-2", "200.00", "2000.00"),
                trade(
                    after,
                    "2022-09-01 10:00:00",
                    "sell-1",
                    "250.00",
                    "2500.00",
                    "Market sell",
                ),
            ),
        },
    )
    cmd = build_cmd(
        "--year",
        "2022",
        "--trading212-dir",
        str(folder),
        "--no-report",
        "--no-balance-check",
    )

    result = run_cli(cmd)

    assert stderr_alerts(result.stderr) == []
    assert "Final portfolio\n  META: 10.00\n" in result.stdout
    assert re.search(r"Allowable costs:\s+£1,500\.00\n", result.stdout)
    assert re.search(r"Total gain:\s+£1,000\.00\n", result.stdout)


@pytest.mark.parametrize(
    ("exports", "copies"),
    [
        pytest.param([[("X", "Old")], [("X", "New")]], 1, id="one ID"),
        pytest.param([[("", "Old")], [("", "New")]], 2, id="no ID"),
        pytest.param([[("X", "Old")], [("", "New")]], 2, id="an ID in one export"),
        pytest.param(
            [[("X", "Old")], [("X", "New")], [("", "New")]],
            1,
            id="one ID, and no ID under a name already matched",
        ),
        pytest.param(
            [[("X", "Old"), ("X", "Old")], [("X", "New")]],
            2,
            id="one ID listed twice by one export",
        ),
    ],
)
def test_only_a_shared_id_matches_rows_under_two_names(
    tmp_path: Path, exports: list[list[tuple[str, str]]], copies: int
) -> None:
    """A name is ignored only between rows Trading 212 gives the same ID.

    Every row is the same purchase apart from its ID and name. Without a
    shared ID nothing else shows that two names are one security. The export
    reporting the most rows still decides how many there were.
    """
    folder = _prepare_files(
        tmp_path,
        {
            f"{index}.csv": _export(
                *(
                    _trade_row(
                        "2024-01-01 10:00:00",
                        transaction_id,
                        overrides={Trading212Column.NAME: name},
                    )
                    for transaction_id, name in rows
                )
            )
            for index, rows in enumerate(exports)
        },
    )

    assert len(Trading212Parser.load_from_dir(folder)) == copies


# ----- conflicting descriptions of one ID -----


def test_restated_row_keeps_both_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """One ID, one instant, one action and one total, but a different fee.

    That is an export restating a row another still reports the old way.
    Neither can be preferred, so both are kept and the double count is
    announced rather than left to be found in the totals.
    """
    restated: Mapping[str | Trading212Column, str] = {
        Trading212Column.PRICE_PER_SHARE: "9.50",
        Trading212Column.TRANSACTION_FEE: "0.50",
        Trading212Column.CURRENCY_TRANSACTION_FEE: "GBP",
    }
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X", overrides=restated)
            ),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 2
    assert "Transaction ID X is described differently" in caplog.text
    assert "a.csv" in caplog.text
    assert "b.csv" in caplog.text


@pytest.mark.parametrize(
    "restated",
    [
        pytest.param(
            {
                Trading212Column.NO_OF_SHARES: "2.0000000000",
                Trading212Column.PRICE_PER_SHARE: "5.00",
            },
            id="quantity",
        ),
        pytest.param(
            {
                Trading212Column.TOTAL: "-11.00",
                Trading212Column.PRICE_PER_SHARE: "11.00",
            },
            id="amount",
        ),
        pytest.param({Trading212Column.CURRENCY_TOTAL: "EUR"}, id="currency"),
    ],
)
def test_one_id_with_two_quantities_or_amounts_is_refused(
    tmp_path: Path, restated: Mapping[str | Trading212Column, str]
) -> None:
    """Counting both rows is wrong whichever export is right."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X", overrides=restated)
            ),
        },
    )

    with pytest.raises(ParsingError) as error:
        Trading212Parser.load_from_dir(folder)

    message = str(error.value)
    assert (
        "Transaction ID X has a different number of shares or a different amount at"
        in message
    )
    assert f"{folder / 'a.csv'}, row 2" in message
    assert f"{folder / 'b.csv'}, row 2" in message


def _conversion_exports(
    tmp_path: Path, restated: Mapping[str | Trading212Column, str]
) -> Path:
    """Two exports of one conversion, of which the second prints `restated`."""
    unchanged: Mapping[str | Trading212Column, str] = {}
    return _prepare_files(
        tmp_path,
        {
            name: _export(
                _make_conversion_row(
                    HEADER_2026,
                    "-0.10",
                    overrides={Trading212Column.CURRENCY_TOTAL: "EUR", **overrides},
                ),
                header=HEADER_2026,
            )
            for name, overrides in (("a.csv", unchanged), ("b.csv", restated))
        },
    )


def test_two_exports_of_a_conversion_are_one_however_a_figure_is_printed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """50.00 and 50.0000000000 are one amount: a fee and two cash rows, once."""
    folder = _conversion_exports(
        tmp_path, {Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT: "50.0000000000"}
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 3
    assert caplog.text == ""


@pytest.mark.parametrize(
    ("column", "value"),
    [
        pytest.param(
            Trading212Column.CURRENCY_CONVERSION_FROM_AMOUNT,
            "55.00",
            id="another amount taken",
        ),
        pytest.param(
            Trading212Column.CURRENCY_CURRENCY_CONVERSION_FROM_AMOUNT,
            "USD",
            id="another currency taken",
        ),
        pytest.param(
            Trading212Column.CURRENCY_CONVERSION_TO_AMOUNT,
            "60.00",
            id="another amount received",
        ),
        pytest.param(
            Trading212Column.CURRENCY_CURRENCY_CONVERSION_TO_AMOUNT,
            "CHF",
            id="another currency received",
        ),
    ],
)
def test_two_exports_of_a_conversion_that_disagree_on_its_amounts_are_refused(
    tmp_path: Path, column: Trading212Column, value: str
) -> None:
    """The cash is read from the amounts converted, and the fee is the same.

    One export says 50.00 GBP became 58.00 EUR and the other disagrees about
    either amount or either currency, so the total alone would not show it.
    """
    folder = _conversion_exports(tmp_path, {column: value})

    with pytest.raises(
        ParsingError,
        match="Transaction ID conversion-1 has a different number of shares or a "
        "different amount",
    ):
        Trading212Parser.load_from_dir(folder)


def test_reused_id_across_buy_and_sell_does_not_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The ordinary reuse must stay silent or the warning is useless."""
    rows = _export(
        _trade_row("2024-01-01 10:00:00", "X"),
        _trade_row("2024-04-29 13:20:03", "X", action="Market sell", total="12.00"),
    )
    folder = _prepare_files(tmp_path, {"a.csv": rows, "b.csv": rows})

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 2
    assert caplog.text == ""


def test_a_buy_and_sell_sharing_an_id_may_be_in_different_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The figures differ because they are two transactions, not one restated.

    Exports cut by tax year put a buy and its closing sell in different files.
    Both are given the same second here, so only the action tells them apart.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
            "b.csv": _export(
                _trade_row(
                    "2024-01-01 10:00:00", "X", action="Market sell", total="12.00"
                )
            ),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert [transaction.action for transaction in transactions] == [
        ActionType.BUY,
        ActionType.SELL,
    ]
    assert caplog.text == ""


def test_one_file_holding_both_descriptions_does_not_warn(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An export listing both proves they are separate rows."""
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row("2024-01-01 10:00:00", "X", total="-11.00"),
            ),
            "b.csv": _export(_trade_row("2024-01-01 10:00:00", "X")),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 2
    assert caplog.text == ""


# ----- how hard the merge is allowed to work -----


def _anonymous_export(fractions: list[str]) -> list[list[str]]:
    return _export(
        *(_trade_row(f"2024-01-01 10:00:00.{f}") for f in fractions),
    )


def _identified_export(count: int) -> list[list[str]]:
    return _export(
        *(
            _trade_row("2024-01-01 10:00:00.100", f"ID{index:03d}")
            for index in range(count)
        )
    )


def test_large_bucket_falls_back_to_timestamp_order_and_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Forty rows needing twenty is 137,846,528,820 candidates.

    Ranking them is out of the question, so the merge takes them by
    timestamp alone and says so. The count and the tax figures are
    unchanged; only the choice of which rows carry which sub-second time
    is.

    The export lists `.400` first and `.000` last, and the result is the
    same as if it had listed them in order, because the single-file phase
    sorts before the merge ever sees the rows.

    The whole-second rows are what show the ordering is not simply
    "earliest". `10:00:00` is the earliest instant present, yet every one
    of those rows is dropped: a row stating a fraction is preferred to
    one stating a whole second, because the two can be the same
    transaction reported at different precision.
    """
    fractions = [f"{value:03d}" for value in (400, 0, 300, 200) for _ in range(10)]
    folder = _prepare_files(
        tmp_path,
        {"a.csv": _anonymous_export(fractions), "b.csv": _identified_export(20)},
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert len(transactions) == 40
    assert "taken by timestamp alone" in caplog.text
    # Twenty identified rows at .100, then the twenty anonymous rows the
    # ordering picks: the .200s and .300s. Every .000 row loses despite
    # 10:00:00 being the earliest instant in the group.
    assert sorted(_fractions(transactions)) == (
        [100000] * 20 + [200000] * 10 + [300000] * 10
    )
    assert 0 not in _fractions(transactions)


def test_one_warning_names_every_approximated_source(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Two exports are approximated, and one warning covers both.

    Both are over the gate, so neither was ranked exactly and either
    could have won a contest it lost. Reporting only the winner, or
    reporting each source as it is tried, would misstate which
    comparisons were approximate.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _anonymous_export([f"{100 + i:03d}" for i in range(20)] * 2),
            "b.csv": _anonymous_export([f"{500 + i:03d}" for i in range(20)] * 2),
            "c.csv": _identified_export(20),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        Trading212Parser.load_from_dir(folder)

    approximated = [
        record for record in caplog.messages if "exact comparison" in record
    ]
    assert len(approximated) == 1
    assert "a.csv" in approximated[0]
    assert "b.csv" in approximated[0]


def test_losing_fallback_source_still_warns(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An approximated source that loses still taints the comparison.

    `a.csv` offers `C(20, 16) = 4,845` candidates, so its subset is the
    prefix rather than its best. Its ten lowest fractions are identical,
    which makes that prefix duplicate-heavy, and `b.csv` wins on distinct
    timestamps. Ranked exactly, `a.csv` would have won instead: it holds
    ten distinct fractions that the prefix never reaches.

    So the gate decided which export supplied the rows. Warning only when
    the winner fell back would have said nothing here, and raising the
    limit would silently change the result.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _anonymous_export(
                ["001"] * 10 + [f"{100 + index:03d}" for index in range(10)]
            ),
            "b.csv": _export(
                *(
                    _trade_row("2024-01-01 10:00:00.900", f"ID{index:03d}")
                    for index in range(4)
                ),
                *(_trade_row("2024-01-01 10:00:00.200") for _ in range(8)),
                *(
                    _trade_row(f"2024-01-01 10:00:00.{201 + index:03d}")
                    for index in range(8)
                ),
            ),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        transactions = Trading212Parser.load_from_dir(folder)

    # b.csv supplies the anonymous rows, yet a.csv is what was approximated.
    assert {
        _source_of(transaction).name
        for transaction in transactions
        if _transaction_id_of(transaction) is None
    } == {"b.csv"}
    assert "may differ from an exact comparison" in caplog.text
    assert "a.csv" in caplog.text


def test_candidate_limit_boundary(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """C(12, 6) is 924 and stays exact; C(13, 6) is 1,716 and does not."""
    at_limit = _prepare_files(
        tmp_path / "at",
        {
            "a.csv": _anonymous_export([f"{100 + i:03d}" for i in range(12)]),
            "b.csv": _identified_export(6),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        assert len(Trading212Parser.load_from_dir(at_limit)) == 12
    assert caplog.text == ""

    over_limit = _prepare_files(
        tmp_path / "over",
        {
            "a.csv": _anonymous_export([f"{100 + i:03d}" for i in range(13)]),
            "b.csv": _identified_export(7),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        assert len(Trading212Parser.load_from_dir(over_limit)) == 13
    assert "taken by timestamp alone" in caplog.text


def test_large_but_cheap_buckets_stay_exact(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The gate counts candidates, not rows.

    Thirteen rows all needed is one candidate, and a hundred rows needing
    one is a hundred. A gate on bucket size would have sent both to the
    fallback, the first of them being how a single export arrives here.
    """
    all_needed = _prepare_files(
        tmp_path / "all",
        {
            "a.csv": _anonymous_export([f"{100 + i:03d}" for i in range(13)]),
            "b.csv": _anonymous_export(["100"]),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        assert len(Trading212Parser.load_from_dir(all_needed)) == 13
    assert caplog.text == ""

    one_needed = _prepare_files(
        tmp_path / "one",
        {
            "a.csv": _anonymous_export([f"{i:03d}" for i in range(100, 200)]),
            "b.csv": _identified_export(99),
        },
    )
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.trading212"):
        assert len(Trading212Parser.load_from_dir(one_needed)) == 100
    assert caplog.text == ""


# ----- the whole pipeline -----


def test_duplicated_export_matches_reading_it_once(tmp_path: Path) -> None:
    """The likeliest real overlap: the same range exported twice.

    Goes through a real fixture rather than a constructed one, so it
    exercises grouping, bucket choice and the final sort together.
    """
    fixture = Path(__file__).parent / "data" / "2024" / "inputs" / "transactions.csv"
    folder = tmp_path / "inputs"
    folder.mkdir()
    for name in ("first.csv", "second.csv"):
        (folder / name).write_text(fixture.read_text(encoding="utf-8"), "utf-8")

    once = Trading212Parser.load_from_file(fixture)
    twice = Trading212Parser.load_from_dir(folder)

    assert _identity(twice) == _identity(once)


# Prints what the merge can actually vary: which representative was kept
# and in what order. Printing only the data class fields would compare
# equal however the rows were chosen or ordered.
_DETERMINISM_SCRIPT = """
import sys
from pathlib import Path

from cgt_calc.core.parsers.trading212 import Trading212Parser

for transaction in Trading212Parser.load_from_dir(Path(sys.argv[1])):
    print(
        transaction.datetime.isoformat(),
        transaction.transaction_id,
        transaction.source.file.name,
        transaction.source.index,
        transaction.action,
        transaction.amount,
        sep="|",
    )
"""


def test_result_does_not_depend_on_hash_randomisation(tmp_path: Path) -> None:
    """No set of transactions may decide the output order.

    Once the invalid hash is gone this holds by construction, since the
    groups are dict-ordered and only provenance keys reach a set. The
    test guards against a `set` creeping back in.
    """
    folder = _prepare_files(
        tmp_path,
        {
            "a.csv": _export(
                _trade_row("2024-01-01 10:00:00", "X"),
                _trade_row("2024-01-01 10:00:00.500"),
            ),
            "b.csv": _export(
                _trade_row("2024-01-01 10:00:00", "Y"),
                _trade_row("2024-01-01 10:00:00.100"),
            ),
        },
    )
    runs = {
        subprocess.run(
            [sys.executable, "-c", _DETERMINISM_SCRIPT, str(folder)],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout
        for seed in ("0", "1", "12345")
    }
    assert len(runs) == 1
    # Two IDs fill the two slots the widest export establishes, so the
    # anonymous rows are absorbed as their other representation.
    lines = next(iter(runs)).splitlines()
    assert len(lines) == 2
    # The two rows differ only in ID and provenance, so the probe has to
    # print those for a reordering to be visible at all.
    assert [line.split("|")[1] for line in lines] == ["X", "Y"]


# ----- empty inputs -----


def test_empty_directory_warns_and_returns_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory with no exports is reported, not treated as no activity.

    The merge runs on the combined list either way, so this also covers
    it being handed nothing.
    """
    folder = tmp_path / "inputs"
    folder.mkdir()

    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.parsers.base_parsers"):
        transactions = Trading212Parser.load_from_dir(folder)

    assert transactions == []
    assert "No transactions detected in directory" in caplog.text
    assert "Trading 212" in caplog.text


def test_header_only_export_warns_for_the_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A file with a header and no rows leaves the directory empty.

    `load_from_dir` suppresses the per-file warning and reports once for
    the directory, which is what stops a multi-file export warning for
    every file that happens to cover a quiet period.
    """
    folder = _prepare_files(tmp_path, {"a.csv": [HEADER_2024]})

    with caplog.at_level(logging.WARNING):
        transactions = Trading212Parser.load_from_dir(folder)

    assert transactions == []
    assert caplog.text.count("No transactions detected") == 1
    assert "in directory" in caplog.text


def test_completely_empty_file_is_rejected(tmp_path: Path) -> None:
    """A file with no header at all cannot be parsed, so it raises."""
    folder = tmp_path / "inputs"
    folder.mkdir()
    (folder / "a.csv").write_text("", encoding="utf-8")

    with pytest.raises(ParsingError) as exc:
        Trading212Parser.load_from_dir(folder)

    assert "Trading 212 CSV file is empty" in str(exc.value)


def test_empty_file_alongside_a_real_one_is_rejected(tmp_path: Path) -> None:
    """The empty file is not quietly skipped because another file parsed."""
    folder = _prepare_files(
        tmp_path, {"b.csv": _export(_trade_row("2024-01-01 10:00:00"))}
    )
    (folder / "a.csv").write_text("", encoding="utf-8")

    with pytest.raises(ParsingError) as exc:
        Trading212Parser.load_from_dir(folder)

    assert "Trading 212 CSV file is empty" in str(exc.value)
