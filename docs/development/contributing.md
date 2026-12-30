# Contributing

Thanks for your interest in improving **cgt-calc**. Contributions of all kinds are welcome! If you
find a bug or have feature ideas, please open an
[issue](https://github.com/cgt-calc/capital-gains-calculator/issues) or pull request.

## Getting started

This project uses [uv](https://docs.astral.sh/uv/) for dependency management, testing, and builds.

### 1. Install uv

Follow [uv’s installation guide](https://docs.astral.sh/uv/getting-started/installation/):

```shell
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### 2. Clone the repository

```shell
git clone https://github.com/cgt-calc/capital-gains-calculator.git
cd capital-gains-calculator
```

### 3. Set up the environment

```shell
uv sync
```

This command creates a virtual environment and installs all project and development dependencies
into it. Run it again after pulling new changes to update dependencies.

## Writing documentation

Write for someone using cgt-calc to prepare their figures, without assuming they know the code or
tax terminology. Developer pages can assume programming knowledge. Use plain British English,
address the reader as “you”, and explain unfamiliar terms while keeping the names shown in the
product and HMRC guidance.

- **Start with the task.** Give prerequisites, steps and expected results in the order the reader
    needs them. Keep optional explanations and detailed reference out of the main sequence; link to
    them where they help. Split a page when it serves separate tasks, not just because it is long.
- **Make the page easy to scan.** Use descriptive headings, numbered steps for a sequence, bullets
    for related items, and tables for comparisons. Put conditions before the instructions they
    affect. Keep each paragraph about one idea.
- **Preserve useful detail.** Keep examples and warnings that prevent mistakes. For a limitation,
    say what is unsupported, whether cgt-calc detects it, what could go wrong, and what to do.
    Remove repetition and unnecessary wording without rewriting prose that already works.
- **Check the evidence.** Verify behaviour against the implementation and tests. Check tax, security
    and privacy claims against current primary sources, and link to the relevant section. Check
    commands, output labels, calculations and citations against their sources, separately from
    polishing the wording. Use small examples with invented names, dates and values; do not copy or
    rescale a real transaction history.

### Using an LLM

Treat text from a large language model (LLM) as a draft. Give it the reader's task, existing page,
relevant code and tests, and checked sources. Request a focused edit without invented details. Apply
the evidence checks above yourself; a second LLM agreeing is not verification. Read the whole page
afterwards to check the order of steps, remove repetition and retain important limitations.

### Check your documentation change

Update navigation in `zensical.toml` and links from other pages when moving content. When a heading
moves to another page, add a redirect from its old address under `redirect_maps` in `zensical.toml`,
so that links cgt-calc has printed and existing bookmarks still work. Run the
[formatting, spelling and grammar checks](#code-style), then build the site and check links:

```shell
uv run --group docs zensical build --clean
scripts/check_links.sh
```

Preview the result with:

```shell
uv run --group docs zensical serve
```

Open the local address printed in the terminal. Follow the changed instructions and links, open any
old address you redirected, and check that headings, tables and code blocks are readable on both a
narrow and a wide screen.

### Where the docs are published

- [cgt-calc.uk](https://cgt-calc.uk/) shows the docs of the latest stable release. They are built
    from the release’s tag when it is published, so they match the latest stable version on PyPI. If
    you have an older version installed, they may describe newer behaviour.
- [next.cgt-calc.uk](https://next.cgt-calc.uk/) shows the docs on `main`, including changes that are
    not released yet. It is updated after each change to the docs on `main`. A banner on every page
    says that the version is unreleased, and search engines are asked not to index the site.
- A pull request that changes the rendered docs gets a preview, built like next.cgt-calc.uk. A
    comment on the pull request links to it. If the main content of a page changed or a page is new,
    the header has a list of these pages and a switch. Added text is green and removed text is red,
    but new pages are not coloured. Turn the switch off to see the pages as they will be published.
    A preview without the list changes only other things, such as a style, a replaced image or a
    removed page, or it could not be compared, and then the **Build docs** run shows a warning.

A docs change merged to `main` therefore reaches cgt-calc.uk with the next release. Maintainers can
publish a fix to the released docs sooner, as described in
[Fix the released docs without a release](releasing.md#fix-the-released-docs-without-a-release).

## Code layout

The calculation has two passes:

`broker files → parsers → BrokerTransaction → ingestion → matching → CapitalGainsReport → renderers`

`cgt_calc/core/` holds the calculation, which another program can run without the command line:

- `parsers/` reads broker exports and converts their rows into `BrokerTransaction` values. Keep
    broker-specific columns and normalisation here, and keep tax matching outside the parsers.
- `ingestion.py` validates transactions and runs the first pass. It records dividends and interest
    for `income.py` to process, and delegates share-reorganisation planning to
    `stock_split_planning.py`.
- `calculator_state.py` holds `PreparedHistory`, which the first pass fills and the second pass only
    reads, and `RunState`, which the second pass builds and which is reset at the start of every
    calculation.
- `matching.py` runs the second pass, applying the same-day, bed-and-breakfast and Section 104
    matching rules.
- `model.py` defines shared values and the report model. `render_pdf.py` formats that report without
    calculating it.
- `tax_estimate.py` estimates the tax on the report's taxable gain.
- `calculator.py` connects the stages behind `CapitalGainsCalculator`, whose `calculate()` runs the
    two passes in order.
- `request.py` defines `CalculationRequest`: the files, tax year and choices of one calculation,
    with the checks they must pass.
- `file_summary.py` holds `inspect()`, which says what each file is, how many transactions it states
    and the dates they cover, or why cgt-calc cannot read it, without calculating.
- `__init__.py` runs a request: `load()` reads the exports, `prepare()` runs the first pass and
    `calculate()` the second.

`cgt_calc/cli/` holds the command line:

- `__init__.py` handles command-line input and output, and is where `main`, `init` and
    `calculate_cgt` are imported from. It turns the parsed arguments into a `CalculationRequest`.
- `args_parser.py` and `args_validators.py` define the options and check their values.
- `render_text.py` formats the report for the terminal and explains the tax estimate in words.
- `__main__.py`, and `main.py` one folder up, only start it: `python -m cgt_calc.cli` and
    `python -m cgt_calc.main`.

`cgt_calc/service/` lets a desktop app, which is in development, use the core. It is a separate
program that reads requests from standard input and writes the answers to standard output, one JSON
object a line. The app and the service are released together, so the format can change in any
version: do not build another program on it.

- `requests.py` holds the requests and turns refusals into data that the app can show. Raise its
    `VERSION` when a request or an answer changes.
- `options.py` gives the app's name for each command-line option that a message can mention. A new
    option needs an entry here.
- `__main__.py` runs the loop and keeps any other output away from the answers.

The command line and the service use the core, never the reverse, and neither uses the other. Within
`cgt_calc`, a core module may import only from `core/` and from `resources/`, the bundled data
files, and nothing in the core or the service may use `argparse`; a test checks this.

A refusal from the service names a row without its prices, amounts or description. When you print a
row in an error message, use `str(transaction)`. If you print a row's cells yourself, check
`is_row_detail_shown()` from `core/util.py` first. Keep a figure that explains the refusal, such as
a price that cannot be right or two amounts that disagree: the user needs it to correct the row.

Put a change in the module that owns its behaviour. Extract a new module only when one complete
concern can move behind explicit inputs; do not split a file only to reduce its line count.

## Code style

All checks in CI must pass before merging changes.

We use:

- [ruff](https://docs.astral.sh/ruff/) for Python linting and formatting
- [mypy](https://mypy-lang.org/) for static type checking
- [ty](https://docs.astral.sh/ty/) for additional static type checking
- [pytest](https://docs.pytest.org/) for running tests
- [dprint](https://dprint.dev/) for formatting Markdown, YAML, TOML, JSON, and Dockerfiles
- [shfmt](https://github.com/mvdan/sh#shfmt) for formatting shell scripts
- [codespell](https://github.com/codespell-project/codespell) for catching common misspellings
- [Harper](https://writewithharper.com/) for grammar and spell checking of comments, docstrings, and
    Markdown docs

`prek` can be used to run all checks with one command (see below).

Links in Markdown are checked separately by [lychee](https://lychee.cli.rs/), which runs in CI. Run
`scripts/check_links.sh` to check them locally. It makes two passes: an offline one over local files
and heading anchors, then a network one over external links. Pass `offline` or `external` to run
just one. Shared settings live in `lychee.toml`.

The project uses **Python 3.12** as the minimum supported version.

## Prek

`prek` is fully compatible with `pre-commit`, so `pre-commit` can be used as well.

Install [`prek`](https://prek.j178.dev/) first, e.g. using `uv` or `pipx`:

```shell
uv tool install prek
```

Installing it globally avoids issues when `prek` invokes `uv` inside hooks.

Activate the `prek` hook:

```shell
prek install
```

This will automatically check code style, linting, and types before each commit.

Type suppressions must name the diagnostic for both checkers. When both tools report the same
intentional violation, keep their targeted comments together:

```python
value = untyped_value  # type: ignore[assignment]  # ty: ignore[invalid-assignment]
```

You can also run all checks on the repository manually:

```shell
prek run --all-files
```

Or you can run a single hook:

```shell
prek run mypy --all-files
prek run ty --all-files
prek run pytest
```

Harper runs as a regular hook via `uv` (the `harper-cli` dev dependency), so no separate
installation is needed. Project vocabulary (tickers, broker names, identifiers) lives in
`.harper-dictionary.txt`; the Harper editor extension picks it up automatically. Harper
dialect-gates US spellings, so the dictionary cannot whitelist them; those the project needs, such
as product names, are accepted via regexes in `.harper-ignore.txt`.

## Running linters and tests manually

You can also run linters and tests directly:

```shell
uv run pytest
uv run pytest -k <expr> -q # run subset
uv run ruff check .
uv run mypy cgt_calc tests scripts
uv run ty check cgt_calc tests scripts
```

## Managing dependencies

| Task                                                        | Command                             |
| ----------------------------------------------------------- | ----------------------------------- |
| Add a runtime dependency                                    | `uv add <package-name>`             |
| Add a development dependency                                | `uv add --group dev <package-name>` |
| Upgrade dependencies                                        | `uv lock --upgrade`, then `uv sync` |
| Apply manual edits to `pyproject.toml` and update `uv.lock` | `uv sync`                           |

## Updating the example report

To regenerate the example PDF report used in the docs, run:

```shell
./scripts/generate_example_report.sh
```

This writes `docs/assets/example_report.pdf`. Commit the updated file if your changes affect report
generation; a test fails while its text differs from a fresh run. The example source transactions
and fixed exchange rates live in `scripts/example_data/`, so generation is deterministic and does
not call the exchange-rate API.

After regenerating the PDF, update the images made from it: the README teasers for light and dark
themes and the full-page images the docs show:

```shell
./scripts/generate_example_preview.sh
```

The script writes one image per page. `docs/index.md` lists the page images by hand, so update that
list if the number of pages changes.
