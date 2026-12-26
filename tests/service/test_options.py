"""Tests for the app's names of the command line's options."""

from __future__ import annotations

from cgt_calc.cli.args_parser import create_parser
from cgt_calc.service.options import APP_NAMES, options_in


def test_every_option_has_an_entry_and_there_are_no_others() -> None:
    """A new option needs a decision: the app's name for its place, or None."""
    # The help would be public, but it leaves out the options' old names.
    actions = create_parser()._actions  # noqa: SLF001
    options = {option for action in actions for option in action.option_strings}

    assert set(APP_NAMES) == options


def test_a_message_gives_each_option_the_app_has_a_place_for_once() -> None:
    """The app has no place for --verbose, and --rawhide is no option."""
    text = (
        "Pass it with --raw-file, or --spin-offs-file=x. See --raw-file, "
        "--verbose and --rawhide."
    )

    assert options_in(text) == [
        {"option": "--raw-file", "name": "Your accounts"},
        {"option": "--spin-offs-file", "name": "Your answers"},
    ]
