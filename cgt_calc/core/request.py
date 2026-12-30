"""What a calculation is asked for, and the checks every caller's request gets."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import datetime as dt
import stat
from typing import TYPE_CHECKING

from .const import EARLIEST_TAX_YEAR, STDIN_PATH
from .dates import get_tax_year_for_date
from .exceptions import CgtError, RejectedInput, without_file

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping, Sequence
    from pathlib import Path

    from .model import DatePeriod
    from .parsers.base_parsers import InputOption


@dataclass(frozen=True, kw_only=True)
class CalculationRequest:
    """One calculation: the files to read, the tax year and the choices made.

    Every field is plain data, so that a request can be built by any program
    and written down. `input_files` is keyed by the name of the option that
    takes the file, such as `schwab_file` or `eri_raw_file`. A cache left out
    is neither read nor written.

    What needs no file is checked here; `core.load` checks the paths.
    """

    # The first year of the tax year to report, 2024 for 2024/25.
    tax_year: int
    # Reports only these days, both included, instead of the whole tax year.
    period: DatePeriod | None = None
    # Files, folders or `-`, whose broker is recognised from their contents.
    inputs: tuple[Path, ...] = ()
    input_files: Mapping[str, Path] = field(default_factory=dict)
    prices_file: Path | None = None
    exchange_rates_file: Path | None = None
    isin_translation_file: Path | None = None
    spin_offs_file: Path | None = None
    interest_fund_tickers: tuple[str, ...] = ()
    cgt_exempt_tickers: tuple[str, ...] = ()
    non_uk_resident_periods: tuple[DatePeriod, ...] = ()
    balance_check: bool = True
    autoconvert_currency: bool = False
    calc_unrealized_gains: bool = False
    gifts_to_spouse: bool = False

    def __post_init__(self) -> None:
        """Put the tickers in upper case and refuse dates that cannot be meant."""
        for name in ("interest_fund_tickers", "cgt_exempt_tickers"):
            tickers = (ticker.strip().upper() for ticker in getattr(self, name))
            object.__setattr__(self, name, tuple(filter(None, tickers)))
        for start, end in self.non_uk_resident_periods:
            if end is not None and end < start:
                raise CgtError(
                    f"non_uk_resident_periods: the period from {start} to {end} "
                    "ends before it starts"
                )
        self._check_tax_year()

    def _check_tax_year(self) -> None:
        """Refuse a year cgt-calc does not support, or a period outside it."""
        if self.period is None:
            latest = dt.datetime.now().year
            if not EARLIEST_TAX_YEAR <= self.tax_year <= latest:
                raise CgtError(
                    f"tax_year must be between {EARLIEST_TAX_YEAR} and {latest}, "
                    f"got {self.tax_year}"
                )
            return
        if self.tax_year < EARLIEST_TAX_YEAR:
            raise CgtError(
                f"tax_year must not be before {EARLIEST_TAX_YEAR}, got {self.tax_year}"
            )
        start, end = self.period
        if end is None:
            raise CgtError(f"period: the period from {start} needs an end date")
        if end < start:
            raise CgtError(
                f"period: the period from {start} to {end} ends before it starts"
            )
        if {get_tax_year_for_date(start), get_tax_year_for_date(end)} != {
            self.tax_year
        }:
            # The year is not made into a date: any number can be given here,
            # such as 202324, and a date holds none after 9999.
            raise CgtError(
                f"period: {start} to {end} is not within tax_year {self.tax_year}, "
                f"6 April {self.tax_year} to 5 April {self.tax_year + 1}"
            )


def check_input_path(path: Path, shown: str, *, folder: bool) -> None:
    """Refuse a path that is not an existing file or folder that can be read.

    `shown` is the path as it was given, for the message.
    """
    if not path.exists():
        raise CgtError(f"path does not exist: '{shown}'")
    if folder:
        if not path.is_dir():
            raise CgtError(f"expected directory path, got: '{shown}'")
        try:
            next(path.iterdir(), None)
        except OSError as err:
            raise CgtError(f"unable to read directory path: '{shown}': {err}") from err
        return
    if path.is_fifo():
        # Opening a pipe blocks until a writer attaches, and the probe would
        # consume from the stream the real read needs.
        return
    if not path.is_file():
        raise CgtError(f"expected file path, got: '{shown}'")
    _check_readable(path, shown)


def check_cache_path(path: Path, shown: str) -> None:
    """Refuse a cache path that holds something other than a readable file.

    A path that does not exist yet is where the cache will be saved.
    """
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return
    except (OSError, ValueError) as err:
        # Path.exists() would call a cache in a folder that cannot be searched
        # missing, and the run would go on without it.
        raise CgtError(f"unable to read file path: '{shown}': {err}") from err
    if stat.S_ISDIR(mode):
        raise CgtError(f"expected file path, got directory: '{shown}'")
    if not stat.S_ISREG(mode):
        # Every cache is read back through Path.is_file(), so a pipe,
        # socket or device would be written to and then never read again.
        raise CgtError(f"expected regular file path, got: '{shown}'")
    _check_readable(path, shown)


def _check_readable(path: Path, shown: str) -> None:
    try:
        with path.open("rb"):
            pass
    except OSError as err:
        raise CgtError(f"unable to read file path: '{shown}': {err}") from err


@contextmanager
def _naming(
    field_name: str, advice: str = "", *, export: Path | None = None
) -> Generator[None]:
    """Name the request's field in a refusal of its path.

    `export` is the path when it is a plain INPUT, for `rejected_inputs`.
    """
    try:
        yield
    except (CgtError, OSError) as err:
        # On Python 3.12 and 3.13, asking whether a path exists raises an
        # OSError when its folder cannot be searched.
        rejected = [] if export is None else [RejectedInput(export, str(err))]
        raise CgtError(
            f"{field_name}: {err}{advice}", rejected_inputs=rejected
        ) from err


def check_paths(request: CalculationRequest, options: Sequence[InputOption]) -> None:
    """Refuse a request whose files cannot be the ones meant.

    `options` are the names `input_files` may use. An unknown name or a
    missing file would otherwise leave a whole export out of the report
    without a word.
    """
    folders = {option.name: option.folder for option in options}
    for name, path in request.input_files.items():
        if name not in folders:
            raise CgtError(
                f"input_files: no option is named '{name}'. The names are "
                f"{', '.join(folders)}"
            )
        with _naming(f"input_files['{name}']"):
            if folders[name] or path != STDIN_PATH:
                check_input_path(path, str(path), folder=folders[name])
    for path in request.inputs:
        with _naming("inputs", export=path):
            if path != STDIN_PATH:
                check_input_path(path, str(path), folder=path.is_dir())
    # A folder option given `-` names a folder, not standard input.
    files = [path for name, path in request.input_files.items() if not folders[name]]
    if (given := [*files, *request.inputs].count(STDIN_PATH)) > 1:
        raise CgtError(
            "input_files and inputs: '-' reads from stdin and can be given only "
            f"once, but was given {given} times"
        )
    if request.prices_file is not None:
        with _naming("prices_file"):
            check_input_path(
                request.prices_file, str(request.prices_file), folder=False
            )
    for name, cache in (
        ("exchange_rates_file", request.exchange_rates_file),
        ("isin_translation_file", request.isin_translation_file),
        ("spin_offs_file", request.spin_offs_file),
    ):
        if cache is not None:
            advice = without_file(f"--{name.replace('_', '-')}")
            with _naming(name, f". {advice}"):
                check_cache_path(cache, str(cache))
