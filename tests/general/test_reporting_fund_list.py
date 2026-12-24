"""Tests for the warning about a held reporting fund with no ERI figures.

The runs use real entries of HMRC's list of reporting funds, bundled in
cgt_calc/resources/reporting_fund_list.csv from the list of 4 December 2026,
for funds with no bundled ERI figures, held under made-up names:

- CAC, LU1681046931: a reporting fund from 2019-10-01, still one;
- CROWN, IE00B66MZ845: a reporting fund from 2012-01-01 to 2020-04-01;
- TBC, LU0511383928: start "To Be Confirmed", still one;
- MIXED, LU2280335451: start "To Be Confirmed" until 2022-01-28, and a
  reporting fund again from 2022-01-29;
- SLIP, IE00BZ16DV34: a reporting fund from 2016-03-01 to 0224-09-11, an end
  before its start, so read as still one;
- ONEDAY, GB00B02F7788: a reporting fund from 2010-06-01 to 2010-06-01.

Units count as held on a day when the holding has them at its end. Trades
are in pounds, so no exchange rate is needed.
"""

from __future__ import annotations

import datetime as dt
import subprocess
from typing import TYPE_CHECKING

import pytest

from tests.general.test_eri_gaps import ERI_HEADER, RAW_HEADER, _report
from tests.utils import build_cmd, no_eri_figures_warning

if TYPE_CHECKING:
    from pathlib import Path

TRANSLATIONS = (
    "LU1681046931,CAC\n"
    "IE00B66MZ845,CROWN\n"
    "LU0511383928,TBC\n"
    "LU2280335451,MIXED\n"
    "IE00BZ16DV34,SLIP\n"
    "GB00B02F7788,ONEDAY\n"
    "IE00BFMXXD54,VUAG\n"
    "US0378331005,AAPL\n"
)
NO_FIGURES = "cgt-calc has no excess reported income figures for it"


def _warning(names: str, isin: str, status: str) -> str:
    return f"{no_eri_figures_warning(names, isin, status)}\n"


def _run(
    tmp_path: Path,
    trades: list[str],
    *,
    reports: tuple[str, ...] = (),
    translations: str = TRANSLATIONS,
) -> subprocess.CompletedProcess[str]:
    """Run cgt-calc for 2021/22 over RAW `trades`."""
    raw = tmp_path / "raw.csv"
    raw.write_text(RAW_HEADER + "".join(f"{row}\n" for row in trades), "utf-8")
    eri = tmp_path / "eri.csv"
    eri.write_text(ERI_HEADER + "".join(f"{row}\n" for row in reports), "utf-8")
    isins = tmp_path / "isins.csv"
    isins.write_text(f"ISIN,symbol\n{translations}", "utf-8")
    return subprocess.run(
        build_cmd(
            "--raw-file",
            str(raw),
            "--eri-raw-file",
            str(eri),
            "--isin-translation-file",
            str(isins),
            "--year",
            "2021",
            "--no-balance-check",
            "--no-report",
        ),
        capture_output=True,
        encoding="utf-8",
        check=False,
    )


@pytest.mark.parametrize(
    ("trades", "warning"),
    [
        pytest.param(
            ["2020-05-01,BUY,CAC,10,40.00,0.00,GBP"],
            _warning("CAC", "LU1681046931", "as a reporting fund from 2019-10-01"),
            id="still a reporting fund",
        ),
        pytest.param(
            [
                "2019-01-10,BUY,CAC,10,40.00,0.00,GBP",
                "2019-10-02,SELL,CAC,10,40.00,0.00,GBP",
            ],
            _warning("CAC", "LU1681046931", "as a reporting fund from 2019-10-01"),
            id="held at the end of its start date",
        ),
        pytest.param(
            ["2020-04-01,BUY,CROWN,10,40.00,0.00,GBP"],
            _warning(
                "CROWN",
                "IE00B66MZ845",
                "as a reporting fund from 2012-01-01 to 2020-04-01",
            ),
            id="bought on its end date",
        ),
        pytest.param(
            ["2020-05-01,BUY,TBC,10,40.00,0.00,GBP"],
            _warning(
                "TBC",
                "LU0511383928",
                "as a reporting fund, with a start date to be confirmed",
            ),
            id="start to be confirmed",
        ),
        pytest.param(
            [
                "2020-05-01,BUY,MIXED,10,40.00,0.00,GBP",
                "2021-12-01,SELL,MIXED,10,40.00,0.00,GBP",
            ],
            _warning(
                "MIXED",
                "LU2280335451",
                "as a reporting fund until 2022-01-28, with a start date to be "
                "confirmed",
            ),
            id="start to be confirmed, with an end",
        ),
        pytest.param(
            ["2022-03-01,BUY,MIXED,10,40.00,0.00,GBP"],
            _warning("MIXED", "LU2280335451", "as a reporting fund from 2022-01-29"),
            id="held during the second of two entries only",
        ),
        pytest.param(
            ["2021-12-01,BUY,MIXED,10,40.00,0.00,GBP"],
            _warning(
                "MIXED",
                "LU2280335451",
                "as a reporting fund until 2022-01-28, with a start date to be "
                "confirmed",
            ),
            id="held during both entries, named once",
        ),
        pytest.param(
            ["2020-05-01,BUY,SLIP,10,40.00,0.00,GBP"],
            _warning("SLIP", "IE00BZ16DV34", "as a reporting fund from 2016-03-01"),
            id="an end before its start",
        ),
    ],
)
def test_warns_about_a_held_reporting_fund_with_no_figures(
    tmp_path: Path, trades: list[str], warning: str
) -> None:
    """A holding HMRC lists as a reporting fund on a day it held units warns.

    CAC sold on 2019-10-02 was held at the end of 2019-10-01, its start date.
    CROWN bought on 2020-04-01 was held at the end of its end date. MIXED held
    from 2020-05-01 to 2021-11-30 overlaps only its first entry, which ends
    2022-01-28; bought on 2022-03-01, only its second, from 2022-01-29; bought
    on 2021-12-01 and kept, both, and the warning names it once, with the
    first entry the list gives.
    """
    result = _run(tmp_path, trades)

    assert result.returncode == 0, result.stderr
    assert warning in result.stderr
    assert result.stderr.count(NO_FIGURES) == 1


