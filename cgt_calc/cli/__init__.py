"""Capital Gain Calculator command line interface."""

from __future__ import annotations

import decimal
import logging
import sys
from typing import TYPE_CHECKING

from colorama import Fore

from cgt_calc import core
from cgt_calc.core.exceptions import CgtError, TransactionDumpError
from cgt_calc.core.logging import setup_logging, style_text
from cgt_calc.core.model import DatePeriod
from cgt_calc.core.parsers.broker_registry import BrokerRegistry
from cgt_calc.core.render_pdf import render_pdf
from cgt_calc.core.request import CalculationRequest
from cgt_calc.core.transaction_dumper import dump_transactions
from cgt_calc.version import get_version

# The whole module: importing its function of the same name would hide it.
from . import render_text
from .args_parser import (
    create_parser,
    parse_arguments,
    reject_duplicate_stdin,
    reject_schwab_file_and_dir,
    resolve_reporting_period,
)

if TYPE_CHECKING:
    import argparse
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from cgt_calc.core.model import BrokerTransaction

LOGGER = logging.getLogger(__name__)

# Printed after the traceback of a failure cgt-calc did not expect, and after
# the message of one marked as needing an update (CgtError.needs_update). Each
# URL stays whole on a line of its own. The link check reads this file as text,
# so the documentation URL would stop being checked, without failing, if it
# were split across two strings.
REPORTING_FOOTER = """\
This may need a cgt-calc update. Upgrade and retry; for an import, use a fresh,
unchanged export. If it still fails, open an issue with cgt-calc {version}, the
complete error, and the smallest redacted example that still fails:
https://github.com/cgt-calc/capital-gains-calculator/issues/new
Never upload unredacted data. What to send and what to redact:
https://cgt-calc.uk/reporting-problems/"""


def _paths_written_after_dump(args: argparse.Namespace) -> Iterator[tuple[Path, str]]:
    """Yield each file the rest of this run may write, and what it is.

    The dump is saved before anything else, so a destination naming one of
    these would be silently replaced by the time the run finished. The report
    name follows render_pdf.render_pdf.
    """
    if not args.no_report:
        yield args.output, "the report from --output"
        # The PDF is named after the report's stem, so an --output carrying
        # any other suffix, or none, still lands here.
        yield (
            args.output.parent / f"{args.output.stem}.pdf",
            "the PDF report from --output",
        )
    for cache, option in (
        (args.exchange_rates_file, "--exchange-rates-file"),
        (args.isin_translation_file, "--isin-translation-file"),
        (args.spin_offs_file, "--spin-offs-file"),
    ):
        if cache is not None:
            yield cache, f"the cache from {option}"


def _save_transaction_dump(
    args: argparse.Namespace, transactions: Sequence[BrokerTransaction]
) -> None:
    """Write the parsed transactions to the new CSV file the user asked for."""
    path: Path = args.dump_transactions
    destination = path.resolve()
    for other, description in _paths_written_after_dump(args):
        if other.resolve() == destination:
            raise TransactionDumpError(
                f"--dump-transactions path '{path}' is also {description}, "
                "which this run writes after saving the dump. Choose a "
                "different filename."
            )
    if not path.parent.is_dir():
        raise TransactionDumpError(
            f"--dump-transactions directory '{path.parent}' does not exist. "
            "Create it, or choose a path in a directory that does."
        )
    try:
        with path.open("x", encoding="utf-8", newline="") as stream:
            dump_transactions(transactions, stream)
    except FileExistsError as err:
        raise TransactionDumpError(
            f"--dump-transactions file '{path}' already exists. Choose a new "
            "filename, or move the existing file out of the way."
        ) from err
    except OSError as err:
        raise TransactionDumpError(
            f"Could not write parsed transactions to '{path}': {err}. A partly "
            "written file may be left behind; remove it or choose another "
            "filename before retrying."
        ) from err
    count = len(transactions)
    noun = "transaction" if count == 1 else "transactions"
    LOGGER.info(
        style_text(
            f"Saved {count} parsed {noun} to {path}",
            colour=Fore.CYAN,
            emoji="💾",
            stream=sys.stderr,
        )
    )


