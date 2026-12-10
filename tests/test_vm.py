"""Tests for the Verity stack machine (:mod:`verity.vm`).

The VM is the only component that *runs* Phase 2 bytecode, so these tests pin
down the runtime half of the language contract:

* values and operators behave like their Python counterparts, and containers
  are mutated in place;
* the object model (``VerityClass`` / ``VerityInstance`` / ``BoundMethod`` /
  ``VeritySuper``) resolves attributes through the MRO and binds ``self``;
* ``CALL_FUNCTION`` binds positional, keyword, default, ``*args`` and
  ``**kwargs`` arguments the way the compiler's descriptors describe them;
* failures keep their Python exception type and gain ``__notes__`` naming the
  file, line and opcode that raised;
* the verification surface (tactics, checks, trace logs) is recorded on the
  machine rather than thrown away.
"""

from __future__ import annotations

from typing import Any

import pytest

from verity.adt import Err, Nothing, Ok, Option, Result, Some, runtime_namespace
from verity.compiler import compile_source, deserialize, load_code, save_code, serialize
from verity.dag import clear_invariants, clear_scopes, set_strict
from verity.errors import VerityRuntimeError, VerityVerificationError
from verity.opcodes import CodeObject, Instruction, Opcode
from verity.vm import (
    BoundMethod,
    Function,
    InvariantCheck,
    VerityClass,
    VerityInstance,
    VeritySuper,
    VerityVM,
    TacticCall,
    execute_code,
    run_code,
)

#: Every name the runner preloads before a module executes.
SURFACE = frozenset(runtime_namespace())


@pytest.fixture(autouse=True)
def _clean_registry():
    """Every test starts with no invariants, no scopes and default strictness."""
    previous = set_strict(False)
    clear_invariants()
    clear_scopes()
    yield
    clear_scopes()
    clear_invariants()
    set_strict(previous)


def namespace(**extra: Any) -> dict[str, Any]:
    """A runner-style namespace with the Phase 1.5 surface preloaded."""
    values: dict[str, Any] = {"__name__": "__main__", "__file__": "vm.vty"}
    values.update(runtime_namespace())
    values.update(extra)
    return values


def run(source: str, **kwargs: Any) -> dict[str, Any]:
    """Compile ``source`` and execute it on a fresh VM."""
    code = compile_source(source, path="vm.vty")
    kwargs.setdefault("namespace", namespace())
    return execute_code(code, path="vm.vty", **kwargs)


def machine(source: str, **kwargs: Any) -> VerityVM:
    """Compile ``source`` and return the machine that ran it."""
    code = compile_source(source, path="vm.vty")
    kwargs.setdefault("namespace", namespace())
    return run_code(code, path="vm.vty", **kwargs)


def results(source: str, *names: str) -> Any:
    """Execute ``source`` and return the named globals in order."""
    space = run(source)
    values = []
    for name in names:
        assert name in space, f"{name!r} missing from {sorted(space)}"
        values.append(space[name])
    return values[0] if len(values) == 1 else tuple(values)


def crash(source: str, **kwargs: Any) -> BaseException:
    """Execute ``source``, assert it fails and hand back the exception."""
    with pytest.raises(BaseException) as error:
        run(source, **kwargs)
    return error.value


def notes(error: BaseException) -> tuple:
    """The PEP 678 notes the VM appended to ``error``."""
    return tuple(getattr(error, "__notes__", ()))



# ---------------------------------------------------------------------------
# Execution basics
# ---------------------------------------------------------------------------


def test_execute_code_returns_the_module_namespace() -> None:
    space = run("answer: int = 42\n")

    assert space["answer"] == 42
    assert space["__name__"] == "__main__"
    assert "missing" not in space


def test_execute_code_seeds_the_namespace() -> None:
    space = run("answer: int = seed * 2\n", namespace=namespace(seed=21))

    assert space["answer"] == 42
    assert space["seed"] == 21


def test_execute_code_injects_builtins() -> None:
    space = execute_code(compile_source("value: int = len('abc')\n", path="vm.vty"))

    assert space["value"] == 3
    assert space["__builtins__"] is not None


def test_run_code_returns_a_finished_machine() -> None:
    vm = machine("value: int = 1\n")

    assert isinstance(vm, VerityVM)
    assert vm.frames == []
    assert vm.globals["value"] == 1
    assert vm.path == "vm.vty"
    assert vm.instructions_run > 0


def test_run_code_rejects_non_module_code_objects() -> None:
    code = compile_source("def helper() -> int:\n    return 1\n", path="vm.vty")
    nested = next(value for value in code.consts if isinstance(value, CodeObject))

    with pytest.raises(VerityRuntimeError) as error:
        execute_code(nested, namespace=namespace())

    assert error.value.phase == "runtime"
    assert "cannot run a 'function' code object" in str(error.value)


