#!/usr/bin/env python3
"""The calculation beside the test build's window, without a command line.

The window's program starts this and sends one JSON message a line; each gets
one line back. A stand-in: it calculates the made-up example only. Progress and
warnings go to the error stream.
"""

from __future__ import annotations

import errno
import json
import logging
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Any

from cgt_calc import core
from cgt_calc.core.exceptions import CgtError
from cgt_calc.core.render_pdf import render_pdf

if TYPE_CHECKING:
    from cgt_calc.core.model import CapitalGainsReport

PROTOCOL = 1


class Service:
    """Answers the requests, and keeps the last report to save it as a PDF."""

    def __init__(self) -> None:
        """Start with nothing calculated."""
        self.report: CapitalGainsReport | None = None

    def answer(self, message: dict[str, Any]) -> dict[str, object]:
        """Do what one message asks for."""
        if message["v"] != PROTOCOL:
            raise CgtError(f"unknown message version {message['v']}")
        requests = {
            "hello": self.hello,
            "calculate": self.calculate,
            "save-pdf": self.save_pdf,
            "read": self.read,
        }
        return requests[message["do"]](**message["with"])

    def hello(self) -> dict[str, object]:
        """Say that everything is imported and ready."""
        return {}

    def calculate(self, example: str, rates: str, isins: str) -> dict[str, object]:
        """Calculate the example and return its figures as text."""
        files = Path(example)
        request = core.CalculationRequest(
            tax_year=2020,
            input_files={
                "schwab_file": files / "schwab_transactions.csv",
                "mssb_dir": files / "morgan_stanley",
                "trading212_dir": files / "trading212",
            },
            exchange_rates_file=Path(rates),
            isin_translation_file=Path(isins),
        )
        report = core.calculate(core.prepare(request, core.load(request)))
        self.report = report
        return {
            "disposals": str(report.disposal_count),
            "proceeds": f"£{report.disposal_proceeds:,.2f}",
            "costs": f"£{report.allowable_costs:,.2f}",
            "gain": f"£{report.total_gain():,.2f}",
            "taxable": f"£{report.taxable_gain():,.2f}",
        }

    def save_pdf(self, path: str) -> dict[str, object]:
        """Write the last report to exactly `path`, which the user has confirmed."""
        chosen = Path(path)
        # render_pdf picks its own ending: "my.report" would become "my.pdf",
        # a file nobody agreed to replace.
        if chosen.name != f"{chosen.stem}.pdf":
            raise CgtError(f"a report's name must end in .pdf, got '{chosen.name}'")
        if self.report is None:
            raise CgtError("nothing has been calculated yet")
        render_pdf(self.report, chosen)
        return {}

    def read(self, path: str) -> dict[str, object]:
        """Open a remembered file and say whether it could be read."""
        try:
            with Path(path).open("rb") as file:
                file.read(1)
        except OSError as err:
            # The name of the code only: a message would hold the path.
            return {"outcome": errno.errorcode.get(err.errno or 0, "unknown")}
        return {"outcome": "read"}


def main() -> None:
    """Answer requests until the window's program closes the input."""
    replies = sys.stdout
    # Nothing but replies may reach the window, whatever a library prints.
    sys.stdout = sys.stderr
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    service = Service()
    for line in sys.stdin.buffer:
        message = json.loads(line)
        reply: dict[str, object] = {"v": PROTOCOL, "id": message["id"]}
        try:
            reply["result"] = service.answer(message)
        except (CgtError, OSError) as err:
            reply["error"] = str(err)
        print(json.dumps(reply), file=replies, flush=True)


if __name__ == "__main__":
    main()
