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
2024-11-01,GIFT_UNCONNECTED,ROCK,5,18.00,3.00,GBP
2024-12-02,SELL,ACME,50,14.00,5.00,GBP
2025-01-15,BUY,ACME,20,12.75,5.00,GBP
2025-01-15,SELL,ACME,40,13.50,4.00,GBP
2025-03-03,SELL,ACME,40,15.00,4.00,GBP
2025-03-20,BUY,ACME,25,14.00,5.00,GBP
"""

# Worked by hand. Proceeds are gross; each cost adds the line's share of the
# sale fee, shared by units.
#
# ROCK: pool 5 x 20.00 + 2 = 102.00, 20.40/unit. The gift of all 5 at a
# market value of 18.00: proceeds 90.00, cost 102.00 + 3.00 = 105.00, loss
# 15.00. The pool is empty after it, and the line still states its average.
# Its one-digit units and proceeds show the columns are right-aligned.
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
  1. 2024-11-01 ROCK: gave away 5, loss £15.00
       Section 104 at £20.40/unit      5    £90.00 - £105.00 = £-15.00
  2. 2024-12-02 ACME: sold 50, gain £145.00
       Section 104 at £11.00/unit     50   £700.00 - £555.00 = £145.00
  3. 2025-01-15 ACME: sold 40, gain £56.00
       Same day                       20   £270.00 - £262.00 =   £8.00
       Section 104 at £11.00/unit     20   £270.00 - £222.00 =  £48.00
  4. 2025-03-03 ACME: sold 40, gain £76.00
       Bed and breakfast 2025-03-20   25   £375.00 - £357.50 =  £17.50
       Section 104 at £11.00/unit     15   £225.00 - £166.50 =  £58.50

Tax summary for 2024/2025
"""


def test_each_disposal_lists_the_rules_that_priced_it(tmp_path: Path) -> None:
    """Pool, same-day and 30-day matches print with their own figures."""
    raw_file = tmp_path / "raw.csv"
    raw_file.write_text(RAW_ROWS, encoding="utf-8")
    result = run_cli(
        build_cmd("--year", "2024", "--raw-file", str(raw_file), "--no-report")
    )
    start = result.stdout.index("Disposals in ")
    end = result.stdout.index("\n", result.stdout.index("Tax summary for ")) + 1
    assert result.stdout[start:end] == EXPECTED
