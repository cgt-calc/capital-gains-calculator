"""Tests for no gain/no loss transfers to a spouse or civil partner.

Covers the RAW TRANSFER_TO_SPOUSE action, how a transfer is identified
against the transferor's own acquisitions, and the broker gift rows that
have to be classified before anything can be calculated.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
import logging
from typing import TYPE_CHECKING

import pytest

from cgt_calc.cli.render_text import render_text
from cgt_calc.core.calculator import CapitalGainsCalculator
from cgt_calc.core.currency_converter import CurrencyConverter
from cgt_calc.core.current_price_fetcher import CurrentPriceFetcher
from cgt_calc.core.exceptions import (
    CalculationError,
    InvalidTransactionError,
    PriceMissingError,
    QuantityNotPositiveError,
    UnclassifiedGiftError,
)
from cgt_calc.core.isin_converter import IsinConverter
from cgt_calc.core.model import ActionType, BrokerTransaction, CurrencyCode, RuleType
from cgt_calc.core.parsers.broker_registry import _transaction_sort_key
from cgt_calc.core.parsers.raw import RawParser
from cgt_calc.core.share_prices import SharePrices
from cgt_calc.core.spin_off_handler import SpinOffHandler
from tests.utils import report_text

from .calc_test_data import (
    GBP,
    split_transaction,
    transaction,
    transfer_to_spouse_transaction,
)
from .test_calc import _gbp_trade, _rename_transaction, create_calculator, get_report

if TYPE_CHECKING:
    from pathlib import Path


def test_transfer_to_spouse_from_pool_is_no_gain_no_loss() -> None:
    """A transfer to spouse leaves the Section 104 pool at base cost with nil gain."""
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                buy_day, ActionType.BUY, "BAR", 5, 5, 0, -25, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 4),
            transfer_to_spouse_transaction(transfer_day, "BAR", 2),
        ],
    )

    # Not a taxable disposal.
    assert report.total_gain() == Decimal(0)
    assert report.disposal_count == 0
    assert report.disposal_proceeds == Decimal(0)

    # Pool reduced by 4 units at the £10 average cost.
    assert calculator.portfolio["FOO"].quantity == Decimal(6)
    assert calculator.portfolio["FOO"].amount == Decimal(60)

    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    # Nothing bought that day or in the next 30, so all of it is from the pool.
    assert [e.rule_type for e in entries] == [RuleType.SECTION_104]
    assert sum((e.quantity for e in entries), Decimal(0)) == Decimal(4)
    assert sum((e.gain for e in entries), Decimal(0)) == Decimal(0)
    # £40 base cost passes to the recipient (4 units * £10 average).
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(40)

    # The second symbol transferred that day is handled independently.
    bar = report.calculation_log[transfer_day]["transfer-to-spouse$BAR"]
    assert sum((e.allowable_cost for e in bar), Decimal(0)) == Decimal(10)
    assert calculator.portfolio["BAR"].quantity == Decimal(3)


def test_a_transfer_on_6_april_belongs_to_the_year_it_starts() -> None:
    """The tax year runs from 6 April: that day's transfer is listed, 5 April's is not."""
    day_before = dt.date(2024, 4, 5)
    first_day = dt.date(2024, 4, 6)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        [
            _gbp_trade(dt.date(2024, 3, 1), ActionType.BUY, "FOO", 30, 300),
            transfer_to_spouse_transaction(day_before, "FOO", 10),
            transfer_to_spouse_transaction(first_day, "FOO", 5),
        ],
    )

    (entry,) = report.calculation_log[first_day]["transfer-to-spouse$FOO"]
    assert entry.quantity == Decimal(5)
    # Five of the twenty that 5 April left, pooled at £10 each.
    assert entry.allowable_cost == Decimal(50)
    assert "transfer-to-spouse$FOO" not in report.calculation_log.get(day_before, {})


def test_transfer_to_spouse_matches_repurchase_within_30_days() -> None:
    """A purchase within 30 days after a transfer is matched first (s106A).

    The base cost passing to the spouse is then the cost of the re-purchased
    shares, not the Section 104 average - the case a plain pool reduction gets
    wrong.
    """
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    rebuy_day = dt.date(2024, 6, 15)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 5),
            transaction(
                rebuy_day, ActionType.BUY, "FOO", 5, 12, 0, -60, CurrencyCode(GBP)
            ),
        ],
    )

    assert report.total_gain() == Decimal(0)
    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    # Matched to the £12 re-purchase, so base cost is £60 not the £50 average.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(60)
    # The original 10 @ £10 pool is left untouched by the transfer.
    assert calculator.portfolio["FOO"].quantity == Decimal(10)
    assert calculator.portfolio["FOO"].amount == Decimal(100)


def test_transfer_to_spouse_entire_holding_empties_pool() -> None:
    """Transferring the whole holding removes it from the portfolio with nil gain."""
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 10),
        ],
    )

    assert report.total_gain() == Decimal(0)
    assert calculator.portfolio["FOO"].quantity == Decimal(0)
    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(100)


def test_transfer_to_spouse_matches_same_day_acquisition() -> None:
    """A purchase on the transfer day is matched first (same day rule).

    The base cost passing to the spouse is then the cost of the shares bought
    that day, not the Section 104 average.
    """
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                transfer_day, ActionType.BUY, "FOO", 3, 20, 0, -60, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 3),
        ],
    )

    assert report.total_gain() == Decimal(0)
    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    # Matched to the £20 same-day purchase, so base cost is £60 not the £10 average.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(60)
    # The original 10 @ £10 pool is left untouched by the transfer.
    assert calculator.portfolio["FOO"].quantity == Decimal(10)
    assert calculator.portfolio["FOO"].amount == Decimal(100)


@pytest.mark.parametrize(
    "acquisition_day",
    [
        pytest.param(dt.date(2024, 6, 10), id="same-day"),
        pytest.param(dt.date(2024, 7, 9), id="within-30-days"),
    ],
)
def test_transfer_to_spouse_same_day_as_sale_is_rejected(
    acquisition_day: dt.date,
) -> None:
    """A sale and a transfer competing for the same acquisitions is unsupported."""
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(CalculationError, match="does not say how to split") as err:
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transaction(
                    event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
                ),
                transfer_to_spouse_transaction(event_day, "FOO", 2),
                transaction(
                    acquisition_day,
                    ActionType.BUY,
                    "FOO",
                    4,
                    30,
                    0,
                    -120,
                    CurrencyCode(GBP),
                ),
            ],
        )

    # The message names the clash concretely so it can be acted on.
    message = str(err.value)
    assert "sold 3 units of FOO and transferred 2" in message
    assert str(acquisition_day) in message


def test_transfer_to_spouse_same_day_as_sale_from_pool_is_allowed() -> None:
    """A sale and a transfer both drawing on the pool alone are unambiguous.

    Neither can be identified against an acquisition, so both take the same
    Section 104 average cost and the order between them cannot matter.
    """
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(event_day, "FOO", 2),
        ],
    )

    # Only the sale is taxable: £60 proceeds against a £30 allowable cost.
    assert report.disposal_count == 1
    assert report.disposal_proceeds == Decimal(60)
    assert report.total_gain() == Decimal(30)

    entries = report.calculation_log[event_day]["transfer-to-spouse$FOO"]
    # The transfer takes the same £10 average, so £20 passes to the recipient.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(20)
    assert calculator.portfolio["FOO"].quantity == Decimal(5)
    assert calculator.portfolio["FOO"].amount == Decimal(50)


def test_transfer_to_spouse_more_than_owned_is_rejected() -> None:
    """Transferring more units than held is refused."""
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(
        InvalidTransactionError, match=r"to a spouse on .*, but the holding is"
    ):
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transfer_to_spouse_transaction(transfer_day, "FOO", 11),
            ],
        )


def test_transfer_to_spouse_of_not_owned_symbol_is_rejected() -> None:
    """Transferring a symbol that was never acquired is refused."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(
        InvalidTransactionError,
        match=r"^Tried to transfer FOO to a spouse on 2024-06-10, but no FOO is held\. Check",
    ):
        get_report(
            calculator,
            [transfer_to_spouse_transaction(dt.date(2024, 6, 10), "FOO", 1)],
        )


