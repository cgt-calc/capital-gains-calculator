"""Tests for ERI raw parser error handling."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
import re
import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from cgt_calc.cli import request_from_args
from cgt_calc.cli.args_parser import create_parser
from cgt_calc.core.const import ERI_TAX_DATE_DELTA
from cgt_calc.core.exceptions import ParsingError
from cgt_calc.core.parsers.eri.raw import ERIRawParser
from tests.utils import build_cmd, report_path, run_cli, stderr_alerts, summary_figure

if TYPE_CHECKING:
    from pathlib import Path

HEADER = (
    "ISIN,Fund Reporting Period End Date,Currency,"
    "Excess of reporting income over distribution\n"
)
VALID_ISIN = "US5949181045"
INVALID_ISIN = "US1234567890"


def test_eri_raw_file_option_adds_its_rows_to_the_bundled_ones(tmp_path: Path) -> None:
    """--eri-raw-file is read as well as the fund data cgt-calc ships with."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(
        HEADER + f"{VALID_ISIN},01/02/2023,USD,1.23\n", encoding="utf8"
    )
    args = create_parser().parse_args(
        ["--year", "2023", "--eri-raw-file", str(file_path)]
    )

    transactions = ERIRawParser.load_inputs(request_from_args(args).input_files, [])

    given = [t for t in transactions if t.source and t.source.file == file_path]
    assert [(t.isin, t.date, t.price) for t in given] == [
        (VALID_ISIN, dt.date(2023, 2, 1), Decimal("1.23"))
    ]
    assert len(transactions) > len(given)


