"""Warn about a held fund on HMRC's list of reporting funds with no ERI figures.

A reporting fund reports excess income for every reporting period (Offshore
Funds (Tax) Regulations 2009, reg 90), taxed on the holder as income (reg 94).
cgt-calc bundles figures for some providers only, so a holding HMRC lists as a
reporting fund, held while it was one, with no figure from the bundled data or
`--eri-raw-file`, may have income missing.
"""

from __future__ import annotations

from collections import defaultdict
import csv
import datetime as dt
from importlib import resources
import io
import logging
from typing import TYPE_CHECKING

from cgt_calc.resources import RESOURCES_PACKAGE

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from .model import Isin

LOGGER = logging.getLogger(__name__)

LIST_FILE = "reporting_fund_list.csv"
DOCS_URL = "https://cgt-calc.uk/offshore-funds/#funds-with-no-figures"

# A reporting fund's start and end; either may be unknown (None).
Period = tuple[dt.date | None, dt.date | None]


def listed_periods(isins: Collection[str]) -> dict[str, list[Period]]:
    """Return each entry of HMRC's list of reporting funds for `isins`.

    The start is None when HMRC gives it as "To Be Confirmed", and the end is
    None while the fund is still a reporting fund. An end before the start,
    such as 0224-09-11 for a fund listed from 2016-03-01, is a slip in the
    list, so it is read as no end: the fund is not left unchecked.
    """
    text = resources.files(RESOURCES_PACKAGE).joinpath(LIST_FILE).read_text("utf-8")
    periods: defaultdict[str, list[Period]] = defaultdict(list)
    for row in csv.DictReader(io.StringIO(text)):
        if row["isin"] not in isins:
            continue
        start = dt.date.fromisoformat(row["start"]) if row["start"] else None
        end = dt.date.fromisoformat(row["end"]) if row["end"] else None
        if start and end and end < start:
            end = None
        periods[row["isin"]].append((start, end))
    return dict(periods)


def _describe(period: Period) -> str:
    start, end = period
    if start is None:
        until = f" until {end}" if end else ""
        return f"as a reporting fund{until}, with a start date to be confirmed"
    return f"as a reporting fund from {start}" + (f" to {end}" if end else "")


def report_funds_without_figures(
    held: Mapping[str, Collection[tuple[dt.date, dt.date]]],
    owners: Mapping[str, Isin],
    reports: Mapping[Isin, Collection[str]],
) -> None:
    """Warn, once a fund, about each held reporting fund with no ERI figure.

    `held` gives the days each holding had units at a day's end, as first and
    last days of each run of them; `owners` the ISIN of each holding; and
    `reports` the names that each fund's ERI rows, bundled or from
    `--eri-raw-file`, reach. The missing-period checks cover those names.
    """
    reached = {name for names in reports.values() for name in names}
    unreached = {
        name: owners[name]
        for name in sorted(held)
        if name in owners and name not in reached
    }
    if not unreached:
        return
    listed = listed_periods(set(unreached.values()))
    found: dict[Isin, tuple[list[str], Period]] = {}
    for name, isin in unreached.items():
        for period in listed.get(isin, ()):
            start, end = period
            if any(
                (start is None or start <= last) and (end is None or first <= end)
                for first, last in held[name]
            ):
                found.setdefault(isin, ([], period))[0].append(name)
                break

    for isin, (names, period) in found.items():
        LOGGER.warning(
            "HMRC's list shows %s (ISIN %s) %s, and you may have held units while "
            "it was one, but cgt-calc has no excess reported income figures for "
            "it. If you are taxed in the UK on excess income it reported for a "
            "period you held units at the end of, that income is missing from "
            "your income and from the cost of your units, so a gain on them may "
            "be shown too high. A newer cgt-calc may include its figures: upgrade "
            "first. If the latest release still lacks them, check that it was a "
            "reporting fund while you held units, and add the figures from its "
            "reports with --eri-raw-file, entering 0 for a period the report "
            "states as nil. See %s",
            ", ".join(names),
            isin,
            _describe(period),
            DOCS_URL,
        )