def test_transfer_to_spouse_warns_about_the_ignored_price(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A gift has no consideration, so any price on the row is ignored."""
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with caplog.at_level(logging.WARNING, logger="cgt_calc.core.ingestion"):
        report = get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transaction(
                    transfer_day,
                    ActionType.TRANSFER_TO_SPOUSE,
                    "FOO",
                    4,
                    25,
                    0,
                    0,
                    CurrencyCode(GBP),
                ),
            ],
        )

    assert "Ignoring the price" in caplog.text
    # Still the pool average, not the £25 that was in the price column.
    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(40)


def test_transfer_to_spouse_fee_is_added_to_the_base_cost() -> None:
    """A fee is an incidental cost of the disposal, so the recipient inherits it.

    s58 fixes the consideration at the amount giving neither gain nor loss, and
    that amount has to cover the fee, so the fee ends up in the base cost the
    recipient takes on (TCGA 1992 s38(2), CG15250).
    """
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                transfer_day,
                ActionType.TRANSFER_TO_SPOUSE,
                "FOO",
                4,
                None,
                5,
                -5,
                CurrencyCode(GBP),
            ),
        ],
    )

    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    # £40 of pool cost plus the £5 fee.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(45)
    # Still no gain to the transferor.
    assert sum((e.gain for e in entries), Decimal(0)) == Decimal(0)
    assert report.total_gain() == Decimal(0)
    # The fee does not come out of the pool the transferor keeps.
    assert calculator.portfolio["FOO"].amount == Decimal(60)


def test_transfer_to_spouse_shown_in_report() -> None:
    """The text report lists each transfer with the base cost passed on.

    It also prints the exact RAW row the recipient needs.
    """
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 1000, 10, 0, -10000, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 400),
        ],
    )

    output = render_text(report)
    assert "Transferred to spouse" in output
    # Quantities are shown as entered, like the PDF, so fractions survive.
    assert f"{transfer_day}: FOO 400 units, base cost £4,000.00" in output
    assert "2024-06-10,TRANSFER_FROM_SPOUSE,FOO,400,10,0.00,GBP" in output


def test_the_pdf_names_the_rule_behind_each_part_of_a_transfer(
    tmp_path: Path,
) -> None:
    """Each part of a transfer is listed with its rule, units, cost and the pool left.

    Each holding is bought on 1 May 2024, then (TCGA 1992 s105(1)(a), s106A):

    - FOO: 40 of 100 at £10 go with nothing bought around them, all from the
      pool: £400, leaving 60 units, £600.
    - BAR: 10 bought at £25 and passed on the same day are matched to each
      other: £250, leaving the 50 units at £20, £1,000.
    - BAZ: 4 passed on 1 August are matched to the 4 bought at £13 on
      12 August: £52. The pool still gives up 4 at its £10 average, leaving
      6 units, £60; the 12 August purchase later returns those 4 units and
      their £40 to the pool.
    - QUX: 30 passed on 2 September with a £3 fee, the day 10 are bought at
      £9; 5 more are bought at £11 on 16 September. The fee is part of the
      base cost (TCGA 1992 s38(2)) and is shared between the parts by units,
      as a sale's fees are; it does not come out of the pool. 10 match the day's
      purchase: £90 + 10/30 * £3 = £91, leaving the 100 units at £8, £800.
      5 match the later purchase: £55 + 5/30 * £3 = £55.50, and take 5 * £8
      out of the pool, leaving 95 units, £760. The last 15 come from the
      pool: 15 * £8 + the remaining £1.50 of the fee = £121.50, leaving 80
      units, £640. £91 + £55.50 + £121.50 = £268 passes to the recipient.
    """
    may_1 = dt.date(2024, 5, 1)
    report = get_report(
        create_calculator(tax_year=2024, balance_check=False),
        [
            _gbp_trade(may_1, ActionType.BUY, "FOO", 100, 1000),
            _gbp_trade(may_1, ActionType.BUY, "BAR", 50, 1000),
            _gbp_trade(may_1, ActionType.BUY, "BAZ", 10, 100),
            _gbp_trade(may_1, ActionType.BUY, "QUX", 100, 800),
            transfer_to_spouse_transaction(dt.date(2024, 6, 3), "FOO", 40),
            _gbp_trade(dt.date(2024, 7, 1), ActionType.BUY, "BAR", 10, 250),
            transfer_to_spouse_transaction(dt.date(2024, 7, 1), "BAR", 10),
            transfer_to_spouse_transaction(dt.date(2024, 8, 1), "BAZ", 4),
            _gbp_trade(dt.date(2024, 8, 12), ActionType.BUY, "BAZ", 4, 52),
            _gbp_trade(dt.date(2024, 9, 2), ActionType.BUY, "QUX", 10, 90),
            transaction(
                dt.date(2024, 9, 2),
                ActionType.TRANSFER_TO_SPOUSE,
                "QUX",
                30,
                None,
                3,
                -3,
                CurrencyCode(GBP),
            ),
            _gbp_trade(dt.date(2024, 9, 16), ActionType.BUY, "QUX", 5, 55),
        ],
    )

    text = report_text(report, tmp_path)
    header = "Rule Quantity Base cost"
    left = "Number of units left in the pool:"
    assert (
        "Transferred to spouse: 40 units of FOO (no gain/no loss) "
        f"Base cost of £400.00 passes to the recipient. {header} "
        f"1. SECTION 104 40 £400.00 {left} 60, new pool cost: £600.00 (£10.00/unit)."
    ) in text
    assert (
        "Transferred to spouse: 10 units of BAR (no gain/no loss) "
        f"Base cost of £250.00 passes to the recipient. {header} "
        f"1. SAME DAY 10 £250.00 {left} 50, new pool cost: £1,000.00 (£20.00/unit)."
    ) in text
    assert (
        "Transferred to spouse: 4 units of BAZ (no gain/no loss) "
        f"Base cost of £52.00 passes to the recipient. {header} "
        "1. BED AND BREAKFAST 4 £52.00 base cost on 12 Aug 2024 "
        f"{left} 6, new pool cost: £60.00 (£10.00/unit)."
    ) in text
    assert (
        "Transferred to spouse: 30 units of QUX (no gain/no loss) "
        f"Base cost of £268.00 passes to the recipient. {header} "
        f"1. SAME DAY 10 £91.00 {left} 100, new pool cost: £800.00 (£8.00/unit). "
        "2. BED AND BREAKFAST 5 £55.50 base cost on 16 Sep 2024 "
        f"{left} 95, new pool cost: £760.00 (£8.00/unit). "
        f"3. SECTION 104 15 £121.50 {left} 80, new pool cost: £640.00 (£8.00/unit)."
    ) in text


def test_unclassified_gift_is_rejected_with_instructions() -> None:
    """A broker gift with no classification refuses and says how to fix it."""
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(UnclassifiedGiftError) as err:
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transaction(
                    gift_day,
                    ActionType.UNCLASSIFIED_GIFT,
                    "FOO",
                    4,
                    currency=CurrencyCode(GBP),
                ),
            ],
        )

    message = str(err.value)
    # The exact RAW line to paste, so the fix is mechanical. The run reads
    # no RAW file, so the line goes in a new one under the header it needs,
    # and no row in a RAW file can have been meant for this gift.
    assert (
        "Put this line in a CSV under the header line "
        "date,action,symbol,quantity,price,fees,currency and pass it with "
        "--raw-file alongside the file you already use, and the gift is then "
        "taken as accounted for:\n"
        "  2024-06-10,TRANSFER_TO_SPOUSE,FOO,4,0.00,0.00,GBP\n"
    ) in message
    assert "If your RAW file already has" not in message
    # A RAW header can list its columns in any order, so the line's order is
    # given, with how to fit it into a file whose header has another.
    assert (
        "\n\nThe lines above give their values in the order "
        "date,action,symbol,quantity,price,fees,currency. If your RAW file's "
        "header lists its columns in another order, or also has broker or "
        "replaces, put each value under its column in that order, with a blank "
        "cell for each column a line does not use.\n\n"
    ) in message
    # Both outcomes are named, so a non-spouse gift is not quietly treated as one.
    assert "spouse or civil partner" in message
    assert "disposal at market value" in message


def test_gift_matched_by_transfer_to_spouse_is_accounted_for() -> None:
    """A matching transfer row classifies the gift, which is then not counted twice."""
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                gift_day,
                ActionType.UNCLASSIFIED_GIFT,
                "FOO",
                4,
                currency=CurrencyCode(GBP),
            ),
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
        ],
    )

    assert report.total_gain() == Decimal(0)
    # Four units left once, not twice: the broker row is redundant, not extra.
    assert calculator.portfolio["FOO"].quantity == Decimal(6)
    assert calculator.portfolio["FOO"].amount == Decimal(60)
    entries = report.calculation_log[gift_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(40)


@pytest.mark.parametrize("gifts_to_spouse", [False, True])
def test_gift_with_mismatched_transfer_is_rejected(gifts_to_spouse: bool) -> None:
    """A transfer row that does not match the gift does not classify it.

    `--gifts-to-spouse` does not rescue the gift either. The broker says 4
    left that day and the row says 3, and the option says only who received
    them. Promoting the gift beside the row would take 7 from the pool when
    one of the two counts is more likely a typing mistake.
    """
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=gifts_to_spouse
    )
    with pytest.raises(
        UnclassifiedGiftError, match="a gift of 4 units of FOO on 2024-06-10"
    ):
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transaction(
                    gift_day,
                    ActionType.UNCLASSIFIED_GIFT,
                    "FOO",
                    4,
                    currency=CurrencyCode(GBP),
                ),
                # Same day and symbol, different quantity.
                transfer_to_spouse_transaction(gift_day, "FOO", 3),
            ],
        )


def test_a_gift_refusal_names_only_the_row_no_gift_takes(tmp_path: Path) -> None:
    """Of the day's RAW rows, the refusal names only the one no gift takes.

    The broker reports gifts of 4 and 5 FOO and the RAW file has rows of 3
    and 5. The gift of 5 takes the row of 5, so the row of 3 is the only one
    left over, and its count is the likely mistake for the gift of 4. Naming
    the row of 5 as well would send the user to correct a row that is right.
    """
    gift_day = dt.date(2024, 6, 10)
    raw_file = tmp_path / "transfers.csv"
    raw_file.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2024-06-10,TRANSFER_TO_SPOUSE,FOO,3,0.00,0.00,GBP\n"
        "2024-06-10,TRANSFER_TO_SPOUSE,FOO,5,0.00,0.00,GBP\n",
        encoding="utf-8",
    )
    with pytest.raises(UnclassifiedGiftError) as err:
        get_report(
            create_calculator(tax_year=2024, balance_check=False),
            [
                transaction(
                    dt.date(2024, 6, 1),
                    ActionType.BUY,
                    "FOO",
                    20,
                    10,
                    0,
                    -200,
                    CurrencyCode(GBP),
                ),
                _gift(gift_day, 4),
                _gift(gift_day, 5),
                *RawParser().load_from_file(raw_file),
            ],
        )

    message = str(err.value)
    assert "a gift of 4 units of FOO on 2024-06-10" in message
    assert (
        "Your RAW file has a TRANSFER_TO_SPOUSE row with quantity 3 for FOO on "
        "2024-06-10 that no reported gift accounts for."
    ) in message
    assert "quantity 5" not in message


def test_a_gift_refusal_names_a_row_with_no_quantity(tmp_path: Path) -> None:
    """A row left with a blank quantity is named too, with both counts offered.

    The gift was printed before a split, so it is 2 or 40 FOO. The day's RAW
    row leaves the quantity blank, so it matches neither, and the refusal
    names it as having none and offers both counts the gift could be.
    """
    gift_day = dt.date(2024, 6, 10)
    raw_file = tmp_path / "transfers.csv"
    raw_file.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2024-06-10,TRANSFER_TO_SPOUSE,FOO,,0.00,0.00,GBP\n",
        encoding="utf-8",
    )
    with pytest.raises(UnclassifiedGiftError) as err:
        get_report(
            create_calculator(tax_year=2024, balance_check=False),
            [_gift(gift_day, 2, Decimal(40)), *RawParser().load_from_file(raw_file)],
        )

    assert (
        "Your RAW file has a TRANSFER_TO_SPOUSE row with no quantity for FOO on "
        "2024-06-10 that no reported gift accounts for. If that row is meant for "
        "this gift, correct its quantity to 2 or 40 instead of adding a line, or "
        "cgt-calc counts both."
    ) in str(err.value)


def test_a_gift_refusal_names_the_first_gift_and_every_row_left_over(
    tmp_path: Path,
) -> None:
    """With two gifts and two rows unmatched, the first gift and both rows are named.

    The broker reports gifts of 4 and then 6 FOO and the RAW file has rows of
    3 and 5. Neither row matches either gift, so the refusal names the first
    gift, as it did before it named rows, and both rows, since either could be
    the one mistyped for the gift of 4.
    """
    gift_day = dt.date(2024, 6, 10)
    raw_file = tmp_path / "transfers.csv"
    raw_file.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2024-06-10,TRANSFER_TO_SPOUSE,FOO,3,0.00,0.00,GBP\n"
        "2024-06-10,TRANSFER_TO_SPOUSE,FOO,5,0.00,0.00,GBP\n",
        encoding="utf-8",
    )
    with pytest.raises(UnclassifiedGiftError) as err:
        get_report(
            create_calculator(tax_year=2024, balance_check=False),
            [
                transaction(
                    dt.date(2024, 6, 1),
                    ActionType.BUY,
                    "FOO",
                    20,
                    10,
                    0,
                    -200,
                    CurrencyCode(GBP),
                ),
                _gift(gift_day, 4),
                _gift(gift_day, 6),
                *RawParser().load_from_file(raw_file),
            ],
        )

    message = str(err.value)
    assert "a gift of 4 units of FOO on 2024-06-10" in message
    assert (
        "Your RAW file has a TRANSFER_TO_SPOUSE row with quantity 3 and a "
        "TRANSFER_TO_SPOUSE row with quantity 5 for FOO on 2024-06-10 that no "
        "reported gift accounts for. If one of those rows is meant for this gift, "
        "correct its quantity to 4 instead of adding a line, or cgt-calc counts "
        "both."
    ) in message


@pytest.mark.parametrize("gifts_to_spouse", [False, True])
def test_a_separate_transfer_beside_a_classified_gift_is_kept(
    gifts_to_spouse: bool,
) -> None:
    """A RAW row beside the one that classifies a gift is a transfer of its own.

    The broker reports a gift of 4 FOO and the RAW file has rows of 4 and 3
    that day. The row of 4 classifies the gift and the row of 3 is a separate
    transfer, with or without --gifts-to-spouse. 10 units bought for £100
    cost £10 each, so 4 + 3 = 7 leave with £70 of that cost and 10 - 7 = 3
    stay, costing £30.
    """
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=gifts_to_spouse
    )
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            _gift(gift_day, 4),
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
            transfer_to_spouse_transaction(gift_day, "FOO", 3),
        ],
    )

    entries = report.calculation_log[gift_day]["transfer-to-spouse$FOO"]
    assert sum((e.quantity for e in entries), Decimal(0)) == Decimal(7)
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(70)
    assert calculator.portfolio["FOO"].quantity == Decimal(3)
    assert calculator.portfolio["FOO"].amount == Decimal(30)


def test_transfer_to_spouse_without_quantity_is_rejected() -> None:
    """A transfer row has to say how many units moved."""
    buy_day = dt.date(2024, 6, 1)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(QuantityNotPositiveError):
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transfer_to_spouse_transaction(dt.date(2024, 6, 10), "FOO", 0),
            ],
        )


def test_gift_without_quantity_is_rejected() -> None:
    """A gift row with no quantity is refused before asking who received it."""
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(QuantityNotPositiveError):
        get_report(
            calculator,
            [
                transaction(
                    dt.date(2024, 6, 10),
                    ActionType.UNCLASSIFIED_GIFT,
                    "FOO",
                    0,
                    currency=CurrencyCode(GBP),
                )
            ],
        )


def test_transfer_to_spouse_reserves_its_share_of_a_same_day_acquisition() -> None:
    """An earlier sale cannot bed-and-breakfast shares a later transfer will claim.

    The transfer is same-day with the repurchase, and the same-day rule beats
    bed and breakfast, so the sale has to leave those shares alone or they get
    counted twice.
    """
    buy_day = dt.date(2024, 6, 1)
    sell_day = dt.date(2024, 6, 10)
    rebuy_day = dt.date(2024, 6, 15)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                sell_day, ActionType.SELL, "FOO", 5, 20, 0, 100, CurrencyCode(GBP)
            ),
            transaction(
                rebuy_day, ActionType.BUY, "FOO", 5, 30, 0, -150, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(rebuy_day, "FOO", 5),
        ],
    )

    # The sale falls through to the pool at £10 rather than matching the £30
    # repurchase, so the gain is £100 - £50 rather than £100 - £150.
    assert report.total_gain() == Decimal(50)
    sale = report.calculation_log[sell_day]["sell$FOO"]
    assert all(e.rule_type is RuleType.SECTION_104 for e in sale)
    # The transfer takes the repurchase under the same-day rule.
    entries = report.calculation_log[rebuy_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(150)
    assert calculator.portfolio["FOO"].quantity == Decimal(5)
    assert calculator.portfolio["FOO"].amount == Decimal(50)


def test_transfer_to_spouse_after_a_spin_off_takes_the_apportioned_cost() -> None:
    """A spin-off before the transfer has already moved part of the cost away.

    FOO keeps 90% of its £1,000 at the spin-off, so the 50 units transferred
    carry £450, and the spin-off is recorded under its own date.
    """
    buy_day = dt.date(2024, 4, 10)
    spin_off_day = dt.date(2024, 5, 5)
    transfer_day = dt.date(2024, 6, 10)
    currency_converter = CurrencyConverter(None, {})
    spin_off_handler = SpinOffHandler()
    spin_off_handler.cache = {"BAR": "FOO"}
    calculator = CapitalGainsCalculator(
        2024,
        currency_converter,
        IsinConverter(),
        CurrentPriceFetcher(
            currency_converter,
            {},
            {
                "FOO": {spin_off_day: Decimal(90)},
                "BAR": {spin_off_day: Decimal(10)},
            },
        ),
        spin_off_handler,
        SharePrices(),
        interest_fund_tickers=[],
        balance_check=False,
    )
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 100, 10, 0, -1000, CurrencyCode(GBP)
            ),
            transaction(
                spin_off_day,
                ActionType.SPIN_OFF,
                "BAR",
                100,
                10,
                0,
                currency=CurrencyCode(GBP),
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 50),
        ],
    )

    assert report.total_gain() == Decimal(0)
    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(450)
    (spin_off_entry,) = report.calculation_log[spin_off_day]["spin-off$FOO"]
    assert spin_off_entry.rule_type is RuleType.SPIN_OFF
    assert spin_off_entry.new_pool_cost == Decimal(900)
    assert calculator.portfolio["BAR"].amount == Decimal(100)


def test_transfer_to_spouse_before_the_tax_year_still_reduces_the_pool() -> None:
    """A historical transfer shapes the pool without appearing in the report.

    The whole history is walked to build the pool, but only events inside the
    reported period belong in the calculations.
    """
    buy_day = dt.date(2022, 5, 1)
    transfer_day = dt.date(2022, 6, 10)
    sell_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 4),
            transaction(
                sell_day, ActionType.SELL, "FOO", 6, 20, 0, 120, CurrencyCode(GBP)
            ),
        ],
    )

    assert transfer_day not in report.calculation_log
    # The pool lost 4 units at £10, so the later sale has a £60 allowable cost.
    assert report.disposal_count == 1
    assert report.total_gain() == Decimal(60)


def test_disposal_is_not_matched_against_a_same_day_split() -> None:
    """A split is not an acquisition, so it cannot be matched on the same day.

    TCGA 1992 s127 treats the new shares as acquired when the original ones
    were (CG51805). Matching against them would give the disposal their nil
    cost and leave the whole pool cost behind on fewer shares.
    """
    buy_day = dt.date(2024, 6, 1)
    split_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            split_transaction(split_day, "FOO", 10),
            transaction(
                split_day, ActionType.SELL, "FOO", 4, 12, 0, 48, CurrencyCode(GBP)
            ),
        ],
    )

    entries = report.calculation_log[split_day]["sell$FOO"]
    assert all(e.rule_type is RuleType.SECTION_104 for e in entries)
    # 20 units hold £100, so 4 of them cost £20, not £0.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(20)
    assert report.total_gain() == Decimal(28)
    assert calculator.portfolio["FOO"].amount == Decimal(80)


def test_transfer_to_spouse_is_not_matched_against_a_same_day_split() -> None:
    """The same, for a transfer: the recipient must not inherit a nil base cost."""
    buy_day = dt.date(2024, 6, 1)
    split_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            split_transaction(split_day, "FOO", 10),
            transfer_to_spouse_transaction(split_day, "FOO", 4),
        ],
    )

    entries = report.calculation_log[split_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(20)
    assert calculator.portfolio["FOO"].quantity == Decimal(16)
    assert calculator.portfolio["FOO"].amount == Decimal(80)


@pytest.mark.parametrize("confirmed", [Decimal(2), Decimal(40)])
def test_either_reading_of_an_ambiguous_gift_settles_it(confirmed: Decimal) -> None:
    """The row the user confirms settles the share count as well as who got them.

    A gift printed before a split could state either count, so the tool cannot
    pick. Whichever the user confirms from a statement is accepted.
    """
    gift_day = dt.date(2024, 6, 10)
    gift = BrokerTransaction(
        date=gift_day,
        action=ActionType.UNCLASSIFIED_GIFT,
        symbol="FOO",
        description="",
        quantity=Decimal(2),
        price=None,
        fees=Decimal(0),
        amount=Decimal(0),
        currency=CurrencyCode(GBP),
        broker="Testing",
        ambiguous_quantity=Decimal(40),
    )
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                100,
                10,
                0,
                -1000,
                CurrencyCode(GBP),
            ),
            gift,
            transfer_to_spouse_transaction(gift_day, "FOO", float(confirmed)),
        ],
    )

    entries = report.calculation_log[gift_day]["transfer-to-spouse$FOO"]
    assert sum((e.quantity for e in entries), Decimal(0)) == confirmed
    assert calculator.portfolio["FOO"].quantity == Decimal(100) - confirmed


@pytest.mark.parametrize(
    ("gifts_to_spouse", "with_raw_file"),
    [
        pytest.param(False, False, id="no RAW file"),
        pytest.param(True, False, id="no RAW file, --gifts-to-spouse"),
        pytest.param(False, True, id="RAW file"),
    ],
)
def test_ambiguous_gift_error_offers_both_readings(
    tmp_path: Path, gifts_to_spouse: bool, with_raw_file: bool
) -> None:
    """Unresolved, the error shows both rows rather than guessing one.

    `--gifts-to-spouse` says who received the shares, not how many left, so
    it leaves this refusal in place. cgt-calc reads one RAW file, so a run
    that reads one, here for an unrelated purchase, is told to add the line
    there.
    """
    gift_day = dt.date(2024, 6, 10)
    gift = BrokerTransaction(
        date=gift_day,
        action=ActionType.UNCLASSIFIED_GIFT,
        symbol="FOO",
        description="",
        quantity=Decimal(2),
        price=None,
        fees=Decimal(0),
        amount=Decimal(0),
        currency=CurrencyCode(GBP),
        broker="Testing",
        ambiguous_quantity=Decimal(40),
    )
    history: list[BrokerTransaction] = [gift]
    raw_file = tmp_path / "purchases.csv"
    if with_raw_file:
        raw_file.write_text(
            "date,action,symbol,quantity,price,fees,currency\n"
            "2024-06-01,BUY,BAR,1,1.00,0.00,GBP\n",
            encoding="utf-8",
        )
        history += RawParser().load_from_file(raw_file)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=gifts_to_spouse
    )
    with pytest.raises(UnclassifiedGiftError) as err:
        get_report(calculator, history)

    message = str(err.value)
    if with_raw_file:
        assert (
            f"You record that by adding a line to your RAW file ({raw_file}).\n"
            in message
        )
    else:
        assert (
            "You record that by putting a line in a CSV under the header line "
            "date,action,symbol,quantity,price,fees,currency and passing it "
            "with --raw-file alongside the file you already use.\n"
        ) in message
    # Only a RAW file can hold a row mistyped for either count.
    assert (
        "If your RAW file already has a row meant for this gift" in message
    ) == with_raw_file
    assert "2024-06-10,TRANSFER_TO_SPOUSE,FOO,2,0.00,0.00,GBP" in message
    assert "2024-06-10,TRANSFER_TO_SPOUSE,FOO,40,0.00,0.00,GBP" in message


def test_a_certain_gift_is_not_stranded_by_an_uncertain_one() -> None:
    """A gift with one possible count must not lose its row to one with two.

    Taking rows in input order let the ambiguous gift claim the 2 that the
    unambiguous one had no alternative to, and the run failed with both rows
    present and correct.
    """
    gift_day = dt.date(2024, 6, 10)

    def gift(quantity: int, ambiguous: Decimal | None = None) -> BrokerTransaction:
        return BrokerTransaction(
            date=gift_day,
            action=ActionType.UNCLASSIFIED_GIFT,
            symbol="FOO",
            description="",
            quantity=Decimal(quantity),
            price=None,
            fees=Decimal(0),
            amount=Decimal(0),
            currency=CurrencyCode(GBP),
            broker="Testing",
            ambiguous_quantity=ambiguous,
        )

    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                100,
                10,
                0,
                -1000,
                CurrencyCode(GBP),
            ),
            gift(2, Decimal(40)),
            gift(2),
            transfer_to_spouse_transaction(gift_day, "FOO", 40),
            transfer_to_spouse_transaction(gift_day, "FOO", 2),
        ],
    )

    assert report.total_gain() == Decimal(0)
    # Both gifts accounted for: 40 and 2 left the pool of 100.
    assert calculator.portfolio["FOO"].quantity == Decimal(58)


def _gift(
    day: dt.date, quantity: int, ambiguous: Decimal | None = None
) -> BrokerTransaction:
    return BrokerTransaction(
        date=day,
        action=ActionType.UNCLASSIFIED_GIFT,
        symbol="FOO",
        description="",
        quantity=Decimal(quantity),
        price=None,
        fees=Decimal(0),
        amount=Decimal(0),
        currency=CurrencyCode(GBP),
        broker="Testing",
        ambiguous_quantity=ambiguous,
    )


def test_two_uncertain_gifts_are_read_the_way_that_fits_both() -> None:
    """Which reading each gift takes is settled for the day, not one by one.

    Read first come, first served, the 20-or-400 gift takes the 20 row and
    the 1-or-20 gift is stranded, although 400 and 20 fit them perfectly.
    """
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                1000,
                10,
                0,
                -10000,
                CurrencyCode(GBP),
            ),
            _gift(gift_day, 20, Decimal(400)),
            _gift(gift_day, 1, Decimal(20)),
            transfer_to_spouse_transaction(gift_day, "FOO", 400),
            transfer_to_spouse_transaction(gift_day, "FOO", 20),
        ],
    )

    assert report.total_gain() == Decimal(0)
    assert calculator.portfolio["FOO"].quantity == Decimal(580)


def test_gifts_no_reading_can_satisfy_still_name_the_one_left_out() -> None:
    """When no way of reading the day fits, the gift without a row is named."""
    gift_day = dt.date(2024, 6, 10)
    with pytest.raises(UnclassifiedGiftError) as err:
        get_report(
            create_calculator(tax_year=2024, balance_check=False),
            [
                transaction(
                    dt.date(2024, 6, 1),
                    ActionType.BUY,
                    "FOO",
                    1000,
                    10,
                    0,
                    -10000,
                    CurrencyCode(GBP),
                ),
                _gift(gift_day, 20, Decimal(400)),
                _gift(gift_day, 20, Decimal(400)),
                # One row between two gifts that both need one.
                transfer_to_spouse_transaction(gift_day, "FOO", 20),
            ],
        )

    message = str(err.value)
    assert "2024-06-10,TRANSFER_TO_SPOUSE,FOO,20,0.00,0.00,GBP" in message
    assert "2024-06-10,TRANSFER_TO_SPOUSE,FOO,400,0.00,0.00,GBP" in message


def test_each_gift_needs_its_own_classification() -> None:
    """Two gifts of the same shares on one day are not settled by one row."""
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(UnclassifiedGiftError):
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 20, 10, 0, -200, CurrencyCode(GBP)
                ),
                transaction(
                    gift_day,
                    ActionType.UNCLASSIFIED_GIFT,
                    "FOO",
                    4,
                    currency=CurrencyCode(GBP),
                ),
                transaction(
                    gift_day,
                    ActionType.UNCLASSIFIED_GIFT,
                    "FOO",
                    4,
                    currency=CurrencyCode(GBP),
                ),
                transfer_to_spouse_transaction(gift_day, "FOO", 4),
            ],
        )


def test_two_gifts_are_settled_by_two_classifications() -> None:
    """Matching one row per gift accounts for both."""
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 20, 10, 0, -200, CurrencyCode(GBP)
            ),
            transaction(
                gift_day,
                ActionType.UNCLASSIFIED_GIFT,
                "FOO",
                4,
                currency=CurrencyCode(GBP),
            ),
            transaction(
                gift_day,
                ActionType.UNCLASSIFIED_GIFT,
                "FOO",
                4,
                currency=CurrencyCode(GBP),
            ),
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
        ],
    )

    assert report.total_gain() == Decimal(0)
    # Both transfers left the pool: 20 - 8.
    assert calculator.portfolio["FOO"].quantity == Decimal(12)
    assert calculator.portfolio["FOO"].amount == Decimal(120)


def test_transfer_to_spouse_sorts_after_a_same_day_acquisition() -> None:
    """A hand-written transfer must not be read before the buy it depends on.

    Transfers come from a RAW file while the shares come from a broker export,
    and parsers merge in registry order, so without this the transfer is
    validated first and fails as nothing held.
    """
    day = dt.date(2024, 6, 10)
    buy = transaction(day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP))
    transfer = transfer_to_spouse_transaction(day, "FOO", 4)

    # Worst case: the transfer is read first, as a RAW file would give it.
    report = get_report(
        create_calculator(tax_year=2024, balance_check=False),
        sorted([transfer, buy], key=_transaction_sort_key),
    )

    entries = report.calculation_log[day]["transfer-to-spouse$FOO"]
    assert sum((e.quantity for e in entries), Decimal(0)) == Decimal(4)


def test_management_fee_is_not_a_contended_acquisition() -> None:
    """A fee buys no shares, so it cannot be something two disposals fight over.

    Fees are recorded in the acquisition list with a cost and no quantity, so
    a naive "has a cost" test mistakes one for a purchase.
    """
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    fee_day = dt.date(2024, 6, 20)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(event_day, "FOO", 2),
            transaction(
                fee_day, ActionType.FEE, "FOO", None, None, 0, -1, CurrencyCode(GBP)
            ),
        ],
    )

    assert report.total_gain() == Decimal(30)
    entries = report.calculation_log[event_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(20)


def test_fractional_transfer_keeps_its_units_in_the_report() -> None:
    """Rounding to two places would report a real transfer as zero units."""
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    report = get_report(
        create_calculator(tax_year=2024, balance_check=False),
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 0.001),
        ],
    )

    assert "FOO 0.001 units" in render_text(report)


def test_split_shares_do_not_dilute_a_same_day_purchase() -> None:
    """A split on the day of a purchase must not spread its cost over free shares.

    Both land in the acquisition list for the day, so treating the total as one
    acquisition prices the purchase across shares that cost nothing.
    """
    day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                10,
                10,
                0,
                -100,
                CurrencyCode(GBP),
            ),
            split_transaction(day, "FOO", 10),
            transaction(day, ActionType.BUY, "FOO", 5, 20, 0, -100, CurrencyCode(GBP)),
            transfer_to_spouse_transaction(day, "FOO", 5),
        ],
    )

    entries = report.calculation_log[day]["transfer-to-spouse$FOO"]
    # The five shares bought that day cost £100, and that is what is passed on.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(100)
    # 10 original plus 10 free shares, still holding the original £100.
    assert calculator.portfolio["FOO"].quantity == Decimal(20)
    assert calculator.portfolio["FOO"].amount == Decimal(100)


def test_transfer_reservation_survives_a_split_before_the_repurchase() -> None:
    """Reservations are counted in the acquisition's units, not the disposal's.

    A split between an earlier sale and the repurchase means the two are
    counted differently; subtracting one from the other unconverted drove the
    available quantity negative.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                10,
                10,
                0,
                -100,
                CurrencyCode(GBP),
            ),
            transaction(
                dt.date(2024, 6, 5),
                ActionType.SELL,
                "FOO",
                4,
                15,
                0,
                60,
                CurrencyCode(GBP),
            ),
            split_transaction(dt.date(2024, 6, 8), "FOO", 6),
            transaction(
                dt.date(2024, 6, 12),
                ActionType.BUY,
                "FOO",
                10,
                5,
                0,
                -50,
                CurrencyCode(GBP),
            ),
            transfer_to_spouse_transaction(dt.date(2024, 6, 12), "FOO", 6),
        ],
    )

    assert report.disposal_count == 1
    assert report.total_gain() == Decimal(20)