def test_arithmetic_operators_match_python() -> None:
    space = run(
        "quotient: float = 7 / 2\n"
        "whole: int = 7 // 2\n"
        "power: int = 2 ** 5\n"
        "remainder: int = 7 % 4\n"
        "shifted: int = 1 << 3\n"
        "unshifted: int = 16 >> 2\n"
        "masked: int = 0b1010 & 0b0110\n"
        "merged: int = 0b1010 | 0b0101\n"
        "flipped: int = 5 ^ 3\n"
        "negative: int = -3\n"
        "inverted: int = ~5\n"
        "negated: bool = not 0\n"
    )

    assert space["quotient"] == 3.5
    assert space["whole"] == 3
    assert space["power"] == 32
    assert space["remainder"] == 3
    assert space["shifted"] == 8
    assert space["unshifted"] == 4
    assert space["masked"] == 2
    assert space["merged"] == 15
    assert space["flipped"] == 6
    assert space["negative"] == -3
    assert space["inverted"] == -6
    assert space["negated"] is True


def test_matrix_multiply_uses_the_host_protocol() -> None:
    class Scalar:
        def __init__(self, value: int) -> None:
            self.value = value

        def __matmul__(self, other: Scalar) -> int:
            return self.value * other.value

    space = run(
        "product: int = left @ right\n",
        namespace=namespace(left=Scalar(2), right=Scalar(5)),
    )

    assert space["product"] == 10


def test_augmented_assignment_mutates_in_place() -> None:
    space = run(
        "counter: int = 1\n"
        "counter += 4\n"
        "counter *= 3\n"
        "text: str = 'a'\n"
        "text += 'b'\n"
        "items: list[int] = [1]\n"
        "items += [2]\n"
    )

    assert space["counter"] == 15
    assert space["text"] == "ab"
    assert space["items"] == [1, 2]


def test_comparisons_chains_and_membership() -> None:
    space = run(
        "chained: bool = 1 < 2 < 3\n"
        "broken: bool = 3 < 2 < 1\n"
        "different: bool = 3 != 4\n"
        "inside: bool = 'b' in 'abc'\n"
        "absent: bool = 'z' not in 'abc'\n"
        "same: bool = None is None\n"
        "other: bool = 1 is not 2\n"
        "sorted_pairs: bool = (1, 2) <= (1, 2)\n"
    )

    assert space["chained"] is True
    assert space["broken"] is False
    assert space["different"] is True
    assert space["inside"] is True
    assert space["absent"] is True
    assert space["same"] is True
    assert space["other"] is True
    assert space["sorted_pairs"] is True


def test_short_circuit_skips_the_skipped_operand() -> None:
    space = run(
        "def boom() -> bool:\n"
        "    raise ValueError('boom')\n\n"
        "guarded: bool = False and boom()\n"
        "rescued: bool = True or boom()\n"
        "chosen: int = 1 if guarded else 2\n"
    )

    assert space["guarded"] is False
    assert space["rescued"] is True
    assert space["chosen"] == 2


def test_boolean_operators_leave_the_stack_balanced() -> None:
    """``and``/``or`` inside a loop body must not leak values onto the stack.

    ``JUMP_IF_FALSE_OR_POP`` pops the tested value when it falls through, so the
    compiler must not duplicate it; a duplicate would survive the branch and sit
    above the iterator of the enclosing loop.
    """
    space = run(
        "def total(items: list[int]) -> int:\n"
        "    result: int = 0\n"
        "    for item in items:\n"
        "        if item > 1 and item < 10:\n"
        "            result = result + item\n"
        "        if item == 2 or item == 3:\n"
        "            result = result + 100\n"
        "    while result > 200 and result < 300:\n"
        "        result = result - 200\n"
        "    return result\n\n"
        "counted: int = total([1, 2, 3, 11])\n"
        "folded: int = 1 and 2 and 3\n"
        "defaulted: str = '' or 'fallback'\n"
        "short: int = 0 and 5\n"
    )

    assert space["counted"] == 5
    assert space["folded"] == 3
    assert space["defaulted"] == "fallback"
    assert space["short"] == 0


def test_f_strings_format_and_convert_values() -> None:
    space = run(
        "name: str = 'verity'\n"
        "count: int = 3\n"
        "padded: str = f'{name}!{count:03d}'\n"
        "quoted: str = f'{name!r}'\n"
        "nested: str = f'{name.upper()}'\n"
    )

    assert space["padded"] == "verity!003"
    assert space["quoted"] == "'verity'"
    assert space["nested"] == "VERITY"


def test_while_loops_support_break_and_continue() -> None:
    space = run(
        "total: int = 0\n"
        "index: int = 0\n"
        "while index < 10:\n"
        "    index += 1\n"
        "    if index % 2:\n"
        "        continue\n"
        "    if index > 6:\n"
        "        break\n"
        "    total += index\n"
    )

    assert space["total"] == 12
    assert space["index"] == 8


