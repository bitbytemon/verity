"""Tests for the self-hosted frontend in :mod:`verity.bootstrap`.

The bootstrap is a second implementation of the Verity frontend, written in Verity
itself: ``ast.vty`` lexes and parses, ``checker.vty`` type-checks,
``compiler.vty`` lowers the AST to bytecode and ``frontend.vty`` runs the whole
pipeline.  Every stage is compiled by the Phase 2 compiler and executed by
:class:`verity.vm.VerityVM`, so each test loads the stage it exercises and drives the
callables that come out of the machine.

This module covers every stage: ``ast.vty`` (token kinds, the
indentation-aware lexer and the recursive-descent parser), ``checker.vty``
(scopes, annotations and diagnostic codes), ``compiler.vty`` (bytecode lowering)
and ``frontend.vty`` (the ``Result`` pipeline).  Node vocabulary and positions
are pinned against CPython's :mod:`ast`, malformed sources have to come back as
diagnostics instead of exceptions, the parser has to be able to read its own
source, and the self-hosted compiler has to produce byte-for-byte the same
``CodeObject`` tree as :mod:`verity.compiler` — including when it compiles the four
``.vty`` files of the bootstrap itself.
"""

from __future__ import annotations

import ast as py_ast
from collections import Counter
from typing import Any

import pytest

from verity.adt import runtime_namespace
from verity.bootstrap import (
    SOURCES,
    BootstrapError,
    diff_code,
    load,
    module_source,
    source_path,
)
from verity.compiler import compile_source as compile_verity_source
from verity.dag import (
    clear_invariants,
    clear_scopes,
    register_invariant,
    registered_invariants,
)
from verity.errors import VerityRuntimeError
from verity.opcodes import CodeObject
from verity.primitives import NATIVE_PRIMITIVES
from verity.vm import VerityInstance, VerityVM, run_code


@pytest.fixture(scope="module")
def ast_machine() -> VerityVM:
    """The machine that executed ``ast.vty``."""
    path = str(source_path("ast"))
    code = compile_verity_source(module_source("ast"), path=path)
    return run_code(code, namespace=runtime_namespace(), path=path)


@pytest.fixture(scope="module")
def ast_stage(ast_machine: VerityVM) -> dict[str, Any]:
    """Namespace of ``ast.vty``: token kinds, ``Lexer``, ``Parser``, ``parse``."""
    return ast_machine.globals


def make(machine: VerityVM, py_class: Any, *args: Any) -> Any:
    """Instantiate a Verity class from the host side."""
    return machine.call(py_class, args)


def call(obj: Any, name: str, *args: Any) -> Any:
    """Call a method defined in Verity source on ``obj`` from the host side."""
    return obj.cls.lookup(name)(obj, *args)


#: Bootstrap kinds that are spelled differently in CPython's ``ast``.
CPYTHON_NAMES = {"Keyword": "keyword", "Param": "arg", "Alias": "alias"}

#: Bootstrap nodes without a CPython counterpart (CPython keeps no position).
NO_CPYTHON_POSITION = frozenset({"Module", "WithItem"})


def _walk(node: Any, found: list[tuple[str, int, int]]) -> None:
    """Collect ``(kind, line, column)`` for ``node`` and its children."""
    kind = node.attrs.get("kind")
    if isinstance(kind, str) and kind not in NO_CPYTHON_POSITION:
        found.append(
            (
                CPYTHON_NAMES.get(kind, kind),
                node.attrs.get("line"),
                node.attrs.get("column"),
            )
        )
    for value in node.attrs.values():
        if isinstance(value, VerityInstance):
            _walk(value, found)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, VerityInstance):
                    _walk(item, found)


def bootstrap_nodes(module: Any) -> list[tuple[str, int, int]]:
    """Every position the bootstrap parser recorded, depth first."""
    found: list[tuple[str, int, int]] = []
    _walk(module, found)
    return found


def cpython_nodes(source: str) -> list[tuple[str, int, int]]:
    """Every positioned node CPython's parser produces for ``source``."""
    found: list[tuple[str, int, int]] = []
    for node in py_ast.walk(py_ast.parse(source)):
        if not hasattr(node, "lineno"):
            continue
        found.append((type(node).__name__, node.lineno, node.col_offset))
    return found


def differences(
    bootstrap: list[tuple[str, int, int]],
    cpython: list[tuple[str, int, int]],
) -> list[str]:
    """Report positions the two parsers disagree on.

    CPython starts the node of a parenthesised operator expression at the
    opening ``(``, so those nodes sit one column to the left of the operand the
    bootstrap parser points at.  That single-column shift is accepted; anything
    else is reported.
    """
    left = Counter(bootstrap)
    right = Counter(cpython)
    report: list[str] = []
    for pair in sorted(left, key=str):
        while left[pair] > 0:
            if right[pair] > 0:
                left[pair] -= 1
                right[pair] -= 1
                continue
            shifted = (pair[0], pair[1], pair[2] - 1)
            if right[shifted] > 0:
                left[pair] -= 1
                right[shifted] -= 1
                continue
            report.append(f"bootstrap only: {pair}")
            left[pair] -= 1
    for pair in sorted(right, key=str):
        for _ in range(right[pair]):
            report.append(f"cpython only: {pair}")
    return report


# ---------------------------------------------------------------------------
# The documented syntax surface
# ---------------------------------------------------------------------------