def test_fully_matched_acquisition_is_not_contended() -> None:
    """An acquisition its own day's sale consumes cannot reach an earlier day."""
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    later = dt.date(2024, 6, 15)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 20, 10, 0, -200, CurrencyCode(GBP)
            ),
            transaction(
                event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(event_day, "FOO", 2),
            transaction(
                later, ActionType.BUY, "FOO", 4, 30, 0, -120, CurrencyCode(GBP)
            ),
            transaction(
                later, ActionType.SELL, "FOO", 4, 31, 0, 124, CurrencyCode(GBP)
            ),
        ],
    )

    # £30 on the 10th (3 units at £10 cost) plus £4 on the 15th.
    assert report.total_gain() == Decimal(34)


def test_acquisition_an_earlier_disposal_took_is_not_contended() -> None:
    """A settled bed and breakfast match leaves nothing to argue over.

    The 5 June sale takes the whole 15 June purchase, so neither the sale nor
    the transfer on 10 June can reach it and both fall to the pool.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                20,
                10,
                0,
                -200,
                CurrencyCode(GBP),
            ),
            transaction(
                dt.date(2024, 6, 5),
                ActionType.SELL,
                "FOO",
                4,
                15,
                0,
                60,
                CurrencyCode(GBP),
            ),
            transaction(
                dt.date(2024, 6, 10),
                ActionType.SELL,
                "FOO",
                3,
                20,
                0,
                60,
                CurrencyCode(GBP),
            ),
            transfer_to_spouse_transaction(dt.date(2024, 6, 10), "FOO", 2),
            transaction(
                dt.date(2024, 6, 15),
                ActionType.BUY,
                "FOO",
                4,
                30,
                0,
                -120,
                CurrencyCode(GBP),
            ),
        ],
    )

    # £60 loss bed-and-breakfasted on 5 June, £30 gain from the pool on the 10th.
    assert report.total_gain() == Decimal(-30)
    entries = report.calculation_log[dt.date(2024, 6, 10)]["transfer-to-spouse$FOO"]
    assert [e.rule_type for e in entries] == [RuleType.SECTION_104]


def test_same_day_sale_and_transfer_after_a_split_is_allowed() -> None:
    """A split is not an acquisition a sale and a transfer can contend over.

    It hands over shares for free, so the B&B rule skips it and neither
    disposal can be identified against it. Both fall through to the pool.
    """
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    split_day = dt.date(2024, 6, 15)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
            ),
            transfer_to_spouse_transaction(event_day, "FOO", 2),
            split_transaction(split_day, "FOO", 5),
        ],
    )

    entries = report.calculation_log[event_day]["transfer-to-spouse$FOO"]
    # Straight out of the pool at the £10 average.
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(20)


def test_same_day_sale_and_transfer_message_caps_the_dates_it_lists() -> None:
    """Too many contended acquisitions are summarised rather than all listed."""
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)
    rebuys = [
        transaction(
            event_day + dt.timedelta(days=offset),
            ActionType.BUY,
            "FOO",
            1,
            30,
            0,
            -30,
            CurrencyCode(GBP),
        )
        for offset in (1, 2, 3, 4)
    ]
    with pytest.raises(CalculationError) as err:
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
                ),
                transaction(
                    event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
                ),
                transfer_to_spouse_transaction(event_day, "FOO", 2),
                *rebuys,
            ],
        )

    message = str(err.value)
    assert "2024-06-11, 2024-06-12, 2024-06-13 and 1 more" in message


def test_transfer_fee_does_not_move_the_cash_balance() -> None:
    """A hand-written transfer row has no funded ledger to charge the fee to.

    RAW rows come in under their own broker, so charging the fee there drives
    that balance straight below zero and trips the balance check.
    """
    buy_day = dt.date(2024, 6, 1)
    transfer_day = dt.date(2024, 6, 10)
    transfer = BrokerTransaction(
        date=transfer_day,
        action=ActionType.TRANSFER_TO_SPOUSE,
        symbol="FOO",
        description="",
        quantity=Decimal(4),
        price=Decimal(0),
        fees=Decimal(5),
        amount=Decimal(-5),
        currency=CurrencyCode(GBP),
        broker="Unknown",
    )
    calculator = create_calculator(tax_year=2024)
    report = get_report(
        calculator,
        [
            transaction(
                buy_day,
                ActionType.TRANSFER,
                None,
                None,
                None,
                0,
                200,
                CurrencyCode(GBP),
            ),
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transfer,
        ],
    )

    # The fee still reaches the recipient's base cost: £40 of pool plus £5.
    entries = report.calculation_log[transfer_day]["transfer-to-spouse$FOO"]
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(45)


def test_transfer_from_spouse_enters_the_pool_at_the_given_cost() -> None:
    """The shares arrive at the base cost stated, with no cash paid for them.

    The balance check is on and the account is never funded: nothing was
    bought, so there is nothing for the check to find.
    """
    arrival = dt.date(2024, 6, 15)
    sale = dt.date(2024, 9, 1)
    calculator = create_calculator(tax_year=2024)
    report = get_report(
        calculator,
        [
            transaction(
                arrival,
                ActionType.TRANSFER_FROM_SPOUSE,
                "FOO",
                40,
                10,
                0,
                None,
                CurrencyCode(GBP),
            ),
            transaction(
                sale, ActionType.SELL, "FOO", 40, 20, 0, 800, CurrencyCode(GBP)
            ),
        ],
    )

    # £800 proceeds against the £400 the shares arrived with.
    assert report.disposal_count == 1
    assert report.allowable_costs == Decimal(400)
    assert report.total_gain() == Decimal(400)


def test_transfer_from_spouse_needs_the_cost() -> None:
    """The price column is the whole point of the row; it cannot be blank."""
    with pytest.raises(PriceMissingError):
        get_report(
            create_calculator(tax_year=2024, balance_check=False),
            [
                transaction(
                    dt.date(2024, 6, 15),
                    ActionType.TRANSFER_FROM_SPOUSE,
                    "FOO",
                    40,
                    None,
                    0,
                    None,
                    CurrencyCode(GBP),
                ),
            ],
        )


def test_transfer_from_spouse_sorts_before_a_same_day_sale() -> None:
    """Shares sold on the day they arrive must be read as arriving first."""
    day = dt.date(2024, 6, 15)
    sale = transaction(day, ActionType.SELL, "FOO", 40, 20, 0, 800, CurrencyCode(GBP))
    arrival = transaction(
        day,
        ActionType.TRANSFER_FROM_SPOUSE,
        "FOO",
        40,
        10,
        0,
        None,
        CurrencyCode(GBP),
    )

    report = get_report(
        create_calculator(tax_year=2024, balance_check=False),
        sorted([sale, arrival], key=_transaction_sort_key),
    )

    assert report.total_gain() == Decimal(400)


def test_hand_over_row_round_trips_through_the_raw_parser(tmp_path: Path) -> None:
    """What the transferor's report prints is exactly what the recipient reads.

    The report gives the header line that starts a new RAW file and the row
    to go under it, and those two lines alone make a file the recipient can
    read. A pool of 15 shares costing £155 gives 3 of them a base cost of
    £31, and £31 over 3 shares does not terminate. The row still has to
    reproduce £31 once parsed and pooled, with nothing rounded away on the way.
    """
    transfer_day = dt.date(2024, 6, 10)
    sender = get_report(
        create_calculator(tax_year=2024, balance_check=False),
        [
            transaction(
                dt.date(2024, 6, 1),
                ActionType.BUY,
                "FOO",
                10,
                10,
                0,
                -100,
                CurrencyCode(GBP),
            ),
            transaction(
                dt.date(2024, 6, 2),
                ActionType.BUY,
                "FOO",
                5,
                11,
                0,
                -55,
                CurrencyCode(GBP),
            ),
            transfer_to_spouse_transaction(transfer_day, "FOO", 3),
        ],
    )
    lines = [line.strip() for line in render_text(sender).splitlines()]
    (intro,) = (
        index
        for index, line in enumerate(lines)
        if line.endswith("A new RAW file starts with this header line:")
    )
    header = lines[intro + 1]
    row = next(line for line in lines if "TRANSFER_FROM_SPOUSE" in line)
    raw_file = tmp_path / "transfers.csv"
    raw_file.write_text(f"{header}\n{row}\n")

    (arrival,) = RawParser().load_from_file(raw_file)
    recipient = get_report(
        create_calculator(tax_year=2024),
        [
            arrival,
            transaction(
                dt.date(2024, 9, 1),
                ActionType.SELL,
                "FOO",
                3,
                20,
                0,
                60,
                CurrencyCode(GBP),
            ),
        ],
    )

    assert arrival.action is ActionType.TRANSFER_FROM_SPOUSE
    assert arrival.quantity == Decimal(3)
    assert recipient.allowable_costs == Decimal(31)
    assert recipient.total_gain() == Decimal(29)


def test_transfer_to_spouse_on_the_day_of_a_rename() -> None:
    """The pool is under the new name by the time a transfer is recorded.

    Transfers are the last thing a day does, after its renames have been
    applied, so the holding is already where the rename left it and the
    literal ticker on the row is the one that holds it.
    """
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "OLD", 100, 10, 0, -1000, CurrencyCode(GBP)
            ),
            _rename_transaction(rename_day, "OLD", "NEW"),
            transfer_to_spouse_transaction(rename_day, "NEW", 30),
        ],
    )

    (entry,) = report.calculation_log[rename_day]["transfer-to-spouse$NEW"]
    assert entry.rule_type is RuleType.SECTION_104
    assert entry.quantity == Decimal(30)
    assert entry.allowable_cost == Decimal(300)
    assert report.total_gain() == Decimal(0)
    assert calculator.portfolio["NEW"].quantity == Decimal(70)
    assert calculator.portfolio["NEW"].amount == Decimal(700)


@pytest.mark.parametrize("spelling", ["OLD", "NEW"])
def test_transfer_to_spouse_matches_the_day_s_purchase_across_a_rename(
    spelling: str,
) -> None:
    """The same-day rule reaches the purchase under the holding's other name.

    A transfer to a spouse is a disposal (TCGA 1992 s58) and is identified
    like one, so the day's purchase is matched first (s105(1)(a), CG51560).
    A rename recorded that day means the purchase can be written under either
    ticker, and the transfer under either, without changing what was
    transferred.
    """
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "OLD", 100, 10, 0, -1000, CurrencyCode(GBP)
            ),
            transaction(
                rename_day, ActionType.BUY, "OLD", 50, 15, 0, -750, CurrencyCode(GBP)
            ),
            # The first pass reads the day in row order, so a transfer under
            # the name a rename has yet to create has to follow that rename,
            # and one under the name it retires has to come first.
            *(
                [
                    _rename_transaction(rename_day, "OLD", "NEW"),
                    transfer_to_spouse_transaction(rename_day, spelling, 50),
                ]
                if spelling == "NEW"
                else [
                    transfer_to_spouse_transaction(rename_day, spelling, 50),
                    _rename_transaction(rename_day, "OLD", "NEW"),
                ]
            ),
        ],
    )

    (entry,) = report.calculation_log[rename_day][f"transfer-to-spouse${spelling}"]
    assert entry.rule_type is RuleType.SAME_DAY
    assert entry.quantity == Decimal(50)
    # The day's purchase, not a slice of the whole 150-unit pool.
    assert entry.allowable_cost == Decimal(750)
    assert report.total_gain() == Decimal(0)
    assert calculator.portfolio["NEW"].quantity == Decimal(100)
    assert calculator.portfolio["NEW"].amount == Decimal(1000)


def test_a_sale_and_a_transfer_under_two_names_of_one_holding_are_refused() -> None:
    """A rename does not stop a sale and a transfer contending for a purchase.

    The sale is written under the old ticker and the transfer under the new
    one, but the day's rename makes them disposals of the same holding, both
    identified against the same purchase.
    """
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="does not say how to split") as err:
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "OLD", 100, 5, 0, -500, CurrencyCode(GBP)
                ),
                transaction(
                    rename_day,
                    ActionType.BUY,
                    "NEW",
                    30,
                    20,
                    0,
                    -600,
                    CurrencyCode(GBP),
                ),
                transaction(
                    rename_day,
                    ActionType.SELL,
                    "OLD",
                    25,
                    20,
                    0,
                    500,
                    CurrencyCode(GBP),
                ),
                _rename_transaction(rename_day, "OLD", "NEW"),
                transfer_to_spouse_transaction(rename_day, "NEW", 25),
            ],
        )

    message = str(err.value)
    assert "sold 25 units of NEW and transferred 25" in message
    assert (
        "The sale is recorded under OLD, which the day's renames make one "
        "holding with NEW." in message
    )


CONTENTION_BUY_DAY = dt.date(2024, 6, 1)
CONTENTION_DAY = dt.date(2024, 6, 10)
CONTENTION_LATER_DAY = dt.date(2024, 6, 20)


def _contention_history(
    later_day_rows: list[BrokerTransaction],
) -> list[BrokerTransaction]:
    """Build a sale and a transfer of one holding, then a later rename day."""
    return [
        _gbp_trade(CONTENTION_BUY_DAY, ActionType.BUY, "X", 100, 500),
        _gbp_trade(CONTENTION_DAY, ActionType.SELL, "X", 25, 500),
        transfer_to_spouse_transaction(CONTENTION_DAY, "X", 25),
        *later_day_rows,
        _rename_transaction(CONTENTION_LATER_DAY, "X", "Z"),
    ]


def test_a_later_day_s_own_sale_leaves_nothing_to_contend_over() -> None:
    """A later day's purchase its own sale has taken is not in dispute.

    The 20 June purchase is written under the new ticker and the sale of it
    under the retired one, which the day's rename makes one holding. That
    sale takes the whole purchase under the same-day rule, so neither the
    sale nor the transfer of 10 June can be identified against it and there
    is nothing for them to argue over.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        _contention_history(
            [
                _gbp_trade(CONTENTION_LATER_DAY, ActionType.BUY, "Z", 30, 600),
                _gbp_trade(CONTENTION_LATER_DAY, ActionType.SELL, "X", 30, 600),
            ]
        ),
    )

    (sale,) = report.calculation_log[CONTENTION_DAY]["sell$X"]
    (transfer,) = report.calculation_log[CONTENTION_DAY]["transfer-to-spouse$X"]
    # Both price from the pool at its 5 a share average, which is what neither
    # of them reaching the 20 a share purchase of 20 June looks like.
    assert sale.rule_type is RuleType.SECTION_104
    assert sale.allowable_cost == Decimal(125)
    assert transfer.allowable_cost == Decimal(125)
    assert report.total_gain() == Decimal(375)


