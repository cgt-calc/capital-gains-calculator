# Adding a broker

Start with the [development setup](contributing.md#getting-started). A broker parser converts an
export into `BrokerTransaction` values; tax matching belongs in the calculator, not the parser. The
[Revolut parser](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/core/parsers/revolut.py)
and its
[tests](https://github.com/cgt-calc/capital-gains-calculator/blob/main/tests/revolut/test_revolut.py)
show file loading, transaction conversion and errors for unsupported rows.

1. Add a new parser class in
    [`cgt_calc/core/parsers/`](https://github.com/cgt-calc/capital-gains-calculator/tree/main/cgt_calc/core/parsers)
2. Register it in
    [`cgt_calc/core/parsers/broker_registry.py`](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/core/parsers/broker_registry.py)
3. Add tests in `tests/`
4. Add a docs page under `docs/brokers/` and a nav entry in `zensical.toml`, and add the broker to
    the table in [Brokers](../brokers/index.md) and the list in the README. All three are sorted by
    broker name, with the RAW format left last
5. Submit a pull request describing your changes

## Parser checklist

- Choose a shared base from
    [`base_parsers.py`](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/core/parsers/base_parsers.py):
    `BaseSingleFileParser` for one file, `StandardCSVParser` for a CSV with known columns, or
    `BaseDirParser` for a directory of exports. Its `options()` builds the broker's option from
    `arg_name`, `pretty_name` and `format_name`, and its `load_inputs()` reads what the option is
    given. Override them only for a broker that needs more than one option. A parser does not use
    `argparse`: the command line builds its arguments from `options()`.
- Check transaction types, dates, identifiers, currencies, quantities, amounts and fees against the
    export. Use `Decimal` for monetary values and make the sign of purchases and sales explicit in
    your test expectations.
- Reject unknown transaction types and malformed rows with a useful `ParsingError`. Skip a row only
    when you can explain why it contains no relevant transaction, such as a link to a statement.
- Test through the parser's public loading method with small, invented exports. Cover supported
    transactions with non-zero fees, unsupported rows and invalid data. Check that errors identify
    the file and row where available. Include a CLI test showing that the registered option loads
    the broker's data.
- On a share reorganisation (`STOCK_SPLIT`) row, the `price`, `fees` and `amount` of the
    `BrokerTransaction` your parser returns are money paid or received, and `price` is consideration
    per share, as on a purchase or sale. cgt-calc refuses the row if any of them holds a value other
    than zero; `None` and zero pass. The check reads these fields, not the export's cells. If the
    broker prints a share price on its split rows for information, leave it out of `price`, as the
    [Schwab parser](https://github.com/cgt-calc/capital-gains-calculator/blob/main/cgt_calc/core/parsers/schwab.py)
    does by setting it to `None`. Give the split rows in your tests every cell the export fills, the
    price included, so that a test shows the parser leaves it out.
- In the broker's documentation, explain how to download the export, which accounts and transactions
    are supported, and what users should do about unsupported cases. Follow the
    [documentation guidance](contributing.md#writing-documentation).