#: Sources the parser must accept, covering the constructs of the language.
ACCEPTED = [
    "pass\n",
    "x = 1; y = 2\n",
    "x = a = b = 1\n",
    "x: list[int] = []\n",
    "x += 1\ny //= 2\nz **= 3\nw @= m\n",
    "a[0] = 1\nb.c = 2\n",
    "if x: y = 1\n",
    "if x:\n    pass\nelif y:\n    pass\nelse:\n    pass\n",
    "while x:\n    continue\nelse:\n    pass\n",
    "for i, (j, k) in items:\n    pass\nelse:\n    pass\n",
    "with open('p') as h:\n    h.read()\n",
    "def f(a, /, b, *, c, **kw) -> int:\n    return a\n",
    "class C(A, B):\n    def m(self):\n        return self.x\n",
    "def outer():\n    def inner():\n        return 1\n    return inner\n",
    "f = lambda a, b=1, *c, **d: (a, b)\n",
    "x = a if b else c\n",
    "x = not a is not b\n",
    "x = -a ** 2\n",
    "x = ~a & b | c ^ d\n",
    "x = a << 2 >> 1\n",
    "x = f(1, k=2, *a, **kw)\n",
    "x = a[1:2, ::3]\n",
    "x = [1, 2,]\n",
    "x = ()\n",
    "x = (1,)\n",
    "x = {}\n",
    "x = {'a': 1, **kw}\n",
    "x = {1, 2}\n",
    "x = ...\n",
    "x = 'a' 'b' \"c\"\n",
    "x = 0x1F + 0b101 + 0o17 + 1_000 + 1.5e3 + 2j + .5\n",
    "assert x, 'boom'\n",
    "raise ValueError('x') from cause\n",
    "global a, b\nnonlocal c\n",
    "import a.b.c as abc\nfrom .mod import g\nfrom a import *\n",
    "@a.b(1)\n@c\nclass K:\n    pass\n",
    "x = (1 +\n     2)\n",
    "x = 1 + \\\n    2\n",
    "s = 'tab\\tnewline\\nquote\\'end'\n",
    "x = 1  # trailing comment\n\n\n",
]

#: Sources the parser must reject with at least one diagnostic.
REJECTED = [
    "x = \n",
    "def f(:\n    pass\n",
    "if x\n    pass\n",
    "x = (1\n",
    "x = 'unterminated\n",
    "else:\n    pass\n",
    "x = [i for i in y]\n",
]


@pytest.mark.parametrize("source", ACCEPTED)
def test_parser_accepts_the_documented_syntax(
    ast_stage: dict[str, Any], source: str
) -> None:
    outcome = ast_stage["parse"](source, "<string>")

    assert outcome.attrs["errors"] == []
    assert call(outcome, "ok") is True
    assert outcome.attrs["module"].attrs["kind"] == "Module"


@pytest.mark.parametrize("source", ACCEPTED)
def test_parser_records_cpython_positions(
    ast_stage: dict[str, Any], source: str
) -> None:
    outcome = ast_stage["parse"](source, "<string>")
    bootstrap = bootstrap_nodes(outcome.attrs["module"])
    cpython = cpython_nodes(source)

    assert {kind for kind, _line, _column in bootstrap} == {
        kind for kind, _line, _column in cpython
    }
    assert differences(bootstrap, cpython) == []


# ---------------------------------------------------------------------------
# Diagnostics instead of exceptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", REJECTED)
def test_parser_reports_diagnostics_instead_of_raising(
    ast_stage: dict[str, Any], source: str
) -> None:
    outcome = ast_stage["parse"](source, "<string>")

    assert call(outcome, "ok") is False
    messages = list(outcome.attrs["errors"])
    assert messages
    assert all(message.startswith("<string>:") for message in messages)
    assert outcome.attrs["module"].attrs["kind"] == "Module"


def test_outcome_describe_joins_every_diagnostic(ast_stage: dict[str, Any]) -> None:
    outcome = ast_stage["parse"]("x = \n", "<string>")

    described = call(outcome, "describe")

    assert described == "; ".join(outcome.attrs["errors"])
    assert "expected an expression" in described


def test_outcome_unwrap_raises_a_bootstrap_error(ast_stage: dict[str, Any]) -> None:
    outcome = ast_stage["parse"]("x = \n", "<string>")

    with pytest.raises(VerityRuntimeError):
        call(outcome, "unwrap")


def test_outcome_unwrap_returns_the_module(ast_stage: dict[str, Any]) -> None:
    outcome = ast_stage["parse"]("x = 1\n", "<string>")

    module = call(outcome, "unwrap")

    assert module.attrs["kind"] == "Module"
    assert len(module.attrs["body"]) == 1


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------


def kinds_of(lexer: Any) -> list[str]:
    """Token kinds produced by ``lexer``."""
    return [token.attrs["kind"] for token in call(lexer, "tokenize")]


def test_lexer_emits_indent_and_dedent(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "if x:\n    pass\n", "<string>")

    assert kinds_of(lexer) == [
        ast_stage["NAME"],
        ast_stage["NAME"],
        ast_stage["OP"],
        ast_stage["NEWLINE"],
        ast_stage["INDENT"],
        ast_stage["NAME"],
        ast_stage["NEWLINE"],
        ast_stage["DEDENT"],
        ast_stage["END"],
    ]


def test_lexer_hides_the_newline_of_a_continued_line(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "x = 1 + \\\n    2\n", "<string>")

    assert kinds_of(lexer).count(ast_stage["NEWLINE"]) == 1


def test_lexer_suppresses_newlines_inside_brackets(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "x = [1,\n     2]\n", "<string>")

    assert kinds_of(lexer).count(ast_stage["NEWLINE"]) == 1


def test_lexer_tokens_carry_line_and_column(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "value = 41\n", "<string>")

    positions = [
        (token.attrs["text"], token.attrs["line"], token.attrs["column"])
        for token in call(lexer, "tokenize")
        if token.attrs["kind"] == ast_stage["NAME"]
    ]

    assert positions == [("value", 1, 0)]