def test_for_loops_iterate_strings_dicts_and_ranges() -> None:
    space = run(
        "letters: list[str] = []\n"
        "for letter in 'abc':\n"
        "    letters.append(letter)\n"
        "pairs: dict[str, int] = {}\n"
        "for key, value in {'x': 1, 'y': 2}.items():\n"
        "    pairs[key] = value\n"
        "total: int = 0\n"
        "for number in range(1, 4):\n"
        "    total += number\n"
    )

    assert space["letters"] == ["a", "b", "c"]
    assert space["pairs"] == {"x": 1, "y": 2}
    assert space["total"] == 6


def test_print_reaches_standard_output(capsys: pytest.CaptureFixture) -> None:
    run("print('hello', 2)\n")

    captured = capsys.readouterr()
    assert captured.out == "hello 2\n"



# ---------------------------------------------------------------------------
# Containers and statements
# ---------------------------------------------------------------------------


def test_container_literals_and_subscripts() -> None:
    space = run(
        "values: list[int] = [3, 1, 2]\n"
        "values.sort()\n"
        "head: int = values[0]\n"
        "tail: list[int] = values[1:]\n"
        "last: int = values[-1]\n"
        "pair: tuple[int, str] = (1, 'a')\n"
        "name: str = pair[1]\n"
        "letters: set[str] = {'a', 'b'}\n"
        "letters.add('c')\n"
        "mapping: dict[str, int] = {'x': 1}\n"
        "mapping['y'] = 2\n"
        "mapping['x'] = mapping['x'] + 1\n"
    )

    assert space["values"] == [1, 2, 3]
    assert space["head"] == 1
    assert space["tail"] == [2, 3]
    assert space["last"] == 3
    assert space["name"] == "a"
    assert space["letters"] == {"a", "b", "c"}
    assert space["mapping"] == {"x": 2, "y": 2}


def test_slice_assignment_replaces_a_range() -> None:
    space = run(
        "values: list[int] = [1, 2, 3]\n"
        "values[1:] = [9]\n"
        "count: int = len(values)\n"
    )

    assert space["values"] == [1, 9]
    assert space["count"] == 2


def test_assignment_unpacks_sequences() -> None:
    space = run(
        "first, *rest = [1, 2, 3]\n"
        "left, right = (4, 5)\n"
        "for key, value in {'only': 1}.items():\n"
        "    seen: str = key\n"
    )

    assert space["first"] == 1
    assert space["rest"] == [2, 3]
    assert space["left"] == 4
    assert space["right"] == 5
    assert space["seen"] == "only"


def test_delete_removes_names_subscripts_and_attributes() -> None:
    space = run(
        "class Holder:\n"
        "    pass\n\n"
        "holder: Holder = Holder()\n"
        "holder.value = 1\n"
        "del holder.value\n"
        "mapping: dict[str, int] = {'a': 1}\n"
        "del mapping['a']\n"
        "obsolete: int = 5\n"
        "del obsolete\n"
    )

    assert space["holder"].attrs == {}
    assert space["mapping"] == {}
    assert "obsolete" not in space


def test_calls_forward_starred_arguments() -> None:
    space = run(
        "def add(a: int, b: int, c: int) -> int:\n"
        "    return a + b + c\n\n"
        "items: list[int] = [1, 2, 3]\n"
        "spread: int = add(*items)\n"
        "keywords: dict[str, int] = {'a': 1, 'b': 2, 'c': 3}\n"
        "mapped: int = add(**keywords)\n"
    )

    assert space["spread"] == 6
    assert space["mapped"] == 6


def test_imports_load_standard_library_modules() -> None:
    space = run(
        "import math\n"
        "from math import sqrt\n\n"
        "root: float = math.sqrt(9)\n"
        "direct: float = sqrt(16)\n"
    )

    assert space["root"] == 3.0
    assert space["direct"] == 4.0
    assert space["math"].__name__ == "math"


def test_bare_assert_and_assert_with_a_message() -> None:
    space = run("assert 1 == 1\nassert 2 > 1, 'ordering'\n")

    assert space["__name__"] == "__main__"

    error = crash("assert 1 == 2, 'boom'\n")

    assert isinstance(error, AssertionError)
    assert str(error) == "boom"
    assert notes(error) == ("vm.vty:1: while executing ASSERT in <module>",)


def test_raise_preserves_the_exception_type_and_message() -> None:
    error = crash("value: int = 1\nraise ValueError('nope')\n")

    assert isinstance(error, ValueError)
    assert str(error) == "nope"
    assert notes(error) == ("vm.vty:2: while executing RAISE in <module>",)


def test_starred_displays_extend_lists_tuples_and_dicts() -> None:
    space = run(
        "extras: list[int] = [1, 2]\n"
        "values: list[int] = [0, *extras]\n"
        "pair: tuple[int, ...] = (0, *extras)\n"
        "mapping: dict[str, int] = {'a': 1, **{'b': 2}, 'c': 3}\n"
    )

    assert space["values"] == [0, 1, 2]
    assert space["pair"] == (0, 1, 2)
    assert space["mapping"] == {"a": 1, "b": 2, "c": 3}