def test_a_later_day_s_sale_leaves_the_rest_of_its_purchase_to_contend_over() -> None:
    """What that day's own sale does not take is still in dispute."""
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="does not say how to split") as err:
        get_report(
            calculator,
            _contention_history(
                [
                    _gbp_trade(CONTENTION_LATER_DAY, ActionType.BUY, "Z", 60, 1200),
                    _gbp_trade(CONTENTION_LATER_DAY, ActionType.SELL, "X", 30, 600),
                ]
            ),
        )

    assert str(CONTENTION_LATER_DAY) in str(err.value)


def test_a_later_day_s_transfer_to_a_spouse_reserves_its_purchase_too() -> None:
    """A transfer claims a later day's purchase exactly as a sale does."""
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        _contention_history(
            [
                _gbp_trade(CONTENTION_LATER_DAY, ActionType.BUY, "Z", 30, 600),
                transfer_to_spouse_transaction(CONTENTION_LATER_DAY, "X", 30),
            ]
        ),
    )

    # The whole 20 a share purchase, not a share of the 5 a share pool.
    (later,) = report.calculation_log[CONTENTION_LATER_DAY]["transfer-to-spouse$X"]
    assert later.allowable_cost == Decimal(600)
    assert report.total_gain() == Decimal(375)


@pytest.mark.parametrize("purchase_spelling", ["X", "Z"])
def test_a_later_day_s_purchase_is_contended_under_either_of_its_names(
    purchase_spelling: str,
) -> None:
    """A rename that day does not put the purchase beyond one of the two.

    The 20 June purchase is the same holding whichever of the day's tickers
    it is written under, so the sale and the transfer of 10 June both have a
    claim on it either way. Looking only under the name the day ends with
    found it spelled Z and missed it spelled X, and the two were then
    computed with nothing said, whichever ran first taking the whole
    purchase.
    """
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="does not say how to split") as err:
        get_report(
            calculator,
            _contention_history(
                [
                    _gbp_trade(
                        CONTENTION_LATER_DAY, ActionType.BUY, purchase_spelling, 30, 600
                    )
                ]
            ),
        )

    assert str(CONTENTION_LATER_DAY) in str(err.value)