def test_warns_once_for_two_names_of_one_fund(tmp_path: Path) -> None:
    """Two holdings the ISIN data gives one ISIN share a warning."""
    result = _run(
        tmp_path,
        [
            "2020-05-01,BUY,CAC,10,40.00,0.00,GBP",
            "2020-05-01,BUY,CACX,10,40.00,0.00,GBP",
        ],
        translations="LU1681046931,CAC,CACX\n",
    )

    assert result.returncode == 0, result.stderr
    assert (
        _warning("CAC, CACX", "LU1681046931", "as a reporting fund from 2019-10-01")
        in result.stderr
    )
    assert result.stderr.count(NO_FIGURES) == 1


@pytest.mark.parametrize(
    ("trades", "reports"),
    [
        pytest.param(
            [
                "2019-01-10,BUY,CAC,10,40.00,0.00,GBP",
                "2019-10-01,SELL,CAC,10,40.00,0.00,GBP",
            ],
            (),
            id="sold on its start date",
        ),
        pytest.param(
            ["2020-04-02,BUY,CROWN,10,40.00,0.00,GBP"],
            (),
            id="bought the day after its end date",
        ),
        pytest.param(
            [
                "2011-06-01,BUY,CROWN,10,40.00,0.00,GBP",
                "2011-12-01,SELL,CROWN,10,40.00,0.00,GBP",
                "2020-05-01,BUY,CROWN,10,40.00,0.00,GBP",
            ],
            (),
            id="sold before its start, bought after its end",
        ),
        pytest.param(
            ["2020-05-01,BUY,ONEDAY,10,40.00,0.00,GBP"],
            (),
            id="bought after its start and end on one day",
        ),
        pytest.param(
            [
                "2020-05-01,BUY,CAC,10,40.00,0.00,GBP",
                "2020-12-01,SELL,CAC,10,40.00,0.00,GBP",
            ],
            (_report(dt.date(2020, 9, 30), "0.00", "LU1681046931"),),
            id="a figure from --eri-raw-file",
        ),
        pytest.param(
            [
                "2020-05-01,BUY,VUAG,10,40.00,0.00,GBP",
                "2020-06-15,SELL,VUAG,10,40.00,0.00,GBP",
            ],
            (),
            id="bundled figures",
        ),
        pytest.param(
            ["2020-05-01,BUY,AAPL,10,40.00,0.00,GBP"],
            (),
            id="not on HMRC's list",
        ),
        pytest.param(
            ["2020-05-01,BUY,NOISIN,10,40.00,0.00,GBP"],
            (),
            id="no ISIN",
        ),
    ],
)
def test_no_warning(tmp_path: Path, trades: list[str], reports: tuple[str]) -> None:
    """No warning without a held day inside HMRC's dates, or with a figure.

    CAC sold on its start date, 2019-10-01, was last held at the end of
    2019-09-30. CROWN bought on 2020-04-02 is held only after its end date;
    held from 2011-06-01 to 2011-11-30 and from 2020-05-01, never between its
    start, 2012-01-01, and its end, 2020-04-01. ONEDAY's end on its start date
    is a real end, so units bought in 2020 are held after it. A nil figure for
    CAC's period ending 2020-09-30 is a figure; the units held from 2020-05-01
    to 2020-11-30 reach no other period end it would predict.
    VUAG (IE00BFMXXD54), a reporting fund from 2019-05-14, has bundled
    figures; held to 2020-06-14, it reaches none of its 30 June period ends,
    so no dollar figure needs a rate. AAPL's ISIN is not on HMRC's list;
    NOISIN has no ISIN.
    """
    result = _run(tmp_path, trades, reports=reports)

    assert result.returncode == 0, result.stderr
    assert NO_FIGURES not in result.stderr
