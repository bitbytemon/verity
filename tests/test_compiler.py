"""Tests for :mod:`verity.compiler`, which lowers Verity ASTs to bytecode.

The compiler is the only place that decides *which* language constructs exist
in Phase 2, so these tests pin down both halves of that contract:

* supported syntax lowers to the documented :class:`verity.opcodes.Opcode` shapes
  (pools, absolute jumps, nested code objects, line tables);
* unsupported syntax fails at compile time with a ``phase="compile"``
  :class:`verity.errors.VerityRuntimeError` that names the offending construct.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from verity.ast import VerityModule
from verity.compiler import (
    BYTECODE_SUFFIX,
    Compiler,
    bytecode_path,
    compile_file,
    compile_module,
    compile_result,
    compile_source,
    dump_code,
    load_code,
    parse_code,
    save_code,
)
from verity.errors import VerityRuntimeError
from verity.opcodes import JUMP_OPS, CodeObject, Opcode


def nested(code: CodeObject, name: str) -> CodeObject:
    """Return the nested code object called ``name``."""
    for value in code.consts:
        if isinstance(value, CodeObject) and value.name == name:
            return value
    raise AssertionError(f"no nested code object {name!r} in {code!r}")


def ops(code: CodeObject) -> list:
    """Opcode names of ``code``, in order."""
    return [instruction.op for instruction in code]


def supported(source: str, name: str) -> CodeObject:
    """Compile ``source`` and return the nested code object ``name``."""
    return nested(compile_source(source, path="module.vty"), name)


# ---------------------------------------------------------------------------
# Module-level compilation
# ---------------------------------------------------------------------------


def test_module_code_object_is_named_and_attributed() -> None:
    code = compile_source("x = 1\n", path="module.vty")

    assert code.kind == "module"
    assert code.name == "<module>"
    assert code.filename == "module.vty"
    assert code.params == ()


def test_module_ends_with_an_implicit_return() -> None:
    code = compile_source("x = 1\n", path="module.vty")

    assert ops(code)[-2:] == [Opcode.LOAD_CONST, Opcode.RETURN_VALUE]
    assert code.consts[code.instructions[-2].arg] is None


def test_assignment_lowers_to_load_and_store_name() -> None:
    code = compile_source("answer = 42\n", path="module.vty")

    assert ops(code) == [
        Opcode.LOAD_CONST,
        Opcode.STORE_NAME,
        Opcode.LOAD_CONST,
        Opcode.RETURN_VALUE,
    ]
    assert code.consts[code[0].arg] == 42
    assert code.names[code[1].arg] == "answer"


def test_annotated_assignment_keeps_the_value() -> None:
    code = compile_source("answer: int = 42\n", path="module.vty")

    assert code.consts[code[0].arg] == 42
    assert code.names[code[1].arg] == "answer"


def test_augmented_assignment_reads_and_writes_once() -> None:
    code = compile_source("total = 1\ntotal += 2\n", path="module.vty")

    assert ops(code) == [
        Opcode.LOAD_CONST,
        Opcode.STORE_NAME,
        Opcode.LOAD_NAME,
        Opcode.LOAD_CONST,
        Opcode.BINARY_ADD,
        Opcode.STORE_NAME,
        Opcode.LOAD_CONST,
        Opcode.RETURN_VALUE,
    ]


def test_compilation_is_deterministic() -> None:
    source = "def f(x: int) -> int:\n    return x + 1\n"

    first = compile_source(source, path="module.vty")
    second = compile_source(source, path="module.vty")

    assert first.digest == second.digest


def test_line_table_matches_the_instruction_stream() -> None:
    code = compile_source(
        "x = 1\nif x:\n    y = 2\nelse:\n    y = 3\n", path="module.vty"
    )

    assert len(code.linetable) == len(code)
    assert len(code.columntable) == len(code)
    source_lines = [
        code.line_for(offset)
        for offset, instruction in enumerate(code)
        if instruction.line > 0
    ]
    assert source_lines == [instruction.line for instruction in code if instruction.line]
    assert min(source_lines) >= 1


def test_compile_module_accepts_a_parsed_module() -> None:
    module = VerityModule.parse("x = 1\n", path="parsed.vty")
    code = compile_module(module)

    assert code.filename == "parsed.vty"
    assert code.names[code[1].arg] == "x"


def test_compiler_instances_are_single_use() -> None:
    compiler = Compiler(path="reused.vty")
    module = VerityModule.parse("a = 1\n", path="reused.vty")

    assert compiler.path == "reused.vty"
    assert compiler.compile(module).names == ("a",)

    with pytest.raises(VerityRuntimeError) as error:
        compiler.compile(module)

    assert "already been used" in str(error.value)


# ---------------------------------------------------------------------------
# Functions, classes and closures
# ---------------------------------------------------------------------------


def test_function_body_becomes_a_nested_code_object() -> None:
    code = compile_source(
        "def add(a: int, b: int) -> int:\n    return a + b\n", path="module.vty"
    )
    function = nested(code, "add")

    assert function.kind == "function"
    assert function.qualname == "add"
    assert function.filename == "module.vty"
    assert ops(function) == [
        Opcode.LOAD_FAST,
        Opcode.LOAD_FAST,
        Opcode.BINARY_ADD,
        Opcode.RETURN_VALUE,
        Opcode.LOAD_CONST,
        Opcode.RETURN_VALUE,
    ]
    assert function.varnames == ("a", "b")


def test_make_function_records_the_default_count() -> None:
    code = compile_source(
        "def f(a: int, b: int = 2, *, c: int = 3) -> int:\n    return a\n",
        path="module.vty",
    )
    maker = next(item for item in code if item.op is Opcode.MAKE_FUNCTION)

    assert maker.arg == {"defaults": 1, "kw_defaults": 1}


def test_parameters_keep_their_kinds_and_defaults() -> None:
    function = supported(
        "def f(a: int, b: int = 1, *rest: int, flag: bool = True, **opts: int) -> int:\n"
        "    return a\n",
        "f",
    )

    assert [(param.name, param.kind, param.has_default) for param in function.params] == [
        ("a", "positional", False),
        ("b", "positional", True),
        ("rest", "var_positional", False),
        ("flag", "keyword_only", True),
        ("opts", "var_keyword", False),
    ]


def test_positional_only_parameters_are_marked() -> None:
    function = supported(
        "def f(a: int, /, b: int) -> int:\n    return a + b\n", "f"
    )

    assert [(param.name, param.kind) for param in function.params] == [
        ("a", "positional_only"),
        ("b", "positional"),
    ]


def test_functions_are_qualified_inside_classes() -> None:
    code = compile_source(
        "class Shape:\n"
        "    def area(self) -> int:\n"
        "        return 1\n",
        path="module.vty",
    )
    klass = nested(code, "Shape")
    method = nested(klass, "area")

    assert klass.kind == "class"
    assert klass.qualname == "Shape"
    assert method.qualname == "Shape.area"
    assert method.params[0].name == "self"


def test_class_bodies_declare_their_bases() -> None:
    code = compile_source(
        "class Base:\n    pass\n\nclass Child(Base):\n    pass\n", path="module.vty"
    )
    builders = [item for item in code if item.op is Opcode.BUILD_CLASS]

    assert builders[0].arg == {"name": "Base", "qualname": "Base", "bases": 0}
    assert builders[1].arg == {"name": "Child", "qualname": "Child", "bases": 1}


def test_closures_use_deref_opcodes() -> None:
    outer = supported(
        "def outer() -> int:\n"
        "    total = 1\n"
        "    def inner() -> int:\n"
        "        return total\n"
        "    return inner()\n",
        "outer",
    )
    inner = nested(outer, "inner")

    assert inner[0].op is Opcode.LOAD_DEREF
    assert inner.names[inner[0].arg] == "total"
    assert inner.varnames == ()


def test_nonlocal_writes_use_store_deref() -> None:
    outer = supported(
        "def outer() -> int:\n"
        "    total = 1\n"
        "    def inner() -> None:\n"
        "        nonlocal total\n"
        "        total = 2\n"
        "    inner()\n"
        "    return total\n",
        "outer",
    )
    inner = nested(outer, "inner")

    assert Opcode.STORE_DEREF in ops(inner)
    assert inner.names[0] == "total"

# ---------------------------------------------------------------------------
# Control flow: absolute jumps, loops and iterators
# ---------------------------------------------------------------------------


def test_if_else_uses_absolute_jump_targets() -> None:
    code = compile_source(
        "if 1:\n    x = 2\nelse:\n    x = 3\n", path="module.vty"
    )

    jumps = [instruction for instruction in code if instruction.op in JUMP_OPS]
    assert [(jump.op, jump.arg) for jump in jumps] == [
        (Opcode.JUMP_IF_FALSE, 5),
        (Opcode.JUMP, 7),
    ]
    assert code[5].op is Opcode.LOAD_CONST
    assert code.consts[code[5].arg] == 3
    assert code[7].op is Opcode.LOAD_CONST
    assert code.consts[code[7].arg] is None


def test_every_jump_target_is_a_valid_offset() -> None:
    code = compile_source(
        "def pick(value: int) -> str:\n"
        "    if value > 10:\n"
        "        return 'big'\n"
        "    elif value > 5:\n"
        "        return 'medium'\n"
        "    else:\n"
        "        return 'small'\n",
        path="module.vty",
    )

    for target in [code, nested(code, "pick")]:
        for instruction in target:
            if instruction.op in JUMP_OPS:
                assert 0 <= instruction.arg < len(target)


def test_while_loops_jump_backwards() -> None:
    code = compile_source(
        "while True:\n    break\n", path="module.vty"
    )
    test = code[0]

    assert test.op is Opcode.LOAD_CONST
    assert code[1].op is Opcode.JUMP_IF_FALSE
    assert code[2].op is Opcode.JUMP
    assert code[3].op is Opcode.JUMP
    assert code[3].arg < 1 + 3


def test_for_loops_iterate_with_for_iter() -> None:
    code = compile_source(
        "for item in [1, 2]:\n    value = item\n", path="module.vty"
    )
    names = ops(code)

    assert Opcode.GET_ITER in names
    assert Opcode.FOR_ITER in names
    for_iter = next(item for item in code if item.op is Opcode.FOR_ITER)
    assert for_iter.arg == len(code) - 2
    assert code[for_iter.arg].op is Opcode.LOAD_CONST


def test_break_and_continue_target_the_loop_boundaries() -> None:
    code = compile_source(
        "for item in [1, 2]:\n"
        "    if item == 1:\n"
        "        continue\n"
        "    break\n",
        path="module.vty",
    )
    for_iter = next(
        offset
        for offset, instruction in enumerate(code)
        if instruction.op is Opcode.FOR_ITER
    )
    jumps = [instruction for instruction in code if instruction.op is Opcode.JUMP]

    assert jumps[0].arg == for_iter
    assert jumps[1].arg == code[for_iter].arg


def test_return_without_value_loads_none() -> None:
    function = supported("def f() -> None:\n    return\n", "f")

    assert function[0].op is Opcode.LOAD_CONST
    assert function.consts[function[0].arg] is None
    assert function[1].op is Opcode.RETURN_VALUE


# ---------------------------------------------------------------------------
# Calls, tactics and imports
# ---------------------------------------------------------------------------


def test_calls_record_positional_and_keyword_counts() -> None:
    code = compile_source(
        "def f(a: int, b: int) -> int:\n    return a + b\n\nresult = f(1, b=2)\n",
        path="module.vty",
    )
    calls = [item for item in code if item.op is Opcode.CALL_FUNCTION]

    assert calls[-1].arg == {"pos": 1, "kw": 1}


def test_keyword_arguments_are_counted_separately() -> None:
    code = compile_source(
        "def f(a: int, b: int) -> int:\n    return a + b\n\nresult = f(1, b=2)\n",
        path="module.vty",
    )
    calls = [item for item in code if item.op is Opcode.CALL_FUNCTION]

    assert calls[-1].arg == {"pos": 1, "kw": 1}


def test_star_arguments_use_call_function_ex() -> None:
    code = compile_source(
        "def f(a: int, b: int) -> int:\n    return a + b\n\n"
        "one = f(*(1, 2))\n"
        "two = f(1, **{'b': 2})\n",
        path="module.vty",
    )
    calls = [item for item in code if item.op is Opcode.CALL_FUNCTION_EX]

    assert calls[0].arg == {"pos": True, "kw": False, "ex": True}
    assert calls[1].arg == {"pos": True, "kw": True, "ex": True}
    assert Opcode.TUPLE_EXTEND in ops(code)
    assert Opcode.MAP_UPDATE in ops(code)


def test_calls_to_tactics_emit_emit_tactic() -> None:
    code = compile_source(
        "from verity.dag import tactic\n\n"
        '@tactic(name="double")\n'
        "def double(value: int) -> int:\n"
        "    return value * 2\n\n"
        "total = double(2)\n",
        path="module.vty",
    )
    emitters = [item for item in code if item.op is Opcode.EMIT_TACTIC]

    assert emitters[0].arg == {"pos": 1, "kw": 0, "tactic": "double"}


def test_import_from_lowers_to_import_name_and_import_from() -> None:
    code = compile_source("from verity.dag import tactic\n", path="module.vty")

    assert code[0].op is Opcode.IMPORT_NAME
    assert code[0].arg["name"] == "verity.dag"
    assert code[0].arg["fromlist"] == ["tactic"]
    assert code[1].op is Opcode.IMPORT_FROM
    assert code.names[code[1].arg] == "tactic"


# ---------------------------------------------------------------------------
# Rejected syntax
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "construct"),
    [
        ("f = lambda x: x\n", "lambda"),
        ("xs = [x for x in [1]]\n", "ListComp"),
        ("xs = {k: 1 for k in [1]}\n", "DictComp"),
        ("xs = {x for x in [1]}\n", "SetComp"),
        ("xs = (x for x in [1])\n", "GeneratorExp"),
        ('with open("f") as handle:\n    pass\n', "`with` statement"),
        ("try:\n    pass\nexcept ValueError:\n    pass\n", "Try"),
        ("async def f() -> None:\n    pass\n", "async def"),
        ("def f() -> int:\n    yield 1\n", "Yield"),
        ("match 1:\n    case 1:\n        pass\n", "Match"),
    ],
)
def test_unsupported_constructs_fail_at_compile_time(
    source: str, construct: str
) -> None:
    with pytest.raises(VerityRuntimeError) as error:
        compile_source(source, path="module.vty")

    message = str(error.value)
    assert error.value.phase == "compile"
    assert message.startswith("module.vty:")
    assert f"cannot compile {construct}" in message
    assert "not supported" in message


def test_unsupported_constructs_report_the_source_line() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        compile_source("x = 1\ny = [v for v in [1]]\n", path="module.vty")

    assert "module.vty:2:" in str(error.value)


def test_syntax_errors_become_compile_errors() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        compile_source("def broken(:\n", path="module.vty")

    assert error.value.phase == "compile"
    assert str(error.value).startswith("module.vty:")
    assert "syntax error" in str(error.value)


# ---------------------------------------------------------------------------
# Files on disk
# ---------------------------------------------------------------------------


def test_bytecode_path_swaps_the_suffix() -> None:
    assert bytecode_path("pkg/module.vty") == Path("pkg/module.vbc")
    assert BYTECODE_SUFFIX == ".vbc"


def test_compile_file_reads_the_source(tmp_path: Path) -> None:
    source = tmp_path / "module.vty"
    source.write_text("x = 1\n", encoding="utf-8")

    code = compile_file(source)

    assert code.filename == str(source)
    assert code.names == ("x",)


def test_compile_file_reports_missing_files(tmp_path: Path) -> None:
    with pytest.raises(VerityRuntimeError) as error:
        compile_file(tmp_path / "missing.vty")

    assert error.value.phase == "compile"
    assert "cannot read" in str(error.value)


def test_save_and_load_code_round_trip(tmp_path: Path) -> None:
    code = compile_source("x = 1\n", path="module.vty")
    target = tmp_path / "build" / "module.vbc"

    written = save_code(code, target)

    assert written == target
    assert target.read_bytes().startswith(b"VRTBYTECODE")
    assert load_code(target) == code


def test_in_memory_bytecode_helpers_match_disk_helpers(tmp_path: Path) -> None:
    code = compile_source("x = 1\n", path="module.vty")
    payload = dump_code(code)

    assert parse_code(payload) == code
    target = save_code(code, bytecode_path(tmp_path / "module.vty"))
    assert target.read_bytes() == payload


def test_load_code_reports_corrupted_files(tmp_path: Path) -> None:
    target = tmp_path / "broken.vbc"
    target.write_bytes(b"VRTBYTECODE{not json")

    with pytest.raises(VerityRuntimeError):
        load_code(target)


def test_compile_result_uses_the_recorded_source() -> None:
    class Result:
        source = "x = 1\n"
        path = "recorded.vty"

    code = compile_result(Result())

    assert code.filename == "recorded.vty"
    assert code.names == ("x",)


def test_compile_result_honours_an_explicit_path() -> None:
    class Result:
        source = "x = 1\n"
        path = "recorded.vty"

    assert compile_result(Result(), path="override.vty").filename == "override.vty"


def test_compile_result_requires_source() -> None:
    with pytest.raises(VerityRuntimeError) as error:
        compile_result(object())

    assert "source" in str(error.value)

