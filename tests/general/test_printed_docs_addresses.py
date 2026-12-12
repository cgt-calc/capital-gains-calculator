"""Each docs address that cgt-calc prints stays in one string literal.

The offline link check (scripts/check_links.sh) reads the package sources as
plain text, so it sees an address only up to the quote that ends its literal.
An address split across implicitly concatenated literals, such as a page in
one and its `#anchor` in the next, is never checked in full, and a renamed
heading would break the printed link with no check failing.
"""

from __future__ import annotations

import io
from pathlib import Path
import re
import tokenize

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# A literal's prefix, quotes and content, read from its source.
_QUOTED = re.compile(r"[A-Za-z]*(\"\"\"|'''|\"|')(.*)\1", re.DOTALL)
# A docs address, the bare host or a longer one, running to the end of a
# literal's source. A backslash starts an escape, such as \n, which ends the
# address, and a brace starts an f-string field, whose value the link check
# cannot read.
_ADDRESS_AT_END = re.compile(r"https://cgt-calc\.uk(/[^\s'\"\\{}]*)?\Z")
# The characters that would carry an address on: a path, a slug or an anchor.
_CONTINUES = re.compile(r"[\w#/-]")


def _split_addresses(source: str) -> list[int]:
    """Return the first line of each literal continuing an address from the last.

    Only comments and line breaks may come between implicitly concatenated
    literals. An f-string is read as one literal, from its prefix to its
    closing quote; the fields inside it are skipped.
    """
    lines = io.StringIO(source).readlines()

    def text(start: tuple[int, int], end: tuple[int, int]) -> str:
        """Return the source between two tokenize positions."""
        before_end = "".join(lines[start[0] - 1 : end[0] - 1])
        return (before_end + lines[end[0] - 1][: end[1]])[start[1] :]

    found = []
    previous = ""  # The content of the literal just read, if the last token was one.
    depth = 0  # How many f-strings the current token is inside.
    start = (0, 0)  # Where the literal, or outermost f-string, being read starts.
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.FSTRING_START:
            depth += 1
            if depth == 1:
                start = token.start
            continue
        if token.type == tokenize.FSTRING_END:
            depth -= 1
            if depth:
                continue
            literal = text(start, token.end)
        elif depth or token.type in {tokenize.NL, tokenize.COMMENT}:
            continue
        elif token.type == tokenize.STRING:
            start = token.start
            literal = token.string
        else:
            previous = ""
            continue
        quoted = _QUOTED.fullmatch(literal)
        assert quoted, literal
        content = quoted[2]
        if _ADDRESS_AT_END.search(previous) and _CONTINUES.match(content):
            found.append(start[0])
        previous = content
    return found


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Split before the anchor, with a comment between the literals.
        ('x = (\n    "See https://cgt-calc.uk/a/"\n    # c\n    "#b"\n)\n', [4]),
        # Split inside a slug, before a hyphen, on one line.
        ('x = "https://cgt-calc.uk/a" "-b/"\n', [1]),
        # Split straight after the host.
        ('x = ("https://cgt-calc.uk"\n    "/a/#b")\n', [2]),
        # Multi-line f-strings continuing the address, reported where they
        # start, and being continued.
        ('x = ("https://cgt-calc.uk/a"\n    f"""/b/\n{y}""")\n', [2]),
        ('x = (f"""{y}\n    https://cgt-calc.uk/a/"""\n    "b/")\n', [3]),
        # Whole addresses followed by more text, a line break or a new statement.
        ('x = ("https://cgt-calc.uk/a/#b" " for more.")\n', []),
        ('x = ("Docs: https://cgt-calc.uk" ".")\n', []),
        ('x = ("See https://cgt-calc.uk/a/\\n" "#b")\n', []),
        ('x = "https://cgt-calc.uk/a/"\n"""b"""\n', []),
        # The address's end comes from an f-string field.
        ('x = (f"https://cgt-calc.uk/{y}" "#b")\n', []),
    ],
)
def test_split_addresses_finds_continued_literals(
    source: str, expected: list[int]
) -> None:
    """The search flags a split address, and only that, in made-up sources."""
    assert _split_addresses(source) == expected


def test_printed_docs_addresses_are_one_literal_each() -> None:
    """No docs address in the package is split across string literals."""
    paths = sorted((REPO_ROOT / "cgt_calc").rglob("*.py"))
    assert paths
    split = [
        f"{path.relative_to(REPO_ROOT).as_posix()}:{line}"
        for path in paths
        for line in _split_addresses(path.read_text(encoding="utf-8"))
    ]
    assert split == [], (
        "These literals continue a cgt-calc.uk address from the literal "
        "before them. Keep each address in one literal, so that the link "
        f"check reads it whole: {', '.join(split)}"
    )
