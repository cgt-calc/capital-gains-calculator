[![PyPI version](https://img.shields.io/pypi/v/cgt-calc?style=flat-square)](https://pypi.org/project/cgt-calc/)
[![CI](https://img.shields.io/github/actions/workflow/status/cgt-calc/capital-gains-calculator/ci.yml?style=flat-square&label=CI)](https://github.com/cgt-calc/capital-gains-calculator/actions)
[![codecov](https://img.shields.io/codecov/c/github/cgt-calc/capital-gains-calculator?style=flat-square)](https://app.codecov.io/gh/cgt-calc/capital-gains-calculator)

# <img src="https://cgt-calc.uk/assets/logo.svg" alt="" width="34" valign="middle"> UK Capital Gains Calculator

Use cgt-calc to calculate **UK capital gains** from your investment transaction history and generate
a detailed report from a supported broker export.

Supported sources are **Charles Schwab**, **Freetrade**, **Hargreaves Lansdown**, **Interactive
Brokers**, **Morgan Stanley**, **Revolut**, **Sharesight**, **Trading 212**, **Vanguard** and a
custom **RAW** format. Check your broker's guide before starting, especially for employer shares,
because not every award export or transaction type is supported.

See the [full documentation](https://cgt-calc.uk/) for installation, broker export guides, offshore
funds (ERI), extra data and options, and Docker.

## 🚀 Quick Start

Install with [uv](https://docs.astral.sh/uv/getting-started/installation/) and generate a report for
a tax year. `--python 3.12` makes uv use Python 3.12, which it downloads if needed. Without it, uv
may use an older Python it finds and install an old release of cgt-calc without an error. pipx and
pip also work, but need Python 3.12 or newer.

```shell
uv tool install --python 3.12 cgt-calc
cgt-calc --year 2025 schwab_transactions.csv
```

Pass your broker's export, or the folder of exports: cgt-calc recognises the broker from each file's
contents. The broker options, such as `--schwab-file`, still work. See
[Installation](https://cgt-calc.uk/installation/), [Brokers](https://cgt-calc.uk/brokers/), and
[Generate a report](https://cgt-calc.uk/usage/) for the complete steps.

## What cgt-calc calculates

For supported transactions, cgt-calc calculates capital gains in **GBP** using the UK **same-day**,
**30-day ("bed and breakfast")** and **Section 104 holding** rules. The terminal summary and
detailed **PDF report** show **Disposal proceeds** (sale amounts or values for other disposals),
**Allowable costs** (costs deducted when calculating gains), gains, losses, dividends and interest.
See [Generate a report](https://cgt-calc.uk/usage/) for how to create and check them.

For supported tax years, cgt-calc also provides [tax estimates](https://cgt-calc.uk/tax-estimates/),
which use your income if you give it. cgt-calc covers only the transactions you supply, does not
work out your final tax bill and does not submit a return. Check your
[broker's limitations](https://cgt-calc.uk/brokers/) and the
[offshore funds limitations](https://cgt-calc.uk/offshore-funds/#unsupported-functionality) before
relying on the result.

## 📊 Example Report

This compact 2025/26 example shows foreign-currency transactions, how sales are matched with shares
acquired at different times, gains and losses, a dividend with overseas tax, and cash interest.

<a href="https://cgt-calc.uk/assets/example_report.pdf">
  <img src="https://cgt-calc.uk/assets/example_report_preview.webp" alt="Pages 1 and 2 of the 2025/26 example report, overlapping: the capital gains summary and the first capital gains events" width="600">
</a>

## 🤝 Contributing

Contributions are welcome! If you find a bug, have feature ideas, or want to add support for more
brokers, please open an **issue** or **pull request**. See the
[development guide](https://next.cgt-calc.uk/development/contributing/).

Found cgt-calc useful? A star on [GitHub](https://github.com/cgt-calc/capital-gains-calculator) is a
quick way to say thank you, and it also helps other people find it.

## ⚠️ Disclaimer

This tool is a calculation aid, **not tax advice**. It calculates capital gains figures from the
transaction history you provide and is designed to apply the UK tax rules it supports, following the
legislation and published HMRC guidance. Its authors and contributors are not acting as your tax
advisers, the results may contain errors, and tax rules change.

You are responsible for providing complete data and checking the figures against your records and
current HMRC guidance before using them in a tax return. For unusual or uncertain circumstances,
consider consulting a suitably qualified tax adviser. The software is provided "as is", without
warranty of any kind; see the [MIT License](LICENSE). The PDF report's Noto Sans fonts ship with
cgt-calc under the
[SIL Open Font License](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/fonts/noto-sans/OFL.txt).
HMRC's reporting fund dates ship under the
[Open Government Licence v3.0](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/reporting_funds_notice.txt),
and its exchange rates for April 2002 to December 2020 under the Open Government Licence v2.0 and
v3.0, as
[their notice](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/resources/hmrc_exchange_rates_notice.txt)
sets out.
