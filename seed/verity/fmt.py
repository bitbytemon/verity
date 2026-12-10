"""A conservative, whitespace-only formatter for Verity sources.

Verity has no canonical re-printer: diagnostics point into the exact source
text and the checker keeps that text on its :class:`~verity.checker.CheckResult`,
so formatting must never change what a program *means*.  This module
therefore only rewrites whitespace that cannot be significant:

* ``\\r\\n`` and ``\\r`` line endings become ``\\n``;
* tabs in leading indentation become four spaces;
* trailing whitespace disappears;
* runs of blank lines collapse to at most two at module level and one inside
  a block, and the file ends with exactly one newline;
* ``# fmt: off`` / ``# fmt: on`` regions stay byte-for-byte intact, and
  nothing inside a multi-line string literal is ever touched.

Every rule is idempotent, so ``format_source(format_source(text))`` equals
``format_source(text)``, including for sources that do not parse yet -- that
property is what lets the LSP server format while the user is still typing.

The ``verity fmt`` command and ``textDocument/formatting`` share this one entry
point, so the editor and the terminal can never disagree about a file.
"""

from __future__ import annotations

import io
import re
import tokenize

__all__ = [
    "INDENT",
    "MAX_BLANK_LINES",
    "MAX_BLANK_LINES_IN_BLOCK",
    "format_source",
    "is_formatted",
    "protected_lines",
]

#: One indentation level, as Verity source is written everywhere in this repo.
INDENT = "    "

#: Widest gap kept between two top-level statements.
MAX_BLANK_LINES = 2

#: Widest gap kept between two statements inside a block.
MAX_BLANK_LINES_IN_BLOCK = 1

#: Matches the marker comments that switch formatting off and on again.
_FMT_MARKER = re.compile(r"^#\s*fmt:\s*(off|on)\b", re.IGNORECASE)


def _token_lines(source: str) -> tuple[set[int], set[int]]:
    """Return ``(string lines, verbatim lines)`` as zero-based indices.

    ``string lines`` covers every line of a multi-line string literal
    (including its first and last line, whose trailing whitespace is part of
    the literal).  ``verbatim lines`` covers ``# fmt: off`` regions.

    Tokenizing is best effort: an incomplete buffer (a half-typed string, an
    unterminated bracket) yields the lines discovered so far instead of an
    exception, because the editor formats in exactly that state.
    """
    strings: set[int] = set()
    verbatim: set[int] = set()
    disabled = False
    disabled_at = 0
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.STRING and token.start[0] != token.end[0]:
                strings.update(range(token.start[0] - 1, token.end[0]))
            elif token.type == tokenize.COMMENT:
                marker = _FMT_MARKER.match(token.string.strip())
                if marker is None:
                    continue
                if marker.group(1).lower() == "off":
                    if not disabled:
                        disabled = True
                        disabled_at = token.start[0] - 1
                elif disabled:
                    verbatim.update(range(disabled_at, token.start[0]))
                    disabled = False
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    if disabled:
        total = len(source.split("\n"))
        verbatim.update(range(disabled_at, total))
    return strings, verbatim


def protected_lines(source: str) -> set[int]:
    """Zero-based indices of the lines the formatter leaves untouched."""
    strings, verbatim = _token_lines(source)
    return strings | verbatim


def _expand_indent(line: str, tab_width: int) -> str:
    """Return ``line`` with tabs in its leading whitespace expanded."""
    stripped = line.lstrip(" \t")
    if not stripped:
        return ""
    leading = line[: len(line) - len(stripped)]
    if "\t" in leading:
        leading = leading.replace("\t", " " * tab_width)
    return leading + stripped


def _indent_width(line: str) -> int:
    """Visual width of the leading whitespace of ``line``."""
    width = 0
    for char in line:
        if char == " ":
            width += 1
        elif char == "\t":
            width += 4
        else:
            break
    return width


def _normalise_lines(
    text: str, *, indent: str, tab_width: int
) -> tuple[list[str], set[int]]:
    """Split ``text`` into lines with indentation and trailing space fixed."""
    raw = text.split("\n")
    if raw and raw[-1] == "":
        raw.pop()
    protected = protected_lines(text)
    lines: list[str] = []
    for index, line in enumerate(raw):
        if index in protected:
            lines.append(line)
            continue
        expanded = _expand_indent(line, tab_width)
        if indent != " " * tab_width:
            width = len(expanded) - len(expanded.lstrip(" "))
            level, remainder = divmod(width, tab_width)
            expanded = indent * level + " " * remainder + expanded.lstrip(" ")
        lines.append(expanded.rstrip(" \t"))
    return lines, protected


def _collapse_blanks(lines: list[str], protected: set[int]) -> list[str]:
    """Drop leading/trailing blank lines and cap the gaps between statements."""
    collapsed: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        if line.strip():
            collapsed.append(line)
            index += 1
            continue
        start = index
        while index < total and not lines[index].strip():
            index += 1
        if not collapsed or index >= total:
            continue
        if any(position in protected for position in range(start, index)):
            collapsed.extend(lines[start:index])
            continue
        limit = (
            MAX_BLANK_LINES
            if _indent_width(lines[index]) == 0
            else MAX_BLANK_LINES_IN_BLOCK
        )
        collapsed.extend([""] * min(index - start, limit))
    return collapsed


def format_source(
    source: str, *, indent: str = INDENT, tab_width: int = 4
) -> str:
    """Return ``source`` with its unsafe-to-keep whitespace normalised.

    Args:
        source: Verity source text (any line endings, any mix of tabs).
        indent: One indentation level; the default is four spaces.
        tab_width: Width a tab counts as when it is expanded.
    """
    if not indent:
        raise ValueError("indent must be at least one character")
    text = source.replace("\r\n", "\n").replace("\r", "\n")
    lines, protected = _normalise_lines(
        text, indent=indent, tab_width=tab_width
    )
    collapsed = _collapse_blanks(lines, protected)
    if not collapsed:
        return ""
    return "\n".join(collapsed) + "\n"


def is_formatted(source: str, *, indent: str = INDENT) -> bool:
    """``True`` when :func:`format_source` would leave ``source`` unchanged."""
    return format_source(source, indent=indent) == source
