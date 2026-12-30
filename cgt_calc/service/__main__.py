"""Answer the app's requests, one JSON object a line, until it closes the pipe.

The imports are absolute because PyInstaller runs this file as a plain script,
and the core is imported only once stray output has nowhere to go.
"""

from __future__ import annotations

import decimal
import io
import os
from pathlib import Path
import sys


def main() -> int:
    """Answer requests from standard input until it ends."""
    folders = [Path(argument) for argument in sys.argv[1:]]
    if [folder.is_absolute() for folder in folders] != [True, True]:
        sys.exit("Give the absolute paths of the list folder and the lookups folder.")
    with (
        os.fdopen(os.dup(0), "rb") as requests,
        os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n") as answers,
        os.fdopen(os.dup(2), "w", encoding="utf-8", newline="\n") as diagnostics,
        Path(os.devnull).open("w", encoding="utf-8", errors="replace") as nowhere,
    ):
        # A stray line would break the answers, and it can hold the user's data.
        # The descriptors are for output that does not come from Python.
        os.dup2(nowhere.fileno(), 1)
        os.dup2(nowhere.fileno(), 2)
        sys.stdout = sys.stderr = nowhere
        # Not a terminal, so the core does not stop to ask for a spin-off's source.
        sys.stdin = io.StringIO()

        try:
            from cgt_calc.core.util import row_detail  # noqa: PLC0415
            from cgt_calc.service.requests import Service, answer  # noqa: PLC0415
        except ImportError as err:
            # Nothing else would say which module a packaged app lacks.
            diagnostics.write(f"fault {type(err).__name__} {err.name}\n")
            return 1

        # Throw exception on accidental float usage
        decimal.getcontext().traps[decimal.FloatOperation] = True
        list_folder, lookups_folder = folders
        service = Service(list_folder, lookups_folder)
        with row_detail(shown=False):
            for line in requests:
                answers.write(f"{answer(service, line, diagnostics)}\n")
                answers.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