def test_augmented_subscript_assignment_and_unary_operators() -> None:
    space = run(
        "values: list[int] = [1, 2]\n"
        "values[0] += 10\n"
        "mapping: dict[str, int] = {'a': 1}\n"
        "mapping['a'] *= 3\n"
        "sign: int = +5\n"
        "flipped: int = ~1\n"
    )

    assert space["values"] == [11, 2]
    assert space["mapping"] == {"a": 3}
    assert space["sign"] == 5
    assert space["flipped"] == -2


def test_del_removes_a_local_binding() -> None:
    space = run(
        "def drop() -> int:\n"
        "    scratch: int = 1\n"
        "    del scratch\n"
        "    return 0\n\n"
        "value: int = drop()\n"
    )

    assert space["value"] == 0



def test_extended_unpacking_collects_the_remainder() -> None:
    space = run(
        "values: list[int] = [1, 2, 3, 4]\n"
        "head, *rest = values\n"
        "first, *middle, last = values\n"
        "size: int = len(middle)\n"
    )

    assert space["head"] == 1
    assert space["rest"] == [2, 3, 4]
    assert space["first"] == 1
    assert space["middle"] == [2, 3]
    assert space["last"] == 4
    assert space["size"] == 2


# ---------------------------------------------------------------------------
# Functions and calls
# ---------------------------------------------------------------------------


def test_defaults_yield_to_keyword_arguments() -> None:
    space = run(
        "def add(first: int, second: int = 10) -> int:\n"
        "    return first + second\n\n"
        "defaulted: int = add(1)\n"
        "keyword: int = add(1, second=2)\n"
        "positional: int = add(1, 3)\n"
    )

    assert space["defaulted"] == 11
    assert space["keyword"] == 3
    assert space["positional"] == 4


def test_keyword_only_parameters_need_their_name() -> None:
    space = run(
        "def scale(value: int, *, factor: int = 2) -> int:\n"
        "    return value * factor\n\n"
        "plain: int = scale(3)\n"
        "scaled: int = scale(3, factor=5)\n"
    )

    assert space["plain"] == 6
    assert space["scaled"] == 15

    error = crash(
        "def scale(value: int, *, factor: int = 2) -> int:\n"
        "    return value * factor\n\n"
        "value: int = scale(3, 5)\n"
    )

    assert isinstance(error, TypeError)
    assert "takes 1 positional argument(s) but 2 were given" in str(error)


def test_varargs_and_kwargs_collect_extra_arguments() -> None:
    space = run(
        "def pack(*args: int, **extras: int) -> int:\n"
        "    return sum(args) + sum(extras.values())\n\n"
        "value: int = pack(1, 2, 3, bonus=4)\n"
    )

    assert space["value"] == 10


def test_functions_return_none_without_a_value() -> None:
    space = run(
        "def noop() -> None:\n"
        "    pass\n\n"
        "result = noop()\n"
    )

    assert space["result"] is None


def test_closures_share_the_enclosing_frame() -> None:
    space = run(
        "def make_counter(start: int):\n"
        "    value: int = start\n"
        "    def bump() -> int:\n"
        "        nonlocal value\n"
        "        value += 1\n"
        "        return value\n"
        "    return bump\n\n"
        "counter = make_counter(10)\n"
        "first: int = counter()\n"
        "second: int = counter()\n"
    )

    assert (space["first"], space["second"]) == (11, 12)


def test_global_declaration_writes_the_module_namespace() -> None:
    space = run(
        "total: int = 0\n\n"
        "def add(step: int) -> None:\n"
        "    global total\n"
        "    total += step\n\n"
        "add(2)\n"
        "add(3)\n"
    )

    assert space["total"] == 5


def test_recursion_uses_the_vm_call_stack() -> None:
    space = run(
        "def factorial(n: int) -> int:\n"
        "    if n <= 1:\n"
        "        return 1\n"
        "    return n * factorial(n - 1)\n\n"
        "value: int = factorial(5)\n"
    )

    assert space["value"] == 120


def test_max_depth_stops_runaway_recursion() -> None:
    error = crash(
        "def loop() -> int:\n    return loop()\n\nvalue: int = loop()\n",
        max_depth=5,
    )

    assert isinstance(error, RecursionError)
    assert "maximum VM call depth (5) exceeded in loop()" in str(error)
    assert notes(error)[-1] == "vm.vty:4: while executing CALL_FUNCTION in <module>"


@pytest.mark.parametrize(
    ("source", "message"),
    [
        (
            "def add(a: int, b: int) -> int:\n    return a + b\n\nvalue: int = add(1, 2, 3)\n",
            "takes 2 positional argument(s) but 3 were given",
        ),
        (
            "def add(a: int, b: int) -> int:\n    return a + b\n\nvalue: int = add(1)\n",
            "missing required positional argument: 'b'",
        ),
        (
            "def add(a: int, b: int) -> int:\n    return a + b\n\nvalue: int = add(1, a=2)\n",
            "got multiple values for argument 'a'",
        ),
        (
            "def add(a: int, b: int) -> int:\n    return a + b\n\nvalue: int = add(1, c=2)\n",
            "got an unexpected keyword argument 'c'",
        ),
    ],
)
def test_argument_binding_errors_are_type_errors(source: str, message: str) -> None:
    error = crash(source)

    assert isinstance(error, TypeError)
    assert message in str(error)
    assert isinstance(error.__notes__[0], str)
    assert "while executing CALL_FUNCTION" in error.__notes__[0]