def _free_shares(date: dt.date, symbol: str, quantity: int) -> BrokerTransaction:
    """Build a purchase of shares that cost nothing."""
    return BrokerTransaction(
        date=date,
        action=ActionType.BUY,
        symbol=symbol,
        description=f"free {symbol}",
        quantity=Decimal(quantity),
        price=Decimal(0),
        fees=Decimal(0),
        amount=Decimal(0),
        currency=CurrencyCode(GBP),
        broker="Testing",
    )


def test_a_sale_and_a_transfer_contending_for_free_shares_are_refused() -> None:
    """Shares that cost nothing are still worth arguing over.

    Whichever of the two is identified against them takes a nil allowable
    cost and the other takes a share of the pool instead, so which one gets
    them changes both answers.
    """
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="does not say how to split") as err:
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "FOO", 20, 10, 0, -200, CurrencyCode(GBP)
                ),
                _free_shares(event_day, "FOO", 2),
                transaction(
                    event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
                ),
                transfer_to_spouse_transaction(event_day, "FOO", 2),
            ],
        )

    assert "sold 3 units of FOO and transferred 2" in str(err.value)


def test_free_shares_are_matched_same_day_when_only_one_disposal_wants_them() -> None:
    """With nothing to argue over the nil-cost shares are matched as usual."""
    buy_day = dt.date(2024, 6, 1)
    event_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 20, 10, 0, -200, CurrencyCode(GBP)
            ),
            _free_shares(event_day, "FOO", 2),
            transaction(
                event_day, ActionType.SELL, "FOO", 3, 20, 0, 60, CurrencyCode(GBP)
            ),
        ],
    )

    same_day, section_104 = report.calculation_log[event_day]["sell$FOO"]
    assert same_day.rule_type is RuleType.SAME_DAY
    assert same_day.quantity == Decimal(2)
    assert same_day.allowable_cost == Decimal(0)
    assert section_104.quantity == Decimal(1)
    assert section_104.allowable_cost == Decimal(10)
    assert calculator.portfolio["FOO"].quantity == Decimal(19)
    assert calculator.portfolio["FOO"].amount == Decimal(190)


