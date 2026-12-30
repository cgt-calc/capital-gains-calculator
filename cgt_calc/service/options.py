"""Where the app has what a command-line option does.

The core's messages name options, which the app's user cannot pass.
"""

from __future__ import annotations

import re
from typing import Final

# None is an option that the app has no place for.
APP_NAMES: Final[dict[str, str | None]] = {
    "--year": "Year switch",
    **dict.fromkeys(
        (
            "--freetrade",
            "--freetrade-file",
            "--hl-dir",
            "--interactive-brokers-file",
            "--mssb",
            "--mssb-dir",
            "--raw",
            "--raw-file",
            "--revolut-file",
            "--schwab",
            "--schwab-award",
            "--schwab-award-file",
            "--schwab-dir",
            "--schwab-equity-award-json",
            "--schwab-file",
            "--schwab_equity_award_json",
            "--sharesight",
            "--sharesight-dir",
            "--trading212",
            "--trading212-dir",
            "--vanguard",
            "--vanguard-file",
        ),
        "Your accounts",
    ),
    **dict.fromkeys(
        ("--exchange-rates-file", "--isin-translation-file"), "Saved lookups"
    ),
    "--spin-offs-file": "Your answers",
    **dict.fromkeys(("--gifts-to-spouse", "--non-uk-resident-periods"), "Sort out"),
    **dict.fromkeys(("--output", "-o"), "Save PDF report"),
    **dict.fromkeys(
        (
            "--autoconvert-currency",
            "--cgt-exempt-tickers",
            "--dump-transactions",
            # A plain file with this data is refused, and the service takes no
            # other kind yet.
            "--eri-raw-file",
            "--from",
            "--help",
            "--income",
            "--initial-prices",
            "--initial-prices-file",
            "--interest-fund-tickers",
            "--no-balance-check",
            "--no-report",
            "--prices-file",
            "--print-completion",
            "--report",
            "--to",
            "--unrealized-gains",
            "--verbose",
            "--version",
            "-h",
            "-v",
        )
    ),
}


def options_in(text: str) -> list[dict[str, str]]:
    """List the options a message mentions that the app has a place for."""
    mentioned = dict.fromkeys(re.findall(r"--[a-z][\w-]*", text))
    return [
        {"option": option, "name": name}
        for option in mentioned
        if (name := APP_NAMES.get(option)) is not None
    ]
