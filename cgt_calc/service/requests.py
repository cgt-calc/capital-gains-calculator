"""The requests the service answers, and the JSON it answers them with.

What cgt-calc refuses with a message of its own is a `stop`, and so is a file it
cannot read. Anything else that goes wrong is a `fault`, a request with the wrong
fields included, because only a change to the app or to cgt-calc puts it right.
Money and quantities go out as text, because JavaScript reads a JSON number as a
float.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
import datetime as dt
from decimal import Decimal
from itertools import chain
import json
import logging
from pathlib import Path, PurePath
import re
import traceback
from typing import TYPE_CHECKING, Final, override
from uuid import uuid4

from cgt_calc import core
from cgt_calc.core.exceptions import (
    CgtError,
    ClosingPriceRequestError,
    ExternalApiError,
    InteractiveInputRequiredError,
    InvalidTransactionError,
    ParsingError,
    RejectedInput,
    UnclassifiedGiftError,
)
from cgt_calc.core.parsers.broker_registry import BrokerRegistry
from cgt_calc.core.parsers.hl import HargreavesLansdownParser
from cgt_calc.core.parsers.recognise import Recognised, files_of, recognise_file
from cgt_calc.core.render_pdf import render_pdf
from cgt_calc.core.report_view import build_report_view
from cgt_calc.core.tax_estimate import estimate_tax
from cgt_calc.core.util import row_detail

from .options import options_in

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Sequence
    from typing import TextIO

    from cgt_calc.core.model import BrokerTransaction, CapitalGainsReport

# The app sends its own number with every request, and the two must be the same.
# Raise it when a request or an answer changes. The first is 2, because 1 was a
# trial program that answered `hello` alike and other requests differently.
VERSION: Final = 2


class PdfRefusedError(CgtError):
    """Raised instead of writing a PDF that the app must not write."""

    def __init__(self, reason: str, message: str, **details: object) -> None:
        """Initialise; `reason` and `details` are for the app, `message` its user."""
        super().__init__(message)
        self.details = {"reason": reason, **details}


@dataclass(frozen=True)
class KeptReport:
    """A report the user can still save."""

    # A UUID, so that a later service never gives the same one: the app stops a long
    # calculation by ending the service, and can still show figures from it.
    calculation: str
    report: CapitalGainsReport


def _is_summary(file: Path) -> bool:
    """Tell whether a file is a Hargreaves Lansdown summary."""
    # The core says what is wrong with a file it cannot open.
    with suppress(OSError):
        if file.is_file():
            found = recognise_file(file, file, [HargreavesLansdownParser])
            return isinstance(found, Recognised)
    return False


@dataclass
class Service:
    """What the service knows from one request to the next."""

    list_folder: Path
    lookups_folder: Path
    # The latest report of each tax year. The app calculates every year in turn,
    # so the last one calculated is often not the one on screen.
    reports: dict[int, KeptReport] = field(default_factory=dict)
    # Every export in a request so far. A user can add files while the figures on
    # screen are from before, so a report's own files are not enough.
    exports: set[Path] = field(default_factory=set)
    # The core reads the contract notes beside a Hargreaves Lansdown summary,
    # although no request names them. The user can rename one at any time, so
    # every file in these folders counts as an export.
    note_folders: set[Path] = field(default_factory=set)
    yahoo_folder_set: bool = False

    @contextmanager
    def protecting(self, inputs: Sequence[Path]) -> Generator[None]:
        """Let no PDF replace an export of this request from here on.

        The exports are looked at last, so a summary whose download finishes while
        the core reads it is seen. One that has gone, been locked or been replaced
        by then is not.
        """
        try:
            yield
        finally:
            for given in inputs:
                files = [given]
                # Python 3.12 and 3.13 raise this in a folder they cannot search.
                with suppress(OSError):
                    files = [file for file, _ in files_of(given)]
                for file in files:
                    self.exports.add(file)
                    if _is_summary(file):
                        self.note_folders.add(file.parent)

    def could_be_export(self, path: Path) -> bool:
        """Tell whether a file could be one of the exports, by whatever name."""
        if not path.exists():
            return False
        folders = [folder for folder in self.note_folders if folder.is_dir()]
        beside = chain.from_iterable(folder.iterdir() for folder in folders)
        return any(
            path.samefile(export)
            for export in chain(self.exports, beside)
            if export.exists()
        )


@dataclass(frozen=True)
class Call:
    """One request's fields, and the warnings while it is answered."""

    given: object
    checks: list[str] = field(default_factory=list)