def test_calling_a_non_callable_raises_a_type_error() -> None:
    error = crash("value: int = 1\nvalue()\n")

    assert isinstance(error, TypeError)
    assert "'int' object is not callable" in str(error)


def test_bound_methods_capture_their_instance() -> None:
    vm = machine(
        "class Counter:\n"
        "    def __init__(self) -> None:\n"
        "        self.value = 0\n\n"
        "    def bump(self) -> int:\n"
        "        self.value = self.value + 1\n"
        "        return self.value\n\n"
        "item: Counter = Counter()\n"
        "method = item.bump\n"
        "first: int = item.bump()\n"
    )
    method = vm.globals["method"]

    assert isinstance(method, BoundMethod)
    assert "bound method bump" in repr(method)
    assert vm.globals["first"] == 1
    assert vm.call(method) == 2


# ---------------------------------------------------------------------------
# Object model
# ---------------------------------------------------------------------------

SHAPES = (
    "class Shape:\n"
    "    sides: int = 0\n\n"
    "    def __init__(self, sides: int) -> None:\n"
    "        self.sides = sides\n\n"
    "    def area(self, scale: int = 1) -> int:\n"
    "        return self.sides * scale\n\n"
    "class Square(Shape):\n"
    "    def __init__(self) -> None:\n"
    "        super().__init__(4)\n\n"
    "shape: Shape = Shape(3)\n"
    "square: Square = Square()\n"
)


def test_class_statement_builds_a_pyclass() -> None:
    space = run(SHAPES)
    shape = space["Shape"]

    assert isinstance(shape, VerityClass)
    assert repr(shape) == "<class Shape>"
    assert shape.name == "Shape"
    assert shape.qualname == "Shape"
    assert shape.bases == ()
    assert shape.mro == (shape,)
    assert sorted(shape.namespace) == ["__init__", "area", "sides"]


def test_inheritance_records_bases_and_mro() -> None:
    space = run(SHAPES)
    shape, square = space["Shape"], space["Square"]

    assert square.bases == (shape,)
    assert square.mro == (square, shape)
    assert sorted(square.namespace) == ["__init__"]


def test_constructor_binds_instance_attributes() -> None:
    space = run(SHAPES)
    square = space["square"]

    assert isinstance(square, VerityInstance)
    assert repr(square) == "<Square object>"
    assert square.cls is space["Square"]
    assert square.attrs == {"sides": 4}


def test_methods_resolve_through_the_mro() -> None:
    space = run(SHAPES + "scaled: int = square.area(2)\n")

    assert space["square"].attrs == {"sides": 4}
    assert space["scaled"] == 8


def test_zero_arg_super_delegates_to_the_base() -> None:
    space = run(
        "class A:\n"
        "    def label(self) -> str:\n"
        "        return 'a'\n\n"
        "class B(A):\n"
        "    def label(self) -> str:\n"
        "        return super().label() + '+b'\n\n"
        "value: str = B().label()\n"
    )

    assert space["value"] == "a+b"


def test_two_arg_super_starts_after_the_named_class() -> None:
    space = run(
        "class A:\n"
        "    def label(self) -> str:\n"
        "        return 'a'\n\n"
        "class B(A):\n"
        "    def label(self) -> str:\n"
        "        return 'b'\n\n"
        "class C(B):\n"
        "    def label(self) -> str:\n"
        "        return 'c'\n\n"
        "overridden: str = C().label()\n"
        "skipped: str = super(B, C()).label()\n"
        "proxy = super(C, B())\n"
    )

    assert space["overridden"] == "c"
    assert space["skipped"] == "a"
    assert isinstance(space["proxy"], VeritySuper)
    assert repr(space["proxy"]) == "<super: C, <B object>>"


def test_class_attributes_are_shared_and_can_be_shadowed() -> None:
    space = run(
        "class Shape:\n"
        "    kind: str = 'poly'\n\n"
        "left: Shape = Shape()\n"
        "right: Shape = Shape()\n"
        "Shape.kind = 'shape'\n"
        "shared: str = left.kind\n"
        "left.kind = 'square'\n"
        "shadowed: str = left.kind\n"
        "untouched: str = right.kind\n"
    )

    assert space["shared"] == "shape"
    assert space["shadowed"] == "square"
    assert space["untouched"] == "shape"


def test_missing_attributes_raise_attribute_error() -> None:
    error = crash(
        "class Box:\n"
        "    pass\n\n"
        "box: Box = Box()\n"
        "value: int = box.nope\n"
    )

    assert isinstance(error, AttributeError)
    assert "has no attribute 'nope'" in str(error)
    assert notes(error) == ("vm.vty:5: while executing LOAD_ATTR in <module>",)