@pytest.mark.parametrize(
    ("literal", "value"),
    [
        ("0x1F", 31),
        ("0b101", 5),
        ("0o17", 15),
        ("1_000", 1000),
        ("1.5e3", 1500.0),
        (".5", 0.5),
        ("2j", 2j),
    ],
)
def test_lexer_decodes_numeric_literals(
    ast_machine: VerityVM, ast_stage: dict[str, Any], literal: str, value: Any
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "x = " + literal + "\n", "<string>")

    numbers = [
        token.attrs["value"]
        for token in call(lexer, "tokenize")
        if token.attrs["kind"] == ast_stage["NUMBER"]
    ]

    assert numbers == [value]


def test_lexer_measures_indentation_in_tab_stops(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(
        ast_machine,
        ast_stage["Lexer"],
        "if x:\n\tpass\n        pass\n",
        "<string>",
    )

    kinds = kinds_of(lexer)

    assert kinds.count(ast_stage["INDENT"]) == 1
    assert kinds.count(ast_stage["DEDENT"]) == 1


def test_lexer_columns_are_raw_offsets(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "if x:\n\tpass\n", "<string>")

    columns = [
        token.attrs["column"]
        for token in call(lexer, "tokenize")
        if token.attrs["text"] == "pass"
    ]

    # CPython reports the byte offset, not the tab-expanded column.
    assert columns == [1]


def test_lexer_tracks_columns_across_indented_lines(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    source = "def f(x: int) -> int:\n    a: int = 1\n    b: int = 2\n    return a + b\n"
    lexer = make(ast_machine, ast_stage["Lexer"], source, "<string>")

    tokens = call(lexer, "tokenize")
    kinds = [token.attrs["kind"] for token in tokens]
    names = [
        (token.attrs["text"], token.attrs["line"], token.attrs["column"])
        for token in tokens
        if token.attrs["kind"] == ast_stage["NAME"]
    ]

    assert kinds.count(ast_stage["INDENT"]) == 1
    assert kinds.count(ast_stage["DEDENT"]) == 1
    assert ("b", 3, 4) in names
    assert ("return", 4, 4) in names


def test_lexer_dedents_out_of_a_nested_block(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    source = (
        "def f(x: int) -> int:\n"
        "    if x:\n"
        "        return 1\n"
        "    if x:\n"
        "        return 2\n"
        "    return 0\n"
    )
    lexer = make(ast_machine, ast_stage["Lexer"], source, "<string>")

    kinds = kinds_of(lexer)

    assert kinds.count(ast_stage["INDENT"]) == 3
    assert kinds.count(ast_stage["DEDENT"]) == 3
    assert len(lexer.attrs["errors"]) == 0


def test_lexer_errors_name_the_path(
    ast_machine: VerityVM, ast_stage: dict[str, Any]
) -> None:
    lexer = make(ast_machine, ast_stage["Lexer"], "x = 'oops\n", "sample.vty")
    call(lexer, "tokenize")

    messages = list(lexer.attrs["errors"])

    assert messages
    assert all(message.startswith("sample.vty:") for message in messages)


# ---------------------------------------------------------------------------
# Node shapes
# ---------------------------------------------------------------------------


def statement(ast_stage: dict[str, Any], source: str) -> Any:
    """Parse ``source`` and return its only statement."""
    outcome = ast_stage["parse"](source, "<string>")
    assert call(outcome, "ok") is True, call(outcome, "describe")
    return outcome.attrs["module"].attrs["body"][0]


def expression(ast_stage: dict[str, Any], source: str) -> Any:
    """Parse ``x = source`` and return the assigned expression."""
    node = statement(ast_stage, "x = " + source + "\n")

    assert node.attrs["kind"] == "Assign"
    return node.attrs["value"]


def test_assign_keeps_every_target(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "a = b = c = 1\n")

    assert [target.attrs["id"] for target in node.attrs["targets"]] == ["a", "b", "c"]
    assert node.attrs["value"].attrs["value"] == 1


def test_annotated_assign_keeps_the_annotation(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "x: list[int] = []\n")

    assert node.attrs["kind"] == "AnnAssign"
    assert node.attrs["annotation"].attrs["value"].attrs["id"] == "list"
    assert node.attrs["value"].attrs["kind"] == "List"


def test_aug_assign_keeps_the_bare_operator(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "x //= 2\n")

    assert node.attrs["kind"] == "AugAssign"
    assert node.attrs["op"] == "//"
    assert node.attrs["target"].attrs["id"] == "x"
    assert node.attrs["value"].attrs["value"] == 2


def test_boolean_operators_are_flattened(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "a and b and c")

    assert node.attrs["kind"] == "BoolOp"
    assert node.attrs["op"] == "and"
    assert [value.attrs["id"] for value in node.attrs["values"]] == ["a", "b", "c"]


def test_comparisons_keep_parallel_lists(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "a < b <= c")

    assert node.attrs["kind"] == "Compare"
    assert list(node.attrs["ops"]) == ["<", "<="]
    assert [value.attrs["id"] for value in node.attrs["comparators"]] == ["b", "c"]


def test_unary_minus_applies_to_the_whole_power(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "-a ** 2")

    assert node.attrs["kind"] == "UnaryOp"
    assert node.attrs["op"] == "-"
    assert node.attrs["operand"].attrs["kind"] == "BinOp"
    assert node.attrs["operand"].attrs["op"] == "**"


def test_calls_split_arguments_from_keywords(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "f(1, k=2, *a, **kw)")

    assert node.attrs["kind"] == "Call"
    kinds = [argument.attrs["kind"] for argument in node.attrs["args"]]
    assert kinds == ["Constant", "Starred"]
    keywords = node.attrs["keywords"]
    assert [keyword.attrs["arg"] for keyword in keywords] == ["k", None]


def test_subscript_slices_are_tuple_elements(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "a[1:2, ::3]")

    assert node.attrs["kind"] == "Subscript"
    index = node.attrs["index"]
    assert index.attrs["kind"] == "Tuple"
    first, second = index.attrs["elts"]
    assert first.attrs["kind"] == "Slice"
    assert first.attrs["lower"].attrs["value"] == 1
    assert first.attrs["upper"].attrs["value"] == 2
    assert first.attrs["step"] is None
    assert second.attrs["lower"] is None
    assert second.attrs["step"].attrs["value"] == 3


def test_dict_expansion_has_no_key(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "{'a': 1, **kw}")

    assert node.attrs["kind"] == "Dict"
    keys = node.attrs["keys"]
    assert keys[0].attrs["value"] == "a"
    assert keys[1] is None
    assert node.attrs["values"][1].attrs["id"] == "kw"


def test_literal_displays_keep_their_elements(ast_stage: dict[str, Any]) -> None:
    empty_tuple = expression(ast_stage, "()")
    one_tuple = expression(ast_stage, "(1,)")

    assert empty_tuple.attrs["kind"] == "Tuple"
    assert empty_tuple.attrs["elts"] == []
    assert one_tuple.attrs["kind"] == "Tuple"
    assert len(one_tuple.attrs["elts"]) == 1


def test_adjacent_strings_are_concatenated(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "'a' 'b' \"c\"")

    assert node.attrs["kind"] == "Constant"
    assert node.attrs["value"] == "abc"


def test_string_escapes_are_decoded(ast_stage: dict[str, Any]) -> None:
    node = expression(ast_stage, "'tab\\tnewline\\n'")

    assert node.attrs["value"] == "tab\tnewline\n"


def test_function_def_records_parameter_bindings(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "def f(a, /, b, *, c, **kw) -> int:\n    return a\n")

    assert node.attrs["kind"] == "FunctionDef"
    assert node.attrs["name"] == "f"
    bindings = [param.attrs["binding"] for param in node.attrs["params"]]
    assert bindings == ["positional_only", "positional", "keyword_only", "var_keyword"]
    assert node.attrs["returns"].attrs["id"] == "int"


def test_function_defaults_live_on_their_parameters(
    ast_stage: dict[str, Any],
) -> None:
    node = statement(ast_stage, "def f(a, b=2):\n    return a\n")
    first, second = node.attrs["params"]

    assert first.attrs["default"] is None
    assert second.attrs["default"].attrs["value"] == 2


def test_lambda_parameters_carry_no_annotations(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "f = lambda a, b=1, *c, **d: (a, b)\n")
    value = node.attrs["value"]

    assert value.attrs["kind"] == "Lambda"
    assert [param.attrs["annotation"] for param in value.attrs["params"]] == [
        None,
        None,
        None,
        None,
    ]
    assert value.attrs["body"].attrs["kind"] == "Tuple"


def test_class_def_keeps_decorators_and_bases(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "@a.b(1)\nclass K(A, B):\n    pass\n")

    assert node.attrs["kind"] == "ClassDef"
    assert node.attrs["name"] == "K"
    decorator = node.attrs["decorators"][0]
    assert decorator.attrs["kind"] == "Call"
    assert decorator.attrs["func"].attrs["attr"] == "b"
    assert [base.attrs["id"] for base in node.attrs["bases"]] == ["A", "B"]


def test_relative_import_counts_the_dots(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "from .mod import g\n")

    assert node.attrs["kind"] == "ImportFrom"
    assert node.attrs["level"] == 1
    assert node.attrs["module"] == "mod"
    assert [alias.attrs["name"] for alias in node.attrs["names"]] == ["g"]


def test_star_import_is_an_alias_named_star(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "from a import *\n")

    alias = node.attrs["names"][0]
    assert alias.attrs["name"] == "*"
    assert alias.attrs["asname"] is None


def test_import_alias_keeps_both_names(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "import a.b.c as abc\n")

    alias = node.attrs["names"][0]
    assert alias.attrs["name"] == "a.b.c"
    assert alias.attrs["asname"] == "abc"


def test_with_statement_keeps_item_targets(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "with open('p') as h:\n    h.read()\n")

    assert node.attrs["kind"] == "With"
    item = node.attrs["items"][0]
    assert item.attrs["context"].attrs["kind"] == "Call"
    assert item.attrs["target"].attrs["id"] == "h"


def test_for_targets_destructure_tuples(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "for i, (j, k) in items:\n    pass\n")

    assert node.attrs["kind"] == "For"
    target = node.attrs["target"]
    assert target.attrs["kind"] == "Tuple"
    assert target.attrs["elts"][1].attrs["kind"] == "Tuple"


def test_raise_keeps_the_cause(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "raise ValueError('x') from cause\n")

    assert node.attrs["kind"] == "Raise"
    assert node.attrs["exc"].attrs["kind"] == "Call"
    assert node.attrs["cause"].attrs["id"] == "cause"


def test_assert_keeps_the_message(ast_stage: dict[str, Any]) -> None:
    node = statement(ast_stage, "assert x, 'boom'\n")

    assert node.attrs["kind"] == "Assert"
    assert node.attrs["test"].attrs["id"] == "x"
    assert node.attrs["msg"].attrs["value"] == "boom"


# ---------------------------------------------------------------------------
# The bootstrap package itself
# ---------------------------------------------------------------------------


def test_bootstrap_modules_are_listed_in_import_order() -> None:
    assert SOURCES == ("ast", "checker", "compiler", "frontend")


@pytest.mark.parametrize("name", SOURCES)
def test_bootstrap_sources_are_written_in_verity(name: str) -> None:
    assert source_path(name).suffix == ".vty"


def test_parser_reads_its_own_source(ast_stage: dict[str, Any]) -> None:
    source = module_source("ast")
    outcome = ast_stage["parse"](source, str(source_path("ast")))

    assert call(outcome, "ok") is True, call(outcome, "describe")
    assert (
        differences(bootstrap_nodes(outcome.attrs["module"]), cpython_nodes(source))
        == []
    )


# ---------------------------------------------------------------------------
# The self-hosted checker, compiler and frontend
# ---------------------------------------------------------------------------

#: Snippets the compiler has to lower.  They may use names nothing binds,
#: because ``compile_module`` never runs the checker.
SNIPPETS = [
    "x: int = 1\n",
    "y = 1 + 2 * 3 - 4 / 5 // 6 % 7 ** 2\n",
    "z = a & b | c ^ d << 1 >> 2\n",
    "n = -a + ~b\n",
    "x = a and b or not c\n",
    "x = a < b <= c\n",
    "x = a is not b\n",
    "x = a not in b\n",
    "x = y if z else w\n",
    "x = obj.attr\nobj.attr = 1\nobj.attr += 2\n",
    "x = xs[0]\nxs[0] = 1\nxs[0] += 2\n",
    "x = xs[1:2]\ny = xs[1:2:3]\nz = xs[:]\n",
    "xs = [1, *rest]\nt = (1, *rest)\ns = {1, 2}\nd = {'a': 1, **extra}\n",
    "f(1, 2, k=3)\ng(*a, **kw)\nh(*a)\ni(**kw)\n",
    "import os\nimport a.b.c as abc\nfrom a.b import c as d, e\n",
    "assert x, 'boom'\nraise ValueError('x') from cause\n",
    "a = b = c = 1\n(p, q) = (1, 2)\nr, *s = [1, 2, 3]\n",
    "def f(a: int, b: int = 2, *rest, k: int = 3, **kw) -> int:\n    return a\n",
    "def g(a, b, /, c) -> int:\n    return c\n",
    ("def outer(x: int) -> int:\n"
    "    def inner() -> int:\n"
    "        return x\n"
    "    return inner()\n"),
    ("def counter() -> int:\n"
    "    total: int = 0\n"
    "\n"
    "    def bump() -> int:\n"
    "        nonlocal total\n"
    "        total += 1\n"
    "        return total\n"
    "\n"
    "    return bump()\n"),
    ("class C:\n"
    "    x: int = 1\n"
    "\n"
    "    def m(self, y: int) -> int:\n"
    "        return self.x + y\n"),
    "class D(C):\n    def m(self, y: int) -> int:\n        return super().m(y)\n",
    "if a:\n    b = 1\nelif c:\n    b = 2\nelse:\n    b = 3\n",
    "for i in range(3):\n    if i > 1:\n        break\n    continue\nelse:\n    pass\n",
    "while n > 0:\n    n -= 1\nelse:\n    n = 0\n",
    "x = Some(1)\ny = Nothing\nz = Ok(2)\nw = Err('e')\n",
    ("with verification_scope(invariants=[bounded], name='loop') as scope:\n"
    "    scope.check(State(1))\n"
    "    scope.require(State(2))\n"),
    "@tactic\ndef decrement(state: State) -> Any:\n    return State(state.data - 1)\n",
    "def use() -> Any:\n    return decrement(State(2))\n",
    "def h() -> int:\n    'doc'\n    return 1\n",
    "x = 0x10 + 0o7 + 0b1 + 1_0 + 1.5e3 + 2j + .5\n",
    "x = (1,)\ny = ()\nz = {}\n",
    "x = a.b.c(1)(2)\n",
    "x = 'a' + \"b\" + 'c'\n",
    "",
]

#: Whole programs the pipeline has to accept: every name resolves.
PROGRAMS = [
    "x: int = 1\n",
    "x: int = 1\ny: int = x + 2\nprint(y)\n",
    "def add(a: int, b: int = 2) -> int:\n    return a + b\n\n\ntotal: int = add(1)\n",
    ("def fact(n: int) -> int:\n"
    "    if n <= 1:\n"
    "        return 1\n"
    "    return n * fact(n - 1)\n"),
    ("class Counter:\n"
    "    count: int = 0\n"
    "\n"
    "    def bump(self) -> int:\n"
    "        self.count += 1\n"
    "        return self.count\n"),
    ("class Base:\n"
    "    def value(self) -> int:\n"
    "        return 1\n"
    "\n"
    "\n"
    "class Child(Base):\n"
    "    def value(self) -> int:\n"
    "        return super().value() + 1\n"),
    ("values: list[int] = [1, 2, 3]\n"
    "total: int = 0\n"
    "for value in values:\n"
    "    total += value\n"),
    "i: int = 0\nwhile i < 3:\n    i += 1\n",
    ("def classify(n: int) -> str:\n"
    "    if n > 0:\n"
    "        return 'positive'\n"
    "    elif n < 0:\n"
    "        return 'negative'\n"
    "    else:\n"
    "        return 'zero'\n"),
    "name: str = 'verity'\nmessage: str = name + '!'\n",
    "flag: bool = True and not False\n",
    "pair: tuple = (1, 2)\nfirst: int = pair[0]\n",
    "mapping: dict[str, int] = {'a': 1}\nvalue: int = mapping['a']\n",
    "def identity(value: Any) -> Any:\n    return value\n",
    "nums: list[int] = [1, 2]\nnums[0] = 3\nnums[0] += 1\n",
    ("def closures(start: int) -> int:\n"
    "    total: int = start\n"
    "\n"
    "    def bump() -> int:\n"
    "        nonlocal total\n"
    "        total += 1\n"
    "        return total\n"
    "\n"
    "    return bump()\n"),
    "sizes: list[int] = [1, 2, 3]\nfirst_two: list[int] = sizes[0:2]\n",
    "label: str = 'a'\ncombined: str = label + 'b'\n",
]


@pytest.fixture(scope="module")
def bootstrap() -> Any:
    """A fully loaded self-hosted frontend.

    Executing the ``.vty`` modules registers their invariants in
    :mod:`verity.dag`'s process-wide registry, so the fixture restores it when the
    module is done: the next test module must see the registry it expects.
    """
    before = tuple(registered_invariants())
    loaded = load()
    yield loaded
    clear_scopes()
    clear_invariants()
    for item in before:
        register_invariant(
            item.fn, name=item.name, reason=item.reason, strict=item.strict
        )


def compile_stage(bootstrap: Any, source: str, path: str = "<string>") -> Any:
    """Compile ``source`` with the self-hosted parser and compiler only."""
    parsed = bootstrap.namespaces["ast"]["parse"](source, path)
    assert call(parsed, "ok") is True, call(parsed, "describe")
    return bootstrap.namespaces["compiler"]["compile_module"](
        parsed.attrs["module"], path
    )


@pytest.mark.parametrize("source", SNIPPETS)
def test_compiler_matches_the_phase_two_bytecode(
    bootstrap: Any, source: str
) -> None:
    expected = compile_verity_source(source, path="<string>")
    outcome = compile_stage(bootstrap, source)

    assert call(outcome, "ok") is True, call(outcome, "describe")
    assert diff_code(expected, outcome.attrs["code"]) == []


@pytest.mark.parametrize("source", PROGRAMS)
def test_frontend_matches_the_phase_two_compiler(
    bootstrap: Any, source: str
) -> None:
    expected = compile_verity_source(source, path="<string>")
    result = bootstrap.compile_result(source, path="<string>")

    assert not result.is_err, result.error
    assert diff_code(expected, result.value) == []


@pytest.mark.parametrize("name", SOURCES)
def test_frontend_recompiles_its_own_sources(bootstrap: Any, name: str) -> None:
    source = module_source(name)
    path = str(source_path(name))
    result = bootstrap.compile_result(source, path=path)

    assert not result.is_err, result.error
    assert diff_code(compile_verity_source(source, path=path), result.value) == []


def test_load_publishes_every_stage(bootstrap: Any) -> None:
    assert tuple(bootstrap.modules) == SOURCES
    assert len(bootstrap.vms) == len(SOURCES)
    for name in SOURCES:
        module = bootstrap.modules[name]
        assert module.__name__ == f"verity.bootstrap.{name}"
        assert module.__file__ == str(source_path(name))


def test_frontend_exposes_the_pipeline(bootstrap: Any) -> None:
    for attribute in ("parse_source", "check_source", "compile_source"):
        assert callable(getattr(bootstrap.frontend, attribute))


def test_parse_source_returns_the_module(bootstrap: Any) -> None:
    result = bootstrap.parse("x: int = 1\n")

    assert not result.is_err
    assert result.value.attrs["kind"] == "Module"


def test_parse_source_reports_syntax_errors(bootstrap: Any) -> None:
    result = bootstrap.parse("x = \n")

    assert result.is_err
    assert "expected an expression" in result.error


def test_check_source_returns_a_report(bootstrap: Any) -> None:
    result = bootstrap.check("x: int = 1\n")

    assert not result.is_err
    report = result.value
    assert call(report, "ok") is True
    assert call(report, "codes") == []
    assert call(report, "count") == 0
    assert call(report, "format") == ""


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("print(missing)\n", "VRT130"),
        ("def f(a):\n    return a\n", "VRT110"),
        (
            "class Box:\n"
            "    @staticmethod\n"
            "    def create(self) -> int:\n"
            "        return 1\n",
            "VRT110",
        ),
        ("answer = 42\n", "VRT110"),
        ("class Box:\n    size = 1\n", "VRT110"),
        ("class Shape(Shape):\n    pass\n", "VRT130"),
        ("class Square(int):\n    pass\n", "VRT260"),
        ("class Square(Missing):\n    pass\n", "VRT130"),
        (
            "class Shape:\n    pass\n\n"
            "class Square(Shape, Shape):\n    pass\n",
            "VRT150",
        ),
        ("def f() -> None:\n    pass\n\n\ndef f() -> None:\n    pass\n", "VRT150"),
        ("x: Missing = 1\n", "VRT140"),
        ("with open('p') as handle:\n    pass\n", "VRT260"),
        ("@tactic\ndef f(a: int, b: int) -> int:\n    return a\n", "VRT290"),
    ],
)
def test_check_source_reports_diagnostics(
    bootstrap: Any, source: str, code: str
) -> None:
    result = bootstrap.check(source)

    assert result.is_err
    assert code in result.error


@pytest.mark.parametrize(
    ("source", "code"),
    [
        ("value: int = 'wrong'\n", "VRT200"),
        ("value: int = 1 + 'wrong'\n", "VRT220"),
        (
            "def identity(value: int) -> int:\n    return value\n\n"
            "result: int = identity('wrong')\n",
            "VRT230",
        ),
        ("def value() -> int:\n    return 'wrong'\n", "VRT240"),
        (
            "def value(flag: bool) -> int:\n"
            "    if flag:\n        return 1\n",
            "VRT241",
        ),
        ("if 1:\n    pass\n", "VRT250"),
        ("value: int = 1\nvalue = 'wrong'\n", "VRT210"),
        (
            "class Box:\n    size: int\n\n"
            "box: Box = Box()\nvalue: int = box.missing\n",
            "VRT280",
        ),
        (
            "class Box:\n    def grow(self, amount: int) -> int:\n"
            "        return amount\n\nbox: Box = Box()\nbox.grow('wrong')\n",
            "VRT230",
        ),
        (
            "class Box:\n"
            "    @staticmethod\n"
            "    def create(value: int) -> int:\n"
            "        return value\n\n"
            "result: int = Box.create('wrong')\n",
            "VRT230",
        ),
        (
            "class Box:\n"
            "    @staticmethod\n"
            "    def create(value: int) -> int:\n"
            "        return value\n\n"
            "box: Box = Box()\nresult: int = box.create()\n",
            "VRT231",
        ),
        (
            "class Box:\n"
            "    def __init__(self, size: int) -> None:\n"
            "        pass\n\nbox: Box = Box()\n",
            "VRT231",
        ),
        (
            "class Box:\n    size: int\n\n"
            "    def reset(self) -> None:\n        self.size = 'wrong'\n",
            "VRT200",
        ),
        (
            "class Base:\n    def value(self, item: int) -> int:\n"
            "        return item\n\n"
            "class Child(Base):\n    pass\n\n"
            "child: Child = Child()\nchild.value('wrong')\n",
            "VRT230",
        ),
        ("value: Option[int] = Some('wrong')\n", "VRT200"),
        (
            "value: int = Some(1).unwrap_or('wrong')\n",
            "VRT200",
        ),
        ("value: Option[int] = Nothing()\n", "VRT231"),
        ("value: int = Some(1).missing\n", "VRT280"),
        ("items: list[int] = []\nitems.append('wrong')\n", "VRT230"),
        ("items: list[int] = [1]\nvalue: int = items['bad']\n", "VRT270"),
        (
            "items: list[int] = [1]\nitems[0] = 'wrong'\n",
            "VRT200",
        ),
        (
            "values: dict[str, int] = {}\nvalue: int = values[1]\n",
            "VRT270",
        ),
        (
            "items: tuple[int, ...] = (1,)\nitems.append(2)\n",
            "VRT280",
        ),
        ("buffer_append(buffer_new(), 1)\n", "VRT230"),
        ("buffer_append(buffer_new())\n", "VRT231"),
        ("value: str = buffer_len(buffer_new())\n", "VRT200"),
        ("value: int = len(1)\n", "VRT230"),
        ("range('wrong')\n", "VRT230"),
        ("int('ff', 'wrong')\n", "VRT230"),
        ("text_find('text', 'needle')\n", "VRT231"),
        ("file_exists(1)\n", "VRT230"),
        (
            "class Base:\n    pass\n\nclass Child(Base):\n"
            "    def invalid(self) -> Any:\n        return super()\n",
            "VRT260",
        ),
        ("def invalid() -> Any:\n    return super()\n", "VRT260"),
    ],
)
def test_check_source_reports_type_diagnostics(
    bootstrap: Any, source: str, code: str
) -> None:
    result = bootstrap.check(source)

    assert result.is_err
    assert code in result.error


def test_check_source_accepts_typed_calls_and_container_values(
    bootstrap: Any,
) -> None:
    result = bootstrap.check(
        "def double(value: int) -> int:\n"
        "    return value * 2\n\n"
        "values: list[int] = [double(2), double(3)]\n"
        "total: int = values[0] + values[1]\n"
    )

    assert not result.is_err, result.error


def test_module_assignments_can_precede_their_annotation(
    bootstrap: Any,
) -> None:
    result = bootstrap.check("answer = 42\nanswer: int = 0\n")

    assert not result.is_err, result.error


def test_static_methods_bind_identically_on_class_and_instance(
    bootstrap: Any,
) -> None:
    result = bootstrap.check(
        "class Converter:\n"
        "    @staticmethod\n"
        "    def parse(value: int) -> int:\n"
        "        return value\n\n"
        "instance: Converter = Converter()\n"
        "from_class: int = Converter.parse(1)\n"
        "from_instance: int = instance.parse(2)\n"
    )

    assert not result.is_err, result.error


def test_class_methods_bind_on_class_and_instance(bootstrap: Any) -> None:
    result = bootstrap.check(
        "class Converter:\n"
        "    @classmethod\n"
        "    def parse(cls, value: int) -> int:\n"
        "        return value\n\n"
        "instance: Converter = Converter()\n"
        "from_class: int = Converter.parse(1)\n"
        "from_instance: int = instance.parse(2)\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_complete_function_branches(
    bootstrap: Any,
) -> None:
    result = bootstrap.check(
        "def value(flag: bool) -> int:\n"
        "    if flag:\n"
        "        return 1\n"
        "    else:\n"
        "        return 2\n"
    )

    assert not result.is_err, result.error


def test_branch_scopes_merge_inferred_types(bootstrap: Any) -> None:
    result = bootstrap.check(
        "def choose(flag: bool) -> int | str:\n"
        "    if flag:\n"
        "        value = 'text'\n"
        "    else:\n"
        "        value = 1\n"
        "    return value\n"
    )

    assert not result.is_err, result.error


def test_loop_scopes_preserve_inferred_types(bootstrap: Any) -> None:
    result = bootstrap.check(
        "def total(values: list[int]) -> int:\n"
        "    result = 0\n"
        "    for value in values:\n"
        "        result += value\n"
        "    return result\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_typed_class_members(bootstrap: Any) -> None:
    result = bootstrap.check(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "    def __init__(self, size: int) -> None:\n"
        "        self.size = size\n"
        "\n"
        "    def grow(self, amount: int) -> int:\n"
        "        return self.size + amount\n"
        "\n"
        "box: Box = Box(1)\n"
        "size: int = box.grow(2)\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_inherited_class_members(bootstrap: Any) -> None:
    result = bootstrap.check(
        "class Base:\n"
        "    size: int\n"
        "\n"
        "    def value(self, extra: int) -> int:\n"
        "        return self.size + extra\n"
        "\n"
        "class Child(Base):\n"
        "    pass\n"
        "\n"
        "child: Child = Child()\n"
        "size: int = child.value(1)\n"
        "class NewChild(Child):\n"
        "    def value(self, extra: int) -> int:\n"
        "        return super().value(extra)\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_subclasses_where_bases_are_expected(
    bootstrap: Any,
) -> None:
    result = bootstrap.check(
        "class Root:\n"
        "    depth: int\n"
        "\n"
        "class Left(Root):\n"
        "    pass\n"
        "\n"
        "class Right(Root):\n"
        "    pass\n"
        "\n"
        "class Diamond(Left, Right):\n"
        "    pass\n"
        "\n"
        "root: Root = Diamond()\n"
        "depth: int = root.depth\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_typed_option_and_result_values(
    bootstrap: Any,
) -> None:
    result = bootstrap.check(
        "maybe: Option[int] = Some(3)\n"
        "count: int = maybe.unwrap_or(0)\n"
        "absent: Option[int] = Nothing\n"
        "result: Result[int, str] = Ok(count)\n"
        "value: int = result.unwrap()\n"
        "error: str = result.error\n"
        "succeeded: bool = result.is_ok\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_typed_container_methods(bootstrap: Any) -> None:
    result = bootstrap.check(
        "names: list[str] = []\n"
        "names.append('verity')\n"
        "first: str = names.pop()\n"
        "sizes: dict[str, int] = {'verity': 6}\n"
        "size: int | None = sizes.get('verity')\n"
        "keys: list[str] = sizes.keys()\n"
        "items: tuple[int, ...] = (1, 2)\n"
        "index: int = items.index(2)\n"
        "upper: str = first.upper()\n"
    )

    assert not result.is_err, result.error


def test_check_source_accepts_native_primitive_signatures(
    bootstrap: Any,
) -> None:
    result = bootstrap.check(
        "buffer: int = buffer_new()\n"
        "buffer_append(buffer, 'text')\n"
        "length: int = buffer_len(buffer)\n"
        "table: int = table_new()\n"
        "table_set(table, 'key', 'value')\n"
        "present: bool = table_has(table, 'key')\n"
        "write_stdout(buffer_text(buffer))\n"
    )

    assert not result.is_err, result.error


def test_bootstrap_primitive_signatures_match_the_native_table(
    bootstrap: Any,
) -> None:
    calls: list[str] = []
    for index, primitive in enumerate(NATIVE_PRIMITIVES.values()):
        arguments: list[str] = []
        for parameter in primitive.parameters:
            if str(parameter) == "str":
                arguments.append("'text'")
            elif str(parameter) == "bool":
                arguments.append("True")
            else:
                arguments.append("1")
        call = primitive.name + "(" + ", ".join(arguments) + ")"
        if str(primitive.returns) == "None":
            calls.append(call)
        else:
            calls.append(
                "result_" + str(index) + ": " + str(primitive.returns)
                + " = " + call
            )
    result = bootstrap.check("\n".join(calls) + "\n")

    assert not result.is_err, result.error


def test_check_source_accepts_typed_builtin_calls(bootstrap: Any) -> None:
    result = bootstrap.check(
        "names: list[str] = ['verity']\n"
        "length: int = len(names)\n"
        "numbers: list[int] = range(3)\n"
        "parsed: int = int('ff', 16)\n"
        "magnitude: int = abs(-2)\n"
        "found: int = text_find('verity', 'it', 0)\n"
        "present: bool = file_exists('verity.vty')\n"
    )

    assert not result.is_err, result.error


def test_compile_source_rejects_a_bad_program(bootstrap: Any) -> None:
    result = bootstrap.compile_result("print(missing)\n")

    assert result.is_err
    assert "VRT130" in result.error


def test_compile_source_returns_a_code_object(bootstrap: Any) -> None:
    code = bootstrap.compile_source("x: int = 1\n")

    assert isinstance(code, CodeObject)
    assert code.name == "<module>"
    assert code.kind == "module"


def test_compile_source_raises_when_the_pipeline_fails(bootstrap: Any) -> None:
    with pytest.raises(BootstrapError):
        bootstrap.compile_source("x = \n")


def test_frontend_records_tactics_and_checks(bootstrap: Any) -> None:
    bootstrap.compile_source("x: int = 1\n")

    labels = [item.label for item in bootstrap.tactics]
    assert "check_stage" in labels
    assert "lower_stage" in labels
    assert bootstrap.checks
    assert {item.scope for item in bootstrap.checks} >= {"frontend"}
    assert all(not item.violations for item in bootstrap.checks)


def test_frontend_runs_a_program(bootstrap: Any) -> None:
    namespace = bootstrap.run("x: int = 2\ny: int = x * 3\n")

    assert namespace["x"] == 2
    assert namespace["y"] == 6


def test_compiler_refuses_lambdas(bootstrap: Any) -> None:
    outcome = compile_stage(bootstrap, "f = lambda a: a\n")

    assert call(outcome, "ok") is False
    assert "lambda" in call(outcome, "describe")


def test_compiler_refuses_star_imports(bootstrap: Any) -> None:
    outcome = compile_stage(bootstrap, "from a import *\n")

    assert call(outcome, "ok") is False
    assert "star import" in call(outcome, "describe")