class _ChecksHandler(logging.Handler):
    """Keep the text of each warning, exactly as the command line prints it."""

    def __init__(self, checks: list[str]) -> None:
        """Initialise with the list to add to."""
        super().__init__(logging.WARNING)
        self.checks = checks

    @override
    def emit(self, record: logging.LogRecord) -> None:
        """Add the warning, with any row in it shown whole."""
        with row_detail(shown=True):
            self.checks.append(record.getMessage())


@contextmanager
def _collecting(checks: list[str]) -> Generator[None]:
    """Add the core's warnings to `checks`; other libraries' go nowhere."""
    logger = logging.getLogger("cgt_calc")
    handler = _ChecksHandler(checks)
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)


def _take_fields(
    given: object, required: set[str], optional: Iterable[str] = ()
) -> dict[str, object]:
    """Return a JSON object's fields, refusing a missing or unknown one."""
    if not isinstance(given, dict):
        raise TypeError("The fields must be a JSON object")
    if not required <= given.keys() <= required.union(optional):
        raise ValueError("A field is missing or unknown")
    return given


def _path(given: object) -> Path:
    # Refuses "-" too, which the core reads from standard input.
    if not isinstance(given, str) or not Path(given).is_absolute():
        raise ValueError("A path must be the text of an absolute path")
    return Path(given)


def _paths(given: object) -> tuple[Path, ...]:
    if not isinstance(given, list):
        raise TypeError("The files must be a list")
    return tuple(_path(path) for path in given)


def _income(given: object) -> Decimal:
    if not isinstance(given, str):
        raise TypeError("The income must be text")
    # As on the command line: the dot in 60.000 can separate thousands or pence.
    if not re.fullmatch(r"\d{1,12}", given):
        raise CgtError(
            "The income must be whole pounds, written in digits only such as 45000, "
            f"but it is '{given}'"
        )
    return Decimal(given)


def _is_pipe(path: Path) -> bool:
    # Python 3.12 and 3.13 raise this in a folder that cannot be searched.
    with suppress(OSError):
        return path.is_fifo()
    return False


def _refuse_unusable(files: Sequence[Path], *, needs_update: bool = False) -> None:
    """Refuse the files that `describe` gives a reason for, each with its reason."""
    # A report that a calculation leaves out on purpose has a reason too.
    skipped = {
        kind for broker in BrokerRegistry.brokers() for kind in broker.skipped_kinds
    }
    unusable = [
        RejectedInput(described.path, described.reason)
        for described in core.inspect(files)
        if described.reason and described.kind not in skipped
    ]
    if unusable:
        raise CgtError(
            "\n".join(file.reason for file in unusable),
            needs_update=needs_update,
            rejected_inputs=unusable,
        )


def _as_json(value: object) -> object:
    """Give `json.dumps` a value of the core's that it cannot write itself."""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    return vars(value)


def _checks(texts: Iterable[str]) -> list[object]:
    return [{"text": text, "options": options_in(text)} for text in texts]


def _fund_income(report: CapitalGainsReport) -> dict[str, object]:
    return {
        "fund_income_missing": report.eri_missing,
        "fund_income_estimated_until": report.eri_estimated_until,
    }


def hello(_service: Service, call: Call) -> dict[str, object]:
    """Say that the service has started and its version is the app's."""
    _take_fields(call.given, set())
    return {}


def describe(service: Service, call: Call) -> dict[str, object]:
    """Say what each file is. A calculation can still refuse one with no `reason`."""
    files = _paths(_take_fields(call.given, {"files"})["files"])
    with service.protecting(files):
        inspected = core.inspect(files)
    return {
        "files": [
            {**vars(described), "options": options_in(described.reason or "")}
            for described in inspected
        ]
    }