def test_a_nil_row_for_a_period_with_a_bundled_figure_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A nil row in --eri-raw-file contradicts the bundled figure for its period.

    The bundled HSBC row `IE00B64PTF05,31/12/2022,GBP,0.06330` is read before
    the user's file, so the error names the bundled data as where the other
    figure is, and prints the user's row as the one to correct or remove. 100
    units are held over that period end under a made-up ticker, where the
    bundled figure alone adds 100 x 0.0633 = £6.33 to their cost. The figures
    are in pounds, and strict mode, as CI runs, refuses to download a rate, so
    the run needs none.
    """
    monkeypatch.setenv("CGT_TEST_MODE_STRICT", "1")
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2022-06-01,TRANSFER,,1,1005.00,0.00,GBP\n"
        "2022-06-01,BUY,HSBX,100,10.00,5.00,GBP\n"
        "2023-08-01,SELL,HSBX,100,11.00,5.00,GBP\n",
        encoding="utf-8",
    )
    eri = tmp_path / "eri.csv"
    eri.write_text(HEADER + "IE00B64PTF05,31/12/2022,GBP,0\n", encoding="utf-8")
    isins = tmp_path / "isins.csv"
    isins.write_text("ISIN,symbol\nIE00B64PTF05,HSBX\n", encoding="utf-8")

    result = subprocess.run(
        build_cmd(
            "--year",
            "2023",
            "--raw-file",
            str(raw),
            "--eri-raw-file",
            str(eri),
            "--isin-translation-file",
            str(isins),
            "--no-report",
        ),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )

    assert result.returncode == 1
    assert (
        "ERROR: Two different excess reported income figures for HSBX for the "
        "period ending 2022-12-31: 0 GBP a unit on the row below, and 0.06330 GBP "
        "a unit in cgt-calc's bundled data. cgt-calc cannot tell which is right. "
        "Check the fund's report, then correct or remove the row below.\n"
        "2022-12-31 Excess reported income, price 0 GBP\n"
        f"  N/A (ISIN IE00B64PTF05), read from row 2 of {eri}\n"
    ) in result.stderr
    assert "Tax summary" not in result.stdout


@pytest.mark.parametrize(
    ("bought", "sold", "year", "eri_lines", "allowable_costs", "outcome"),
    [
        # Held at 31/10/2020 only, a period KPMG states in pounds: 10 x 2.3578
        # is £23.58, paid on 30/04/2021, in 2021/22, with no conversion.
        pytest.param(
            "2020-10-01",
            "2021-06-01",
            "2021",
            ["CSH2: £23.58 (included as dividend)"],
            "£11,833.58",
            ("Gain:", "£266.42"),
            id="2021-22-pounds",
        ),
        # Held at 31/10/2023 only: 10 x 34.5541 EUR at HMRC's rate of 1.1707
        # for 30/04/2024, its distribution date, in 2024/25, is £295.16.
        pytest.param(
            "2023-10-02",
            "2024-06-03",
            "2024",
            ["CSH2: £295.16 (included as dividend)"],
            "£12,105.16",
            ("Loss:", "£5.16"),
            id="2024-25",
        ),
        # Held at 31/10/2024, 07/03/2025 and 30/09/2025, all paid in 2025/26:
        # 10 x 60.7270 / 1.1897 = £510.44, 10 x 25.0609 / 1.1573 = £216.55
        # and 10 x 32.5745 / 1.1469 = £284.02, at HMRC's rates for their
        # distribution dates, 30/04/2025, 07/09/2025 and 30/03/2026; £1,011.01
        # in all.
        pytest.param(
            "2024-10-01",
            "2025-11-03",
            "2025",
            [
                "CSH2: £510.44 (included as dividend)",
                "CSH2: £216.55 (included as dividend)",
                "CSH2: £284.02 (included as dividend)",
            ],
            "£12,821.01",
            ("Loss:", "£721.01"),
            id="2025-26",
        ),
    ],
)
def test_bundled_csh2_eri_is_read_in_the_currency_kpmg_states(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    bought: str,
    sold: str,
    year: str,
    eri_lines: list[str],
    allowable_costs: str,
    outcome: tuple[str, str],
) -> None:
    """Amundi CSH2's bundled ERI is in pounds to 2021 and in euros from 2022.

    KPMG Reporting Funds gives LU1230136894's excess reportable income in GBP
    for the periods to 31 October 2021 and in EUR from the period ending
    31 October 2022 (#1332). Ten units are bought at 1,180.00 and sold at
    1,210.00, each with a 5.00 fee, so the costs are 11,810.00 plus the ERI,
    against proceeds of 12,100.00. Read as pounds, the four euro amounts
    would be between 15% and 19% higher; read as euros, the pound amounts
    would be lower.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        f"{bought},TRANSFER,,1,11805.00,0.00,GBP\n"
        f"{bought},BUY,CSH2,10,1180.00,5.00,GBP\n"
        f"{sold},SELL,CSH2,10,1210.00,5.00,GBP\n",
        encoding="utf-8",
    )

    result = run_cli(
        build_cmd(
            "--year", year, "--raw-file", str(raw), "--output", report_path(request)
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert [line for line in lines if line.startswith("CSH2:")] == eri_lines
    assert f"Allowable costs:    {allowable_costs}" in lines
    label, amount = outcome
    assert any(line.startswith(label) and line.endswith(f" {amount}") for line in lines)


def test_bundled_ishares_eri_reaches_holders_at_the_reports_real_period_ends(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """Two bundled iShares rows are dated at the period end the report means.

    iShares plc's 2019 report prints IE00BD45KH83's first period as
    "12/03/2018 to 28/02/2018": the class started on 12/03/2018, and its fund
    distribution date, 31/08/2019, is the umbrella's for the year to
    28/02/2019. The 2020 report prints FTSEurofirst 100 (IE0030974079)'s last
    period as ending 29/02/2020, but iShares closed the fund on 25/09/2019,
    HMRC's end date, and the report's fund distribution date, 25/03/2020, is
    six months after that. Dated as printed, neither row reaches anyone holding
    the units.

    - EIMU (IE00BD45KH83): 10,000 bought on 01/06/2018 for 40,000.00 plus a
      5.00 fee, held at 28/02/2019, sold on 02/09/2019 for 42,000.00 less a
      5.00 fee. ERI 10,000 x 0.0016 USD = 16.00 USD, received on 28/08/2019
      at HMRC's August 2019 rate of 1.25: 16.00 / 1.25 = 12.80.
    - IQQ1 (IE0030974079): 1,000 bought on 01/03/2019, after the 28/02/2019
      period end, for 30,000.00 plus a 5.00 fee, held at 25/09/2019 and
      redeemed on 27/09/2019 for 30,500.00. ERI 1,000 x 0.01822 EUR =
      18.22 EUR, received on 25/03/2020 at HMRC's March 2020 rate of 1.2:
      18.22 / 1.2 = 15.18.
    - Allowable costs: 40,005.00 + 5.00 + 12.80 + 30,005.00 + 15.18 =
      70,042.98; without the ERI they would be 70,015.00.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2018-06-01,TRANSFER,,1,70010.00,0.00,GBP\n"
        "2018-06-01,BUY,EIMU,10000,4.00,5.00,GBP\n"
        "2019-03-01,BUY,IQQ1,1000,30.00,5.00,GBP\n"
        "2019-09-02,SELL,EIMU,10000,4.20,5.00,GBP\n"
        "2019-09-27,SELL,IQQ1,1000,30.50,0.00,GBP\n",
        encoding="utf-8",
    )

    result = run_cli(
        build_cmd(
            "--year", "2019", "--raw-file", str(raw), "--output", report_path(request)
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert [line for line in lines if line.endswith("(included as dividend)")] == [
        "EIMU: £12.80 (included as dividend)",
        "IQQ1: £15.18 (included as dividend)",
    ]
    assert "Allowable costs:    £70,042.98" in lines


@pytest.mark.parametrize(
    ("year", "trades", "dividends", "allowable_costs"),
    [
        pytest.param(
            "2019",
            "2019-01-03,BUY,GAAA,10000,5.00,5.00,GBP\n"
            "2019-10-01,SELL,GAAA,10000,5.10,5.00,GBP\n",
            ["GAAA: £295.96 (included as dividend)"],
            "Allowable costs:    £50,305.96",
            id="ishares-vi-first-period",
        ),
        pytest.param(
            "2020",
            "2020-07-01,BUY,VX5E,10000,30.00,5.00,GBP\n"
            "2020-08-26,SELL,VX5E,10000,30.50,0.00,GBP\n",
            ["VX5E: £440.46 (included as dividend)"],
            "Allowable costs:    £300,445.46",
            id="vanguard-closed-on-2020-08-25",
        ),
        pytest.param(
            "2021",
            "2020-07-01,BUY,VMOM,1000,30.00,0.00,GBP\n"
            "2020-07-01,BUY,VVAL,1000,30.00,0.00,GBP\n"
            "2020-07-01,BUY,VMVL,1000,30.00,0.00,GBP\n"
            "2020-07-01,BUY,VLIQ,1000,30.00,0.00,GBP\n"
            "2021-02-26,SELL,VMOM,1000,31.00,0.00,GBP\n"
            "2021-02-26,SELL,VVAL,1000,31.00,0.00,GBP\n"
            "2021-02-26,SELL,VMVL,1000,31.00,0.00,GBP\n"
            "2021-02-26,SELL,VLIQ,1000,31.00,0.00,GBP\n",
            [
                "VLIQ: £302.03 (included as dividend)",
                "VMOM: £110.79 (included as dividend)",
                "VMVL: £240.68 (included as dividend)",
                "VVAL: £302.18 (included as dividend)",
            ],
            None,
            id="vanguard-closed-on-2021-02-25",
        ),
    ],
)
def test_bundled_eri_of_closed_vanguard_funds_and_gaaa_first_period_reaches_holders(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    year: str,
    trades: str,
    dividends: list[str],
    allowable_costs: str | None,
) -> None:
    """Six bundled rows carry their corrected period ends.

    Vanguard Funds plc's report for the year to 30/06/2021 gives Euro STOXX 50
    (VX5E, IE00BF4R5F15) the period "01 July 2020 - 25 August 2020", and four
    factor ETFs "01 July 2020 - 25 February 2021": the days the funds closed,
    which are HMRC's end dates. Their rows were dated 30/06/2021, when nobody
    held units. iShares VI's 2019 report gives Global AAA-AA Govt Bond (GAAA,
    IE00BZ171348) "03/07/2018 to 01/04/2019" with the fund distribution date
    30/09/2019. Its row was dated 04/01/2019, the printed date read month
    first. The new date, 31/03/2019, is the year end the report's other classes
    and the distribution date imply.

    GAAA is held across both its old and its new date, so a row at either date
    shows: the old date alone gave 359.00 USD at July 2019's rate of 1.2632,
    284.20, and both rows together give two lines. The Vanguard redemptions are
    recorded the day after each closure, so a date even a day late gives no
    line.

    - GAAA: 10,000 bought on 03/01/2019 for 50,000.00 plus a 5.00 fee, held at
      04/01/2019 and 31/03/2019, sold on 01/10/2019 for 51,000.00 less a 5.00
      fee. ERI 10,000 x 0.0359 USD = 359.00 USD, received on 30/09/2019 at
      HMRC's rate of 1.213: 359.00 / 1.213 = 295.96. Allowable costs
      50,005.00 + 5.00 + 295.96 = 50,305.96.
    - VX5E: 10,000 bought on 01/07/2020, after the 30/06/2020 period end, for
      300,000.00 plus a 5.00 fee, held at 25/08/2020, redemption recorded on
      26/08/2020. ERI 10,000 x 0.0496 EUR = 496.00 EUR, received on 25/02/2021
      at HMRC's rate of 1.1261: 496.00 / 1.1261 = 440.46. Allowable costs
      300,005.00 + 440.46 = 300,445.46.
    - VMOM, VVAL, VMVL and VLIQ: 1,000 of each bought on 01/07/2020, held at
      25/02/2021, redemptions recorded on 26/02/2021, in 2020/21. ERI received
      on 25/08/2021, in 2021/22, at HMRC's rate of 1.3674: VMOM 151.50 USD /
      1.3674 = 110.79, VVAL 413.20 / 1.3674 = 302.18, VMVL 329.10 / 1.3674 =
      240.68, VLIQ 413.00 / 1.3674 = 302.03. The disposals fall in the year
      before, so only the income is checked.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2019-01-02,TRANSFER,,1,500000.00,0.00,GBP\n" + trades,
        encoding="utf-8",
    )

    result = run_cli(
        build_cmd(
            "--year", year, "--raw-file", str(raw), "--output", report_path(request)
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    # The lines follow the bundled data's row order, which the test does not own.
    assert (
        sorted(line for line in lines if line.endswith("(included as dividend)"))
        == dividends
    )
    if allowable_costs is not None:
        assert allowable_costs in lines


def test_bundled_eri_of_iucm_first_period_reaches_holders(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """IUCM's first bundled row is dated at the year end its report means.

    iShares V's 2018 report prints IE00BDDRF478's first period as
    "17/09/2018 to 30/05/2018", which ends before it starts. Its fund
    distribution date, 31/05/2019, is the one the report's other 38 classes
    give for their periods ending 30/11/2018, the umbrella's year end, so the
    row is dated 30/11/2018. Dated as printed, it would reach no holder.

    - IUCM (IE00BDDRF478): 10,000 bought on 01/11/2018 for 50,000.00 plus a
      5.00 fee, held at 30/11/2018, sold on 01/05/2019 for 52,000.00 less a
      5.00 fee. ERI 10,000 x 0.0014 USD = 14.00 USD, received on 30/05/2019
      (cgt-calc's date, six months after the period end) at HMRC's rate of
      1.3049: 14.00 / 1.3049 = 10.73. Allowable costs 50,005.00 + 5.00 +
      10.73 = 50,020.73.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2018-11-01,TRANSFER,,1,60000.00,0.00,GBP\n"
        "2018-11-01,BUY,IUCM,10000,5.00,5.00,GBP\n"
        "2019-05-01,SELL,IUCM,10000,5.20,5.00,GBP\n",
        encoding="utf-8",
    )

    result = run_cli(
        build_cmd(
            "--year", "2019", "--raw-file", str(raw), "--output", report_path(request)
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert [line for line in lines if line.endswith("(included as dividend)")] == [
        "IUCM: £10.73 (included as dividend)"
    ]
    assert "Allowable costs:    £50,020.73" in lines


def test_bundled_eri_of_isf_typed_from_a_pdf_reaches_its_holder(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """An ISF figure typed from BlackRock's PDF report reaches its holder.

    BlackRock's ISF report for the year to 31/05/2017, published only as a
    PDF, gives BlackRock UK Index Sub-Fund Flexible Accumulating Class
    (IE0001200165) 1.5849 GBP per unit. No bundled mapping names its ticker,
    so the user's ISIN translation file does.

    - 1,000 bought on 03/01/2017 for 10,000.00 plus a 5.00 fee, held at
      31/05/2017, sold on 02/01/2018 for 11,000.00 less a 5.00 fee.
    - ERI 1,000 x 1.5849 GBP = 1,584.90 GBP, received on 30/11/2017 (cgt-calc's
      date, six months after the period end), in 2017/18.
    - Allowable costs 10,000.00 + 5.00 + 1,584.90 + 5.00 = 11,594.90.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2017-01-03,TRANSFER,,1,10005.00,0.00,GBP\n"
        "2017-01-03,BUY,ISFUK,1000,10.00,5.00,GBP\n"
        "2018-01-02,SELL,ISFUK,1000,11.00,5.00,GBP\n",
        encoding="utf-8",
    )
    isins = tmp_path / "isins.csv"
    isins.write_text("ISIN,symbol\nIE0001200165,ISFUK\n", encoding="utf-8")

    result = run_cli(
        build_cmd(
            "--year",
            "2017",
            "--raw-file",
            str(raw),
            "--isin-translation-file",
            str(isins),
            "--output",
            report_path(request),
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert [line for line in lines if line.endswith("(included as dividend)")] == [
        "ISFUK: £1,584.90 (included as dividend)"
    ]
    assert "Allowable costs:    £11,594.90" in lines


def test_bundled_eri_of_a_vanguard_us_etf_reaches_its_holder(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """A Vanguard US-domiciled ETF's bundled figure reaches its holder.

    Vanguard's 2023 workbook gives Vanguard Global ex-U.S. Real Estate ETF
    (VNQI, US9220426764) 1.433 USD per unit for the year to 31/10/2023. No
    bundled mapping names its ticker, so the user's ISIN translation file
    does.

    - 100 bought on 01/06/2023 for 7,500.00 plus a 5.00 fee, held at
      31/10/2023, sold on 01/05/2024 for 8,000.00 less a 5.00 fee.
    - ERI 100 x 1.433 USD = 143.30 USD, received on 30/04/2024 (cgt-calc's
      date, six months after the period end), in 2024/25, at HMRC's rate of
      1.2693: 143.30 / 1.2693 = 112.90.
    - Allowable costs 7,500.00 + 5.00 + 112.90 + 5.00 = 7,622.90.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2023-06-01,TRANSFER,,1,7505.00,0.00,GBP\n"
        "2023-06-01,BUY,VNQI,100,75.00,5.00,GBP\n"
        "2024-05-01,SELL,VNQI,100,80.00,5.00,GBP\n",
        encoding="utf-8",
    )
    isins = tmp_path / "isins.csv"
    isins.write_text("ISIN,symbol\nUS9220426764,VNQI\n", encoding="utf-8")

    result = run_cli(
        build_cmd(
            "--year",
            "2024",
            "--raw-file",
            str(raw),
            "--isin-translation-file",
            str(isins),
            "--output",
            report_path(request),
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert [line for line in lines if line.endswith("(included as dividend)")] == [
        "VNQI: £112.90 (included as dividend)"
    ]
    assert "Allowable costs:    £7,622.90" in lines


def test_a_holding_with_euro_eri_sold_and_bought_back_within_30_days(
    tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """A whole holding with euro ERI, sold and bought back in 30 days, computes.

    Ten CSH2 units are bought for 10 x 1,180.00 + 5.00 = 11,805.00 and held
    over the period ending 31/10/2023, whose ERI KPMG states in euros: 10 x
    34.5541 EUR at HMRC's rate of 1.1707 for 30/04/2024, its distribution
    date, is £295.16, added to cost, so the holding costs £12,100.16. All ten
    are sold on 06/11/2023 at 1,210.00 with a 5.00 fee and bought back on
    20/11/2023 at 1,200.00 with a 5.00 fee, so the sale is matched with the
    repurchase (TCGA 1992 s106A): proceeds 10 x 1,210.00 = £12,100.00,
    allowable costs 10 x 1,200.00 + 5.00 + 5.00 = £12,010.00, gain £90.00.
    The ten units held at the year end keep the holding's cost, ERI included,
    at £12,100.16; the gain does not show the ERI, so the cost is asserted.

    The euro amount converts to a 28-digit figure. Added to the cost
    unrounded, it left about 2E-11 behind once the whole holding was matched,
    and the run stopped on an assertion instead of producing a report.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2023-10-02,TRANSFER,,1,11805.00,0.00,GBP\n"
        "2023-10-02,BUY,CSH2,10,1180.00,5.00,GBP\n"
        "2023-11-06,SELL,CSH2,10,1210.00,5.00,GBP\n"
        "2023-11-20,BUY,CSH2,10,1200.00,5.00,GBP\n",
        encoding="utf-8",
    )

    result = run_cli(
        build_cmd(
            "--year", "2023", "--raw-file", str(raw), "--output", report_path(request)
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert "CSH2: 10.00, £12,100.16" in lines
    assert "Disposal proceeds:  £12,100.00" in lines
    assert "Allowable costs:    £12,010.00" in lines
    assert "Gain:                   £90.00" in lines


@pytest.mark.parametrize(
    ("periods", "eri_lines", "allowable_costs", "outcome"),
    [
        # Resident throughout, both periods count: £65.82 is income in
        # 2020/21, and the £23.58 distributed in 2021/22 is still added to cost.
        pytest.param(
            None,
            ["CSH2: £65.82 (included as dividend)"],
            "£11,899.40",
            ("Gain:", "£200.60"),
            id="resident",
        ),
        # Abroad from 30/04/2020, the first distribution date, and not back:
        # both periods are left out and the costs are the purchase alone.
        pytest.param(
            "2020-04-30:", [], "£11,810.00", ("Gain:", "£290.00"), id="left-for-good"
        ),
        # Abroad from a day later: the first period stays, the second goes.
        pytest.param(
            "2020-05-01:",
            ["CSH2: £65.82 (included as dividend)"],
            "£11,875.82",
            ("Gain:", "£224.18"),
            id="left-after-first",
        ),
        # Abroad for 2020 only: the first period goes and the second, paid
        # after coming back, stays.
        pytest.param(
            "2020-01-01:2020-12-31",
            [],
            "£11,833.58",
            ("Gain:", "£266.42"),
            id="came-back",
        ),
        # Abroad over the first period end, 31/10/2019, but back before its
        # distribution date, 30/04/2020. Only the distribution date counts
        # (reg 94(3)), so both periods stay, as for a resident.
        pytest.param(
            "2019-10-01:2020-03-31",
            ["CSH2: £65.82 (included as dividend)"],
            "£11,899.40",
            ("Gain:", "£200.60"),
            id="abroad-at-period-end-only",
        ),
    ],
)
def test_non_uk_resident_periods_drop_eri_income_and_cost_uplift(
    tmp_path: Path,
    request: pytest.FixtureRequest,
    periods: str | None,
    eri_lines: list[str],
    allowable_costs: str,
    outcome: tuple[str, str],
) -> None:
    """ERI distributed while not UK resident is neither income nor cost.

    Ten CSH2 units are held over the periods ending 31/10/2019 and
    31/10/2020, whose ERI KPMG states in pounds: £6.5820 and £2.3578 a unit,
    distributed on 30/04/2020 and 30/04/2021. They are sold on 16/11/2020,
    before the second distribution date. Only ERI charged to UK tax is added
    to cost (Offshore Funds (Tax) Regulations 2009, reg 99(3)), so a period
    left out drops from the allowable costs as well.
    """
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2019-10-01,TRANSFER,,1,11805.00,0.00,GBP\n"
        "2019-10-01,BUY,CSH2,10,1180.00,5.00,GBP\n"
        "2020-11-16,SELL,CSH2,10,1210.00,5.00,GBP\n",
        encoding="utf-8",
    )
    option = [] if periods is None else ["--non-uk-resident-periods", periods]

    result = run_cli(
        build_cmd(
            "--year",
            "2020",
            "--raw-file",
            str(raw),
            *option,
            "--output",
            report_path(request),
        )
    )

    lines = [line.strip() for line in result.stdout.splitlines()]
    assert [line for line in lines if line.startswith("CSH2:")] == eri_lines
    assert f"Allowable costs:    {allowable_costs}" in lines
    label, amount = outcome
    assert any(line.startswith(label) and line.endswith(f" {amount}") for line in lines)


def test_read_eri_raw_raises_on_invalid_date(tmp_path: Path) -> None:
    """An ERI date that cannot be read names its column, row and format."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(
        HEADER + f"{VALID_ISIN},32/13/2024,USD,1.23\n",
        encoding="utf8",
    )

    with pytest.raises(ParsingError) as exc:
        ERIRawParser.load_from_file(file_path)

    assert str(exc.value) == (
        f"While parsing {file_path}, row 2: Invalid date in column 'Fund Reporting "
        "Period End Date': '32/13/2024', expected DD/MM/YYYY, e.g. '30/06/2024'"
    )


@pytest.mark.parametrize("value", ["not-a-number", "NaN", "Infinity"])
def test_read_eri_raw_raises_on_invalid_decimal(tmp_path: Path, value: str) -> None:
    """Raise ParsingError when ERI decimal field is not a finite amount."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(
        HEADER + f"{VALID_ISIN},01/02/2024,USD,{value}\n",
        encoding="utf8",
    )

    with pytest.raises(ParsingError, match=f"Invalid decimal '{value}'"):
        ERIRawParser.load_from_file(file_path)


@pytest.mark.parametrize(
    "content", ["", "\n   \n,,,\n"], ids=["no bytes", "only blank rows"]
)
def test_read_eri_raw_raises_on_empty_file(tmp_path: Path, content: str) -> None:
    """Raise ParsingError when ERI file has no header row."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(content, encoding="utf8")

    with pytest.raises(ParsingError, match="ERI data file is empty"):
        ERIRawParser.load_from_file(file_path)


@pytest.mark.parametrize(
    "blank", ["", "   ", ",,,"], ids=["empty line", "only spaces", "only commas"]
)
def test_read_eri_raw_skips_a_blank_row(tmp_path: Path, blank: str) -> None:
    """A row with nothing in it is ignored, and the rows after it keep their lines."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(
        HEADER
        + f"{VALID_ISIN},01/02/2023,USD,1.23\n"
        + f"{blank}\n"
        + f"{VALID_ISIN},01/02/2024,USD,2.34\n",
        encoding="utf8",
    )

    transactions = ERIRawParser.load_from_file(file_path)

    assert [t.source.row for t in transactions if t.source] == [2, 4]


def test_read_eri_raw_reports_a_half_filled_row(tmp_path: Path) -> None:
    """A row with any cell filled is not blank: it is reported, at its own line."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(HEADER + "\n,01/02/2024,USD,1.23\n", encoding="utf8")

    with pytest.raises(ParsingError, match="Invalid ISIN value ''") as excinfo:
        ERIRawParser.load_from_file(file_path)

    assert excinfo.value.row_index == 3


@pytest.mark.parametrize(
    ("header", "row"),
    [
        (HEADER, f"{VALID_ISIN},01/02/2024,USD,1.23\n"),
        (
            (
                "Currency,Excess of reporting income over distribution,ISIN,"
                "Fund Reporting Period End Date\n"
            ),
            f"USD,1.23,{VALID_ISIN},01/02/2024\n",
        ),
        # Spaces around a name are not part of it, but those inside are.
        (
            (
                "currency, ISIN ,excess of reporting income over distribution,"
                "FUND REPORTING PERIOD END DATE\n"
            ),
            f"USD,{VALID_ISIN},1.23,01/02/2024\n",
        ),
    ],
    ids=["documented column order", "another column order", "another letter case"],
)
def test_read_eri_raw_parses_valid_row(tmp_path: Path, header: str, row: str) -> None:
    """Parse a well-formed ERI CSV row, reading each value by its column name."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(header + row, encoding="utf8")

    transactions = ERIRawParser.load_from_file(file_path)

    assert len(transactions) == 1
    entry = transactions[0]
    assert entry.isin == VALID_ISIN
    assert entry.date.isoformat() == "2024-02-01"
    assert entry.currency == "USD"
    assert entry.price == Decimal("1.23")


def test_read_eri_raw_raises_on_invalid_isin(tmp_path: Path) -> None:
    """Raise ParsingError when ISIN fails validation."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(
        HEADER + f"{INVALID_ISIN},01/02/2024,USD,1.23\n",
        encoding="utf8",
    )

    with pytest.raises(ParsingError, match=f"Invalid ISIN value '{INVALID_ISIN}'"):
        ERIRawParser.load_from_file(file_path)


@pytest.mark.parametrize(
    ("header", "match"),
    [
        pytest.param(
            "Foo,ISIN,Bar,Fund Reporting Period End Date,Currency,"
            "Excess of reporting income over distribution",
            "\nUnknown columns: 'Foo', 'Bar'.\n",
            id="unknown columns, in the header's order",
        ),
        pytest.param(
            "ISIN,Fund Reporting Period End Date,Currency",
            "\nMissing columns: 'Excess of reporting income over distribution'.\n",
            id="a column missing",
        ),
        pytest.param(
            HEADER.strip() + ",Currency",
            "\nRepeated columns: 'Currency'.\n",
            id="a column named twice",
        ),
        pytest.param(
            "ISIN,Currency,Currency,Excess of reporting income over distribution",
            "\nMissing columns: 'Fund Reporting Period End Date'. Repeated "
            "columns: 'Currency'.\n",
            id="one column named twice in place of another",
        ),
        # An inner space is part of the name.
        pytest.param(
            "ISIN,Fund  Reporting Period End Date,Currency,"
            "Excess of reporting income over distribution",
            "\nMissing columns: 'Fund Reporting Period End Date'. Unknown "
            "columns: 'Fund  Reporting Period End Date'.\n",
            id="two spaces inside a name",
        ),
        # The blank line is where the header belongs, so it is refused as blank.
        pytest.param(
            "\n" + HEADER.strip(),
            "This line must be the header, but it is blank. If the header is on a "
            "later line, delete the blank lines above it; otherwise put this "
            "header line in its place, with the names in the order of the values "
            "in each row:\n  ISIN,Fund Reporting Period End Date,Currency,Excess "
            "of reporting income over distribution",
            id="a blank line above the header",
        ),
    ],
)
def test_read_eri_raw_refuses_a_wrong_header(
    tmp_path: Path, header: str, match: str
) -> None:
    """A header that is not the four columns is reported, not left to its rows."""
    file_path = tmp_path / "eri.csv"
    file_path.write_text(
        f"{header}\n{VALID_ISIN},01/02/2024,USD,1.23\n", encoding="utf8"
    )

    with pytest.raises(ParsingError, match=re.escape(match)) as excinfo:
        ERIRawParser.load_from_file(file_path)

    assert excinfo.value.row_index == 1


def test_no_pdf_is_written_while_eri_uses_the_period_end_rate(tmp_path: Path) -> None:
    """The PDF waits until every ERI in it can use its distribution date's rate.

    The PDF is the record to file with a return, and a figure at the stand-in
    rate is not final. The dates are set from today so the ERI's distribution
    date, six months after its period end, is always still to come. Ten units
    are held over the period end, and its USD ERI is converted at the invented
    period-end rate in the run's own rates file. The terminal report is still
    printed, and the output says when the PDF can be had.
    """
    period_end = dt.datetime.now().date() - dt.timedelta(days=30)
    distribution = period_end + ERI_TAX_DATE_DELTA
    bought = period_end - dt.timedelta(days=20)
    year = period_end.year - (period_end < dt.date(period_end.year, 4, 6))
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        f"{bought},TRANSFER,,1,1005.00,0.00,GBP\n"
        f"{bought},BUY,EXAMPLE,10,100.00,5.00,GBP\n",
        encoding="utf-8",
    )
    eri = tmp_path / "eri.csv"
    eri.write_text(
        HEADER + f"XS0123456781,{period_end:%d/%m/%Y},USD,2.00\n", encoding="utf-8"
    )
    isins = tmp_path / "isins.csv"
    isins.write_text("ISIN,symbol\nXS0123456781,EXAMPLE\n", encoding="utf-8")
    rates = tmp_path / "rates.csv"
    rates.write_text(f"month,currency,rate\n{period_end},USD,1.25\n", encoding="utf-8")
    output = tmp_path / "report.pdf"

    result = run_cli(
        [
            sys.executable,
            "-m",
            "cgt_calc.main",
            "--year",
            str(year),
            "--raw-file",
            str(raw),
            "--eri-raw-file",
            str(eri),
            "--isin-translation-file",
            str(isins),
            "--exchange-rates-file",
            str(rates),
            "--output",
            str(output),
        ]
    )

    assert not output.exists()
    assert "Tax summary for" in result.stdout
    assert stderr_alerts(result.stderr)[-1] == (
        "WARNING: The PDF report was not written: the excess reported income in "
        "these figures is converted at the period-end rate until its fund "
        "distribution date, so the figures are not final. Run cgt-calc again on "
        f"or after {distribution}, when every rate they need is final, and the "
        "PDF report will be written."
    )
    assert result.stderr.splitlines()[-1] == (
        "Done! Calculations complete (PDF report not written)."
    )


def test_a_dollar_figure_dated_while_nothing_is_held_needs_no_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A figure is converted to pounds only where units are held.

    Ten units of a made-up fund are bought for 10 x 100.00 + 5.00 = 1,005.00
    on 01/06/2016 and sold for 10 x 110.00 - 5.00 = 1,095.00 on 01/12/2016,
    a gain of £90.00. The fund's one figure, 2.00 USD a unit for the period
    ending 31/03/2017, is within the 2016/17 report but after the sale. The
    run has its own empty rates file, so a rate another test adds to the
    shared one cannot hide a conversion. No rate for the figure's
    distribution date, 30/09/2017, ships with cgt-calc either, and strict
    mode, as CI runs, refuses to download one: converting the figure would
    stop the run.
    """
    monkeypatch.setenv("CGT_TEST_MODE_STRICT", "1")
    raw = tmp_path / "raw.csv"
    raw.write_text(
        "date,action,symbol,quantity,price,fees,currency\n"
        "2016-06-01,TRANSFER,,1,1005.00,0.00,GBP\n"
        "2016-06-01,BUY,EXAMPLE,10,100.00,5.00,GBP\n"
        "2016-12-01,SELL,EXAMPLE,10,110.00,5.00,GBP\n",
        encoding="utf-8",
    )
    eri = tmp_path / "eri.csv"
    eri.write_text(HEADER + "XS0123456781,31/03/2017,USD,2.00\n", encoding="utf-8")
    isins = tmp_path / "isins.csv"
    isins.write_text("ISIN,symbol\nXS0123456781,EXAMPLE\n", encoding="utf-8")
    rates = tmp_path / "rates.csv"
    rates.write_text("month,currency,rate\n", encoding="utf-8")

    result = run_cli(
        [
            sys.executable,
            "-m",
            "cgt_calc.main",
            "--year",
            "2016",
            "--raw-file",
            str(raw),
            "--eri-raw-file",
            str(eri),
            "--isin-translation-file",
            str(isins),
            "--exchange-rates-file",
            str(rates),
            "--no-report",
        ]
    )

    assert summary_figure(result.stdout, "Gain") == "90.00"
    assert stderr_alerts(result.stderr) == []
