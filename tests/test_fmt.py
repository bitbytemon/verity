"""Tests for :mod:`verity.fmt` and the ``verity fmt`` command.

The formatter only touches whitespace that cannot be significant, so the tests
pin three properties: the rewrites it promises (tabs, trailing space, blank
runs, the final newline), the text it must never touch (multi-line strings and
``# fmt: off`` regions), and idempotency -- ``format_source`` has to be a fixed
point after one pass, because the editor formats on every save.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from verity.checker import check_source
from verity.fmt import format_source, is_formatted, protected_lines
from verity.runner import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, main

MESSY = (
    "def add(a: int, b: int) -> int:   \n"
    "\treturn a + b\n"
    "\n"
    "\n"
    "\n"
    "\n"
    "\n"
    "print(add(1, 2))   \n"
)

CLEAN = (
    "def add(a: int, b: int) -> int:\n"
    "    return a + b\n"
    "\n"
    "\n"
    "print(add(1, 2))\n"
)


def write(tmp_path: Path, name: str, text: str) -> Path:
    """Write ``text`` to ``tmp_path / name`` and return the path."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


# ---------------------------------------------------------------------------
# Rewrites
# ---------------------------------------------------------------------------


def test_tabs_trailing_space_and_blank_runs_are_normalised() -> None:
    assert format_source(MESSY) == CLEAN


def test_blank_runs_collapse_to_one_inside_a_block() -> None:
    source = "def f(a: int) -> int:\n    value: int = a\n\n\n\n    return value\n"

    assert format_source(source) == (
        "def f(a: int) -> int:\n    value: int = a\n\n    return value\n"
    )


def test_crlf_and_cr_line_endings_become_lf() -> None:
    assert format_source("x: int = 1\r\nprint(x)\r") == "x: int = 1\nprint(x)\n"


def test_leading_and_trailing_blank_lines_disappear() -> None:
    assert format_source("\n\n\nx: int = 1\n\n\n\n") == "x: int = 1\n"


def test_empty_source_stays_empty() -> None:
    assert format_source("") == ""
    assert format_source("   \n\n\t\n") == ""


def test_one_trailing_newline_is_added_when_missing() -> None:
    assert format_source("x: int = 1") == "x: int = 1\n"


def test_indent_can_be_a_tab() -> None:
    source = "def f(a: int) -> int:\n    return a\n"

    assert format_source(source, indent="\t") == (
        "def f(a: int) -> int:\n\treturn a\n"
    )


def test_indent_must_not_be_empty() -> None:
    with pytest.raises(ValueError, match="indent"):
        format_source("x: int = 1\n", indent="")


# ---------------------------------------------------------------------------
# Text the formatter must leave alone
# ---------------------------------------------------------------------------


def test_multiline_strings_keep_their_whitespace() -> None:
    source = (
        'text: str = """first   \n'
        "  second\t   \n"
        'third"""\n'
        "\n"
        "\n"
        "\n"
        "print(text)\n"
    )

    formatted = format_source(source)

    assert 'text: str = """first   ' in formatted
    assert "  second\t   \n" in formatted
    assert formatted.endswith('third"""\n\n\nprint(text)\n')


def test_fmt_off_region_is_byte_for_byte_identical() -> None:
    source = (
        "# fmt: off\n"
        "matrix: list[int] = [1,   \n"
        "                      2]\n"
        "# fmt: on\n"
        "value: int = 1   \n"
    )

    formatted = format_source(source)

    assert "matrix: list[int] = [1,   \n" in formatted
    assert "                      2]\n" in formatted
    assert formatted.endswith("# fmt: on\nvalue: int = 1\n")


def test_protected_lines_cover_strings_and_fmt_regions() -> None:
    source = 'text: str = """a\nb"""\n# fmt: off\nx: int = 1\n# fmt: on\n'

    assert protected_lines(source) == {0, 1, 2, 3, 4}


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "",
        "x: int = 1\n",
        MESSY,
        "def f(a: int) -> int:\n    return a\n",
        'text: str = """a  \n\n  b"""\n',
        "# fmt: off\nx: int = 1   \n# fmt: on\n",
        "if True:\n\tpass\n",
    ],
)
def test_formatting_is_idempotent(source: str) -> None:
    once = format_source(source)

    assert format_source(once) == once
    assert is_formatted(once)
    twice = format_source(once, indent="\t")
    assert format_source(twice, indent="\t") == twice


def test_formatting_keeps_a_module_checking_clean() -> None:
    source = (
        "def add(a: int, b: int) -> int:\n"
        "\treturn a + b\n"
        "\n"
        "\n"
        "\n"
        "value: int = add(1, 2)\n"
        "print(value)\n"
    )

    result = check_source(format_source(source), path="module.vty")

    assert result.ok, [str(item) for item in result.diagnostics]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def test_fmt_rewrites_the_file(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", MESSY)

    assert main(["fmt", str(path)]) == EXIT_OK

    assert path.read_text(encoding="utf-8") == CLEAN
    assert f"formatted {path}" in capsys.readouterr().out


def test_fmt_check_reports_without_writing(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", MESSY)

    assert main(["fmt", "--check", str(path)]) == EXIT_FAILURE

    captured = capsys.readouterr().out
    assert str(path) in captured
    assert "1 of 1 file(s) would be reformatted" in captured
    assert path.read_text(encoding="utf-8") == MESSY


def test_fmt_check_accepts_a_clean_file(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", CLEAN)

    assert main(["fmt", "--check", str(path)]) == EXIT_OK

    assert "0 of 1 file(s) would be reformatted" in capsys.readouterr().out


def test_fmt_diff_prints_a_patch_and_writes_nothing(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", MESSY)

    assert main(["fmt", "--diff", str(path)]) == EXIT_FAILURE

    captured = capsys.readouterr().out
    assert f"--- {path}" in captured
    assert f"+++ {path} (formatted)" in captured
    assert "-\treturn a + b" in captured
    assert "+    return a + b" in captured
    assert path.read_text(encoding="utf-8") == MESSY


def test_fmt_scans_directories(tmp_path: Path, capsys) -> None:
    first = write(tmp_path, "a.vty", MESSY)
    second = write(tmp_path, "pkg/b.vty", MESSY)

    assert main(["fmt", "--quiet", str(tmp_path)]) == EXIT_OK

    assert first.read_text(encoding="utf-8") == CLEAN
    assert second.read_text(encoding="utf-8") == CLEAN
    assert capsys.readouterr().out.strip() == "formatted 2 of 2 file(s)"


def test_fmt_reports_a_missing_target(tmp_path: Path, capsys) -> None:
    assert main(["fmt", str(tmp_path / "absent.vty")]) == EXIT_USAGE

    assert "no such file or directory" in capsys.readouterr().err


def test_fmt_reports_an_empty_directory(tmp_path: Path, capsys) -> None:
    assert main(["fmt", str(tmp_path)]) == EXIT_USAGE

    assert "nothing to format" in capsys.readouterr().err