def calculate(service: Service, call: Call) -> dict[str, object]:
    """Calculate one tax year, and keep its report for `save_pdf`.

    `income` is the user's taxable income as text, in whole pounds, before the
    Personal Allowance and without the report's dividends, interest and miscellaneous
    income, which the core adds. Two parts it does not add, so the app must ask
    for them. While `tax` depends on the income, the report's income summary
    says when:

    - `explains_dividend_tax_credit`: always include the taxable amount of the
      dividends before 6 April 2016, not the amount received.
    - `explains_trading_allowance`: include the part of the miscellaneous income
      that the trading allowance covers, up to 1,000 pounds and no more, only if
      the allowance is used on other income or expenses are deducted instead.
    """
    given = _take_fields(call.given, {"files", "tax_year"}, {"income"})
    files, tax_year = _paths(given["files"]), given["tax_year"]
    if not isinstance(tax_year, int):
        raise TypeError("The tax year must be a whole number")
    if not service.yahoo_folder_set:
        # Imported here because it loads pandas. Despite its name, this moves
        # all the library's caches out of the home folder.
        import yfinance  # type: ignore[import-untyped]  # noqa: PLC0415

        yfinance.set_tz_cache_location(str(service.lookups_folder / "yahoo"))
        service.yahoo_folder_set = True
    # Around every stop up to the end of the read, so that the files of a stopped
    # calculation are protected too.
    with service.protecting(files):
        income = _income(given["income"]) if "income" in given else None
        # Dropped before any file is looked at, so that whatever goes wrong with one
        # leaves no earlier figures to save.
        service.reports.pop(tax_year, None)
        # The core would wait for a program to write to one.
        _refuse_unusable([file for file in files if _is_pipe(file)])
        request = core.CalculationRequest(
            tax_year=tax_year,
            inputs=files,
            exchange_rates_file=service.lookups_folder / "exchange_rates.csv",
            isin_translation_file=service.lookups_folder / "isin_translation.csv",
            spin_offs_file=service.list_folder / "spin_offs.csv",
        )
        try:
            with _collecting(call.checks):
                loaded = core.load(request)
        except (CgtError, OSError):
            raise
        except Exception:
            # Either a malformed file or a defect. The core tells them apart only
            # when it describes the files.
            _refuse_unusable(files, needs_update=True)
            raise
    with _collecting(call.checks):
        report = core.calculate(core.prepare(request, loaded))
        tax = estimate_tax(report, income)
        view = build_report_view(report)
    kept = KeptReport(str(uuid4()), report)
    service.reports[tax_year] = kept
    has_allowance = report.capital_gain_allowance is not None
    return {
        "calculation": kept.calculation,
        "report": view,
        "annual_exempt_amount": report.capital_gain_allowance,
        "tax_free_gain": report.tax_free_gain() if has_allowance else None,
        "taxable_gain": report.taxable_gain() if has_allowance else None,
        "holdings": [
            {
                "symbol": holding.symbol,
                "shown_quantity": holding.shown_quantity,
                "shown_cost": holding.shown_cost,
            }
            for holding in report.holdings()
        ],
        "tax": {"amount": tax} if isinstance(tax, Decimal) else tax,
        "pdf": _fund_income(report),
        "checks": _checks(call.checks),
    }


def save_pdf(service: Service, call: Call) -> dict[str, object]:
    """Write the report with the figures on screen to the file the user chose."""
    given = _take_fields(call.given, {"calculation", "path"})
    path = _path(given["path"])
    kept = next(
        (
            kept
            for kept in service.reports.values()
            if kept.calculation == given["calculation"]
        ),
        None,
    )
    if kept is None:
        # The year may have no newer figures: its new calculation can have stopped, or
        # an earlier service made these.
        raise PdfRefusedError(
            "calculation",
            "These figures can no longer be saved. Calculate the tax year again, then "
            "save the PDF.",
        )
    if not kept.report.is_fund_income_final:
        raise PdfRefusedError(
            "fund_income",
            "The PDF cannot be saved yet: this report lacks some excess reported "
            "income of a fund, or converts it at an exchange rate that is not final.",
            **_fund_income(kept.report),
        )
    # The core names the file after the path's stem, so any other ending would
    # write a file that the user did not choose.
    if path.name != f"{path.stem}.pdf":
        raise PdfRefusedError(
            "name", "Choose a name that ends in .pdf for the PDF report."
        )
    if service.could_be_export(path):
        raise PdfRefusedError(
            "export",
            "This file may be one of the files you added, so it was not replaced. "
            "Choose another name or folder for the PDF report.",
        )
    render_pdf(kept.report, output_path=path)
    return {}