def request_from_args(args: argparse.Namespace) -> CalculationRequest:
    """Turn the parsed arguments into the request the calculation takes."""
    return CalculationRequest(
        tax_year=args.year,
        period=DatePeriod(args.period_from, args.period_to)
        if args.period_from
        else None,
        inputs=tuple(args.inputs),
        input_files={
            option.name: path
            for option in BrokerRegistry.input_options()
            if (path := getattr(args, option.name))
        },
        prices_file=args.prices_file,
        exchange_rates_file=args.exchange_rates_file,
        isin_translation_file=args.isin_translation_file,
        spin_offs_file=args.spin_offs_file,
        interest_fund_tickers=tuple(args.interest_fund_tickers),
        cgt_exempt_tickers=tuple(args.cgt_exempt_tickers),
        non_uk_resident_periods=tuple(args.non_uk_resident_periods),
        balance_check=args.balance_check,
        autoconvert_currency=args.autoconvert_currency,
        calc_unrealized_gains=args.calc_unrealized_gains,
        gifts_to_spouse=args.gifts_to_spouse,
    )


def calculate_cgt(args: argparse.Namespace) -> None:
    """Perform all the computations."""
    request = request_from_args(args)
    loaded = core.load(request)

    if args.dump_transactions is not None:
        _save_transaction_dump(args, loaded.transactions)

    prepared = core.prepare(request, loaded)
    # Print the summary now so it remains visible if the second pass fails.
    # Both strings are newline-terminated already; avoid a trailing blank line
    # so piped output stays stable under newline normalisation.
    print(render_text.render_first_pass(prepared.totals, prepared.portfolio), end="")
    report = core.calculate(prepared)
    print(render_text.render_text(report, args.income), end="")

    # Generate PDF report. The PDF is the record to file with a return, so it
    # is not written while any figure uses a stand-in exchange rate.
    if args.no_report:
        done_msg = "Done! Calculations complete (PDF generation skipped)."
    elif report.eri_missing or report.eri_estimated_until is not None:
        if report.eri_missing:
            LOGGER.warning(
                "The PDF report was not written: the income in this report lacks "
                "the excess reported income listed above. A newer cgt-calc may "
                "include these figures: upgrade first. Otherwise add each figure "
                "with --eri-raw-file once the fund has published it, and run "
                "cgt-calc again."
            )
        if report.eri_estimated_until is not None:
            LOGGER.warning(
                "The PDF report was not written: the excess reported income in "
                "these figures is converted at the period-end rate until its fund "
                "distribution date, so the figures are not final. Run cgt-calc "
                "again on or after %s, when every rate they need is final, and "
                "the PDF report will be written.",
                report.eri_estimated_until,
            )
        done_msg = "Done! Calculations complete (PDF report not written)."
    else:
        render_pdf(report, output_path=args.output)
        done_msg = "Done! Report generated successfully."
    LOGGER.info(style_text(done_msg, colour=Fore.GREEN, emoji="🎉", stream=sys.stderr))


def main() -> int:
    """Run main function."""

    # Enable colourised logging.
    setup_logging()

    # Throw exception on accidental float usage
    decimal.getcontext().traps[decimal.FloatOperation] = True

    parser = create_parser()

    if len(sys.argv) == 1:
        parser.print_help()
        return 0

    args = parse_arguments(parser, sys.argv[1:])
    reject_duplicate_stdin(parser, args)
    reject_schwab_file_and_dir(parser, args)
    resolve_reporting_period(parser, args)

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    try:
        calculate_cgt(args)
    except CgtError as err:
        if args.verbose:
            LOGGER.exception("Exception:")
        else:
            # Print error without traceback
            LOGGER.error("%s", err)
        if err.needs_update:
            LOGGER.info(REPORTING_FOOTER.format(version=get_version()))
        return 1
    except Exception:
        # Last-resort catch for unexpected exceptions
        LOGGER.critical("Unexpected error!")
        LOGGER.exception("Details:")
        LOGGER.info(REPORTING_FOOTER.format(version=get_version()))
        return 1
    except KeyboardInterrupt:
        # Not an Exception, so neither branch above sees it.
        message = "Stopped by Ctrl-C before the run finished."
        if args.verbose:
            LOGGER.exception(message)
        else:
            LOGGER.error(message)
        # Re-raised so that Python still ends the process as killed by
        # SIGINT, which tells a calling shell or script to stop too. The hook
        # only keeps Python from printing a traceback after the line above.
        sys.excepthook = lambda *_: None
        raise

    return 0


def init() -> None:
    """Entry point."""
    sys.exit(main())
