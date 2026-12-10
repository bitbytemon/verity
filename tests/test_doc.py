"""Tests for :mod:`verity.doc` and the ``verity doc`` command.

Documentation is extracted from the parsed module, so the tests pin the
rebuilt signatures (defaults, decorators, methods, fields), the cleaned
docstrings, and the Markdown that ``verity doc`` prints.  The extractor must also
work for modules that do not type-check yet, which is why one test documents a
module the checker would reject.
"""

from __future__ import annotations

import codecs
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from verity.doc import (
    document_file,
    document_source,
    render_markdown,
)
from verity.errors import VerityRuntimeError, VerityTypeError
from verity.runner import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, main

DOCUMENTED = '''"""Geometry helpers.

Two tiny helpers, documented for ``verity doc``.
"""


@tactic
def add(a: int, b: int = 2) -> int:
    """Add two numbers.

    The default keeps the call sites short.
    """
    return a + b


class Point:
    """A point in the plane."""

    x: int

    def norm(self) -> int:
        """Return the Manhattan norm."""
        return self.x
'''


def write(tmp_path: Path, name: str, text: str) -> Path:
    """Write ``text`` to ``tmp_path / name`` and return the path."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def test_module_docstring_is_cleaned() -> None:
    module = document_source(DOCUMENTED, path="module.vty")

    assert module.path == "module.vty"
    assert module.docstring == (
        "Geometry helpers.\n\nTwo tiny helpers, documented for ``verity doc``."
    )


def test_function_signature_is_rebuilt_from_the_tree() -> None:
    module = document_source(DOCUMENTED)

    assert [function.name for function in module.functions] == ["add"]
    function = module.functions[0]
    assert function.signature == "def add(a: int, b: int = 2) -> int:"
    assert function.docstring == (
        "Add two numbers.\n\nThe default keeps the call sites short."
    )
    assert function.decorators == ("tactic",)
    assert function.lineno == 8
    assert function.is_method is False


def test_class_exposes_fields_and_methods() -> None:
    module = document_source(DOCUMENTED)

    assert [cls.name for cls in module.classes] == ["Point"]
    point = module.classes[0]
    assert point.signature == "class Point:"
    assert point.fields == ("x: int",)
    assert point.docstring == "A point in the plane."
    assert [method.name for method in point.methods] == ["norm"]
    method = point.methods[0]
    assert method.is_method is True
    assert method.signature == "def norm(self) -> int:"
    assert method.docstring == "Return the Manhattan norm."


def test_nested_functions_are_not_documented() -> None:
    module = document_source(
        "def outer() -> int:\n"
        "    def inner() -> int:\n"
        "        return 1\n"
        "    return inner()\n"
    )

    assert [function.name for function in module.functions] == ["outer"]


def test_undocumented_module_is_empty() -> None:
    module = document_source("value: int = 1\n")

    assert module.empty
    assert module.docstring == ""
    assert module.functions == ()
    assert module.classes == ()


def test_a_docstring_alone_is_not_empty() -> None:
    assert not document_source('"""Only prose."""\n').empty


def test_documenting_does_not_require_a_clean_type_check() -> None:
    module = document_source(
        'def identity(value):\n    """Return the argument."""\n    return value\n'
    )

    assert module.functions[0].signature == "def identity(value):"
    assert module.functions[0].docstring == "Return the argument."


def test_syntax_errors_are_reported() -> None:
    with pytest.raises(VerityTypeError) as caught:
        document_source("def broken(\n", path="broken.vty")

    assert caught.value.code == "VRT001"


def test_document_file_accepts_a_byte_order_mark(tmp_path: Path) -> None:
    path = tmp_path / "module.vty"
    path.write_bytes(codecs.BOM_UTF8 + DOCUMENTED.encode("utf-8"))

    module = document_file(path)

    assert module.path == str(path)
    assert [function.name for function in module.functions] == ["add"]


def test_document_file_reports_unreadable_paths(tmp_path: Path) -> None:
    with pytest.raises(VerityRuntimeError, match="cannot read"):
        document_file(tmp_path / "absent.vty")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_markdown_contains_sections_signatures_and_docstrings() -> None:
    markdown = render_markdown(document_source(DOCUMENTED, path="module.vty"))

    assert markdown.startswith("# module.vty\n")
    assert "Geometry helpers." in markdown
    assert "## Functions" in markdown
    assert "### add" in markdown
    assert "@tactic" in markdown
    assert "def add(a: int, b: int = 2) -> int:" in markdown
    assert "The default keeps the call sites short." in markdown
    assert "## Classes" in markdown
    assert "class Point:" in markdown
    assert "    x: int" in markdown
    assert "#### norm" in markdown
    assert markdown.endswith("\n")


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def test_doc_prints_markdown(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", DOCUMENTED)

    assert main(["doc", str(path)]) == EXIT_OK

    captured = capsys.readouterr().out
    assert captured.startswith(f"# {path}\n")
    assert "def add(a: int, b: int = 2) -> int:" in captured


def test_doc_writes_the_output_file(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", DOCUMENTED)
    destination = tmp_path / "module.md"

    assert main(["doc", str(path), "-o", str(destination)]) == EXIT_OK

    assert destination.read_text(encoding="utf-8").startswith(f"# {path}\n")
    assert f"wrote {destination}" in capsys.readouterr().out


def test_doc_json_is_machine_readable(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "module.vty", DOCUMENTED)

    assert main(["doc", "--json", str(path)]) == EXIT_OK

    payload = json.loads(capsys.readouterr().out)
    module = payload["modules"][0]
    assert module["path"] == str(path)
    assert module["functions"][0]["name"] == "add"
    assert module["classes"][0]["fields"] == ["x: int"]
    assert module["classes"][0]["methods"][0]["is_method"] is True


def test_doc_joins_several_modules(tmp_path: Path, capsys) -> None:
    first = write(tmp_path, "a.vty", '"""First."""\n')
    second = write(tmp_path, "b.vty", '"""Second."""\n')

    assert main(["doc", str(first), str(second)]) == EXIT_OK

    captured = capsys.readouterr().out
    assert f"# {first}" in captured
    assert f"# {second}" in captured
    assert "---" in captured


def test_doc_rejects_output_for_several_targets(tmp_path: Path, capsys) -> None:
    first = write(tmp_path, "a.vty", DOCUMENTED)
    second = write(tmp_path, "b.vty", DOCUMENTED)

    assert main(
        ["doc", str(first), str(second), "-o", str(tmp_path / "all.md")]
    ) == EXIT_USAGE

    assert "-o needs exactly one target" in capsys.readouterr().err


def test_doc_reports_syntax_errors(tmp_path: Path, capsys) -> None:
    path = write(tmp_path, "broken.vty", "def broken(\n")

    assert main(["doc", str(path)]) == EXIT_FAILURE

    assert "syntax error" in capsys.readouterr().err


def test_doc_reports_a_missing_target(tmp_path: Path, capsys) -> None:
    assert main(["doc", str(tmp_path / "absent.vty")]) == EXIT_USAGE

    assert "no such file or directory" in capsys.readouterr().err


def test_doc_survives_a_legacy_console_encoding(tmp_path: Path) -> None:
    path = write(
        tmp_path, "module.vty", '"""An em dash \u2014 and a minus \u2212."""\n'
    )
    environment = dict(os.environ, PYTHONIOENCODING="cp1252")
    completed = subprocess.run(
        [sys.executable, "-m", "verity", "doc", str(path)],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=environment,
        capture_output=True,
        check=False,
    )
    stdout = completed.stdout.decode("cp1252", errors="replace")
    stderr = completed.stderr.decode("cp1252", errors="replace")

    assert completed.returncode == EXIT_OK, stderr
    assert "An em dash" in stdout
