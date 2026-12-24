"""The list of disposals in the terminal report, with the rules that priced them."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.utils import build_cmd, run_cli

if TYPE_CHECKING:
    from pathlib import Path

RAW_ROWS = """\
date,action,symbol,quantity,price,fees,currency
2024-04-10,TRANSFER,,1,5000.00,0.00,GBP
2024-05-01,BUY,ACME,100,9.95,5.00,GBP
2024-05-01,BUY,ROCK,5,20.00,2.00,GBP
2024-09-02,BUY,ACME,100,11.95,5.00,GBP
2024-10-01,GIFT_UNCONNECTED,ROCK,2,18.00,0.00,GBP
2024-11-01,GIFT,ROCK,3,18.00,3.00,GBP
2024-12-02,SELL,ACME,50,14.00,5.00,GBP
2025-01-15,BUY,ACME,20,12.75,5.00,GBP
2025-01-15,SELL,ACME,40,13.50,4.00,GBP
2025-03-03,SELL,ACME,40,15.00,4.00,GBP
2025-03-20,BUY,ACME,25,14.00,5.00,GBP
"""

# Worked by hand. Proceeds are gross; each cost adds the line's share of the
# sale fee, shared by units.
#
# ROCK: pool 5 x 20.00 + 2 = 102.00, 20.40/unit. Both gifts are at a market
# value of 18.00. To anyone else, 2: proceeds 36.00, cost 40.80, loss 4.80.
# To a connected person, the last 3: proceeds 54.00, cost 61.20 + 3.00 =
# 64.20, a clogged loss of 10.20. The pool is empty after it, and the line
# still states its average. One-digit units show the columns right-aligned.
#
# ACME: pool 100 x 9.95 + 5 + 100 x 11.95 + 5 = 2200.00 for 200, 11.00/unit.
# - 2024-12-02, 50 from the pool: 700.00 - (550.00 + 5.00) = 145.00.
# - 2025-01-15, 40 at 13.50, fee 4.00 (2.00 for each 20): 20 match that day's
#   purchase of 20 x 12.75 + 5 = 260.00, so 270.00 - 262.00 = 8.00; 20 come
#   from the pool, 270.00 - (220.00 + 2.00) = 48.00. Gain 56.00.
# - 2025-03-03, 40 at 15.00, fee 4.00 (2.50 for 25, 1.50 for 15): 25 match
#   the purchase of 2025-03-20 within 30 days, 25 x 14.00 + 5 = 355.00, so
#   375.00 - 357.50 = 17.50; 15 come from the pool, 225.00 - (165.00 + 1.50)
#   = 58.50. Gain 76.00.
EXPECTED = """\
Disposals in 2024/2025 (costs include sale fees)
  1. 2024-10-01 ROCK: gave away 2, loss £4.80
       Section 104 at £20.40/unit      2    £36.00 -  £40.80 =  £-4.80
  2. 2024-11-01 ROCK: gave away 3, loss £10.20 (clogged)
       Section 104 at £20.40/unit      3    £54.00 -  £64.20 = £-10.20
  3. 2024-12-02 ACME: sold 50, gain £145.00
       Section 104 at £11.00/unit     50   £700.00 - £555.00 = £145.00
  4. 2025-01-15 ACME: sold 40, gain £56.00
       Same day                       20   £270.00 - £262.00 =   £8.00
       Section 104 at £11.00/unit     20   £270.00 - £222.00 =  £48.00
  5. 2025-03-03 ACME: sold 40, gain £76.00
       Bed and breakfast 2025-03-20   25   £375.00 - £357.50 =  £17.50
       Section 104 at £11.00/unit     15   £225.00 - £166.50 =  £58.50