def test_two_transfers_under_two_names_of_one_holding_are_refused() -> None:
    """Only one transfer row can be identified against the day's purchase.

    Both are no gain/no loss, so nothing about the tax turns on which of them
    gets the day's purchase, but this tool matches each row against the
    acquisitions under a single name and cannot share them.
    """
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="cannot share them") as err:
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "OLD", 100, 10, 0, -1000, CurrencyCode(GBP)
                ),
                transaction(
                    rename_day,
                    ActionType.BUY,
                    "NEW",
                    30,
                    20,
                    0,
                    -600,
                    CurrencyCode(GBP),
                ),
                transfer_to_spouse_transaction(rename_day, "OLD", 10),
                _rename_transaction(rename_day, "OLD", "NEW"),
                transfer_to_spouse_transaction(rename_day, "NEW", 10),
            ],
        )

    message = str(err.value)
    assert (
        "you transferred 10 units of OLD to a spouse and 10 of NEW, which the "
        "day's renames make one holding" in message
    )
    assert "record the day's transfers under one name" in message


def test_a_transfer_on_a_day_two_pools_are_renamed_together_is_refused() -> None:
    """Whether the transfer took the merged pool's average cannot be told.

    The transfer row sits before the rename row, but a day carries no order
    the calculator can rely on for this: it applies the day's renames before
    its transfers either way. Taking 50 of the 100 `OLD` shares costs GBP 500;
    taking 50 of a merged 200-share pool costs GBP 750, and the recipient
    carries that figure forward as their own acquisition cost (CG22200). An
    ordinary sale of the same shares is already refused here.
    """
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="pool NEW and OLD together"):
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "OLD", 100, 10, 0, -1000, CurrencyCode(GBP)
                ),
                transaction(
                    buy_day, ActionType.BUY, "NEW", 100, 20, 0, -2000, CurrencyCode(GBP)
                ),
                transfer_to_spouse_transaction(rename_day, "OLD", 50),
                _rename_transaction(rename_day, "OLD", "NEW"),
            ],
        )