def test_super_without_a_base_reports_the_missing_attribute() -> None:
    error = crash(
        "class Solo:\n"
        "    def label(self) -> str:\n"
        "        return super().label()\n\n"
        "value: str = Solo().label()\n"
    )

    assert isinstance(error, AttributeError)
    assert "'super' object of 'Solo' has no attribute 'label'" in str(error)
    assert notes(error)[0] == "vm.vty:3: while executing LOAD_ATTR in Solo.label"


def test_isinstance_walks_the_mro() -> None:
    space = run(
        SHAPES + "as_shape: bool = isinstance(square, Shape)\n"
        "as_square: bool = isinstance(shape, Square)\n"
        "as_self: bool = isinstance(square, Square)\n"
        "either: bool = isinstance(square, (Square, int))\n"
    )

    # A `VerityClass` is not a host type, so the host `isinstance` would raise for
    # every one of these; the machine answers them from the MRO instead.
    assert space["as_shape"] is True
    assert space["as_square"] is False
    assert space["as_self"] is True
    assert space["either"] is True


def test_isinstance_still_answers_for_host_values() -> None:
    space = run(
        "class Solo:\n"
        "    size: int = 0\n"
        "\n\n"
        "number: bool = isinstance(1, int)\n"
        "text: bool = isinstance('a', int)\n"
        "pair: bool = isinstance('a', (int, str))\n"
        "missing: bool = isinstance(Solo(), int)\n"
    )

    assert space["number"] is True
    assert space["text"] is False
    assert space["pair"] is True
    assert space["missing"] is False


def test_the_vm_can_construct_instances_directly() -> None:
    vm = machine(
        "class Shape:\n"
        "    def __init__(self, sides: int) -> None:\n"
        "        self.sides = sides\n"
    )
    shape = vm.call(vm.globals["Shape"], (3,))

    assert isinstance(shape, VerityInstance)
    assert shape.attrs == {"sides": 3}



def test_functions_expose_their_signature() -> None:
    vm = machine("def add(a: int, b: int = 2) -> int:\n    return a + b\n")
    add = vm.globals["add"]

    assert isinstance(add, Function)
    assert repr(add) == "<function add(a, b=...)>"
    assert add.signature() == "(a, b=...)"
    assert [param.name for param in add.params] == ["a", "b"]
    assert add.defaults == (2,)
    assert add.kw_defaults == {}
    assert add.bind((1,), {}) == {"a": 1, "b": 2}
    assert vm.call(add, (1,), {"b": 5}) == 6


# ---------------------------------------------------------------------------
# Verification surface
# ---------------------------------------------------------------------------

TACTIC_PROGRAM = (
    "@tactic(name='inc')\n"
    "def increment(state: State) -> State:\n"
    "    return State(state.data + 1)\n\n"
    "with verification_scope(name='loop') as scope:\n"
    "    start: State = State(0)\n"
    "    scope.require(start)\n"
    "    goal: State = increment(start)\n"
    "    scope.check(goal)\n"
)


def test_tactic_calls_are_recorded_on_the_machine() -> None:
    vm = machine(TACTIC_PROGRAM)
    calls = vm.tactics

    assert len(calls) == 1
    assert isinstance(calls[0], TacticCall)
    assert calls[0].label == "inc"
    assert calls[0].args[0].data == 0
    assert calls[0].result.data == 1
    assert repr(calls[0]) == "TacticCall('inc', 1 argument(s))"


def test_verification_scopes_record_their_checks() -> None:
    vm = machine(TACTIC_PROGRAM)

    assert len(vm.checks) == 2
    assert [check.required for check in vm.checks] == [True, False]
    assert all(isinstance(check, InvariantCheck) for check in vm.checks)
    assert [check.scope for check in vm.checks] == ["loop", "loop"]
    assert vm.checks[0].violations == ()
    assert vm.checks[1].violations == ()
    assert vm.scopes == []



def test_invariants_are_reported_as_violations() -> None:
    vm = machine(
        "@invariant(name='non_negative')\n"
        "def non_negative(state: State) -> bool:\n"
        "    return state.data >= 0\n\n"
        "with verification_scope(invariants=[non_negative], name='audit') as scope:\n"
        "    scope.check(State(-1, op='neg'))\n"
    )
    check = vm.checks[0]

    assert check.scope == "audit"
    assert check.required is False
    assert len(check.violations) == 1
    assert str(check.violations[0]) == "non_negative: predicate returned False"


def test_strict_scopes_reject_invalid_states() -> None:
    error = crash(
        "@invariant(name='non_negative')\n"
        "def non_negative(state: State) -> bool:\n"
        "    return state.data >= 0\n\n"
        "with verification_scope("
        "invariants=[non_negative], name='strict', strict=True) as scope:\n"
        "    scope.require(State(-1, op='neg'))\n"
    )

    assert isinstance(error, VerityVerificationError)
    assert "verification scope 'strict' rejected state" in str(error)