Tax summary for 2024/2025
"""


# Worked by hand from tests/schwab/data/options/transactions.csv and the
# cached HMRC rates: USD 1.2693 for April 2024, 1.2457 May, 1.2709 June.
# - The grant of 2024-05-01, premium 100.00 less fee 0.65: proceeds
#   100.00 / 1.2457 = 80.28, cost 0.65 / 1.2457 = 0.52, gain 99.35 / 1.2457
#   = 79.75. Each figure rounds on its own, so 80.28 - 0.52 shows 79.75.
# - The sale of 100 META on 2024-06-21 at 450.00 takes the 300.00 premium of
#   the call assigned that day: proceeds 45,300.00 / 1.2709 = 35,644.03. The
#   pool is 40,000.00 / 1.2693 = 31,513.43, 315.13/unit; the call's fee adds
#   0.65 / 1.2709 = 0.51, so cost 31,513.94 and gain 4,130.09.
OPTIONS_EXPECTED = """\
Disposals in 2024/2025 (costs include sale fees)
  1. 2024-05-01 META call option expiring 2024-05-17 at a strike of 500: \
granted 1, gain £79.75
       Option                          1       £80.28 -      £0.52 =    £79.75
  2. 2024-06-21 META: sold 100, gain £4,130.09
       Section 104 at £315.13/unit   100   £35,644.03 - £31,513.94 = £4,130.09

Tax summary for 2024/2025
"""


SMALL_ROWS = """\
date,action,symbol,quantity,price,fees,currency
2024-04-10,TRANSFER,,1,5000.00,0.00,GBP
2024-05-01,BUY,ACME,100,10.00,0.00,GBP
2024-05-01,BUY,ETH,1,2101.23,0.00,GBP
2024-06-01,SELL,ETH,0.050000000045,2700.00,0.00,GBP
2024-06-03,BUY,ETH,0.05,2690.00,0.00,GBP
2024-07-01,SELL,ACME,5,9.9995,0.00,GBP
"""

# Worked by hand.
# - ETH: 0.05 of the sale match the purchase two days later, 0.05 x 2700 =
#   135.00 less 0.05 x 2690 = 134.50, gain 0.50. The other 0.000000000045
#   come from the pool, whose only purchase cost 2101.23 a unit; they bring in
#   and cost well under a penny. Both quantities print in full, so the two
#   matches still add up to the sale.
# - ACME: 5 x 9.9995 = 49.9975 less 5 x 10.00 = 50.00, a loss of 0.0025 that
#   rounds to nothing, so no minus sign.
SMALL_EXPECTED = """\
Disposals in 2024/2025 (costs include sale fees)
  1. 2024-06-01 ETH: sold 0.050000000045, gain £0.50
       Bed and breakfast 2024-06-03              0.05   £135.00 - £134.50 = £0.50
       Section 104 at £2,101.23/unit   0.000000000045     £0.00 -   £0.00 = £0.00
  2. 2024-07-01 ACME: sold 5, gain £0.00
       Section 104 at £10.00/unit                   5    £50.00 -  £50.00 = £0.00

Tax summary for 2024/2025
"""


def _disposal_list(stdout: str) -> str:
    """Return the list of disposals, through the heading after it."""
    start = stdout.index("Disposals in ")
    return stdout[start : stdout.index("\n", stdout.index("Tax summary for ")) + 1]


def test_each_disposal_lists_the_rules_that_priced_it(tmp_path: Path) -> None:
    """Pool, same-day and 30-day matches and gifts print with their own figures."""
    raw_file = tmp_path / "raw.csv"
    raw_file.write_text(RAW_ROWS, encoding="utf-8")
    result = run_cli(
        build_cmd("--year", "2024", "--raw-file", str(raw_file), "--no-report")
    )
    assert _disposal_list(result.stdout) == EXPECTED


def test_tiny_quantities_and_losses_are_not_misstated(tmp_path: Path) -> None:
    """No nonzero quantity reads 0, no price is distorted and no zero is negative."""
    raw_file = tmp_path / "raw.csv"
    raw_file.write_text(SMALL_ROWS, encoding="utf-8")
    result = run_cli(
        build_cmd("--year", "2024", "--raw-file", str(raw_file), "--no-report")
    )
    assert _disposal_list(result.stdout) == SMALL_EXPECTED


def test_an_option_grant_is_listed_as_granted() -> None:
    """A written option's grant is a disposal of its own, beside the shares."""
    result = run_cli(
        build_cmd(
            "--year",
            "2024",
            "--schwab-file",
            "tests/schwab/data/options/transactions.csv",
            "--no-report",
        )
    )
    assert _disposal_list(result.stdout) == OPTIONS_EXPECTED
