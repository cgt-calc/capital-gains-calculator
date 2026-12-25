"""Second pass: matching disposals against acquisitions."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, replace
import datetime as dt
from decimal import Decimal
from fractions import Fraction
import logging
from typing import TYPE_CHECKING, NamedTuple

from .const import (
    BED_AND_BREAKFAST_DAYS,
    ERI_TAX_DATE_DELTA,
    MAX_CONTENDED_DATES_SHOWN,
    UK_CURRENCY,
)
from .exceptions import CalculationError
from .model import (
    CalculationEntry,
    CalculationLog,
    CurrencyCode,
    ExcessReportedIncome,
    ExcessReportedIncomeDistribution,
    HmrcTransactionData,
    Position,
    RuleType,
    SpinOff,
)
from .non_reporting import carry_mark, classify_disposal, mark_holdings
from .rename_planning import connected_names, end_name
from .stock_split_planning import unconverted_known_split_message
from .stock_splits import (
    StockSplitDetail,
    StockSplitEvent,
    UnresolvedRatio,
    scale_quantity,
    unscale_quantity,
)
from .transaction_log import add_to_list, has_key
from .util import normalize_amount, round_decimal, strip_zeros

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .calculator_state import CalculatorState
    from .model import Isin
    from .stock_split_planning import KnownSplit
    from .stock_splits import SplitTransformation

LOGGER = logging.getLogger(__name__)


class WalkResult(NamedTuple):
    """What one walk over the days accumulated."""

    disposal_count: int
    disposal_proceeds: Decimal
    allowable_costs: Decimal
    gains_by_date: dict[dt.date, Decimal]
    """Each day's gains: the rate a gain is taxed at depends on its date."""
    capital_loss: Decimal
    gift_loss: Decimal
    exempt_disposal_count: int
    exempt_disposal_proceeds: Decimal
    calculation_log: CalculationLog


class DayIdentity(NamedTuple):
    """What one holding is called on the day a disposal of it is identified."""

    end_name: str
    """The name the day's renames leave the holding under."""

    acquired_under: str
    """The name today's purchases of the holding were recorded under."""

    pool_name: str
    """The name the holding's Section 104 pool is kept under today."""

    names: frozenset[str]
    """Every name today's renames give the holding, this one included."""


@dataclass
class DisposalContext:
    """The running state of one disposal as the identification rules consume it."""

    symbol: str
    identity: DayIdentity
    cost_holder: str
    date_index: dt.date
    no_gain_no_loss: bool
    disposal: HmrcTransactionData
    disposal_quantity: Decimal
    amount_left: Decimal
    fees_left: Decimal
    current_quantity: Decimal
    current_amount: Decimal
    chargeable_gain: Decimal
    calculation_entries: list[CalculationEntry]

    def take_share(self, units: Decimal) -> tuple[Decimal, Decimal]:
        """Take `units` out of what is left to match, with their proceeds and fees.

        A disposal's proceeds and fees are shared out between the acquisitions
        it is identified with, and a share need not divide evenly. Left as long
        decimals, the shares add back up to a hair more or less than the whole,
        which is enough to round a gain of exactly half a penny the wrong way.
        So a share is rounded to ten decimal places, as costs are, and the
        part that finishes the disposal takes whatever is left: the parts then
        add up to the disposal's own figures exactly.

        The units come off the count here too, because which part finishes
        the disposal is read from it.
        """
        if units == self.disposal_quantity:
            amount, fees = self.amount_left, self.fees_left
        else:
            amount = normalize_amount(
                units * self.disposal.amount / self.disposal.quantity
            )
            fees = normalize_amount(units * self.disposal.fees / self.disposal.quantity)
        self.disposal_quantity -= units
        self.amount_left -= amount
        self.fees_left -= fees
        return amount, fees


def _share_of_cost(units: Decimal, quantity: Decimal, amount: Decimal) -> Decimal:
    """Return what `units` of an acquisition of `quantity` for `amount` cost.

    Multiplied before dividing, to keep the division's rounding error out of
    the figure. The result is rounded to ten decimal places, and an amount
    need not sit on that grid, because a conversion out of any other currency
    leaves a repeating decimal. A part of it rounded up can then come to more
    than the whole, and no part of an acquisition costs more than all of it,
    so the whole is also the cap. Claiming all of it costs all of it exactly.
    """
    if units == quantity:
        return amount
    return min(normalize_amount(units * amount / quantity), amount)


