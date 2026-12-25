"""Start the command line: `python -m cgt_calc.cli`."""

import sys

from . import init

if sys.version_info < (3, 14):
    # argparse would name the program `__main__.py`, after this file. Python 3.14
    # shows `python -m cgt_calc.cli`, unless this argument is changed.
    sys.argv[0] = "cli.py"
init()