def test_a_transfer_and_a_fee_under_the_other_name_are_refused() -> None:
    """The same question about cost the rename brings in, not shares."""
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    with pytest.raises(CalculationError, match="pooled cost with no shares"):
        get_report(
            calculator,
            [
                transaction(
                    buy_day, ActionType.BUY, "OLD", 100, 10, 0, -1000, CurrencyCode(GBP)
                ),
                _management_fee(rename_day, "NEW", 500),
                transfer_to_spouse_transaction(rename_day, "OLD", 50),
                _rename_transaction(rename_day, "OLD", "NEW"),
            ],
        )


def test_a_transfer_and_a_fee_under_the_held_name_still_computes() -> None:
    """A fee on the shares themselves costs the same either side of a rename."""
    buy_day = dt.date(2024, 6, 1)
    rename_day = dt.date(2024, 6, 10)
    calculator = create_calculator(tax_year=2024, balance_check=False)

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "OLD", 100, 10, 0, -1000, CurrencyCode(GBP)
            ),
            _management_fee(rename_day, "OLD", 500),
            transfer_to_spouse_transaction(rename_day, "OLD", 50),
            _rename_transaction(rename_day, "OLD", "NEW"),
        ],
    )

    (entry,) = report.calculation_log[rename_day]["transfer-to-spouse$OLD"]
    # 100 shares costing GBP 1,500 all in, so half of them cost GBP 750.
    assert entry.allowable_cost == Decimal(750)
    assert calculator.portfolio["NEW"].quantity == Decimal(50)
    assert calculator.portfolio["NEW"].amount == Decimal(750)