class Matcher:
    """Matches disposals against acquisitions across the whole history."""

    def __init__(
        self,
        state: CalculatorState,
        tax_year_start_date: dt.date,
        tax_year_end_date: dt.date,
        interest_fund_tickers: list[str],
        date_in_tax_year: Callable[[dt.date], bool],
        is_cgt_exempt: Callable[[str], bool],
        eri_in_pounds: Callable[[ExcessReportedIncome], ExcessReportedIncome],
    ):
        """Create matcher object."""
        self.history = state.history
        self.run = state.run
        self.tax_year_start_date = tax_year_start_date
        self.tax_year_end_date = tax_year_end_date
        self.interest_fund_tickers = interest_fund_tickers
        self.date_in_tax_year = date_in_tax_year
        self.is_cgt_exempt = is_cgt_exempt
        self.eri_in_pounds = eri_in_pounds
        # Each report converted to pounds, kept here because the prepared
        # history is read-only to the matcher.
        self._eris_in_pounds: dict[tuple[dt.date, str], ExcessReportedIncome] = {}
        # What each name holds as the day being walked opens, before any of
        # the day's rows. Only the days that record a rename need it, and only
        # to tell a holding of a name's own from what the day put there.
        self._day_open_pools: dict[str, Position] = {}
        # The runs of days each name had units at a day's end, first and last.
        self.held_spans: dict[str, list[tuple[dt.date, dt.date]]] = {}

    def get_eri(self, symbol: str, date: dt.date) -> ExcessReportedIncome | None:
        """Return Excess Reported Income at specific date for the input symbol.

        The report is converted to pounds the first time it is asked for, and
        the converted one is kept for the rest of the run.
        """
        key = (date, symbol)
        if key not in self._eris_in_pounds:
            eri = self.history.eris.get(date, {}).get(symbol)
            if eri is None:
                return None
            self._eris_in_pounds[key] = self.eri_in_pounds(eri)
        return self._eris_in_pounds[key]

    def _note_missing_end(
        self, day: dt.date, symbol: str, missing_ends: list[tuple[dt.date, str, Isin]]
    ) -> None:
        """Collect a period end the fund held as `symbol` has no report for."""
        isin = self.run.predicted_eri_ends.get(day, {}).get(symbol)
        if isin is not None:
            missing_ends.append((day, symbol, isin))

    def _record_missing_eris(self, date_index: dt.date) -> None:
        """Record each period end today the fund has no report for, if held.

        Units held at the end of the day are the ones the day's ERI would have
        counted.
        """
        for symbol, isin in self.run.predicted_eri_ends.get(date_index, {}).items():
            position = self.run.portfolio.get(symbol)
            if position is not None and position.quantity > 0:
                self.run.missing_eris.setdefault((isin, date_index), symbol)

    def _record_held(self, day: dt.date) -> None:
        """Extend each name's run of held days to `day`, or start a new one."""
        for symbol, position in self.run.portfolio.items():
            if position.quantity <= 0:
                continue
            spans = self.held_spans.setdefault(symbol, [])
            if spans and spans[-1][1] == day - dt.timedelta(days=1):
                spans[-1] = (spans[-1][0], day)
            else:
                spans.append((day, day))

    def _record_missing_eris_matched(
        self, missing_ends: list[tuple[dt.date, str, Isin]], repurchase_day: dt.date
    ) -> None:
        """Record each period end before a repurchase the fund has no report for.

        Units disposed of by a period end and identified with a repurchase
        after it count as held at it (reg 94(3A)), so its figure is missing
        for them too.
        """
        for day, symbol, isin in missing_ends:
            if day < repurchase_day:
                self.run.missing_eris.setdefault((isin, day), symbol)

    def _warn_ticker_only_eri(self, eri: ExcessReportedIncome) -> None:
        """Warn, once, that a report just added to a holding's cost may not be its.

        Called where a report is applied, not where it is found: a report
        dated while nothing was held changes nothing, and needs no warning.
        """
        warning = self.history.ticker_only_eri_warnings.get(eri.symbol)
        if warning is not None and eri.symbol not in self.run.ticker_only_eri_warned:
            self.run.ticker_only_eri_warned.add(eri.symbol)
            LOGGER.warning("%s", warning)

    def _note_estimated_eri(
        self, eri: ExcessReportedIncome, *, in_pdf: bool = True
    ) -> None:
        """Warn once, and record for the PDF, that a figure uses a stand-in rate.

        Called only where the report prints a figure that may include it: an
        entry within the report's window for a pool carrying it, or its income
        distributed within the window, which record it for the PDF; or a
        holding's cost in the terminal portfolio (`in_pdf` false), which the
        PDF does not show. For a whole tax year a PDF figure does include it.
        A shortened window can end between a disposal and its
        30-day repurchase, so the disposal's entry may print no ERI; it still
        counts, which holds the PDF back rather than risk a stand-in figure in
        it. The CLI writes no PDF until the latest recorded distribution date.
        """
        key = (eri.date, eri.symbol)
        if not eri.provisional_rate:
            return
        if in_pdf:
            self.run.provisional_eris[key] = eri.distribution_date
        if key in self.run.provisional_eri_warned:
            return
        self.run.provisional_eri_warned.add(key)
        LOGGER.warning(
            "The excess reported income of %s for the period ending %s is "
            "converted at the period-end rate for now: cgt-calc uses the rate "
            "for its fund distribution date, %s, once that date has come. Run "
            "cgt-calc again on or after that date for the final figure.",
            eri.symbol,
            eri.date,
            eri.distribution_date,
        )

    def _note_eri_in_printed_pools(
        self, date_index: dt.date, entries: dict[str, list[CalculationEntry]]
    ) -> None:
        """Note the ERI each pool printed on this day carries in its cost.

        `entries` is the day's calculation log, keyed `kind$pool`, which holds
        only days within the report's window. A renamed pool's ERI has moved
        to its new name. An entry may print no figure that includes the ERI,
        such as a disposal matched only with a 30-day repurchase after a
        shortened window, and it still holds the PDF back.
        """
        renamed = self.history.rename_list.get(date_index, {})
        for key in entries:
            pool = key.partition("$")[2]
            for eri in self.run.pool_eris.get(renamed.get(pool, pool), []):
                self._note_estimated_eri(eri)

    def _note_eri_in_held_pools(self) -> None:
        """Warn about the ERI in each holding's cost the terminal prints.

        Called once the walk reaches the report's end. The terminal portfolio
        shows every holding still held then, with its cost; the PDF does not,
        so this ERI does not hold the PDF back.
        """
        for symbol, position in self.run.portfolio.items():
            if position.quantity > 0:
                for eri in self.run.pool_eris.get(symbol, []):
                    self._note_estimated_eri(eri, in_pdf=False)

    def _carry_eri(self, pool: str, eri: ExcessReportedIncome) -> None:
        """Note that a pool's cost now carries this report, unless it is in pounds.

        A disposal from the pool before the report's distribution date is then
        flagged (see `_match_section_104`). Sterling needs no rate, so a report
        in pounds is the same figure whichever date is used. When part of a
        pool was held at the period end and part bought back within 30 days,
        the report reaches the pool twice and is noted once.
        """
        pool_eris = self.run.pool_eris[pool]
        if (
            self.history.eris[eri.date][eri.symbol].currency != UK_CURRENCY
            and eri not in pool_eris
        ):
            pool_eris.append(eri)

    def _disposal_log_prefix(self, date_index: dt.date, symbol: str) -> str:
        """Name the kind of disposal recorded for a symbol on a day.

        A sale with a gift to someone unconnected is one ordinary disposal,
        reported as a sale.

        A disposal of an instrument the user has classified as CGT-exempt is
        named "exempt" whichever kind it is, so a gift of one is reported as an
        exempt disposal rather than as a gift.
        """
        if self.is_cgt_exempt(symbol):
            return "exempt"
        key = (date_index, symbol)
        connected = self.history.gift_disposals.get(key)
        if connected:
            return "gift"
        if connected is None or key in self.history.sale_days:
            return "sell"
        return "gift-unconnected"

    def process_acquisition(
        self,
        symbol: str,
        date_index: dt.date,
    ) -> list[CalculationEntry]:
        """Process single acquisition."""
        record = self.history.acquisition_list[date_index][symbol]
        acquisition = record.total
        acquisition_amount = acquisition.amount
        spin_offs_here = [
            spin_off
            for spin_off in self.history.spin_offs.get(date_index, [])
            if spin_off.dest == symbol
        ]
        spin_off = spin_offs_here[0] if spin_offs_here else None
        if spin_offs_here:
            # A spin-off carries a share of the source's cost across, and the
            # original cost is apportioned between the two holdings at the
            # reorganisation itself (CG51976). The first pass could only
            # estimate the source pool, so it recorded an estimate for this
            # holding; here the pool is authoritative and in GBP. Record the
            # corrected figure on the run and take the source's side at the
            # same moment, so that what one gives up is what the other
            # receives. The recorded acquisition is left alone: it may also
            # hold ordinary purchases of the same symbol, and the first pass's
            # history stays as written.
            carried = Decimal(0)
            # Several rows for one spin-off, as when the holding is split
            # across brokers, are one reorganisation: the split of value is by
            # the whole of what was received, and the source gives up its
            # share once. Rows from different sources stay separate events,
            # taken in the order they happened. Which source a row names is
            # the holding it names, not the spelling: a rename between two
            # rows of one event leaves them under two names, and apportioning
            # each on its own takes a second share of a pool the first has
            # already reduced.
            renames = self.history.rename_list.get(date_index, {})
            events: dict[str, list[SpinOff]] = {}
            for row in spin_offs_here:
                events.setdefault(end_name(renames, row.source), []).append(row)
            for source_symbol, rows in events.items():
                first = rows[0]
                source = self.run.portfolio[
                    self._spin_off_pool(date_index, source_symbol, first.dest)
                ]
                assert first.source_price is not None
                assert first.dest_price is not None
                received = sum((row.quantity for row in rows), Decimal(0))
                source_value = source.quantity * first.source_price
                total_value = source_value + received * first.dest_price
                proportion = source_value / total_value if total_value else Decimal(1)
                share = round_decimal((1 - proportion) * source.amount, 2)
                carried += share
                self.run.spin_off_entries[date_index][source_symbol].append(
                    CalculationEntry(
                        RuleType.SPIN_OFF,
                        quantity=source.quantity,
                        amount=-source.amount,
                        new_quantity=source.quantity,
                        gain=None,
                        # Fees, if any, are already accounted for on the
                        # acquisition of spun-off shares
                        fees=Decimal(0),
                        new_pool_cost=source.amount - share,
                        allowable_cost=source.amount - share,
                        spin_off=first,
                    )
                )
                source.amount -= share
            # The estimate is not used at all: the real share of the source
            # pool goes in beside what the day genuinely put into the holding.
            acquisition_amount = (
                record.purchased.amount + record.cost_only.amount + carried
            )
            self.run.spin_off_corrected_amounts[date_index, symbol] = acquisition_amount
        modified_amount = acquisition_amount
        position = self.run.portfolio[symbol]
        # Cost needs units to be part of. A FEE for a holding with none - a
        # name nothing is held under, or a holding already sold - would wait
        # in an empty pool and be added to whatever was next bought under the
        # name, and nothing establishes that it belongs there. A name that a
        # rename today or later connects to another is not checked: cost
        # written under one side of a rename is carried to the other when the
        # rename is applied, and the rename-day refusals are built on that.
        # It is a gap: the other name may hold no units either, and the cost
        # then joins a later purchase under either name, which is the case
        # refused here. It is left open on purpose: only a Vanguard ticker
        # change writes a rename row, and the UK funds a FEE is meant for have
        # no ticker to change.
        if (
            record.cost_only.amount != 0
            and position.quantity + acquisition.quantity == 0
            and not any(
                day >= date_index and symbol in {old, new}
                for day, renames in self.history.rename_list.items()
                for old, new in renames.items()
            )
        ):
            raise CalculationError(
                f"Cannot add the cost of the FEE row for {symbol} on "
                f"{date_index}: no units of {symbol} are held that day. Check "
                "the row's symbol and date. If the holding is recorded under "
                "another name, write the FEE row under that name. If you had "
                "disposed of all of it by then, whether this cost belongs to "
                "the units disposed of cannot be established: record the "
                "amount as an ADJUSTMENT instead, which adds it to no cost "
                "(consider professional advice)."
            )
        calculation_entries = []
        # A management fee is cost with no shares, and a fee of nothing is
        # neither, so a day can record either without the other.
        assert acquisition.quantity >= 0
        assert acquisition_amount >= 0

        bnb_acquisition = HmrcTransactionData()
        bed_and_breakfast_fees = Decimal(0)
        # Cost with no shares behind it on a day that also brought shares is
        # logged as an entry of its own, so the report does not state it as
        # the fees of those shares. A day of cost alone is logged as one
        # Section 104 entry with no units.
        cost_only = (
            record.cost_only if acquisition.quantity > 0 else HmrcTransactionData()
        )
        shares_cost = acquisition_amount - cost_only.amount

        # What an earlier disposal took under the 30-day rule has to leave the
        # pool at the price it was given, and it was identified against the
        # day's genuine acquisitions alone. Priced over everything the day
        # brought in, a day that also received shares by reorganisation would
        # hand the disposal one figure and take a smaller one out of the pool,
        # leaving the difference to be relieved a second time.
        identifiable = self._identifiable_acquisition(date_index, symbol)
        if identifiable.quantity > 0 and has_key(self.run.bnb_list, date_index, symbol):
            bnb_acquisition = self.run.bnb_list[date_index][symbol]
            assert bnb_acquisition.quantity <= identifiable.quantity
            bnb_cost_basis = _share_of_cost(
                bnb_acquisition.quantity, identifiable.quantity, identifiable.amount
            )
            modified_amount -= bnb_cost_basis
            modified_amount += bnb_acquisition.amount
            # A repurchase gives up what its own units cost and takes on the
            # basis the disposal it replaces carried, so shares that cost
            # nothing leave it holding nothing. Nil is a real cost, not a
            # broken invariant.
            assert modified_amount >= 0
            bed_and_breakfast_fees = (
                identifiable.fees * bnb_acquisition.quantity / identifiable.quantity
            )
            calculation_entries.append(
                CalculationEntry(
                    rule_type=RuleType.BED_AND_BREAKFAST,
                    quantity=bnb_acquisition.quantity,
                    amount=-bnb_acquisition.amount,
                    new_quantity=position.quantity + bnb_acquisition.quantity,
                    new_pool_cost=position.amount + bnb_acquisition.amount,
                    fees=bed_and_breakfast_fees,
                    allowable_cost=shares_cost,
                    eri_units=bnb_acquisition.eri_units,
                )
            )
        # A pool bought into from nothing no longer carries the ERI it had,
        # unless a 30-day repurchase brings back the cost a disposal took.
        if position.quantity == 0 and bnb_acquisition.quantity == 0:
            self.run.pool_eris.pop(symbol, None)
        for eri in bnb_acquisition.eri_units:
            self._carry_eri(symbol, eri)
        self.run.portfolio[symbol] += Position(
            acquisition.quantity,
            modified_amount,
        )
        if (
            acquisition.quantity - bnb_acquisition.quantity > 0
            or bnb_acquisition.quantity == 0
        ):
            calculation_entries.append(
                CalculationEntry(
                    rule_type=RuleType.SECTION_104,
                    quantity=acquisition.quantity - bnb_acquisition.quantity,
                    amount=-(
                        modified_amount - bnb_acquisition.amount - cost_only.amount
                    ),
                    new_quantity=position.quantity + acquisition.quantity,
                    new_pool_cost=position.amount + modified_amount - cost_only.amount,
                    fees=acquisition.fees - bed_and_breakfast_fees - cost_only.fees,
                    allowable_cost=shares_cost,
                    spin_off=spin_off,
                )
            )
        # A fee's cost goes into the pool whatever became of the day's shares,
        # so it is stated even when a 30-day claim has taken every one of them.
        if cost_only.amount != 0:
            calculation_entries.append(
                CalculationEntry(
                    rule_type=RuleType.SECTION_104,
                    quantity=Decimal(0),
                    amount=-cost_only.amount,
                    new_quantity=position.quantity + acquisition.quantity,
                    new_pool_cost=position.amount + modified_amount,
                    fees=cost_only.fees,
                    allowable_cost=cost_only.amount,
                )
            )
        return calculation_entries

    def process_disposal(
        self,
        symbol: str,
        date_index: dt.date,
        *,
        no_gain_no_loss: bool = False,
    ) -> tuple[Decimal, list[CalculationEntry]]:
        """Process a single disposal.

        With ``no_gain_no_loss`` the event is a transfer to a spouse/civil
        partner: it uses the same same-day/30-day/Section 104 identification as a
        disposal, but each matched tranche's deemed proceeds equal its allowable
        cost so the gain is nil (TCGA 1992 s58), and the source rows come from
        ``transfer_to_spouse_list`` (which carry no fees and no proceeds).
        """
        disposal = (
            self.history.transfer_to_spouse_list
            if no_gain_no_loss
            else self.history.disposal_list
        )[date_index][symbol]
        # A transfer to a spouse is recorded after the day's renames have been
        # applied, so the pool is read under the name the day leaves the
        # holding under rather than the name that opened the day holding it.
        # Which acquisition the day's purchases make up is the same question
        # either way.
        identity = self._day_identity(symbol, date_index, after_renames=no_gain_no_loss)
        # Where the day's purchases of the holding sit. That is the name they
        # were recorded under, unless the day's renames have already merged
        # that pool into the one the holding ends the day under, which they
        # have by the time a transfer to a spouse is recorded.
        cost_holder = identity.pool_name if no_gain_no_loss else identity.acquired_under
        if not no_gain_no_loss:
            # For the same reason, a transfer to a spouse needs nothing
            # gathering: the day's renames have already put the whole holding
            # under one name by the time it is recorded.
            self._pool_what_the_day_did_not_buy(identity, date_index)
        pool = self.run.portfolio[identity.pool_name]
        ctx = DisposalContext(
            symbol=symbol,
            identity=identity,
            cost_holder=cost_holder,
            date_index=date_index,
            no_gain_no_loss=no_gain_no_loss,
            disposal=disposal,
            disposal_quantity=disposal.quantity,
            amount_left=disposal.amount,
            fees_left=disposal.fees,
            current_quantity=pool.quantity,
            current_amount=pool.amount,
            chargeable_gain=Decimal(0),
            calculation_entries=[],
        )
        # What there is to identify the disposal against: the Section 104 pool
        # the holding keeps under one name, and the day's purchases of it,
        # which a rename today may have put under another.
        available = ctx.current_quantity
        if cost_holder != identity.pool_name:
            available += self.run.portfolio.get(cost_holder, Position()).quantity
        assert ctx.disposal_quantity <= available
        self._match_same_day(ctx)
        self._match_bed_and_breakfast(ctx)
        self._match_section_104(ctx)

        assert round_decimal(ctx.disposal_quantity, 23) == 0, (
            f"disposal quantity {ctx.disposal_quantity}"
        )
        self.run.portfolio[ctx.identity.pool_name] = Position(
            ctx.current_quantity, normalize_amount(ctx.current_amount)
        )
        self._note_non_reporting(ctx)
        ctx.chargeable_gain = round_decimal(ctx.chargeable_gain, 2)
        return ctx.chargeable_gain, ctx.calculation_entries

    def _note_non_reporting(self, ctx: DisposalContext) -> None:
        """Note a disposal in the report from a fund that may be non-reporting.

        A transfer to a spouse comes here too, as a no gain/no loss disposal.
        The holding's mark is as the previous day's end left it.
        """
        if ctx.date_index < self.tax_year_start_date:
            return
        pool = ctx.identity.pool_name
        disposal = classify_disposal(
            ctx.date_index,
            pool,
            self.run.fund_statuses.get(pool),
            self.run.non_reporting_marks.get(pool),
            emptied=ctx.current_quantity <= 0,
            spouse=ctx.no_gain_no_loss,
        )
        if disposal is not None:
            self.run.non_reporting_disposals.append(disposal)

    def _pool_what_the_day_did_not_buy(
        self, identity: DayIdentity, date_index: dt.date
    ) -> None:
        """Put what today added to the holding without buying it into its pool.

        A spin-off's new shares go under the ticker its own row spelled, and a
        rename that day need not leave the holding under that ticker. They are
        pool shares rather than an acquisition (TCGA 1992 s127), and the
        rename says the two tickers are one security, so a disposal today is
        priced against them. The day's renames would bring them together, but
        only once the day's disposals have priced themselves, so they are
        brought in here instead. Without this the pool a disposal reads is
        short of them, and where the day opened holding none it is empty.

        A management fee recorded beside shares under such a ticker, bought or
        spun off, comes across the same way. It is cost the pool carries, and
        no part of what the day bought.

        What the day bought stays under the name its row put it under, so the
        same-day rule can still identify a disposal against it (see
        `_match_same_day`).
        """
        for name in sorted(identity.names - {identity.pool_name}):
            matchable = self._matchable_acquisition(date_index, name)
            identifiable = self._identifiable_acquisition(date_index, name)
            carried = Position(
                matchable.quantity - identifiable.quantity,
                matchable.amount - identifiable.amount,
            )
            if not carried.quantity and not carried.amount:
                continue
            self.run.portfolio[name] -= carried
            self.run.portfolio[identity.pool_name] += carried

    def _match_same_day(self, ctx: DisposalContext) -> None:
        """Identify the disposal against the same day's acquisitions."""
        # Same day rule is first, against the day's real purchases only. What a
        # reorganisation brought in is not an acquisition (TCGA 1992 s127,
        # CG51805), so matching it would spread the day's purchase cost over
        # shares that were never bought, and price the sale at the average of
        # the two. What those shares cost reaches a disposal through the
        # Section 104 pool instead (see _identifiable_acquisition).
        # The day's purchases are one acquisition of this holding (TCGA 1992
        # s105(1)(a)) whichever of its names today's rows spell them under.
        acquired_under = ctx.identity.acquired_under
        same_day_acquisition = self._identifiable_acquisition(
            ctx.date_index, acquired_under
        )
        if same_day_acquisition.quantity > 0:
            available_quantity = min(
                ctx.disposal_quantity, same_day_acquisition.quantity
            )
            if available_quantity > 0:
                amount, fees = ctx.take_share(available_quantity)

                # Multiply by available_quantity before divide to avoid rounding errors from division
                acquisition_cost = normalize_amount(
                    (available_quantity * same_day_acquisition.amount)
                    / same_day_acquisition.quantity
                )

                acquisition_price = acquisition_cost / available_quantity
                # No gain/no loss: deemed proceeds equal the allowable cost.
                same_day_amount = acquisition_cost if ctx.no_gain_no_loss else amount
                same_day_proceeds = same_day_amount + fees
                same_day_allowable_cost = acquisition_cost + fees
                same_day_gain = same_day_proceeds - same_day_allowable_cost
                ctx.chargeable_gain += same_day_gain
                LOGGER.debug(
                    "SAME DAY, quantity %s, gain %s, disposal price %s, "
                    "acquisition price %s",
                    available_quantity,
                    same_day_gain,
                    ctx.disposal.amount / ctx.disposal.quantity,
                    acquisition_price,
                )
                # These shares shouldn't be added to Section 104 holding. They
                # went into the pool of the name they were bought under, which
                # a rename today need not have been the name being disposed of,
                # so they come back out of that same pool: the two are one
                # holding by the end of the day either way, and taking the cost
                # out of the wrong one leaves both wrong until then.
                if ctx.cost_holder == ctx.identity.pool_name:
                    ctx.current_quantity -= available_quantity
                    # Taking the last shares need not take the last of the
                    # cost: a management fee's stays behind, pooled with no
                    # shares.
                    ctx.current_amount -= acquisition_cost
                else:
                    self.run.portfolio[ctx.cost_holder] -= Position(
                        available_quantity, acquisition_cost
                    )
                ctx.calculation_entries.append(
                    CalculationEntry(
                        rule_type=RuleType.SAME_DAY,
                        quantity=available_quantity,
                        amount=same_day_amount,
                        gain=same_day_gain,
                        allowable_cost=same_day_allowable_cost,
                        fees=fees,
                        new_quantity=ctx.current_quantity,
                        new_pool_cost=ctx.current_amount,
                    )
                )

    def _match_bed_and_breakfast(self, ctx: DisposalContext) -> None:
        """Identify the disposal against the next 30 days' acquisitions."""
        # Bed and breakfast rule next
        if ctx.disposal_quantity > 0:
            # Each report with the ratio of the splits from the day after the
            # disposal to its period end: the disposal is counted in the
            # day's closing units, the report per unit in issue at the period
            # end (reg 92(3)(a)).
            eris: list[tuple[ExcessReportedIncome, Fraction]] = []
            # Every period end a report is supplied for, at any amount.
            period_ends: list[dt.date] = []
            # And every period end the fund has no report for, with the fund.
            missing_ends: list[tuple[dt.date, str, Isin]] = []
            eri = self.get_eri(ctx.symbol, ctx.date_index)
            if eri:
                eris.append((eri, Fraction(1)))
            if (ctx.date_index, ctx.symbol) in self.history.eri_period_ends:
                period_ends.append(ctx.date_index)
            self._note_missing_end(ctx.date_index, ctx.symbol, missing_ends)

            # A reorganisation between the disposal and the repurchase
            # leaves the two counted in different units. The ratios compose
            # exactly, as one fraction, and are divided by once at the end:
            # multiplying rounded decimal multipliers day by day compounds the
            # very error the exact ratio removed.
            cumulative_ratio = Fraction(1)
            unresolved_splits: list[StockSplitEvent] = []
            # Known splits the history entered holding nothing, with the split
            # it records that day when that is not the known one.
            unconverted_splits: list[tuple[KnownSplit, SplitTransformation | None]] = []
            # A rename recorded on the disposal date itself has taken effect by
            # the time the following days start, so the walk begins under the
            # name it leaves the holding under.
            effective_symbol = ctx.identity.end_name

            for i in range(BED_AND_BREAKFAST_DAYS):
                search_index = ctx.date_index + dt.timedelta(days=i + 1)
                # HMRC treats renames as the same security for B&B purposes.
                # A reorganisation is recorded under the name the holding
                # carried when it happened, which on a day the holding is also
                # renamed is the name it entered the day under. Look there
                # first and under the day's new name second, then carry on
                # under the name the day ends with. Only one can be there:
                # a day whose rename pools two holdings is refused before
                # either pass reaches it (see apply_split_openings). A
                # reorganisation of a holding renamed *into* this name is
                # deliberately not picked up: the shares disposed of here left
                # before that one arrived, so they were never its shares.
                renames = self.history.rename_list.get(search_index, {})
                day_splits = self.history.splits.get(search_index, {})
                renamed_symbol = renames.get(effective_symbol, effective_symbol)
                transformation = day_splits.get(effective_symbol) or day_splits.get(
                    renamed_symbol
                )
                # The name the holding enters the day under, which is its own
                # and no other holding's, whatever else the day's renames pool
                # it with by the close.
                opening_symbol = effective_symbol
                effective_symbol = renamed_symbol
                # An empty opening alone establishes no conversion, so only a
                # split recorded that day with the known ratio converts the
                # two counts; an unresolved one is refused below as it is.
                empty_splits = self.history.empty_known_splits.get(search_index, {})
                known_split = empty_splits.get(opening_symbol) or empty_splits.get(
                    renamed_symbol
                )
                if known_split is not None and (
                    transformation is None
                    or transformation.ratio not in {None, known_split.ratio}
                ):
                    unconverted_splits.append((known_split, transformation))
                if transformation is not None:
                    if transformation.ratio is None:
                        unresolved_splits.append(transformation.event)
                    else:
                        cumulative_ratio *= transformation.ratio
                    # A reorganisation this close to a disposal is worth a
                    # second look, whether or not a match follows.
                    LOGGER.warning(
                        "A split happened shortly after a disposal of %s, double check these transactions."
                        "Disposed on %s and split happened on %s",
                        ctx.symbol,
                        ctx.date_index,
                        search_index,
                    )

                # ERI is distributed annually, but when a fund closes we might have
                # multiple ERI distributions in close succession
                # Found before the checks below can skip the day: a repurchase
                # in the next period still needs this period end's ERI when
                # the day's own purchase is already used (reg 94(3A)).
                eri = self.get_eri(effective_symbol, search_index)
                if eri:
                    eris.append((eri, cumulative_ratio))
                if (search_index, effective_symbol) in self.history.eri_period_ends:
                    period_ends.append(search_index)
                self._note_missing_end(search_index, effective_symbol, missing_ends)
                # The shares are the same holding under either spelling, so
                # reading only the name the day ends with would let a row's
                # spelling decide whether this disposal is identified against it.
                day_names, merged = self._search_day_names(effective_symbol, renames)
                bought_under = [
                    name
                    for name in day_names
                    if self._unclaimed_acquisition(search_index, name) > 0
                ]
                # A merge leaves the day's other names claimed by more than
                # one holding: they were separate until the renames, and a
                # purchase under one of them may belong to either. That
                # includes the name they all end under. Only the name this
                # holding opened the day with is nobody else's, so a purchase
                # under it is still this holding's repurchase.
                if merged:
                    unattributable = [
                        name for name in bought_under if name != opening_symbol
                    ]
                    if unattributable:
                        raise CalculationError(
                            self._merged_repurchase_message(
                                ctx.symbol,
                                ctx.date_index,
                                search_index,
                                day_names,
                                unattributable,
                            )
                        )
                if len(bought_under) > 1:
                    raise CalculationError(
                        self._split_repurchase_message(
                            ctx.symbol, ctx.date_index, search_index, bought_under
                        )
                    )
                # With nothing spare under any of them the name the walk
                # carries stands in, and the day falls out at the checks below.
                acquired_symbol = bought_under[0] if bought_under else effective_symbol
                acquisition = self._identifiable_acquisition(
                    search_index, acquired_symbol
                )
                if acquisition.quantity > 0:
                    bnb_acquisition = (
                        self.run.bnb_list[search_index][acquired_symbol]
                        if has_key(self.run.bnb_list, search_index, acquired_symbol)
                        else HmrcTransactionData()
                    )
                    assert bnb_acquisition.quantity <= acquisition.quantity

                    same_day_disposal = self._same_day_claims(
                        search_index, effective_symbol
                    )
                    if same_day_disposal.quantity > acquisition.quantity:
                        # If the number of shares disposed of exceeds the number
                        # acquired on the same day the excess shares will be identified
                        # in the normal way.
                        continue

                    # Already used, by the day's own disposals or by an
                    # earlier bed and breakfast match
                    if (
                        acquisition.quantity
                        - same_day_disposal.quantity
                        - bnb_acquisition.quantity
                        == 0
                    ):
                        continue
                    # Bed and breakfasting is a record of how the disposal was
                    # matched rather than a problem. Surface it for the computed
                    # tax year; the rest of the history walk logs it at DEBUG.
                    LOGGER.log(
                        logging.INFO
                        if self.date_in_tax_year(ctx.date_index)
                        else logging.DEBUG,
                        "Bed & breakfast match: %s %s %s, re-acquired %s",
                        ctx.symbol,
                        "transferred to spouse" if ctx.no_gain_no_loss else "disposed",
                        ctx.date_index,
                        search_index,
                    )
                    # The conversion needs the ratio, so this is where an
                    # unrecoverable one is refused. Not merely for happening
                    # inside the window: an acquisition before it, or a
                    # disposal already matched, needs no conversion at all.
                    if unresolved_splits:
                        # Dated on the acquisition, which this day is; the
                        # split's own date is in its description.
                        raise CalculationError(
                            self._unresolved_bnb_message(
                                unresolved_splits[0],
                                ctx.symbol,
                                ctx.date_index,
                                search_index,
                            )
                        )
                    if unconverted_splits:
                        known_split, recorded = unconverted_splits[0]
                        raise CalculationError(
                            unconverted_known_split_message(
                                known_split,
                                recorded,
                                ctx.symbol,
                                ctx.date_index,
                                search_index,
                            )
                        )
                    if cumulative_ratio != 1:
                        LOGGER.warning(
                            "Bed & breakfast for %s is taking into account a %sx split "
                            "that happened shortly before the repurchase of shares",
                            ctx.symbol,
                            cumulative_ratio,
                        )
                    # Everything reserved here is counted in the acquisition's
                    # own units, so the whole remainder converts to the
                    # disposal's units once. Converting only the acquisition
                    # would subtract post-split counts from a pre-split one and
                    # can go negative.
                    available_acquisition_units = (
                        acquisition.quantity
                        - same_day_disposal.quantity
                        - bnb_acquisition.quantity
                    )
                    available_quantity, consumed_acquisition_units = (
                        self._match_across_splits(
                            ctx.disposal_quantity,
                            available_acquisition_units,
                            cumulative_ratio,
                            symbol=ctx.symbol,
                            date_index=ctx.date_index,
                            search_index=search_index,
                        )
                    )
                    amount, fees = ctx.take_share(available_quantity)
                    # Both counts here are in the acquisition's own units.
                    bnb_acquisition_cost = _share_of_cost(
                        consumed_acquisition_units,
                        acquisition.quantity,
                        acquisition.amount,
                    )
                    acquisition_price = bnb_acquisition_cost / available_quantity
                    # No gain/no loss: deemed proceeds equal the allowable cost.
                    bed_and_breakfast_amount = (
                        bnb_acquisition_cost if ctx.no_gain_no_loss else amount
                    )
                    bed_and_breakfast_proceeds = bed_and_breakfast_amount + fees
                    bed_and_breakfast_allowable_cost = bnb_acquisition_cost + fees
                    # ERI needs to be reported when doing bed and breakfast as if you
                    # held the stocks at the reporting end date.
                    # https://www.rawknowledge.ltd/eri-explained-four-tricky-questions-answered/
                    # Only for a period end before the repurchase day: units
                    # bought on the period end itself are in the same period,
                    # and the end-of-day ERI counts them if still held then
                    # (regs 94(3) and 94(3A)).
                    # The units sold count as held only at the next period
                    # end (reg 94(3A)), however much either report is.
                    spanned = [day for day in period_ends if day < search_index]
                    if len(spanned) > 1:
                        raise CalculationError(
                            self._several_period_ends_message(
                                ctx, search_index, spanned
                            )
                        )
                    # Only supplied period ends are refused above: a predicted
                    # one is not an exact date.
                    self._record_missing_eris_matched(missing_ends, search_index)
                    # The units sold, as they stood at the period end.
                    matched_eris = {
                        eri: scale_quantity(available_quantity, ratio)
                        for eri, ratio in eris
                        if eri.date < search_index
                    }
                    total_dist_amount = Decimal(0)
                    for eri, eri_units in matched_eris.items():
                        eri_distribution = ExcessReportedIncomeDistribution(
                            price=eri.price,
                            amount=eri_units * eri.price,
                            quantity=eri_units,
                            provisional_rate=eri.provisional_rate,
                        )
                        self._warn_ticker_only_eri(eri)
                        total_dist_amount += eri_distribution.amount
                        if self.date_in_tax_year(eri.distribution_date):
                            self._note_estimated_eri(eri)
                            self.run.eris_distribution[eri.distribution_date][
                                ctx.symbol
                            ] += eri_distribution

                    bed_and_breakfast_gain = (
                        bed_and_breakfast_proceeds - bed_and_breakfast_allowable_cost
                    )
                    ctx.chargeable_gain += bed_and_breakfast_gain
                    LOGGER.debug(
                        "BED & BREAKFAST, quantity %s, gain %s, disposal price %s, "
                        "acquisition price %s%s",
                        available_quantity,
                        bed_and_breakfast_gain,
                        ctx.disposal.amount / ctx.disposal.quantity,
                        acquisition_price,
                        f", added_excess_income: {total_dist_amount}"
                        if total_dist_amount > 0
                        else "",
                    )

                    # Multiply by available_quantity before divide to avoid rounding errors from division
                    amount_delta = normalize_amount(
                        (available_quantity * ctx.current_amount) / ctx.current_quantity
                    )

                    ctx.current_quantity -= available_quantity
                    ctx.current_amount -= amount_delta
                    if ctx.current_quantity == 0:
                        assert round_decimal(ctx.current_amount, 23) == 0, (
                            f"current amount {ctx.current_amount}"
                        )
                    add_to_list(
                        self.run.bnb_list,
                        search_index,
                        acquired_symbol,
                        consumed_acquisition_units,
                        amount_delta + total_dist_amount,
                        Decimal(0),
                        # The units this disposal adds to each ERI, the same
                        # count `total_dist_amount` was worked out from.
                        matched_eris,
                    )
                    ctx.calculation_entries.append(
                        CalculationEntry(
                            rule_type=RuleType.BED_AND_BREAKFAST,
                            quantity=available_quantity,
                            amount=bed_and_breakfast_amount,
                            gain=bed_and_breakfast_gain,
                            allowable_cost=bed_and_breakfast_allowable_cost,
                            fees=fees,
                            bed_and_breakfast_date_index=search_index,
                            new_quantity=ctx.current_quantity,
                            new_pool_cost=ctx.current_amount,
                        )
                    )
                    # If we completely matched the current disposal,
                    # there's no need to keep looking for more B&B days
                    if ctx.disposal_quantity <= 0:
                        break

    def _match_section_104(self, ctx: DisposalContext) -> None:
        """Identify what is left of the disposal against the Section 104 pool."""
        if ctx.disposal_quantity > 0:
            available_quantity = ctx.disposal_quantity
            amount, fees = ctx.take_share(available_quantity)

            # Multiply by available_quantity before divide to avoid rounding errors from division
            amount_delta = normalize_amount(
                (available_quantity * ctx.current_amount) / ctx.current_quantity
            )

            # No gain/no loss: deemed proceeds equal the allowable cost.
            r104_amount = amount_delta if ctx.no_gain_no_loss else amount
            r104_proceeds = r104_amount + fees
            r104_allowable_cost = amount_delta + fees
            r104_gain = r104_proceeds - r104_allowable_cost
            ctx.chargeable_gain += r104_gain
            # ERI in the pool's cost whose distribution date is still to come.
            # Reg 99(5) treats it as received just before this disposal, and
            # the regulations do not settle whether its cost then takes the
            # disposal date's rate. cgt-calc assumes the income's own figure
            # (Offshore Funds (Tax) Regulations 2009, reg 99(3)) and says so at
            # each such disposal in the reported period; the rest of the
            # history walk logs it at DEBUG.
            pending = [
                eri
                for eri in self.run.pool_eris.get(ctx.identity.pool_name, [])
                if ctx.date_index < eri.distribution_date
            ]
            for eri in pending:
                LOGGER.log(
                    logging.INFO
                    if self.date_in_tax_year(ctx.date_index)
                    else logging.DEBUG,
                    "The cost of the disposal of %s on %s includes the excess "
                    "reported income for the period ending %s, whose fund "
                    "distribution date, %s, comes after the disposal. cgt-calc "
                    "adds it to the cost at the same pound amount as the income. "
                    "The regulations do not settle whether the cost should "
                    "instead use the rate for the disposal date. See "
                    "https://cgt-calc.uk/offshore-funds/#disposals-before-the-distribution-date",
                    ctx.symbol,
                    ctx.date_index,
                    eri.date,
                    eri.distribution_date,
                )
            LOGGER.debug(
                "SECTION 104, quantity %s, gain %s, proceeds amount %s, "
                "allowable cost %s",
                available_quantity,
                r104_gain,
                r104_proceeds,
                r104_allowable_cost,
            )
            ctx.current_quantity -= available_quantity
            ctx.current_amount -= amount_delta
            if ctx.current_quantity == 0:
                assert round_decimal(ctx.current_amount, 10) == 0, (
                    f"current amount {ctx.current_amount}"
                )
            ctx.calculation_entries.append(
                CalculationEntry(
                    rule_type=RuleType.SECTION_104,
                    quantity=available_quantity,
                    amount=r104_amount,
                    gain=r104_gain,
                    allowable_cost=r104_allowable_cost,
                    fees=fees,
                    new_quantity=ctx.current_quantity,
                    new_pool_cost=ctx.current_amount,
                    eris=pending,
                )
            )

    def _carry_non_reporting(
        self, old: str, new: str, date_index: dt.date, quantity: Decimal
    ) -> None:
        """Move a renamed holding's mark, noting a rename that closes its fund."""
        closure = carry_mark(
            date_index,
            old,
            new,
            self.run.fund_statuses,
            self.run.non_reporting_marks,
            self.run.held_since,
            moved=quantity > 0,
        )
        if closure is not None and date_index >= self.tax_year_start_date:
            self.run.non_reporting_disposals.append(closure)

    def process_rename(self, old: str, new: str) -> CalculationEntry:
        """Transfer pool from old ticker to new ticker (no disposal)."""
        pos = self.run.portfolio.pop(old, Position())
        self.run.portfolio[new] += pos
        self.run.pool_eris[new] += self.run.pool_eris.pop(old, [])
        return CalculationEntry(
            rule_type=RuleType.RENAME,
            quantity=pos.quantity,
            amount=Decimal(0),
            fees=Decimal(0),
            new_quantity=self.run.portfolio[new].quantity,
            new_pool_cost=self.run.portfolio[new].amount,
            allowable_cost=pos.amount,
            renamed_to=new,
        )

    def apply_split_openings(self, date_index: dt.date) -> None:
        """Restate every holding a reorganisation touches today.

        A reorganisation restates the day's opening pool before any of the
        day's activity: the rows that preceded it are already in the units it
        leaves behind, so scaling after any of them applies the ratio twice.

        Replays what the first pass recorded rather than deciding again.
        Substituting the broker's count in one pass while scaling by the ratio
        in the other differs by a billionth of a share on the Trading 212
        exports this was built from, which is enough to leave a disposal of
        the whole holding short of zero.
        """
        renames = self.history.rename_list.get(date_index, {})
        for symbol, transformation in sorted(
            self.history.splits.get(date_index, {}).items()
        ):
            pooled = self._rename_pooling_with(symbol, renames)
            if pooled is not None:
                raise CalculationError(
                    self._rename_and_split_message(symbol, date_index, *pooled)
                )
            position = self.run.portfolio[symbol]
            if position.quantity != transformation.day_open_quantity:
                raise CalculationError(
                    f"Cannot apply the reorganisation of {symbol} on "
                    f"{date_index}: the holding opens at "
                    f"{strip_zeros(position.quantity)} units here and at "
                    f"{strip_zeros(transformation.day_open_quantity)} where "
                    "the reorganisation was worked out. The two passes over "
                    "the history disagree.",
                    needs_update=True,
                )
            self.run.portfolio[symbol] = Position(
                transformation.scaled_day_open_quantity, position.amount
            )

    def _opened_holding_units(self, symbol: str) -> bool:
        """Whether this name was a holding of its own as the day opened.

        Called from ``apply_split_openings``, before any of the day's rows, so
        the portfolio still holds the day-opening pool.

        What the day itself buys under the name is deliberately not read. A
        purchase is not a second holding: the day's renames say the names are
        one security, and the reorganisation planning that ran in the first
        pass has already placed that purchase either side of the event and
        restated it if it fell before. Shares held before the day are the
        ones no rename accounts for, and they are what this asks about.
        """
        return symbol in self.run.portfolio and self.run.portfolio[symbol].quantity != 0

    @staticmethod
    def _renames_reaching(
        symbol: str, renames: dict[str, str]
    ) -> Iterator[tuple[str, tuple[str, str]]]:
        """Yield every other name the day's renames connect this holding to.

        A rename says the two tickers are one security, so what a holding is
        pooled with today is not only the name at the other end of a rename it
        is itself named in: a holding renamed into the name this one is renamed
        to, or renamed along to it through names it never held, arrives just
        the same. So the whole of the day's rename graph connected to this
        holding is walked, in both directions. The ordinary ticker change
        reaches one empty name and stops.

        Each name comes with the rename that reaches it, taking the renames in
        the order the input lists them.
        """
        reached = {symbol}
        frontier = [symbol]
        while frontier:
            name = frontier.pop(0)
            for old_name, new_name in renames.items():
                other = (
                    new_name
                    if name == old_name
                    else old_name
                    if name == new_name
                    else None
                )
                if other is None or other in reached:
                    continue
                reached.add(other)
                frontier.append(other)
                yield other, (old_name, new_name)

    @staticmethod
    def _search_day_names(
        symbol: str, renames: dict[str, str]
    ) -> tuple[list[str], bool]:
        """Return a day's names for this holding, and whether the day merges it.

        Used walking forward from a disposal, where the day's pools are not
        known yet, so this reads the renames the first pass recorded and
        nothing else. Chains are refused before any of them, so every name of
        a holding ends the day under one closing name.

        Two or more names renamed to that closing name is a merge: holdings
        that were separate until this day end it under a single spelling, and
        nothing in the renames tells a second spelling of this holding from
        another holding joining it. The names are still returned; what may be
        done with a row under them is the flag's business.

        Counting the renames that arrive at the closing name catches the shape
        where two names are retired into a third. It does not catch a rename
        onto a ticker a second holding is already keeping, because only one
        rename arrives there and the day reads as an ordinary ticker change.
        That is deliberate, not an oversight: this fix supports a ticker
        change to a holding's own new name, and a rename onto a name already
        in use is read the same way, as one security continuing under a
        spelling it shares. Telling that apart from two genuinely distinct
        securities colliding on one ticker (which this position-keyed-by-
        string model cannot represent either way) would need a record of
        what every ticker had held before the day, which is a great deal of
        machinery for a collision no single broker's own export would ever
        produce. A hand-built history representing two distinct securities
        under one ticker is computed under the same-security assumption
        instead of refused, and may give an incorrect matching or pool cost.
        """
        closing = end_name(renames, symbol)
        merged = sum(1 for new in renames.values() if new == closing) > 1
        return sorted(connected_names(renames, symbol)), merged

    def _rename_pooling_with(
        self,
        symbol: str,
        renames: dict[str, str],
    ) -> tuple[str, tuple[str, str]] | None:
        """Return a second holding the day's renames would pool this one with.

        A rename says the two tickers are one security, so a reorganisation of
        either restates both. The calculator restates one, and the renames
        bring whatever else they reach in afterwards, untouched, so any name
        the renames reach that holds something of its own is the answer.

        Returns the holding it would be pooled with and the rename that
        reaches it.
        """
        for other, rename in self._renames_reaching(symbol, renames):
            if self._opened_holding_units(other):
                return other, rename
        return None

    def _opened_with(self, symbol: str) -> Position:
        """Return what this name held as the day opened, before its own rows."""
        return self._day_open_pools.get(symbol, Position())

    def _shares_already_moved(self, symbol: str, date_index: dt.date) -> bool:
        """Whether the day's own earlier rows have moved shares from this name.

        What the name opened the day with, plus what the day bought under it,
        is what it would still hold if nothing had left it yet.

        A reorganisation recorded today is neither an acquisition nor a
        disposal (TCGA 1992 s127): it restates the opening holding, and the
        day's passes then reconcile that to the broker's own count. Both
        change the count without anything having left, so the day opens on
        the figure they leave rather than the one the snapshot took.
        """
        transformation = self.history.splits.get(date_index, {}).get(symbol)
        opened_with = (
            self._opened_with(symbol).quantity
            if transformation is None
            else transformation.scaled_day_open_quantity
            + transformation.reconciliation_delta
        )
        return (
            self.run.portfolio.get(symbol, Position()).quantity
            != opened_with + self._matchable_acquisition(date_index, symbol).quantity
        )

    def _holds_cost_without_shares(self, symbol: str, date_index: dt.date) -> bool:
        """Whether this name holds pooled cost that no shares of its own carry.

        A management fee is recorded as cost with no shares, so a name can
        hold one without holding a holding, and there is nothing under that
        name for the same-day rule to identify a disposal against. The cost
        reaches the shares it belongs to only when the day's renames are
        applied, which is after the day's disposals have priced themselves.

        Asked only of the names that are not holding the pool, and those
        opened the day with no shares at all. Such a name holds cost with
        nothing behind it if it brought cost in - which a purchase today
        masks, by making its quantity positive while pricing only its own
        shares - or if the day recorded cost but no shares under it. A fee the
        day recorded beside shares under such a name is not stranded: it is
        carried into the pool with whatever else the day did not buy (see
        `_pool_what_the_day_did_not_buy`).
        """
        acquired = self._matchable_acquisition(date_index, symbol)
        return self._opened_with(symbol).amount != 0 or (
            acquired.quantity == 0 and acquired.amount != 0
        )

    def _same_day_claims(self, date_index: dt.date, symbol: str) -> HmrcTransactionData:
        """Return what a day's own disposals take out of its acquisition first.

        The same-day rule comes before the 30-day rule (CG51560), so shares
        the day's own disposals are identified against are not there for an
        earlier disposal to claim. A rename recorded that day makes the day's
        rows one holding whichever of its names they state, so a disposal
        under either name claims the same purchase and has to be reserved
        here too. A transfer to a spouse competes for it like a sale.
        """
        names = {symbol}
        names.update(
            other
            for other, _ in self._renames_reaching(
                symbol, self.history.rename_list.get(date_index, {})
            )
        )
        claimed = HmrcTransactionData()
        for name in sorted(names):
            for claims in (
                self.history.disposal_list,
                self.history.transfer_to_spouse_list,
            ):
                if has_key(claims, date_index, name):
                    claimed = claimed + claims[date_index][name]
        return claimed

    def _unclaimed_acquisition(self, date_index: dt.date, symbol: str) -> Decimal:
        """Return what a day's purchases under this name still have to give.

        The same-day rule comes first (CG51560) and an earlier disposal's own
        30-day claim is already settled, so neither is left for the disposal
        being identified here. A purchase with nothing spare is not a
        repurchase this disposal could reach, so it is not one of the day's
        names for the walk to choose between.
        """
        acquisition = self._identifiable_acquisition(date_index, symbol)
        if acquisition.quantity <= 0:
            return Decimal(0)
        claimed = self._same_day_claims(date_index, symbol).quantity
        if has_key(self.run.bnb_list, date_index, symbol):
            claimed += self.run.bnb_list[date_index][symbol].quantity
        return acquisition.quantity - claimed

    def _day_identity(
        self, symbol: str, date_index: dt.date, *, after_renames: bool = False
    ) -> DayIdentity:
        """Resolve which names are this holding on the day it is disposed of.

        A rename is neither a disposal nor an acquisition (TCGA 1992 s127,
        CG51700): the same shares carry on under another name, and the name
        changes at the end of the day the rename is recorded on. So the day's
        rows may state either name and mean the same holding, in whatever
        order they sit, and identification has to read them as one - otherwise
        the same facts give a different answer depending on which spelling a
        row happened to use.

        Refuses the days whose renames leave that identity unsettled, rather
        than identifying the disposal against the wrong holding or falling
        back to the Section 104 pool of one name as if the other were a
        different security.

        ``after_renames`` is for a transfer to a spouse, which a day records
        once its renames have been applied: the pool is already under the
        name the day leaves the holding under, so that is the name it is
        priced from. What the day opened holding still settles the rest, so
        the refusals that read it are asked here too: the day merges before
        it transfers whatever order the rows are in, and letting a merge
        through would decide what the transfer costs, and with it what the
        recipient is treated as having paid (CG22200). Only which rows have
        already moved shares out of which name goes unasked. That reads a
        portfolio the renames have reshuffled, and a transfer contending
        with another disposal row is settled where the day's transfers are
        recorded.
        """
        renames = self.history.rename_list.get(date_index, {})
        names = {symbol}
        names.update(other for other, _ in self._renames_reaching(symbol, renames))
        end_name = renames.get(symbol, symbol)
        identity_names = frozenset(names)
        if len(names) == 1:
            return DayIdentity(end_name, symbol, symbol, identity_names)
        pooled = sorted(n for n in names if self._opened_with(n).quantity != 0)
        if len(pooled) > 1:
            raise CalculationError(
                f"Cannot compute the disposal of {symbol} on {date_index}: the "
                f"day's renames pool {' and '.join(pooled)} together, and each "
                "of them holds shares of its own. A rename says the tickers "
                "are one security, so the disposal is identified against one "
                "holding, but the pools only meet at the end of the day and "
                "the input does not say whether these shares were the same "
                "holding before that. Which pool the disposal comes out of, "
                "and at what cost, cannot be established. Work this day out by "
                "hand (consider professional advice)."
            )
        # The holding opens the day with its Section 104 pool under whichever
        # name held shares, and the refusal above leaves at most one.
        opening_pool = pooled[0] if pooled else symbol
        # Only the names the renames reach. Cost under the name that opened
        # the day holding the pool is cost those shares carry whichever side
        # of the rename the row sits, so there is nothing there to strand.
        cost_only = sorted(
            n
            for n in names
            if n != opening_pool and self._holds_cost_without_shares(n, date_index)
        )
        if cost_only:
            raise CalculationError(
                f"Cannot compute the disposal of {symbol} on {date_index}: the "
                f"day's renames make {' and '.join(sorted(names))} one "
                "holding, and pooled cost with no shares of its own is "
                f"recorded under {' and '.join(cost_only)} - a FEE row, most "
                "likely. That cost belongs to the shares being disposed "
                "of here, but it only joins their pool when the day's renames "
                "are applied, so whether this disposal's Section 104 cost "
                "includes it turns on an order the input does not give. "
                "Record the FEE row under the name the shares are held under, or "
                "work this day out by hand (consider professional advice)."
            )
        if after_renames:
            # A transfer to a spouse is written once the day's renames have
            # moved the pool, so it prices itself from the name the day ends
            # with. Which of the day's rows has already moved shares out of
            # which name is a question about a portfolio that no longer
            # exists; a transfer contending with another disposal row is
            # settled where the day's transfers are recorded.
            return self._acquisition_identity(
                symbol, date_index, end_name, end_name, identity_names
            )
        if any(self._shares_already_moved(n, date_index) for n in names):
            raise CalculationError(
                f"Cannot compute the disposal of {symbol} on {date_index}: the "
                f"day's renames make {' and '.join(sorted(names))} one "
                "holding, and a disposal recorded under another of those "
                "names has already been identified against the day's "
                "purchase. The day's purchases are one acquisition (TCGA 1992 "
                "s105(1)(a)) and every disposal of the holding that day is "
                "identified against it, but this tool takes each disposal row "
                "against the purchase under a single name and cannot share "
                "one acquisition between rows written under different names "
                "of the holding. Record the day's sales under one name, or "
                "work this day out by hand (consider professional advice)."
            )
        return self._acquisition_identity(
            symbol, date_index, end_name, opening_pool, identity_names
        )

    def _acquisition_identity(
        self,
        symbol: str,
        date_index: dt.date,
        end_name: str,
        pool_name: str,
        names: frozenset[str],
    ) -> DayIdentity:
        """Name the acquisition the day's purchases of this holding make up."""
        acquired = sorted(
            name
            for name in names
            if self._matchable_acquisition(date_index, name).quantity > 0
        )
        if len(acquired) > 1:
            raise CalculationError(
                f"Cannot compute the disposal of {symbol} on {date_index}: the "
                f"day's renames make {' and '.join(acquired)} one holding, and "
                "shares were bought under each of them today. The day's "
                "purchases are one acquisition at one blended cost (TCGA 1992 "
                "s105(1)(a)), and this tool cannot split that cost back across "
                "the names the shares were bought under. Record the day's "
                "purchases under one name, or work this day out by hand "
                "(consider professional advice)."
            )
        return DayIdentity(
            end_name, acquired[0] if acquired else pool_name, pool_name, names
        )

    def record_split_reconciliations(
        self,
        date_index: dt.date,
        tax_year_start_index: dt.date,
        calculation_log: CalculationLog,
    ) -> None:
        """Reconcile every reorganisation today to the broker's own count.

        Runs after the day's genuine acquisitions, so the correction cannot
        make a holding acquired earlier today look momentarily negative, and
        before its disposals, so a sale of the whole holding sees the count
        the broker stated.

        The delta is quantity only. It absorbs the broker's own rounding of
        the count it reported, and the difference left by restating the
        opening pool and the day's earlier rows separately rather than as one
        sum. It buys nothing and sells nothing, so it changes no cost and
        takes no part in same-day or 30-day identification.
        """
        for symbol, transformation in sorted(
            self.history.splits.get(date_index, {}).items()
        ):
            position = self.run.portfolio[symbol]
            quantity = position.quantity + transformation.reconciliation_delta
            if quantity < 0:
                raise CalculationError(
                    f"Cannot apply the reorganisation of {symbol} on "
                    f"{date_index}: reconciling to the broker's count leaves "
                    f"{strip_zeros(quantity)} units."
                )
            self.run.portfolio[symbol] = Position(quantity, position.amount)
            if date_index < tax_year_start_index:
                continue
            event = transformation.event
            calculation_log[date_index][f"split${symbol}"] = [
                CalculationEntry(
                    rule_type=RuleType.STOCK_SPLIT,
                    # A reorganisation acquires and disposes of nothing; the
                    # counts it moves between two unit systems are in the
                    # detail below.
                    quantity=Decimal(0),
                    amount=Decimal(0),
                    fees=Decimal(0),
                    gain=Decimal(0),
                    allowable_cost=Decimal(0),
                    new_quantity=quantity,
                    new_pool_cost=position.amount,
                    stock_split=StockSplitDetail(
                        ratio_description=transformation.ratio_description,
                        broker_before_quantity=event.before_quantity,
                        broker_after_quantity=event.after_quantity,
                        day_open_quantity=transformation.day_open_quantity,
                        scaled_day_open_quantity=(
                            transformation.scaled_day_open_quantity
                        ),
                        quantity_before_reconciliation=position.quantity,
                        quantity_after_reconciliation=quantity,
                        reconciliation_delta=transformation.reconciliation_delta,
                    ),
                )
            ]

    def verify_split_day_closes(self, date_index: dt.date) -> None:
        """Check every reorganisation today left the holding where it said.

        A holding renamed today is checked under the name it was renamed to:
        the rename has moved the pool by now. That single hop is the whole
        journey, and the pool arrived alone, because a day that renames the
        holding onward again is refused by ``plan_renames`` and one that pools
        it with a second holding by ``apply_split_openings``, both before any
        of this.
        """
        renames = self.history.rename_list.get(date_index, {})
        for symbol, transformation in sorted(
            self.history.splits.get(date_index, {}).items()
        ):
            closing = self.run.portfolio[renames.get(symbol, symbol)].quantity
            if closing != transformation.expected_day_close:
                raise CalculationError(
                    f"Cannot apply the reorganisation of {symbol} on "
                    f"{date_index}: the day closes at {strip_zeros(closing)} "
                    "units where the reorganisation and the day's activity "
                    f"come to {strip_zeros(transformation.expected_day_close)}."
                    " The two passes over the history disagree.",
                    needs_update=True,
                )

    @staticmethod
    def _rename_and_split_message(
        symbol: str,
        date_index: dt.date,
        other: str,
        rename: tuple[str, str],
    ) -> str:
        """Explain why a rename that pools two holdings cannot be applied."""
        old_name, new_name = rename
        return (
            f"Cannot apply the reorganisation of {symbol} on {date_index}: "
            f"the day's renames pool it with {other}, which holds shares of "
            f"its own, by way of the rename of {old_name} to {new_name}. A "
            "rename says the two tickers are one security, so the "
            "reorganisation restates both, but it is applied under one name "
            "and the renames bring the other holding in afterwards, "
            "untouched. Whether those shares were part of the event depends on "
            "whether the renames took effect before it or after, and the input "
            "carries dates but not that order. Work this day out by hand "
            "(consider professional advice)."
        )

    @staticmethod
    def _unresolved_bnb_message(
        event: StockSplitEvent,
        symbol: str,
        date_index: dt.date,
        search_index: dt.date,
    ) -> str:
        """Explain why an unrecoverable ratio blocks a bed and breakfast match."""
        assert isinstance(event.ratio, UnresolvedRatio)
        return (
            f"Cannot compute the disposal of {symbol} on {date_index}: it is "
            f"identified under the 30-day rule against the acquisition on "
            f"{search_index}, and {event.describe()} lies between them, so the "
            "two counts are in different units. Converting one to the other "
            "needs the corporate ratio, and that cannot be recovered from the "
            f"export: {event.ratio.describe()}. Work this disposal out by hand "
            "(consider professional advice)."
        )

    @staticmethod
    def _merged_repurchase_message(
        symbol: str,
        date_index: dt.date,
        search_index: dt.date,
        names: list[str],
        bought_under: list[str],
    ) -> str:
        """Explain why a merge inside the window blocks a 30-day match."""
        # A merge renames two or more names to one, so there are always at
        # least three to list.
        listed = f"{', '.join(names[:-1])} and {names[-1]}"
        return (
            f"Cannot compute the disposal of {symbol} on {date_index}: the "
            f"renames on {search_index} make {listed} one "
            f"holding, and shares were bought under "
            f"{' and '.join(bought_under)} there, within 30 days of this "
            "disposal. A rename says two tickers are one security, but "
            "holdings renamed into one name that day were separate until "
            "then, and the input does not say whether those shares were ever "
            "the same holding as the ones disposed of here. Whether this "
            "disposal is identified against that purchase or against its "
            "Section 104 pool cannot be established, and the two give "
            "different figures. Record the purchase under the ticker the "
            "holding was bought as, or work these holdings out by hand "
            "(consider professional advice)."
        )

    @staticmethod
    def _split_repurchase_message(
        symbol: str,
        date_index: dt.date,
        search_index: dt.date,
        bought_under: list[str],
    ) -> str:
        """Explain why a day's purchases under two names block a 30-day match."""
        return (
            f"Cannot compute the disposal of {symbol} on {date_index}: shares "
            f"were bought under {' and '.join(bought_under)} on "
            f"{search_index}, within 30 days of it, and that day's renames "
            "make them one holding. The day's purchases are one acquisition "
            "at one blended cost (TCGA 1992 s105(1)(a)), and this tool cannot "
            "split that cost back across the names the shares were bought "
            "under, so which of them this disposal is identified against "
            "would be decided by the spelling on the rows. Record that day's "
            "purchases under one name, or work this disposal out by hand "
            "(consider professional advice)."
        )

    def _spin_off_pool(self, date_index: dt.date, source: str, dest: str) -> str:
        """Return the symbol whose pool a spin-off from `source` draws on today.

        A rename on the day is applied after the day's acquisitions, so a
        source renamed that morning still has its pool under the old name
        here.

        Refuses when the source was also traded on the day. Whether a trade
        came before or after the reorganisation decides which shares were
        reorganised and what they cost, and the input carries dates but not
        times, so there is no right answer to give. Shares the source itself
        received by spin-off that day are not a trade; dependency order has
        already put them in its pool.
        """
        renames = self.history.rename_list.get(date_index, {})
        # Every ticker the day's renames say is this holding. A rename changes
        # what the shares are called and nothing else, so a row under either
        # spelling is a row of the same holding, and one recorded under the
        # name the day ends with counts here as much as one under the name it
        # started under. Walking only one way lets a sale under the other
        # spelling pass unseen, and the day is then worked out as though the
        # sale had come after the reorganisation.
        names = [
            source,
            *(other for other, _ in self._renames_reaching(source, renames)),
        ]
        activity = []
        for name in names:
            if (
                has_key(self.history.acquisition_list, date_index, name)
                and self.history.acquisition_list[date_index][name].purchased.quantity
                > 0
            ):
                activity.append("bought")
            if has_key(self.history.disposal_list, date_index, name):
                activity.append("sold")
            if has_key(self.history.transfer_to_spouse_list, date_index, name):
                activity.append("transferred to a spouse")
            if (date_index, name) in self.history.fee_days:
                activity.append("given cost by a FEE row")
        if activity:
            raise CalculationError(
                f"Cannot compute the spin-off of {dest} from {source} on "
                f"{date_index}: {source} was also {' and '.join(activity)} that "
                "day. Whether that came before or after the reorganisation "
                "decides which shares were reorganised and what they cost, and "
                "the input has dates but not times, so this tool cannot tell. "
                f"Work {source} and {dest} out by hand for this period (consider "
                "professional advice). Do not change the dates."
            )
        # The pool sits under whichever of these names holds anything here,
        # since the day's renames are applied after its acquisitions. Cost
        # with no shares counts: a fee charged after a holding was sold out
        # leaves exactly that, and the rename merges it in all the same. Two
        # of them means two holdings became one that day, and whether the
        # spin-off applied to both or to one cannot be told from the input.
        # Asked after the day's own rows, so that a purchase or a fee under
        # the day's other name is reported as the trade it is rather than as
        # a second holding.
        holding = sorted(
            name
            for name in names
            if name in self.run.portfolio
            and (
                self.run.portfolio[name].quantity > 0
                or self.run.portfolio[name].amount != 0
            )
        )
        if len(holding) > 1:
            raise CalculationError(
                f"Cannot compute the spin-off of {dest} from {source} on "
                f"{date_index}: {' and '.join(holding)} were separate holdings "
                "until renamed into one that day, and whether the spin-off "
                "applied to both or just one cannot be told from the input. "
                f"Work {source} and {dest} out by hand (consider professional "
                "advice)."
            )
        return holding[0] if holding else source

    def _acquisition_order(self, date_index: dt.date) -> list[str]:
        """Return the day's acquired symbols, each spun-off holding after its source.

        A spin-off takes its share of the source's pool as it stands on the
        day, and the day's purchases of the source are part of that, since
        same-day acquisitions form a single acquisition (TCGA 1992 s105). So
        every other symbol is pooled first, and a spun-off holding only after
        whatever it was spun off from, so that a holding spun off and spun off
        from on the same day is complete before it is apportioned. Holdings
        spun off from the same source take their shares one after another, so
        among themselves they keep the order the spin-offs happened in, which
        is the order the first pass worked them out in.

        Which holding a spin-off names, rather than which of the day's
        spellings its row used, is what puts one after another: a rename
        between them would otherwise leave the two ends looking unrelated,
        and a holding would be apportioned before it had received what it
        apportions from.
        """
        renames = self.history.rename_list.get(date_index, {})
        sources: dict[str, list[str]] = defaultdict(list)
        first_event: dict[str, int] = {}
        for index, spin_off in enumerate(self.history.spin_offs.get(date_index, [])):
            dest = end_name(renames, spin_off.dest)
            source = end_name(renames, spin_off.source)
            # A new holding renamed back into the one it came from shares its
            # closing name, and nothing waits on itself. The two are still
            # separate while the day's acquisitions are pooled, which is what
            # this order is for.
            if source != dest:
                sources[dest].append(source)
            first_event.setdefault(dest, index)

        def depth(holding: str) -> int:
            # A cycle cannot get here: the first pass refuses a chain that is
            # not in order, and a cycle is never in order.
            return 1 + max((depth(source) for source in sources[holding]), default=-1)

        return sorted(
            self.history.acquisition_list[date_index],
            key=lambda symbol: (
                depth(end_name(renames, symbol)),
                first_event.get(end_name(renames, symbol), -1),
            ),
        )

    def _match_across_splits(
        self,
        disposal_quantity: Decimal,
        available_acquisition_units: Decimal,
        cumulative_ratio: Fraction,
        *,
        symbol: str,
        date_index: dt.date,
        search_index: dt.date,
    ) -> tuple[Decimal, Decimal]:
        """Match a disposal against an acquisition counted in other units.

        Returns what the disposal takes, in its own units, and what that
        consumes of the acquisition, in the acquisition's. Everything
        reserved is counted in the acquisition's own units, so the whole
        remainder converts once: converting only the acquisition would
        subtract post-split counts from a pre-split one and can go negative.

        Both counts are kept to ten decimal places, so a large enough ratio
        can leave a real quantity with nothing to say for itself on the other
        side. That is refused rather than matched at nil cost against an
        acquisition it then fails to reserve.
        """
        available_disposal_units = unscale_quantity(
            available_acquisition_units, cumulative_ratio
        )
        if available_disposal_units <= 0:
            raise CalculationError(
                self._unrepresentable_match_message(
                    symbol, date_index, search_index, cumulative_ratio
                )
            )
        matched = min(disposal_quantity, available_disposal_units)
        # Taking the whole remainder outright, rather than converting it back,
        # keeps a ten-decimal round trip from leaving or over-consuming a
        # residual share.
        if matched == available_disposal_units:
            consumed = available_acquisition_units
        else:
            consumed = min(
                available_acquisition_units,
                scale_quantity(matched, cumulative_ratio),
            )
        if consumed <= 0:
            raise CalculationError(
                self._unrepresentable_match_message(
                    symbol, date_index, search_index, cumulative_ratio
                )
            )
        assert consumed <= available_acquisition_units
        return matched, consumed

    @staticmethod
    def _unrepresentable_match_message(
        symbol: str,
        date_index: dt.date,
        search_index: dt.date,
        cumulative_ratio: Fraction,
    ) -> str:
        """Explain a match the two unit systems cannot both express."""
        return (
            f"Cannot compute the disposal of {symbol} on {date_index}: it is "
            f"identified under the 30-day rule against the acquisition on "
            f"{search_index}, and the reorganisations in between restate the "
            f"count by {cumulative_ratio}. One of the two quantities comes to "
            "less than the ten decimal places this keeps, so the match cannot "
            "be expressed in both unit systems at once. Work this disposal out "
            "by hand (consider professional advice)."
        )

    @staticmethod
    def _several_period_ends_message(
        ctx: DisposalContext,
        search_index: dt.date,
        period_ends: list[dt.date],
    ) -> str:
        """Explain why a match across two reporting period ends is refused."""
        ends = " and ".join(str(day) for day in period_ends)
        return (
            "Cannot work out the excess reported income for the disposal of "
            f"{ctx.symbol} on {ctx.date_index}, which is matched with the "
            f"purchase on {search_index}: the fund has reporting period ends "
            f"on {ends}, from the disposal up to the day before the purchase. "
            "Units disposed of count as held at a "
            "period end only when they are bought back in the next reporting "
            "period (Offshore Funds (Tax) Regulations 2009, reg 94(3A)), and "
            "cgt-calc does not work out a match across more than one period "
            "end. Work out this match's excess reported income and the "
            "repurchase's cost by hand (consider professional advice)."
        )

    def _matchable_acquisition(
        self,
        date_index: dt.date,
        symbol: str,
    ) -> HmrcTransactionData:
        """Return all of a day's additions to a holding, spin-off cost corrected.

        Units a reorganisation restated in place are not here to be taken out:
        they were never acquired (TCGA 1992 s127, CG51805), so they never
        enter ``acquisition_list`` in the first place. Shares a spin-off
        created do enter it, and still answer here along with everything else
        the day put in; which of them a disposal may be identified against is
        a separate question this does not yet ask. A spun-off holding's cost
        is the corrected figure once its day has been walked, in place of the
        estimate the first pass recorded.
        """
        if not has_key(self.history.acquisition_list, date_index, symbol):
            return HmrcTransactionData()
        acquisition = self.history.acquisition_list[date_index][symbol].total
        corrected = self.run.spin_off_corrected_amounts.get((date_index, symbol))
        if corrected is not None:
            return replace(acquisition, amount=corrected)
        return acquisition

    def _identifiable_acquisition(
        self,
        date_index: dt.date,
        symbol: str,
    ) -> HmrcTransactionData:
        """Return the part of a day a disposal may be identified against.

        The same-day rule reads a day's acquisitions as one transaction
        (TCGA 1992 s105(1)(a)), and the 30-day rule reaches acquisitions made
        in the days after a disposal. Shares a reorganisation brings in are
        neither: it is "not to be treated as involving ... any acquisition of
        the new holding or any part of it" (TCGA 1992 s127), and CG51560 says
        of a disposal followed by such a reorganisation that "the additional
        shares are not treated as acquired within the 30 days following the
        disposal". So they are left out here, and reach a later disposal
        through the Section 104 pool instead, which is where s127 puts them.

        A management fee is not an acquisition either: it brings in cost and
        no shares. Counted here, its cost would be relieved against whichever
        disposals are identified against that day's purchase, so it too is
        left to the Section 104 pool (issue 1121).
        """
        if not has_key(self.history.acquisition_list, date_index, symbol):
            return HmrcTransactionData()
        # No spin-off correction is wanted: what a purchase cost is what its
        # own row said, settled when it was read.
        return self.history.acquisition_list[date_index][symbol].purchased

    def _contending_acquisitions(
        self,
        identity: DayIdentity,
        date_index: dt.date,
        bnb_claimed_before_today: dict[tuple[dt.date, str], Decimal],
    ) -> list[dt.date]:
        """Dates a same-day sale and transfer of one holding would both claim.

        Left to the Section 104 pool alone the two draw at the same average
        cost, so the order between them cannot change either result. They only
        contend over acquisitions both could be identified against under the
        same-day or 30-day rules, and then HMRC does not say which one gets
        them. Returns those acquisition dates, earliest first, or an empty list
        when there is nothing to argue over.
        """
        dates = []
        effective_symbol = identity.end_name

        def has_shares_going_spare(
            day: dt.date, ticker: str, *, is_disposal_day: bool
        ) -> bool:
            # Only what is left over is worth arguing about, and only what
            # either of them could be identified against at all: shares a
            # reorganisation brought in are not there for either to claim, and
            # a management fee brings in no shares. Shares that cost nothing are
            # still worth arguing over: whichever disposal is identified
            # against them takes a nil allowable cost, and the other one takes
            # a share of the pool instead.
            acquisition = self._identifiable_acquisition(day, ticker)
            if acquisition.quantity <= 0:
                return False
            # Claims an earlier disposal already made are settled and leave
            # that much less to argue over. What the sale we are contending
            # with took today is deliberately not deducted: those are the very
            # shares in dispute, and it only got them by going first.
            taken = bnb_claimed_before_today.get((day, ticker), Decimal(0))
            if not is_disposal_day:
                # Whatever that later day disposes of under the same-day rule
                # is spoken for before either of ours can reach it, under
                # whichever of the holding's names that day's rows spell it -
                # the same claim the 30-day walk reserves. On the disposal day
                # itself the sale and the transfer are the two laying claim, so
                # subtracting them would hide the clash.
                taken += self._same_day_claims(day, ticker).quantity
            return acquisition.quantity - taken > 0

        if has_shares_going_spare(
            date_index, identity.acquired_under, is_disposal_day=True
        ):
            dates.append(date_index)
        for i in range(BED_AND_BREAKFAST_DAYS):
            search_index = date_index + dt.timedelta(days=i + 1)
            # HMRC treats renames as the same security for B&B purposes, and a
            # rename that day leaves the purchase under either spelling, so
            # every name the day connects is asked. Reading one name here
            # while the 30-day walk reads them all would let a repurchase be
            # matched that this check reported nothing to argue over.
            renames = self.history.rename_list.get(search_index, {})
            effective_symbol = end_name(renames, effective_symbol)
            day_names, _ = self._search_day_names(effective_symbol, renames)
            if any(
                has_shares_going_spare(search_index, name, is_disposal_day=False)
                for name in day_names
            ):
                dates.append(search_index)
        return dates

    @staticmethod
    def _show_dates(dates: list[dt.date]) -> str:
        """Name a few of the dates, and say how many more there are."""
        shown = ", ".join(str(date) for date in dates[:MAX_CONTENDED_DATES_SHOWN])
        if len(dates) > MAX_CONTENDED_DATES_SHOWN:
            shown += f" and {len(dates) - MAX_CONTENDED_DATES_SHOWN} more"
        return shown

    @staticmethod
    def _day_rows(
        log: dict[dt.date, dict[str, HmrcTransactionData]],
        date_index: dt.date,
        identity: DayIdentity,
        *,
        skip: str | None = None,
    ) -> dict[str, Decimal]:
        """Return what each of the holding's names records in a day's log."""
        return {
            name: log[date_index][name].quantity
            for name in sorted(identity.names)
            if name != skip and has_key(log, date_index, name)
        }

    def _transfers_under_two_names_message(
        self,
        identity: DayIdentity,
        symbol: str,
        date_index: dt.date,
        contended: list[dt.date],
    ) -> str:
        """Explain why two transfer rows cannot share the day's purchase."""
        elsewhere = self._day_rows(
            self.history.transfer_to_spouse_list, date_index, identity, skip=symbol
        )
        others = ", ".join(
            f"{strip_zeros(quantity)} of {name}" for name, quantity in elsewhere.items()
        )
        transferred = self.history.transfer_to_spouse_list[date_index][symbol].quantity
        shown = self._show_dates(contended)
        return (
            f"On {date_index} you transferred {strip_zeros(transferred)} units "
            f"of {symbol} to a spouse and {others}, which the day's renames "
            f"make one holding, and you also acquired "
            f"{identity.acquired_under} on {shown}.\n"
            "Every transfer of the holding that day has to be identified "
            "against those acquisitions under the same-day and 30-day rules "
            "(TCGA 1992 s105(1)), and only one of the rows can have them. "
            "This tool identifies each transfer row against the acquisitions "
            "under a single name, so it cannot share them between rows "
            "written under different names of the one holding.\n"
            "What to do: record the day's transfers under one name, which is "
            "what they are. Failing that, work this day out by hand and "
            "consider taking professional advice, then leave the affected "
            "symbol out of the input and add its figures to your return "
            "yourself."
        )

    def _same_day_sale_and_transfer_message(
        self,
        identity: DayIdentity,
        symbol: str,
        date_index: dt.date,
        contended: list[dt.date],
    ) -> str:
        """Explain why a same-day sale and transfer cannot be calculated."""
        disposed = self._day_rows(self.history.disposal_list, date_index, identity)
        sold_under = list(disposed)
        sold = sum(disposed.values(), Decimal(0))
        transferred = self.history.transfer_to_spouse_list[date_index][symbol].quantity
        shown = self._show_dates(contended)
        has_gift = any(
            (date_index, name) in self.history.gift_disposals for name in sold_under
        )
        has_sale = any(
            (date_index, name) in self.history.sale_days for name in sold_under
        )
        if has_gift and has_sale:
            verb, noun = ("sold or gave away", "disposal")
        elif has_gift:
            verb, noun = ("gave away", "gift")
        else:
            verb, noun = ("sold", "sale")
        # The day's renames can put the two rows under different names of the
        # one holding, and then neither ticker alone tells the whole story.
        aliases = (
            ""
            if sold_under == [symbol]
            else (
                f" The {noun} is recorded under {' and '.join(sold_under)}, which "
                f"the day's renames make one holding with {symbol}."
            )
        )
        return (
            f"On {date_index} you {verb} {strip_zeros(sold)} units of {symbol} "
            f"and transferred {strip_zeros(transferred)} to a spouse, and you "
            f"also acquired {identity.acquired_under} on {shown}.{aliases}\n"
            f"Both the {noun} and the transfer have to be identified against those "
            "acquisitions under the same-day and 30-day rules, but they cannot "
            "share them: TCGA 1992 s105(1) treats everything disposed of on one "
            "day as a single transaction, and here one part is chargeable while "
            "the other is no gain/no loss. HMRC does not say how to split the "
            "acquisitions between the two, so this tool will not guess.\n"
            "What to do: work this disposal out by hand and consider taking "
            "professional advice, then leave the affected symbol out of the "
            "input and add its figures to your return yourself. Everything else "
            "in your history still calculates normally.\n"
            "Do not move the real transaction dates to get past this: the dates "
            "are what the identification rules run on, so changing them changes "
            "the tax."
        )

    def _record_transfers_to_spouse(
        self,
        date_index: dt.date,
        tax_year_start_index: dt.date,
        calculation_log: CalculationLog,
        bnb_claimed_before_today: dict[tuple[dt.date, str], Decimal],
    ) -> None:
        """Process and log no gain/no loss transfers to spouse for a single day.

        Each transfer is identified against the transferor's own acquisitions
        exactly like a disposal (see ``process_disposal``), but with a nil gain,
        so it is kept out of the taxable disposal totals.
        """
        if date_index not in self.history.transfer_to_spouse_list:
            return
        for symbol in self.history.transfer_to_spouse_list[date_index]:
            identity = self._day_identity(symbol, date_index, after_renames=True)
            # HMRC does not define how to identify a taxable sale and a no gain/no
            # loss transfer of the same shares on the same day, so refuse the
            # cases where that identification actually changes the answer. A
            # rename today makes the day's names one holding, so the sale need
            # not state the same ticker as the transfer to be a sale of it.
            sold = self._day_rows(self.history.disposal_list, date_index, identity)
            # Transfers of the one holding written under its other names: no
            # gain either way, so nothing about the tax turns on which row
            # gets the day's purchase, but only one of them can have it.
            transferred_elsewhere = self._day_rows(
                self.history.transfer_to_spouse_list, date_index, identity, skip=symbol
            )
            if (sold or transferred_elsewhere) and (
                contended := self._contending_acquisitions(
                    identity, date_index, bnb_claimed_before_today
                )
            ):
                raise CalculationError(
                    self._same_day_sale_and_transfer_message(
                        identity, symbol, date_index, contended
                    )
                    if sold
                    else self._transfers_under_two_names_message(
                        identity, symbol, date_index, contended
                    )
                )
            gain, entries = self.process_disposal(
                symbol, date_index, no_gain_no_loss=True
            )
            assert gain == 0, gain
            base_cost = sum((entry.allowable_cost for entry in entries), Decimal(0))
            # Surface transfers made in the reported period; the rest of the
            # history walk logs them at DEBUG.
            LOGGER.log(
                logging.INFO if self.date_in_tax_year(date_index) else logging.DEBUG,
                "Transferred %s units of %s to spouse on %s "
                "(no gain/no loss, base cost £%s)",
                self.history.transfer_to_spouse_list[date_index][symbol].quantity,
                symbol,
                date_index,
                round_decimal(base_cost, 2),
            )
            if date_index >= tax_year_start_index:
                calculation_log[date_index][f"transfer-to-spouse${symbol}"] = entries

    def process_eri(
        self,
        symbol: str,
        date_index: dt.date,
    ) -> CalculationEntry | None:
        """Process single excess reported income.

        The figure is converted to pounds only when units are held, so this
        needs no exchange rate for a report dated while nothing is held. The
        30-day rule (`_match_bed_and_breakfast`) may still convert one dated
        on the day of a disposal or in the 30 days after it.
        """
        amount = self.run.portfolio[symbol].amount
        quantity = self.run.portfolio[symbol].quantity

        if quantity == 0:
            return None

        eri = self.get_eri(symbol, date_index)
        assert eri is not None
        allowable_cost = quantity * eri.price

        if allowable_cost == 0:
            return None
        self._warn_ticker_only_eri(eri)

        new_amount = amount + allowable_cost
        LOGGER.debug(
            "Detected excess reported income of %s on %s, "
            "modyfing the cost amount from %s to %s",
            eri.symbol,
            eri.date,
            amount,
            new_amount,
        )
        self.run.portfolio[eri.symbol].amount = normalize_amount(new_amount)
        self._carry_eri(eri.symbol, eri)

        if self.date_in_tax_year(eri.distribution_date):
            self._note_estimated_eri(eri)
            self.run.eris_distribution[eri.distribution_date][symbol] += (
                ExcessReportedIncomeDistribution(
                    price=eri.price,
                    amount=allowable_cost,
                    quantity=quantity,
                    provisional_rate=eri.provisional_rate,
                )
            )

        return CalculationEntry(
            RuleType.EXCESS_REPORTED_INCOME,
            quantity=quantity,
            amount=-amount,
            new_quantity=quantity,
            gain=None,
            fees=Decimal(0),
            new_pool_cost=new_amount,
            allowable_cost=allowable_cost,
            eris=[eri],
        )

    def _record_option_disposals(
        self,
        date_index: dt.date,
        calculation_log: CalculationLog,
        gains_by_date: dict[dt.date, Decimal],
    ) -> tuple[int, Decimal, Decimal, Decimal]:
        """Add one day's written-option grants to the report totals and log."""
        count = 0
        proceeds = Decimal(0)
        costs = Decimal(0)
        losses = Decimal(0)
        for option_name, option in self.history.option_disposal_list.get(
            date_index, {}
        ).items():
            raw_gain = option.proceeds - option.allowable_cost
            gain = round_decimal(raw_gain, 2)
            count += 1
            proceeds += option.proceeds
            costs += option.proceeds - gain
            calculation_log[date_index][f"option${option_name}"] = [
                CalculationEntry(
                    rule_type=RuleType.OPTION,
                    quantity=option.quantity,
                    amount=option.proceeds,
                    fees=Decimal(0),
                    gain=raw_gain,
                    allowable_cost=option.allowable_cost,
                    new_quantity=Decimal(0),
                    new_pool_cost=Decimal(0),
                )
            ]
            if gain > 0:
                gains_by_date[date_index] += gain
            else:
                losses += gain
        return count, proceeds, costs, losses

    def walk(self) -> WalkResult:
        """Replay every day from the start of history to the tax year end."""
        tax_year_start_index = self.tax_year_start_date
        begin_index = min(
            self.history.first_date or tax_year_start_index, tax_year_start_index
        )
        end_index = self.tax_year_end_date
        disposal_count = 0
        disposal_proceeds = Decimal(0)
        allowable_costs = Decimal(0)
        gains_by_date: dict[dt.date, Decimal] = defaultdict(Decimal)
        capital_loss = Decimal(0)
        gift_loss = Decimal(0)
        exempt_disposal_count = 0
        exempt_disposal_proceeds = Decimal(0)

        # The first pass left its estimates in the portfolio; the walk rebuilds
        # it from nothing.
        self.run.portfolio.clear()
        self.run.spin_off_entries.clear()
        self.held_spans.clear()
        calculation_log: CalculationLog = defaultdict(dict)

        for date_index in (
            begin_index + dt.timedelta(days=x)
            for x in range((end_index - begin_index).days + 1)
        ):
            # What earlier disposals have already bed-and-breakfasted, captured
            # before today's own disposals add to it. Only those earlier claims
            # settle whether a later acquisition is still up for grabs.
            bnb_claimed_before_today = (
                {
                    (day, ticker): data.quantity
                    for day, tickers in self.run.bnb_list.items()
                    for ticker, data in tickers.items()
                }
                if date_index in self.history.transfer_to_spouse_list
                else {}
            )
            # A rename records that two names are one holding, and what each
            # of them brought into the day is what tells a holding of its own
            # from what the day's own rows put there (see _day_identity).
            self._day_open_pools = (
                {
                    name: position
                    for name, position in self.run.portfolio.items()
                    if position.quantity != 0 or position.amount != 0
                }
                if date_index in self.history.rename_list
                else {}
            )
            self.apply_split_openings(date_index)
            if date_index in self.history.acquisition_list:
                for symbol in self._acquisition_order(date_index):
                    calculation_entries = self.process_acquisition(
                        symbol,
                        date_index,
                    )
                    if date_index >= tax_year_start_index:
                        calculation_log[date_index][f"buy${symbol}"] = (
                            calculation_entries
                        )
            for source, entries in self.run.spin_off_entries.pop(
                date_index, {}
            ).items():
                if date_index >= tax_year_start_index:
                    calculation_log[date_index][f"spin-off${source}"] = entries
            self.record_split_reconciliations(
                date_index, tax_year_start_index, calculation_log
            )
            if date_index in self.history.disposal_list:
                for symbol in self.history.disposal_list[date_index]:
                    transaction_capital_gain, calculation_entries = (
                        self.process_disposal(symbol, date_index)
                    )
                    if date_index >= tax_year_start_index:
                        transaction_amount = self.history.disposal_list[date_index][
                            symbol
                        ].amount
                        transaction_fees = self.history.disposal_list[date_index][
                            symbol
                        ].fees
                        transaction_disposal_proceeds = (
                            transaction_amount + transaction_fees
                        )
                        transaction_quantity = self.history.disposal_list[date_index][
                            symbol
                        ].quantity
                        calculated_quantity = Decimal(0)
                        calculated_proceeds = Decimal(0)
                        calculated_gain = Decimal(0)
                        for entry in calculation_entries:
                            calculated_quantity += entry.quantity
                            calculated_proceeds += entry.amount + entry.fees
                            calculated_gain += entry.gain
                        assert transaction_quantity == calculated_quantity
                        # One side is the amount as recorded, the other adds
                        # the parts back up. The parts are shared out to come
                        # to the same figure (see `take_share`), but an amount
                        # converted from another currency carries 28 digits,
                        # and adding it up part by part can round in the last
                        # of them. Rounded separately the two can then land
                        # either side of a step, so what is measured is the
                        # distance between them: less than half a
                        # ten-decimal-place unit apart and they are the same
                        # amount.
                        assert (
                            round_decimal(
                                transaction_disposal_proceeds - calculated_proceeds, 10
                            )
                            == 0
                        ), f"{transaction_disposal_proceeds} != {calculated_proceeds}"
                        # The gain is not the same shape. What is reported has
                        # already been rounded to the penny, so what is asked
                        # is whether the raw figure rounds to it. Measuring
                        # the distance instead would refuse a gain of exactly
                        # half a penny, which rounds up to a penny and so sits
                        # half a penny away from what is reported.
                        assert transaction_capital_gain == round_decimal(
                            calculated_gain, 2
                        )
                        prefix = self._disposal_log_prefix(date_index, symbol)
                        calculation_log[date_index][f"{prefix}${symbol}"] = (
                            calculation_entries
                        )
                        if prefix == "exempt":
                            exempt_disposal_count += 1
                            exempt_disposal_proceeds += transaction_disposal_proceeds
                            LOGGER.debug(
                                "EXEMPT DISPOSAL on %s of %s, quantity %s, proceeds £%s",
                                date_index,
                                symbol,
                                transaction_quantity,
                                round_decimal(transaction_disposal_proceeds, 2),
                            )
                        else:
                            disposal_count += 1
                            disposal_proceeds += transaction_disposal_proceeds
                            allowable_costs += (
                                transaction_disposal_proceeds - transaction_capital_gain
                            )
                            LOGGER.debug(
                                "DISPOSAL on %s of %s, quantity %s, capital gain $%s",
                                date_index,
                                symbol,
                                transaction_quantity,
                                round_decimal(transaction_capital_gain, 2),
                            )
                            if transaction_capital_gain > 0:
                                gains_by_date[date_index] += transaction_capital_gain
                            elif prefix == "gift":
                                # A clogged loss: usable only against gains on
                                # disposals to the same connected person while
                                # still connected (TCGA 1992 s18(3)). Kept out of
                                # the loss total and reported as its own.
                                gift_loss += transaction_capital_gain
                            else:
                                capital_loss += transaction_capital_gain

            if date_index >= tax_year_start_index:
                (
                    option_count,
                    option_proceeds,
                    option_costs,
                    option_losses,
                ) = self._record_option_disposals(
                    date_index, calculation_log, gains_by_date
                )
                disposal_count += option_count
                disposal_proceeds += option_proceeds
                allowable_costs += option_costs
                capital_loss += option_losses

            if date_index in self.history.rename_list:
                for old, new in self.history.rename_list[date_index].items():
                    entry = self.process_rename(old, new)
                    self._carry_non_reporting(old, new, date_index, entry.quantity)
                    if date_index >= tax_year_start_index:
                        calculation_log[date_index][f"rename${old}"] = [entry]

            self._record_transfers_to_spouse(
                date_index,
                tax_year_start_index,
                calculation_log,
                bnb_claimed_before_today,
            )

            self.verify_split_day_closes(date_index)

            # Excess Reported incomes should be reported at the end of the day
            if date_index in self.history.eris:
                for symbol in self.history.eris[date_index]:
                    maybe_entry = self.process_eri(symbol, date_index)
                    if not maybe_entry:
                        continue

                    if date_index >= tax_year_start_index:
                        eris = maybe_entry.eris
                        assert eris
                        calculation_log[date_index][
                            f"excess-reported-income${symbol}"
                        ] = [maybe_entry]

            self._record_missing_eris(date_index)
            self._record_held(date_index)
            mark_holdings(
                date_index,
                self.run.portfolio,
                self.run.fund_statuses,
                self.run.non_reporting_marks,
                self.run.held_since,
            )

            self._note_eri_in_printed_pools(
                date_index, calculation_log.get(date_index, {})
            )

            # Lastly all the ERI distribution events
            if date_index in self.run.eris_distribution:
                for symbol in self.run.eris_distribution[date_index]:
                    data = self.run.eris_distribution[date_index][symbol]
                    is_interest = symbol.upper() in self.interest_fund_tickers
                    if is_interest:
                        self.run.total_foreign_interest += data.amount
                    self.run.calculation_log_yields[date_index][
                        f"excess-reported-income-distribution${symbol}"
                    ] = [
                        CalculationEntry(
                            RuleType.EXCESS_REPORTED_INCOME_DISTRIBUTION,
                            quantity=data.quantity,
                            amount=data.amount,
                            new_quantity=data.quantity,
                            gain=None,
                            fees=Decimal(0),
                            new_pool_cost=data.amount,
                            allowable_cost=None,
                            eris=[
                                ExcessReportedIncome(
                                    price=data.price,
                                    symbol=symbol,
                                    date=date_index - ERI_TAX_DATE_DELTA,
                                    distribution_date=date_index,
                                    is_interest=is_interest,
                                    currency=CurrencyCode(UK_CURRENCY),
                                    provisional_rate=data.provisional_rate,
                                ),
                            ],
                        )
                    ]
        self._note_eri_in_held_pools()
        return WalkResult(
            disposal_count,
            disposal_proceeds,
            allowable_costs,
            dict(gains_by_date),
            capital_loss,
            gift_loss,
            exempt_disposal_count,
            exempt_disposal_proceeds,
            calculation_log,
        )