REQUESTS: Final[dict[str, Callable[[Service, Call], dict[str, object]]]] = {
    "hello": hello,
    "describe": describe,
    "calculate": calculate,
    "save_pdf": save_pdf,
}


def _row(transaction: BrokerTransaction | None) -> dict[str, object] | None:
    """Say which row a stop is about, without its money or description."""
    if transaction is None:
        return None
    source = transaction.source
    return {
        "path": None if source is None else source.file,
        "row": None if source is None else source.row,
        "date": transaction.date,
        "action": str(transaction.action),
        "symbol": transaction.symbol,
        "quantity": transaction.quantity,
    }


def _kind(error: CgtError | OSError) -> tuple[str, dict[str, object]]:
    """Say what kind of stop an error is, with what the app shows for it."""
    match error:
        case PdfRefusedError():
            return "pdf", error.details
        case InvalidTransactionError(shortfall=shortfall) if shortfall is not None:
            return "short_holding", shortfall._asdict()
        case InvalidTransactionError():
            return "transaction", {}
        case UnclassifiedGiftError():
            return "gift", {}
        case InteractiveInputRequiredError(symbol=symbol, date=date, held=held):
            # The new share can be held already, but it is not its own source.
            sources = [each for each in held if each != symbol]
            return "spin_off_source", {"symbol": symbol, "date": date, "held": sources}
        case ExternalApiError() | ClosingPriceRequestError():
            asked = ("service", "currency", "date", "isin", "symbol")
            values = {name: getattr(error, name, None) for name in asked}
            return "lookup_failed", {
                name: value for name, value in values.items() if value is not None
            }
        case ParsingError(file=file, row_index=row):
            return "file", {"path": file, "row": row}
        case OSError(filename=filename):
            return "file_access", {"path": filename}
        case CgtError(rejected_inputs=rejected) if rejected:
            return "unusable_files", {"files": [each._asdict() for each in rejected]}
    return "other", {}


def _stop(error: CgtError | OSError, checks: Iterable[str]) -> dict[str, object]:
    """Describe a refusal from what the error holds, never from its text."""
    kind, details = _kind(error)
    message = (
        str(error)
        if isinstance(error, CgtError)
        else "A file could not be read or written. Check that it is still in its "
        "place and that no other program is using it, then try again."
    )
    return {
        "kind": kind,
        "message": message,
        "options": options_in(message),
        "needs_update": isinstance(error, CgtError) and error.needs_update,
        "row": _row(getattr(error, "transaction", None)),
        "details": details,
        "checks": _checks(checks),
    }


def _place(error: Exception) -> str:
    """Name the innermost file and line of cgt-calc's that an error came through."""
    place = ""
    for frame, line in traceback.walk_tb(error.__traceback__):
        if frame.f_globals.get("__name__", "").startswith("cgt_calc."):
            path = PurePath(frame.f_code.co_filename).as_posix()
            # From the package on: what comes before can name the user.
            place = f"{path.rpartition('cgt_calc/')[2]}:{line}"
    return place


def answer(service: Service, line: bytes, diagnostics: TextIO) -> str:
    """Answer one line with one line, whatever is in it."""
    reply: dict[str, object] = {"v": VERSION, "id": None}
    try:
        message = json.loads(line)
        reply["id"] = message.get("id")
        if message.get("v") != VERSION:
            # In another version the same words can mean something else.
            return json.dumps({**reply, "mismatch": {"service": VERSION}})
        _take_fields(message, {"v", "id", "do"}, {"with"})
        request = REQUESTS[message["do"]]
        call = Call(message.get("with", {}))
        try:
            outcome = {"result": request(service, call)}
        except (CgtError, OSError) as err:
            outcome = {"stop": _stop(err, call.checks)}
        return json.dumps({**reply, **outcome}, default=_as_json)
    except Exception as err:  # noqa: BLE001
        # Its message can hold amounts and paths, so neither side is given it. The
        # name of a module that a packaged app lacks holds neither.
        module = f" {err.name}" if isinstance(err, ImportError) else ""
        diagnostics.write(f"fault {type(err).__name__} {_place(err)}{module}\n")
        diagnostics.flush()
        return json.dumps({**reply, "fault": {}})