def _management_fee(date: dt.date, symbol: str, amount: int) -> BrokerTransaction:
    """Build a management fee: pooled cost with no shares."""
    return BrokerTransaction(
        date=date,
        action=ActionType.FEE,
        symbol=symbol,
        description="management fee",
        quantity=None,
        price=None,
        fees=Decimal(0),
        amount=Decimal(-amount),
        currency=CurrencyCode(GBP),
        broker="Testing",
    )


# ---------------------------------------------------------------------------
# Tests for the --gifts-to-spouse flag
# ---------------------------------------------------------------------------


def _unclassified_gift(date: dt.date, symbol: str, quantity: int) -> BrokerTransaction:
    """Build a broker-reported gift row (UNCLASSIFIED_GIFT)."""
    return BrokerTransaction(
        date=date,
        action=ActionType.UNCLASSIFIED_GIFT,
        symbol=symbol,
        description=f"gift of {symbol}",
        quantity=Decimal(quantity),
        price=None,
        fees=Decimal(0),
        amount=None,
        currency=CurrencyCode(GBP),
        broker="Testing",
    )


def test_gifts_to_spouse_flag_promotes_unclassified_gift_to_transfer() -> None:
    """--gifts-to-spouse turns every unclassified broker gift into a transfer."""
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=True
    )

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            _unclassified_gift(gift_day, "FOO", 4),
        ],
    )

    # A transfer to a spouse is no gain/no loss and is not a taxable disposal.
    assert report.total_gain() == Decimal(0)
    assert report.disposal_count == 0
    # Four units left the pool.
    assert calculator.portfolio["FOO"].quantity == Decimal(6)
    assert calculator.portfolio["FOO"].amount == Decimal(60)
    # Logged exactly as a transfer to a spouse.
    entries = report.calculation_log[gift_day]["transfer-to-spouse$FOO"]
    assert [e.rule_type for e in entries] == [RuleType.SECTION_104]
    assert sum((e.gain for e in entries), Decimal(0)) == Decimal(0)
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal(40)


def test_gifts_to_spouse_flag_without_any_unclassified_gifts_is_harmless() -> None:
    """The flag has no effect when there are no broker gift rows."""
    buy_day = dt.date(2024, 6, 1)
    sell_day = dt.date(2024, 6, 10)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=True
    )

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                sell_day, ActionType.SELL, "FOO", 5, 20, 0, 100, CurrencyCode(GBP)
            ),
        ],
    )

    assert report.total_gain() == Decimal(50)
    assert calculator.portfolio["FOO"].quantity == Decimal(5)


def test_gifts_to_spouse_flag_explicit_row_still_wins() -> None:
    """An explicit RAW TRANSFER_TO_SPOUSE row is still preferred over auto-promotion.

    When the user has classified the gift manually the broker row is dropped as
    usual and only the classifying row is processed -- the flag changes nothing.
    """
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=True
    )

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            _unclassified_gift(gift_day, "FOO", 4),
            # Explicit classification: the broker row is dropped, this one runs.
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
        ],
    )

    # Same result whether the flag is on or off: only four units leave, once.
    assert report.total_gain() == Decimal(0)
    assert calculator.portfolio["FOO"].quantity == Decimal(6)
    assert calculator.portfolio["FOO"].amount == Decimal(60)


def test_gifts_to_spouse_flag_multiple_gifts_all_promoted() -> None:
    """Every unclassified gift on the same day and different symbols is promoted."""
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=True
    )

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)
            ),
            transaction(
                buy_day, ActionType.BUY, "BAR", 20, 5, 0, -100, CurrencyCode(GBP)
            ),
            _unclassified_gift(gift_day, "FOO", 3),
            _unclassified_gift(gift_day, "BAR", 8),
        ],
    )

    assert report.total_gain() == Decimal(0)
    assert report.disposal_count == 0
    assert calculator.portfolio["FOO"].quantity == Decimal(7)
    assert calculator.portfolio["BAR"].quantity == Decimal(12)


def test_gifts_to_spouse_flag_promotes_only_the_gifts_without_a_row() -> None:
    """Gifts that RAW rows account for are dropped, and only the others are promoted.

    The broker reports gifts of 4, 4, 6 and 3 FOO on one day. Two RAW rows
    classify the two gifts of 4, and a third records a transfer of 1 on a
    later day that the broker does not report. Promoting a gift of 4 as well
    would take it twice, once as the broker's gift and once as its row, and
    the row on the later day is no reason to refuse the 6 and the 3.

    40 units bought for 400 with a fee of 8 cost 408, which is 10.20 each.
    On the gift day the rows take 4 + 4 = 8 and the option promotes 6 + 3 = 9,
    so 17 units leave with 17 x 10.20 = 173.40 of that cost. One more leaves
    later, and 40 - 17 - 1 = 22 units stay, costing 22 x 10.20 = 224.40.
    """
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    later_day = dt.date(2024, 6, 20)
    calculator = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=True
    )

    report = get_report(
        calculator,
        [
            transaction(
                buy_day, ActionType.BUY, "FOO", 40, 10, 8, -408, CurrencyCode(GBP)
            ),
            _unclassified_gift(gift_day, "FOO", 4),
            _unclassified_gift(gift_day, "FOO", 4),
            _unclassified_gift(gift_day, "FOO", 6),
            _unclassified_gift(gift_day, "FOO", 3),
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
            transfer_to_spouse_transaction(gift_day, "FOO", 4),
            transfer_to_spouse_transaction(later_day, "FOO", 1),
        ],
    )

    assert report.total_gain() == Decimal(0)
    assert calculator.portfolio["FOO"].quantity == Decimal(22)
    assert calculator.portfolio["FOO"].amount == Decimal("224.40")
    entries = report.calculation_log[gift_day]["transfer-to-spouse$FOO"]
    assert sum((e.quantity for e in entries), Decimal(0)) == Decimal(17)
    assert sum((e.allowable_cost for e in entries), Decimal(0)) == Decimal("173.40")


def test_gifts_to_spouse_flag_leaves_the_rows_it_was_given_unclassified() -> None:
    """The option converts a copy, so the row it was given stays an unclassified gift.

    Given to a second calculator built without the option, the same rows stop
    on that gift as they would on their own.
    """
    buy_day = dt.date(2024, 6, 1)
    gift_day = dt.date(2024, 6, 10)
    rows = [
        transaction(buy_day, ActionType.BUY, "FOO", 10, 10, 0, -100, CurrencyCode(GBP)),
        _unclassified_gift(gift_day, "FOO", 4),
    ]
    with_option = create_calculator(
        tax_year=2024, balance_check=False, gifts_to_spouse=True
    )
    get_report(with_option, rows)

    without_option = create_calculator(tax_year=2024, balance_check=False)
    with pytest.raises(
        UnclassifiedGiftError, match="a gift of 4 units of FOO on 2024-06-10"
    ):
        get_report(without_option, rows)