def test_trace_logs_capture_the_tactic_chain() -> None:
    vm = machine(TACTIC_PROGRAM, trace=True)
    log = vm.trace_log()

    assert log.ops == ("init", "inc")
    assert log.goal_op == "inc"
    assert len(log) == 2
    assert log.path == "vm.vty"
    assert log.is_valid is True
    assert len(log.digest) == 64
    assert log.entries[0].as_dict()["op"] == "init"


def test_trace_log_requires_tracing() -> None:
    vm = machine("value: int = 1\n")

    with pytest.raises(VerityRuntimeError) as error:
        vm.trace_log()

    assert error.value.phase == "runtime"
    assert "tracing is disabled" in str(error.value)


def test_adt_builders_produce_native_values() -> None:
    space = run(
        "present: Option[int] = Some(3)\n"
        "empty: Option[int] = Nothing\n"
        "ok: Result[int, str] = Ok(7)\n"
        "failed: Result[int, str] = Err('bad')\n"
    )

    assert isinstance(space["present"], Option)
    assert space["present"] == Some(3)
    assert space["empty"] is Nothing
    assert repr(space["empty"]) == "Nothing"
    assert isinstance(space["ok"], Result)
    assert space["ok"] == Ok(7)
    assert space["failed"] == Err("bad")


def test_adt_methods_run_inside_the_vm() -> None:
    space = run(
        "present: Option[int] = Some(3)\n"
        "empty: Option[int] = Nothing\n"
        "failed: Result[int, str] = Err('bad')\n\n"
        "has_value: bool = present.is_some\n"
        "is_empty: bool = empty.is_none\n"
        "payload: int = present.unwrap()\n"
        "fallback: int = empty.unwrap_or(0)\n"
        "is_error: bool = failed.is_err\n"
    )

    assert space["has_value"] is True
    assert space["is_empty"] is True
    assert space["payload"] == 3
    assert space["fallback"] == 0
    assert space["is_error"] is True



# ---------------------------------------------------------------------------
# Error reporting and limits
# ---------------------------------------------------------------------------


def test_undefined_names_raise_name_error_with_a_note() -> None:
    error = crash("value: int = missing + 1\n")

    assert isinstance(error, NameError)
    assert "name 'missing' is not defined" in str(error)
    assert notes(error) == ("vm.vty:1: while executing LOAD_NAME in <module>",)


def test_division_by_zero_keeps_the_python_exception() -> None:
    error = crash("value: int = 1 / 0\n")

    assert isinstance(error, ZeroDivisionError)
    assert "division by zero" in str(error)
    assert "while executing BINARY_TRUE_DIVIDE" in notes(error)[0]


def test_unbound_locals_are_reported_before_use() -> None:
    error = crash(
        "def bump() -> int:\n"
        "    total += 1\n"
        "    return total\n\n"
        "value: int = bump()\n"
    )

    assert isinstance(error, UnboundLocalError)
    assert "local variable 'total' is not bound" in str(error)
    assert notes(error)[0] == "vm.vty:2: while executing LOAD_FAST in bump"
    assert notes(error)[1] == "vm.vty:5: while executing CALL_FUNCTION in <module>"


def test_subscript_errors_propagate_from_the_container() -> None:
    with pytest.raises(KeyError):
        run("mapping: dict[str, int] = {'a': 1}\nvalue: int = mapping['b']\n")

    with pytest.raises(IndexError):
        run("values: list[int] = [1]\nvalue: int = values[5]\n")


def test_instructions_run_counts_every_executed_opcode() -> None:
    source = "value: int = 1\n"
    vm = machine(source)

    assert vm.instructions_run == len(compile_source(source, path="vm.vty"))


# ---------------------------------------------------------------------------
# Dispatch and bytecode parity
# ---------------------------------------------------------------------------


def test_every_opcode_has_a_handler() -> None:
    handlers = VerityVM()._handlers

    assert set(handlers) == set(Opcode)
    assert len(handlers) == len(Opcode)


def test_handlers_are_named_after_their_opcode() -> None:
    for opcode, handler in VerityVM()._handlers.items():
        assert handler.__name__ == f"_op_{opcode.value}", opcode


def test_serialised_bytecode_runs_identically() -> None:
    source = (
        "def add(a: int, b: int = 2) -> int:\n"
        "    return a + b\n\n"
        "value: int = add(3)\n"
    )
    code = compile_source(source, path="vm.vty")

    direct = execute_code(code, namespace=namespace())
    restored = execute_code(deserialize(serialize(code)), namespace=namespace())

    assert restored["value"] == 5
    assert restored["value"] == direct["value"]


def test_saved_bytecode_runs_from_disk(tmp_path) -> None:
    source = "value: int = sum([1, 2, 3])\n"
    target = save_code(compile_source(source, path="vm.vty"), tmp_path / "vm.vbc")
    vm = run_code(load_code(target), path=str(target), namespace=namespace())

    assert vm.globals["value"] == 6
    assert vm.path == str(target)


