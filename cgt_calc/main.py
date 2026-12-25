"""Start the command line: `python -m cgt_calc.main`."""

if __name__ == "__main__":
    # Imported here, so that importing this module brings in no command line.
    from .cli import init

    init()
