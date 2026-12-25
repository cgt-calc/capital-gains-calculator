"""Handle stock spin-offs."""

from __future__ import annotations

import csv
import logging
import sys
from typing import TYPE_CHECKING, Final

from .csv_columns import CsvColumns
from .exceptions import (
    InteractiveInputRequiredError,
    ParsingError,
    UnexpectedColumnCountError,
    reading_as,
    saving,
    without_file,
)
from .util import is_blank_row, save_csv

if TYPE_CHECKING:
    import datetime as dt
    from pathlib import Path

    from .model import Position

CHOICES_TO_SHOW: Final = 10
SPIN_OFFS_HEADER: Final = ["dst", "src"]
SPIN_OFFS_COLUMNS: Final = CsvColumns(tuple(SPIN_OFFS_HEADER))
LOGGER = logging.getLogger(__name__)


class SpinOffHandler:
    """Handles spin-offs."""

    def __init__(
        self,
        spin_offs_file: Path | None = None,
    ):
        """Load data from spin_offs_file."""
        self.spin_offs_file = spin_offs_file
        self.cache = self._read_spin_offs_file()

    def _read_spin_offs_file(self) -> dict[str, str]:
        cache: dict[str, str] = {}
        if self.spin_offs_file is None or not self.spin_offs_file.is_file():
            return cache

        with (
            reading_as("utf-8-sig", self.spin_offs_file),
            self.spin_offs_file.open(encoding="utf-8-sig") as fin,
        ):
            csv_reader = csv.DictReader(fin)
            header = csv_reader.fieldnames
            # Checked before any row: a file of one mapping and no header has
            # no row left to check, and would be read as empty. The rows are
            # then read by the names as declared, whatever their spelling.
            if header is not None:
                csv_reader.fieldnames = list(
                    SPIN_OFFS_COLUMNS.positions(header, self.spin_offs_file)
                )
            # The row each new ticker was first read from, to name it in the error.
            first_rows: dict[str, int] = {}
            for line in csv_reader:
                # A value beyond the last column is filed under the key None.
                extra = line.pop(None, None)
                if extra is not None:
                    raise UnexpectedColumnCountError(
                        [*line.values(), *extra],
                        len(SPIN_OFFS_HEADER),
                        self.spin_offs_file,
                        row_index=csv_reader.line_num,
                    )
                # Skip harmless blank rows left by editors or tooling.
                if is_blank_row(line.values()):
                    continue
                # A short row leaves the missing column as None. Spaces typed
                # beside the comma are not part of a ticker.
                dst = (line["dst"] or "").strip()
                src = (line["src"] or "").strip()
                if not dst or not src:
                    raise ParsingError(
                        self.spin_offs_file,
                        "this row needs both tickers: the new one under dst, and "
                        "the one it was spun off from under src.",
                        row_index=csv_reader.line_num,
                    )
                # Keeping the later row would drop the earlier one's source
                # without a word. The same row twice says nothing new.
                earlier = cache.get(dst)
                if earlier is not None and earlier != src:
                    raise ParsingError(
                        self.spin_offs_file,
                        f"{dst} is spun off from {src} here but from {earlier} "
                        f"on row {first_rows[dst]}. Keep the row that is right.",
                        row_index=csv_reader.line_num,
                    )
                cache[dst] = src
                first_rows.setdefault(dst, csv_reader.line_num)
            return cache

    def _write_spin_off_file(self) -> None:
        if self.spin_offs_file is None:
            return
        data_rows = [[dst, src] for dst, src in self.cache.items()]
        with saving("spin-offs", self.spin_offs_file, without_file("--spin-offs-file")):
            save_csv(self.spin_offs_file, [SPIN_OFFS_HEADER, *data_rows])

    def get_spin_off_source(
        self, symbol: str, date: dt.date, portfolio: dict[str, Position]
    ) -> str:
        """Given a spin-off ticker gets the spin-off source."""
        if symbol in self.cache:
            return self.cache[symbol]

        # Renaming a sold-out holding leaves an entry with no shares.
        held = sorted(
            name for name, position in portfolio.items() if position.quantity > 0
        )
        if not sys.stdin.isatty():
            raise InteractiveInputRequiredError(
                symbol, date, self.spin_offs_file, held=held
            )

        while True:
            # This would ideally be fetched from some stock DB but yfinance does not
            # provide any info on SpinOffs
            try:
                ticker = input(
                    "For a spin-off, please enter the original ticker from which the "
                    f"new stock (symbol: {symbol}) was spun off on {date}: "
                )
            except EOFError as err:
                raise InteractiveInputRequiredError(
                    symbol, date, self.spin_offs_file, held=held, input_ended=True
                ) from err
            if ticker in portfolio:
                break
            LOGGER.error(
                "Invalid ticker: %s, couldn't find it in the portfolio!", ticker
            )
            choices = sorted(portfolio)
            shown = ", ".join(choices[:CHOICES_TO_SHOW]) or "none"
            if len(choices) > CHOICES_TO_SHOW:
                LOGGER.info(
                    "Available choices (first %d of %d): %s",
                    CHOICES_TO_SHOW,
                    len(choices),
                    shown,
                )
            else:
                LOGGER.info("Available choices: %s", shown)
        self.cache[symbol] = ticker
        self._write_spin_off_file()
        return ticker