# ---------------------------------------------------------------------------
# Hand-assembled bytecode for opcodes the compiler does not emit yet
# ---------------------------------------------------------------------------


def assemble(*steps: tuple[Opcode, Any], **code: Any) -> CodeObject:
    """Build a module ``CodeObject`` from ``(opcode, arg)`` pairs."""
    code.setdefault("filename", "hand.vty")
    code.setdefault("names", ())
    code.setdefault("consts", ())
    return CodeObject(
        name="<module>",
        instructions=tuple(Instruction(op, arg) for op, arg in steps),
        **code,
    )


def test_set_add_and_set_update_build_a_set_in_place() -> None:
    consts: tuple[Any, ...] = (set(), 1, (2, 3), None)
    code = assemble(
        (Opcode.LOAD_CONST, 0),
        (Opcode.LOAD_CONST, 1),
        (Opcode.SET_ADD, None),
        (Opcode.LOAD_CONST, 2),
        (Opcode.SET_UPDATE, None),
        (Opcode.STORE_NAME, 0),
        (Opcode.LOAD_CONST, 3),
        (Opcode.RETURN_VALUE, None),
        consts=consts,
        names=("tags",),
    )

    space = execute_code(code, namespace=namespace())

    assert space["tags"] == {1, 2, 3}
    assert space["tags"] is consts[0]


def test_jump_if_true_pops_and_branches() -> None:
    def jump(flag: bool) -> dict:
        code = assemble(
            (Opcode.LOAD_CONST, 0),
            (Opcode.JUMP_IF_TRUE, 4),
            (Opcode.LOAD_CONST, 1),
            (Opcode.STORE_NAME, 0),
            (Opcode.LOAD_CONST, 2),
            (Opcode.RETURN_VALUE, None),
            consts=(flag, "ran", None),
            names=("marker",),
        )
        return execute_code(code, namespace=namespace())

    assert "marker" not in jump(True)
    assert jump(False)["marker"] == "ran"


def test_import_star_binds_public_module_names() -> None:
    import math

    code = assemble(
        (Opcode.LOAD_CONST, 0),
        (Opcode.IMPORT_NAME, {"name": "math"}),
        (Opcode.IMPORT_STAR, None),
        (Opcode.LOAD_CONST, 1),
        (Opcode.RETURN_VALUE, None),
        consts=("math", None),
    )

    space = execute_code(code, namespace=namespace())

    assert space["sqrt"] is math.sqrt
    assert space["pi"] == math.pi
    assert space["__name__"] == "__main__"
    assert "__loader__" not in space


def test_adt_test_and_unwrap_work_on_built_containers() -> None:
    def probe(container: Any) -> dict:
        code = assemble(
            (Opcode.LOAD_CONST, 0),
            (Opcode.ADT_TEST, {"variant": "some"}),
            (Opcode.STORE_NAME, 0),
            (Opcode.LOAD_CONST, 0),
            (Opcode.ADT_UNWRAP, {"field": "value"}),
            (Opcode.STORE_NAME, 1),
            (Opcode.LOAD_CONST, 1),
            (Opcode.RETURN_VALUE, None),
            consts=(container, None),
            names=("flag", "payload"),
        )
        return execute_code(code, namespace=namespace())

    some = probe(Some(7))

    assert some["flag"] is True
    assert some["payload"] == 7
    assert probe(Ok(3))["payload"] == 3
    assert probe(Err("boom"))["payload"] == "boom"
    empty = assemble(
        (Opcode.LOAD_CONST, 0),
        (Opcode.ADT_TEST, {"variant": "nothing"}),
        (Opcode.STORE_NAME, 0),
        (Opcode.LOAD_CONST, 1),
        (Opcode.RETURN_VALUE, None),
        consts=(Nothing, None),
        names=("flag",),
    )
    failed = assemble(
        (Opcode.LOAD_CONST, 0),
        (Opcode.ADT_TEST, {"variant": "err"}),
        (Opcode.STORE_NAME, 0),
        (Opcode.LOAD_CONST, 1),
        (Opcode.RETURN_VALUE, None),
        consts=(Err("boom"), None),
        names=("flag",),
    )

    assert execute_code(empty, namespace=namespace())["flag"] is True
    assert execute_code(failed, namespace=namespace())["flag"] is True


def test_adt_unwrap_reports_nothing_and_missing_payloads() -> None:
    class Bare:
        pass

    def unwrap(container: Any) -> Any:
        code = assemble(
            (Opcode.LOAD_CONST, 0),
            (Opcode.ADT_UNWRAP, {"field": "value"}),
            (Opcode.STORE_NAME, 0),
            (Opcode.LOAD_CONST, 1),
            (Opcode.RETURN_VALUE, None),
            consts=(container, None),
            names=("payload",),
        )
        return execute_code(code, namespace=namespace())

    with pytest.raises(VerityRuntimeError, match="cannot unwrap Nothing"):
        unwrap(Nothing)
    with pytest.raises(VerityRuntimeError, match="has no payload 'value'"):
        unwrap(Bare())


