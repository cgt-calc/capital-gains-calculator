# Offshore funds (ERI)

Use this page if you hold a fund based outside the UK. Not every non-UK fund is an offshore fund for
UK tax purposes, so check HMRC's
[offshore funds guidance](https://www.gov.uk/government/publications/offshore-funds-self-assessment-helpsheet-hs265/hs265-offshore-funds)
first.

For a reporting fund, excess reported income (ERI) is the income per unit above the amount paid to
investors. It can be taxable even though you did not receive it in cash. It can apply to both
accumulating and distributing share classes.

## What to check

1. Find the exact share class and ISIN in your statement or the fund documents.
2. Confirm that share class had reporting fund status for every period you held it. Match the ISIN
    against HMRC's
    [list of approved offshore reporting funds](https://www.gov.uk/government/publications/approved-offshore-reporting-funds),
    not the fund name alone. Ask the fund manager if its status is unclear.
3. Check that cgt-calc has the ERI per unit for every relevant reporting period. Start with the
    bundled data below. If anything is missing, use the fund's report and the
    [custom ERI guide](custom-eri-data.md).
4. Check how the income should be reported. cgt-calc treats ERI and cash distributions as dividend
    income by default. For a bond fund, pass it to `--interest-fund-tickers` exactly as its income
    names it, which is not always its ticker, to report both as interest. The report then leaves out
    any tax withheld from its distributions: see
    [Bond-fund income](extra-data-and-options.md#bond-fund-income). cgt-calc cannot handle property,
    miscellaneous or mixed fund income; calculate that income outside the tool and do not use its
    income totals. See HMRC's
    [income classification](https://www.gov.uk/government/publications/offshore-funds-self-assessment-helpsheet-hs265/hs265-offshore-funds).

## Years you were not UK resident

ERI is taxed on its fund distribution date, six months after the reporting period ends. If you were
not UK resident on that date, the ERI isn't taxed in the UK, and so it isn't added to the cost of
your units either ([regulation 99(3)](https://www.legislation.gov.uk/uksi/2009/3001/regulation/99)
of the Offshore Funds (Tax) Regulations 2009 and
[section 368](https://www.legislation.gov.uk/ukpga/2005/5/section/368) of the Income Tax (Trading
and Other Income) Act 2005).

To leave this ERI out, list the periods you were not UK resident as `START:END`, with both dates
included. Leave `END` empty for a period that hasn't ended. For a split year, start the period on
the first day of the overseas part. For example, abroad for two tax years and again since April
2025:

```shell
cgt-calc --non-uk-resident-periods 2019-04-06:2021-04-05,2025-04-06: ...
```

Every ERI distributed in one of these periods is then left out, both as income and as a cost. The
option is only used for ERI: cgt-calc doesn't apply any other residence rules, such as those for
gains on disposals.

## Bundled data

cgt-calc currently bundles:

- [Vanguard Funds plc 2018-2025, Vanguard Investment Series plc 2021-2025 and Vanguard US-domiciled ETFs 2022-2026](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/vanguard_eri.csv)
- [BlackRock Strategic Funds 2019-2025, BlackRock Index Selection Fund 2013-2025 and other BlackRock Funds 2020-2026](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/blackrock_eri.csv)
- [iShares (DE) I and iShares Physical Metals plc 2015-2026 and other iShares Funds 2018-2026](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/ishares_eri.csv),
    except iShares IV plc, which starts in 2019, and iShares V plc's year to 30 November 2019, which
    iShares has not published
- [Invesco Funds 2018-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/invesco_eri.csv)
- [JPMorgan ETFs (Ireland) ICAV 2020-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/jpmorgan_eri.csv),
    except the 2020 figures of eight share classes whose currency differs from their fund's, as the
    2020 report does not say which currency they are in
- [Xtrackers Funds 2023-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/xtrackers_eri.csv)
- [Amundi Smart Overnight Return (CSH2) 2015-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/amundi_eri.csv),
    entered by hand from KPMG Reporting Funds
- [SSGA SPDR ETFs Europe I plc and II plc 2015-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/spdr_eri.csv)
- [Legal & General UCITS ETF plc 2023-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/legal_and_general_eri.csv)
- [HSBC ETFs plc 2015-2025](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/eri/hsbc_eri.csv)

Open the relevant file and check that it contains the exact ISIN and every reporting period you
need. cgt-calc checks for most missing periods, but not all; see
[Missing reporting periods](#missing-reporting-periods). If supplied ERI cannot be matched to the
holding, check the ISIN-to-ticker mapping below. Do not assume that missing or unmatched data means
zero ERI.

Bundled ERI data is indexed by ISIN. If your broker does not supply one, cgt-calc uses its
ISIN-to-ticker mapping to match the holding. To check or override the mapping, see
[ISIN to ticker translation](extra-data-and-options.md#isin-to-ticker-translation).

Charles Schwab rows carry no ISIN, and Schwab shows a fund based outside the US under a US
over-the-counter symbol, not under the London tickers the bundled mapping gives it. So a Schwab
holding is matched only when the mapping gives the fund's ISIN the symbol Schwab shows. The bundled
mapping does that for very few funds: a US fund it lists under its US symbol, such as `CHIQ`, and a
fund based outside the US whose over-the-counter symbol it lists. For any other fund, add the row;
see [Funds based outside the US](brokers/schwab.md#funds-based-outside-the-us).

## Missing reporting periods

A reporting fund reports on every reporting period
([regulation 90](https://www.legislation.gov.uk/uksi/2009/3001/regulation/90)), and reports a period
with no excess as nil
([regulation 92](https://www.legislation.gov.uk/uksi/2009/3001/regulation/92)). So once cgt-calc has
a fund's ERI figures, a period you held units through with no figure is a figure missing from the
data, not a period with nothing to report.

cgt-calc predicts the fund's period ends a year apart from the figures it has, and checks each one
you held units at. Units you sold on or before a period end and bought back after it, within 30 days
of the sale, count as held at it
([regulation 94(3A)](https://www.legislation.gov.uk/uksi/2009/3001/regulation/94)). A period that
ends after the report, or has not ended yet, is not checked.

For a fund in the bundled data, cgt-calc uses the dates HMRC's
[list of reporting funds](https://www.gov.uk/government/publications/approved-offshore-reporting-funds)
gives it. It predicts no period end before the fund became a reporting fund or after it stopped. The
date it stopped is its last period end, unless a figure ends within 31 days of that date, or a
figure ends after it, which shows the fund carried on. A single nil figure after that date, ending
within a year of it, does not count: some providers list a share class that closed during the year
with a nil figure at the year end, and cgt-calc takes it as the figure for the period that ended at
the closure. For any other fund, cgt-calc predicts no period end before 1 December 2010, a year
after the reporting fund rules began.

The bundled data starts in a different year for each provider; see [Bundled data](#bundled-data). If
you held a fund before its bundled figures start, cgt-calc names those earlier periods on every run,
and stops a report for one of those years, until you add their figures.

What happens depends on when the missing period's income is taxed, six months after the period ends:

- **In this report, and the tax year or `--from`/`--to` period has ended:** cgt-calc stops with an
    error and prints no report, because the report would leave income out.
- **In this report, and the tax year or `--from`/`--to` period is still running:** cgt-calc warns,
    prints the report and writes no PDF report.
- **Outside this report:** cgt-calc warns. Nothing was added to the cost of your units for that
    period, so a gain on them may be shown too high.

To fix a missing figure:

1. [Upgrade cgt-calc](installation.md#upgrade-cgt-calc). A newer release may include the figure.
2. If the latest release still lacks it, find the fund's report for the period and add the figure
    with `--eri-raw-file`; see [Custom ERI data](custom-eri-data.md). If the report states the
    excess as nil, enter 0. If the report leaves the figure blank, it is not 0.
3. If the fund has not published a figure, ask the fund for it. If it cannot give one, take
    professional advice before entering a figure. HMRC expects a best estimate in your return when a
    fund reports late, and an amended return once the figure is published
    ([HMRC's guidance on late reports](https://www.gov.uk/hmrc-internal-manuals/investment-funds/ifm13326)).

cgt-calc predicts period ends, so it can name a period the fund never had. If the fund changed its
year end, or its first period was longer than a year, add the row for the period end in its report:
that moves the predictions. If the fund's reports show no period ending near the predicted date at
all, add a row for that date with 0, which changes no figure. If the fund was not a reporting fund
for the period, see [Unsupported functionality](#unsupported-functionality).

cgt-calc does not check:

- the periods of a fund it has no figure for at all (see
    [Funds with no figures](#funds-with-no-figures)), or a holding it cannot tie to an ISIN;
- a holding it matches to a fund only through a ticker that is also a US symbol;
- whether a figure is right, only that there is one.

### Funds with no figures

Besides its figures, cgt-calc bundles HMRC's whole
[list of reporting funds](https://www.gov.uk/government/publications/approved-offshore-reporting-funds).
If you held units of a fund on that list, at the end of a day between the dates HMRC gives it as a
reporting fund, and cgt-calc has no ERI figure for it at all, cgt-calc warns. Without a figure it
cannot predict the fund's period ends, so the warning names the fund and an entry in HMRC's list
whose dates overlap your holding, not the missing periods. Any ERI you are taxed on for a period you
held units at the end of is then left out of your income and of the cost of your units, so a gain on
them may be shown too high.

To fix it, follow the steps above: upgrade first, then add the fund's figure for each period you
held units at the end of with `--eri-raw-file`, entering 0 where the report states nil. Once the
fund has a figure, cgt-calc checks it for missing periods as described above. If the fund was not a
reporting fund while you held units, see [Unsupported functionality](#unsupported-functionality).

The warning never stops a run, and it has limits:

- It needs the holding's ISIN, from your broker's export, cgt-calc's bundled list of tickers or your
    [ISIN translation](extra-data-and-options.md#isin-to-ticker-translation) file.
- It uses the copy of HMRC's list in your release. HMRC updates the list every month, so a fund
    added since is not checked.
- Where HMRC gives a fund's start as "To Be Confirmed", cgt-calc treats it as a reporting fund on
    every day up to its end date, or on every day if it has none. Where HMRC gives an end date
    before the start, cgt-calc ignores the end date. In both cases it can warn about a time the fund
    was not a reporting fund.
- It does not use `--non-uk-resident-periods`, so it can warn when no figure is needed. ERI is not
    taxed in the UK when its fund distribution date falls in a period you were not UK resident
    ([Years you were not UK resident](#years-you-were-not-uk-resident)).

## Exchange rate

cgt-calc converts ERI in a foreign currency at HMRC's rate for the fund distribution date, when the
ERI counts as income. The same pound figure is reported as income and added to the cost of your
units ([regulation 99(3)](https://www.legislation.gov.uk/uksi/2009/3001/regulation/99) of the
Offshore Funds (Tax) Regulations 2009).

Until the distribution date comes, cgt-calc uses the rate for the end of the reporting period
instead, and warns you. It switches to the distribution date's rate on that date, not when HMRC
publishes the rate for that month, which can be earlier. Until then the figures are not final, so
cgt-calc writes no PDF report. Its terminal output still shows the figures, marks the estimated ERI
income and the totals that include an estimate, and says the date from which to run it again. Run
cgt-calc again on or after that date and it writes the PDF report with the final figures.

You never need to file with estimated ERI figures. The latest distribution date that can affect a
tax year is 5 October after it ends, before the filing deadlines. HMRC expects a return to include a
provisional figure only when the final figure will not be available before the filing date
([HMRC's guidance on provisional figures](https://www.gov.uk/hmrc-internal-manuals/self-assessment-legal-framework/salf206)).

### When the cost is added

cgt-calc adds ERI to the cost of your units at the end of the reporting period. The PDF report for
the tax year that includes the period end shows the "Excess Reported Income" entry, and your
holding's cost includes the ERI from the end of that day. The regulations date the cost to the fund
distribution date, or to just before an earlier disposal
([regulation 99(4) and (5)](https://www.legislation.gov.uk/uksi/2009/3001/regulation/99)). Adding
the cost at the period end instead does not change a gain or allowable cost when you buy or sell
units or transfer them to a spouse or civil partner, because cgt-calc adds the same pound figure. A
disposal from your Section 104 holding takes the same share of the ERI either way. A disposal
matched with a purchase on the same day or in the following 30 days takes that purchase's cost and
none of the ERI either way.

A spin-off of new shares out of the fund between the two dates is outside this comparison: cgt-calc
has not established the correct treatment or identified a real example. If it happens to you, work
out the cost of both holdings yourself or ask a tax adviser.

Adding the cost at the period end can delay a PDF report. If the ERI is in a foreign currency, the
period ends in one tax year and the distribution date falls in the next, a report for the first year
run before the distribution date would show the cost entry at the period-end rate, so cgt-calc
writes no PDF for that year yet, even if you sold nothing. Apart from "Unrealized gains", the totals
in the terminal output are final unless a note under them says they include an estimate.

### Disposals before the distribution date

If you dispose of units after the end of a reporting period and before its distribution date, the
ERI for those units is treated, for capital gains tax, as received just before the disposal
([regulation 99(5)](https://www.legislation.gov.uk/uksi/2009/3001/regulation/99)). Neither the
regulations nor HMRC's guidance say whether the cost added for them should still use the rate for
the distribution date, or the rate for the disposal date instead.

cgt-calc assumes the distribution date: the cost added is the same pound figure as the income. This
is cgt-calc's assumption, not HMRC's stated position. cgt-calc notes each such disposal in its
output and in the PDF report. The two readings differ by how far the exchange rate moved between the
disposal and the distribution date, which can make your gain higher or lower.

If you take the other view, work out the difference for each such disposal and adjust its allowable
cost yourself, or ask a tax adviser:

1. Find the ERI, in the fund's currency, that your holding's cost took on for the period. It is the
    ERI per unit (from the bundled ERI file or the fund's report) times the units you held at the
    end of the period, plus any units you sold before the end and bought back after it, within 30
    days of the sale. Count those sold units as the units they had become by the end of the period,
    after any split or consolidation up to and including that day. The PDF reports show each part in
    pounds: the report for the tax year that includes the period end has its "Excess Reported
    Income" entry, and the report for the year of the repurchase has its "Cost basis increased"
    line.
2. Work out the share of it in the disposal's cost. Only the units the disposal takes from your
    holding carry ERI: the Section 104 line in the PDF report that has the note. Units matched with
    a purchase on the same day or within 30 days do not. Each disposal takes the same fraction of
    the ERI still in the holding's cost as it takes of the holding's units: taking half the units
    takes half of it.
3. Convert that share at HMRC's rate for the month of the disposal, and again at HMRC's rate for the
    month of the distribution date.
4. Add the first pound figure less the second to the disposal's allowable cost. If the first is
    smaller, this reduces the cost.

## Unsupported functionality

cgt-calc does not support:

- Disposing of a holding in an offshore fund that was non-reporting at any time while you owned it.
    A gain may be an offshore income gain subject to Income Tax, while a loss may still be an
    allowable capital loss. HMRC explains the
    [gain and loss treatment](https://www.gov.uk/hmrc-internal-manuals/investment-funds/ifm13410)
    and
    [funds that changed status](https://www.gov.uk/hmrc-internal-manuals/investment-funds/ifm13412).
    Work out the disposal outside cgt-calc, and run cgt-calc without that holding: see
    [Two securities in separate runs](extra-data-and-options.md#two-securities-in-separate-runs) for
    splitting your files.

    For a fund in the bundled data, cgt-calc checks the dates HMRC's
    [list of reporting funds](https://www.gov.uk/government/publications/approved-offshore-reporting-funds)
    gives it:

    - **A disposal of units you held before the fund became a reporting fund, or made after it
        stopped being one:** cgt-calc stops with an error and prints no report. A gift counts as a
        disposal. A fund whose only figure after that date is a nil one for a period ending within a
        year of it is taken to have closed then (see
        [Missing reporting periods](#missing-reporting-periods)). If such a fund in fact still
        reports, add its next report with `--eri-raw-file`: a second report after the date shows the
        fund carried on.
    - **A disposal that empties the holding within 31 days after the fund stopped being a reporting
        fund:** cgt-calc treats it as the fund closing, and warns. A fund stays a reporting fund
        until it leaves, and a closing fund's payout is often recorded a few days later, so cgt-calc
        calculates an ordinary capital gain. If the fund carried on without reporting status, the
        gain may be an offshore income gain. A rename in those 31 days is treated as a closure too.
        This does not apply to units you held before the fund became a reporting fund: cgt-calc
        stops on those.
    - **Such units you still hold, or gave to your spouse or civil partner:** cgt-calc warns. A
        transfer to a spouse or civil partner gives no gain, so this report is not affected, but a
        later disposal may be.
    - **Units held under a name cgt-calc has no dates for since before the fund became a reporting
        fund, and renamed into the fund after that date:** cgt-calc warns. If the earlier name is a
        fund in the bundled data, add its ISIN to your ISIN translation file and cgt-calc checks it
        too.

    If the fund published a report for a period before HMRC's start date, or after its end date, add
    its figure with `--eri-raw-file`: cgt-calc then takes the report's dates over HMRC's. A single
    nil figure for a period ending within a year after HMRC's end date does not count (see
    [Missing reporting periods](#missing-reporting-periods)): add the fund's next report as well.

    When a fund becomes a reporting fund and your units show a gain, you can elect to be taxed then
    on the gain up to that date, so that later growth is a capital gain
    ([regulation 48](https://www.legislation.gov.uk/uksi/2009/3001/regulation/48)). When it stops
    being one and has reported its final period, you can elect to be treated as disposing of your
    units on that date, so that the gain up to then is a capital gain
    ([regulation 100](https://www.legislation.gov.uk/uksi/2009/3001/regulation/100)). Either
    election goes in your tax return for the tax year that includes the fund's last day under its
    old status. cgt-calc does not include the gain or disposal an election gives, and cannot see an
    election, so it still stops on a later disposal.

    cgt-calc does not check a fund with only your own ERI figures, and does not use a start date on
    or before 1 June 2012, when older rules could still apply. It cannot tell whether HMRC's dates
    are right.

- Full equalisation adjustments. Taxable fund income (cash distributions and/or ERI) and the
    acquisition cost used for CGT can be reduced. cgt-calc does not make these adjustments; use the
    fund's report and HMRC's
    [income guidance](https://www.gov.uk/hmrc-internal-manuals/investment-funds/ifm13328) and
    [CGT guidance](https://www.gov.uk/hmrc-internal-manuals/investment-funds/ifm13372) to make both
    adjustments outside the tool.

- Selling units and buying them back within 30 days when more than one of the fund's reporting
    periods ends from the sale up to the day before the purchase. The units sold count as held at a
    period end only if you bought them back in the next period
    ([regulation 94(3A)](https://www.legislation.gov.uk/uksi/2009/3001/regulation/94)), and cgt-calc
    does not work out a match across two period ends. It stops with an error naming the dates; work
    out that match's excess reported income and the repurchase's cost by hand.
