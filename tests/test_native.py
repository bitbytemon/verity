"""Tests for the native C99 backend (:mod:`verity.native`).

The backend is tested in two layers:

* **Lowering** -- the generated C text, the runtime header, and the refusals for
  constructs that have no native representation.  These tests need no compiler.
* **Differential execution** -- each module is run twice, once on the bytecode
  virtual machine and once as a native binary, and the two must agree on stdout
  and exit status.  These tests skip when the host has no C compiler.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from verity.ast import VerityType
from verity.checker import CheckResult, check_source
from verity.native import (
    RUNTIME_HEADER,
    CProgram,
    NativeError,
    build_program,
    compile_result_to_c,
    compile_source_to_c,
    discover_compiler,
    run_executable,
    write_runtime_header,
)
from verity.native.model import (
    RecordField,
    RecordRegistry,
    RecordType,
    TypeRegistry,
    ctype,
    dict_types,
    is_native_type,
    item_is_orderable,
    item_kind,
    list_element,
    native_type,
    tuple_element,
    zero_expression,
)
from verity.native.toolchain import ToolchainError
from verity.primitives import NATIVE_PRIMITIVES
from verity.runner import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, execute, main

#: Exit status a native trap uses (``VRT_EXIT_TRAP`` in the runtime header).
TRAP_EXIT = 70


def _is_windows() -> bool:
    """``True`` on Windows, where built executables carry ``.exe``."""
    return os.name == "nt"


def _text(captured: str) -> str:
    """Normalise captured output, which is CRLF-translated on Windows."""
    return captured.replace("\r\n", "\n")


def write(tmp_path: Path, name: str, text: str) -> Path:
    """Write ``text`` to ``tmp_path / name`` (creating parents) and return it."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.lstrip("\n"), encoding="utf-8")
    return path


def checked(source: str) -> CheckResult:
    """Check ``source`` and assert that it verifies."""
    result = check_source(source, path="module.vty")
    assert result.ok, [str(item) for item in result.diagnostics]
    return result


def emulate(source: str) -> tuple[int, str]:
    """Run ``source`` on the virtual machine and capture ``(exit, stdout)``."""
    result = checked(source)
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        status = execute(result)
    return status, buffer.getvalue()


def build_native(
    source: str, directory: Path, compiler, name: str = "program"
) -> Path:
    """Lower ``source`` to C and build it, returning the executable path."""
    program = compile_source_to_c(source, path="module.vty")
    return build_program(
        program, compiler=compiler, directory=directory, name=name
    )


def execute_native(source: str, directory: Path, compiler) -> tuple[int, str]:
    """Build ``source`` natively, run it and capture ``(exit, stdout)``."""
    executable = build_native(source, directory, compiler)
    completed = run_executable(executable)
    return completed.returncode, completed.stdout


@pytest.fixture(scope="session")
def compiler():
    """A usable host C compiler, or a skip when the machine has none."""
    host = discover_compiler()
    if host is None:
        pytest.skip("no C compiler available (set VERITY_CC to enable)")
    return host


# ---------------------------------------------------------------------------
# Lowering
# ---------------------------------------------------------------------------


def test_generated_unit_has_the_expected_shape():
    program = compile_source_to_c(
        """
def add(a: int, b: int) -> int:
    return a + b


print(add(2, 3))
""",
        path="module.vty",
    )
    assert isinstance(program, CProgram)
    assert program.path == "module.vty"
    assert program.functions == 1
    assert program.adts == 0
    assert program.lines > 15
    assert len(program.digest) == 64
    assert '#include "verity_runtime.h"' in program.source
    assert "verity_int verity_fn_add(verity_int v_a, verity_int v_b)" in program.source
    assert "int main(void)" in program.source
    assert str(program) == program.source
    assert len(program) == program.lines


def test_declarations_precede_uses():
    program = compile_source_to_c(
        """
LIMIT: int = 3


def clamp(value: int) -> int:
    if value > LIMIT:
        return LIMIT
    return value


print(clamp(9))
""",
        path="module.vty",
    )
    text = program.source
    assert text.index("verity_int g_LIMIT") < text.index("verity_fn_clamp(")
    assert text.index("verity_int verity_fn_clamp(verity_int v_value);") < text.index(
        "int main(void)"
    )
    assert text.index("int main(void)") < len(text)


def test_runtime_header_is_materialised(tmp_path: Path):
    written = write_runtime_header(tmp_path)
    assert written.name == RUNTIME_HEADER
    text = written.read_text(encoding="utf-8")
    assert "VRT_RUNTIME_H" in text
    assert "VRT_EXIT_TRAP 70" in text
    assert "verity_print_str" in text


def test_option_and_result_become_tagged_unions():
    program = compile_source_to_c(
        """
def maybe(flag: bool) -> Option[int]:
    if flag:
        return Some(1)
    return Nothing


def divide(a: int, b: int) -> Result[int, str]:
    if b == 0:
        return Err("division by zero")
    return Ok(a // b)


value: Option[int] = maybe(True)
print(value.unwrap())
print(divide(7, 2).value)
""",
        path="module.vty",
    )
    text = program.source
    assert program.adts == 2
    assert "verity_Option_int" in text
    assert "verity_Result_int_str" in text
    assert "verity_is_some_Option_int" in text
    assert "verity_unwrap_or_Option_int" in text
    assert "verity_unwrap_error_Result_int_str" in text
    # The typedef block must be complete before the prototypes that use it.
    assert text.index("typedef struct verity_Option_int") < text.index(
        "verity_fn_divide"
    )


def test_list_types_get_their_own_runtime_helpers():
    program = compile_source_to_c(
        """
def total(xs: list[int]) -> int:
    acc: int = 0
    for x in xs:
        acc += x
    return acc


names: list[str] = ["a", "b"]
print(total([1, 2]), names)
""",
        path="module.vty",
    )
    text = program.source
    assert "typedef struct verity_list_int {" in text
    assert "verity_list_int_push(" in text
    assert "verity_list_int_len(" in text
    assert "verity_list_int_text(" in text
    assert "verity_list_str_equal(" in text
    # Every helper is declared before the body that calls it.
    assert text.index("verity_list_int_get(") < text.index("int main(void)")
    assert text.index("verity_list_str_text(") < text.index("int main(void)")


def test_list_types_are_declared_before_algebraic_types():
    program = compile_source_to_c(
        """
def maybe(flag: bool) -> Option[int]:
    if flag:
        return Some(1)
    return Nothing


value: Option[int] = maybe(True)
xs: list[int] = [1, 2]
print(value.unwrap(), xs)
""",
        path="module.vty",
    )
    text = program.source
    assert "typedef struct verity_list_int {" in text
    assert "typedef struct verity_Option_int {" in text
    # A list payload is spelled with `c_name`, so lists come first.
    assert text.index("typedef struct verity_list_int {") < text.index(
        "typedef struct verity_Option_int {"
    )


def test_list_handles_share_the_list_they_name():
    program = compile_source_to_c(
        """
xs: list[int] = [1]
alias: list[int] = xs
alias.append(2)
print(xs, len(xs))
""",
        path="module.vty",
    )
    text = program.source
    assert "g_alias = g_xs;" in text
    assert "verity_list_int_push(g_alias, 2)" in text
    assert "verity_list_int_len(g_xs)" in text


def test_dict_types_get_their_own_runtime_helpers():
    program = compile_source_to_c(
        """
def tally(words: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for word in words:
        counts[word] = counts.get(word, 0) + 1
    return counts


print(tally(["a", "b", "a"]))
""",
        path="module.vty",
    )
    text = program.source
    assert program.dicts == 1
    assert "typedef struct verity_dict_str_int {" in text
    assert "verity_dict_str_int_new(" in text
    assert "verity_dict_str_int_get(" in text
    assert "verity_dict_str_int_set(" in text
    assert "verity_dict_str_int_len(" in text
    assert "verity_dict_str_int_text(" in text
    # Every helper is declared before the body that calls it.
    assert text.index("verity_dict_str_int_get(") < text.index("int main(void)")
    assert text.index("verity_dict_str_int_text(") < text.index("int main(void)")


def test_dict_types_are_declared_before_algebraic_types():
    program = compile_source_to_c(
        """
def maybe(flag: bool) -> Option[int]:
    if flag:
        return Some(1)
    return Nothing


counts: dict[str, int] = {"a": 1}
value: Option[int] = maybe(True)
print(value.unwrap(), counts)
""",
        path="module.vty",
    )
    text = program.source
    assert "typedef struct verity_dict_str_int {" in text
    assert "typedef struct verity_Option_int {" in text
    assert text.index("typedef struct verity_dict_str_int {") < text.index(
        "typedef struct verity_Option_int {"
    )


def test_dict_handles_share_the_dict_they_name():
    program = compile_source_to_c(
        """
counts: dict[str, int] = {"a": 1}
alias: dict[str, int] = counts
alias["b"] = 2
print(counts, len(counts))
""",
        path="module.vty",
    )
    text = program.source
    assert "g_alias = g_counts;" in text
    assert "verity_dict_str_int_set(g_alias," in text
    assert "verity_dict_str_int_len(g_counts)" in text


def test_runtime_header_declares_the_dict_storage(tmp_path: Path):
    written = write_runtime_header(tmp_path)
    text = written.read_text(encoding="utf-8")
    assert "typedef struct verity__dict {" in text
    assert "verity__dict_find" in text
    assert "verity__dict_merge" in text
    assert "VRT_RUNTIME_VERSION 7" in text


def test_runtime_header_declares_the_tuple_type(tmp_path: Path):
    written = write_runtime_header(tmp_path)
    text = written.read_text(encoding="utf-8")
    # A tuple is a struct over the sequence handle, so a list and a tuple are
    # different C types even though both name the same table.
    assert "typedef struct verity_tuple {" in text
    assert "verity_int handle;" in text
    assert "verity_tuple_of(" in text
    assert "verity_tuple_contains(" in text
    assert "verity_tuple_index(" in text
    # The sequence family gains the membership test the tuples build on.
    assert "verity_seq_contains(" in text
    # A tuple is read-only: there is no helper that writes one item.
    assert "verity_tuple_set(" not in text


def test_runtime_header_declares_the_record_storage(tmp_path: Path):
    written = write_runtime_header(tmp_path)
    text = written.read_text(encoding="utf-8")
    assert "typedef struct verity__record {" in text
    assert "verity__record_new" in text
    assert "verity__record_bytes" in text
    assert "record handle is not live" in text


def test_classes_become_records_with_field_accessors():
    program = compile_source_to_c(
        """
class Counter:
    count: int = 0

    def __init__(self, count: int) -> None:
        self.count = count

    def bump(self) -> int:
        self.count += 1
        return self.count


counter: Counter = Counter(1)
print(counter.bump())
""",
        path="module.vty",
    )
    text = program.source
    assert program.records == 1
    # The value is one handle, and the fields live behind it.
    assert "typedef struct verity_Counter {" in text
    assert "typedef struct verity__Counter_data {" in text
    assert "verity_int handle;           /* 1-based index into the record table */" in text
    # One accessor pair per field, plus identity and the VM's rendering.
    assert "verity_Counter_get_count(verity_Counter value)" in text
    assert "verity_Counter_set_count(verity_Counter value, verity_int item)" in text
    assert "verity_Counter_equal(verity_Counter left, verity_Counter right)" in text
    assert 'return "<Counter object>";' in text
    # `__init__` and every method are plain C functions taking `self` first.
    assert "static verity_unit verity_fn_Counter___init__(verity_Counter v_self, verity_int v_count)" in text
    assert "static verity_int verity_fn_Counter_bump(verity_Counter v_self)" in text
    assert "verity_t1 = verity_Counter_new();" in text
    assert "verity_fn_Counter___init__(verity_t1, 1);" in text
    # The type must be complete before the body that uses it.
    assert text.index("typedef struct verity__Counter_data {") < text.index("int main(void)")


def test_record_handles_precede_containers_and_unions():
    program = compile_source_to_c(
        """
class Report:
    title: str
    totals: list[int]
    counts: dict[str, int]
    maybe: Option[int]

    def __init__(self, title: str) -> None:
        self.title = title
        self.totals = []
        self.counts = {}
        self.maybe = Nothing


report: Report = Report("x")
print(report.title, report.maybe.unwrap_or(-1))
""",
        path="module.vty",
    )
    text = program.source
    # A record is one integer, so its handle struct comes before the containers
    # and unions its *fields* name; the field struct comes after them.
    handle = text.index("typedef struct verity_Report {")
    assert handle < text.index("typedef struct verity_list_int {")
    assert handle < text.index("typedef struct verity_dict_str_int {")
    assert handle < text.index("typedef struct verity_Option_int {")
    assert text.index("typedef struct verity_Option_int {") < text.index(
        "typedef struct verity__Report_data {"
    )
    assert "verity_list_int totals;" in text
    assert "verity_dict_str_int counts;" in text
    assert "verity_Option_int maybe;" in text


def test_record_handles_share_the_record_they_name():
    program = compile_source_to_c(
        """
class Box:
    size: int

    def __init__(self, size: int) -> None:
        self.size = size

    def grow(self, by: int) -> None:
        self.size += by


one: Box = Box(1)
alias: Box = one
alias.grow(2)
print(one.size, alias.size)
""",
        path="module.vty",
    )
    text = program.source
    # Assigning a record copies the handle, so both names see one instance.
    assert "g_alias = g_one;" in text
    assert "verity_fn_Box_grow(g_alias, 2)" in text
    # A method reaches its instance through the same accessors a caller uses.
    assert "verity_Box_get_size(" in text
    assert "verity_Box_set_size(" in text
    assert "verity_Box_get_size(g_one)" in text


def test_record_field_defaults_are_applied_by_the_allocator():
    program = compile_source_to_c(
        """
class Counter:
    count: int = 7
    label: str = "none"

    def bump(self) -> None:
        self.count += 1


counter: Counter = Counter()
counter.bump()
print(counter.count, counter.label)
""",
        path="module.vty",
    )
    text = program.source
    assert "fields->count = 7;" in text
    assert "fields->verity__set_count = 1u;" in text
    assert 'fields->label = "none";' in text


def test_declared_record_starts_unbound():
    program = compile_source_to_c(
        """
class Box:
    size: int


box: Box
box.size = 1
""",
        path="module.vty",
    )
    text = program.source
    assert "g_box = verity_Box_unset();" in text


def test_scalar_types_map_to_runtime_typedefs():
    assert native_type(VerityType("int")).name == "int"
    assert ctype(VerityType("int")) == "verity_int"
    assert ctype(VerityType("float")) == "verity_float"
    assert ctype(VerityType("bool")) == "verity_bool"
    assert ctype(VerityType("str")) == "verity_str"
    assert ctype(VerityType("None")) == "verity_unit"
    assert ctype(VerityType("Option", (VerityType("int"),))) == "verity_Option_int"
    assert (
        ctype(VerityType("Result", (VerityType("int"), VerityType("str"))))
        == "verity_Result_int_str"
    )


def test_record_types_are_spelled_by_the_registry():
    registry = TypeRegistry()
    record = RecordType(
        "Point",
        (RecordField("x", VerityType("int")), RecordField("y", VerityType("int"), "0")),
    )
    registry.records.declare(record)

    assert ctype(VerityType("Point"), registry) == "verity_Point"
    assert zero_expression(VerityType("Point"), registry) == "verity_Point_unset()"
    # The model cannot know which names a unit declares, so a class is native
    # only through the backend's own check; the registry spells it either way.
    assert is_native_type(VerityType("Point")) is False
    text = registry.definitions()
    assert "typedef struct verity__Point_data {" in text
    assert "verity_int x;" in text
    assert "fields->y = 0;" in text


def test_unrepresentable_types_are_refused():
    with pytest.raises(NativeError) as caught:
        native_type(VerityType("set", (VerityType("int"),)))
    assert "cannot be lowered to native code" in str(caught.value)
    assert "dict[str, T]" in str(caught.value)


def test_native_tuple_types_are_representable():
    element = VerityType("int")
    items = VerityType("tuple", (element,))

    assert tuple_element(items) == element
    assert is_native_type(items)
    assert ctype(items) == "verity_tuple_int"
    # A native tuple is homogeneous, so only `tuple[T, ...]` has a spelling.
    assert tuple_element(VerityType("tuple", (VerityType("str"), VerityType("int")))) is None
    assert tuple_element(VerityType("tuple")) is None
    assert is_native_type(VerityType("tuple", (VerityType("set"),))) is False
    # A tuple of containers is one sequence of handles, like a list of them.
    nested = VerityType("tuple", (VerityType("list", (element,)),))
    assert tuple_element(nested) == VerityType("list", (element,))
    assert ctype(nested) == "verity_tuple_list_int"
    # The inner tuple must itself be one native item type.
    assert tuple_element(VerityType("tuple", (VerityType("tuple", (VerityType("int"), VerityType("int"))),))) is None


def test_tuple_registry_emits_only_the_read_side():
    registry = TypeRegistry()
    items = VerityType("tuple", (VerityType("int"),))

    assert ctype(items, registry) == "verity_tuple_int"
    assert zero_expression(items, registry) == "verity_tuple_int_new()"
    text = registry.definitions()
    assert "typedef struct verity_tuple_int {" in text
    for helper in ("_new", "_len", "_get", "_push", "_slice", "_equal", "_text"):
        assert f"verity_tuple_int{helper}(" in text
    # A tuple never mutates, so the list-only helpers are not emitted for it.
    for helper in ("_set", "_insert", "_pop", "_remove", "_sort", "_reverse"):
        assert f"verity_tuple_int{helper}(" not in text
    # `repr` of a one-item tuple keeps the comma that makes it a tuple.
    assert 'verity_buf_append(buffer, "(");' in text
    assert 'verity_buf_append(buffer, ",");' in text


def test_tuple_display_lowers_to_its_own_handle_struct():
    program = compile_source_to_c(
        """
items: tuple[int, ...] = (1, 2)
print(items, len(items), items[0])
""",
        path="module.vty",
    )

    assert program.tuples == 1
    assert "verity_tuple_int_new()" in program.source
    # The tuple is not a list: nothing in the unit mentions the list helpers.
    assert "verity_list_int" not in program.source


def test_tuple_count_and_index_lower_to_the_read_helpers():
    program = compile_source_to_c(
        """
items: tuple[int, ...] = (1, 2, 2)
print(items.count(2), items.index(1))
""",
        path="module.vty",
    )

    assert "verity_tuple_int_count(" in program.source
    assert "verity_tuple_int_index(" in program.source


def test_container_items_come_from_the_same_table():
    ints = VerityType("list", (VerityType("int"),))
    kind = item_kind(ints)

    assert kind is not None
    assert kind.spelling == "verity_list_int"
    assert kind.equal("a", "b") == "verity_list_int_equal(a, b)"
    assert kind.render("a") == "verity_list_int_text(a)"
    # The runtime orders scalars only, so a container item has no comparator.
    assert kind.before is None
    assert item_is_orderable(ints) is False
    assert item_is_orderable(VerityType("int")) is True
    # A union is not one fixed-size value, so it is not an item type.
    assert item_kind(VerityType("Option", (VerityType("int"),))) is None
    assert item_kind(VerityType("list")) is None


def test_nested_containers_are_declared_inner_first():
    program = compile_source_to_c(
        """
grid: list[list[int]] = [[1]]
levels: tuple[tuple[str, ...], ...] = (("a",),)
groups: tuple[list[int], ...] = ([1],)
buckets: dict[str, list[int]] = {"a": [1]}
""",
        path="module.vty",
    )

    order = [
        "typedef struct verity_list_int {",
        "typedef struct verity_list_list_int {",
        "typedef struct verity_tuple_str {",
        "typedef struct verity_tuple_tuple_str {",
        "typedef struct verity_tuple_list_int {",
        "typedef struct verity_dict_str_list_int {",
    ]
    positions = [program.source.index(block) for block in order]
    assert positions == sorted(positions)
    # Each container still gets exactly one declaration of its own.
    assert program.source.count("typedef struct verity_list_int {") == 1


def test_nested_list_display_takes_its_item_type_from_the_annotation():
    program = compile_source_to_c(
        """
mixed: list[list[str]] = [["a"], []]
print(mixed)
""",
        path="module.vty",
    )

    # The empty inner display is typed by the annotation, not inferred.
    assert "verity_list_list_str_new()" in program.source
    assert "verity_list_str_new()" in program.source



def test_parameter_defaults_are_inlined_at_the_call_site():
    program = compile_source_to_c(
        """
def greet(name: str, greeting: str = "hello", times: int = 1) -> str:
    return greeting + " " + name


print(greet("verity"))
print(greet(name="verity", greeting="hi"))
""",
        path="module.vty",
    )
    text = program.source
    # A parameter with a default is still one C parameter; the default is a
    # literal, so writing it at the call site is what Python's single evaluation
    # of the default amounts to.
    assert (
        "static verity_str verity_fn_greet(verity_str v_name, verity_str v_greeting, "
        "verity_int v_times)" in text
    )
    assert 'verity_fn_greet("verity", "hello", 1)' in text
    # Keywords are matched by name, so the C call lists parameters in order.
    assert 'verity_fn_greet("verity", "hi", 1)' in text


def test_constructor_and_method_defaults_reach_the_runner():
    program = compile_source_to_c(
        """
class Box:
    size: int = 0

    def __init__(self, size: int = 5, step: int = 2) -> None:
        self.size = size + step

    def bump(self, amount: int = 1) -> int:
        self.size += amount
        return self.size


box: Box = Box()
print(box.size, box.bump(), box.bump(amount=4))
print(Box(1, 2).size)
""",
        path="module.vty",
    )
    text = program.source
    # `__init__` keeps `self` first, so its defaults are the trailing slots.
    assert (
        "static verity_unit verity_fn_Box___init__(verity_Box v_self, verity_int v_size, "
        "verity_int v_step)" in text
    )
    assert "verity_fn_Box___init__(verity_t1, 5, 2);" in text
    assert "verity_fn_Box_bump(g_box, 1)" in text
    assert "verity_fn_Box_bump(g_box, 4)" in text
    assert "verity_fn_Box___init__(verity_t5, 1, 2);" in text


def test_static_methods_take_no_receiver():
    program = compile_source_to_c(
        """
class Box:
    size: int = 0

    @staticmethod
    def origin(step: int = 1) -> int:
        return step - 1

    def grow(self, by: int) -> None:
        self.size += by


box: Box = Box()
print(Box.origin(), box.origin(step=3), box.size)
""",
        path="module.vty",
    )
    text = program.source
    # No `self`, so the lowered signature starts with the first real parameter.
    assert "static verity_int verity_fn_Box_origin(verity_int v_step);" in text
    assert "static verity_int verity_fn_Box_origin(verity_int v_step) {" in text
    # `Class.m()` and `instance.m()` both reach the same function; the instance
    # spelling evaluates the receiver and then drops it.
    assert "verity_fn_Box_origin(1)" in text
    assert "verity_fn_Box_origin(3)" in text
    # The instance method is unchanged: it still takes its receiver first.
    assert "static verity_unit verity_fn_Box_grow(verity_Box v_self, verity_int v_by)" in text


def test_global_statements_write_the_module_value():
    program = compile_source_to_c(
        """
COUNT: int = 0


def bump(by: int = 1) -> None:
    global COUNT
    COUNT += by


bump()
bump(2)
print(COUNT)
""",
        path="module.vty",
    )
    text = program.source
    # The statement leaves a trace, and the assignment lands on the module value
    # rather than on a local of the same name.
    assert "/* global COUNT */" in text
    assert "g_COUNT = (g_COUNT + v_by);" in text
    assert "v_COUNT" not in text


def test_a_local_assignment_shadows_the_module_value():
    program = compile_source_to_c(
        """
x: int = 1


def shadow() -> int:
    x: int = 5
    return x


def touch() -> int:
    global x
    x = 9
    return x


print(shadow(), x)
print(touch(), x)
""",
        path="module.vty",
    )
    text = program.source
    # A function that assigns `x` gets a local of its own, while `global x`
    # writes the module value.
    assert "verity_int v_x;" in text
    assert "v_x = 5;" in text
    assert "g_x = 9;" in text
    assert "verity_t2 = g_x;" in text


def test_records_are_container_items():
    records = RecordRegistry()
    records.declare(
        RecordType("Point", (RecordField("x", VerityType("int")),))
    )
    point = VerityType("Point")

    kind = item_kind(point, records)
    assert kind is not None
    # The item is the same handle a `Point` variable is, so no boxing appears.
    assert kind.spelling == "verity_Point"
    # Identity `==` and `<Point object>` are the record's own helpers.
    assert kind.equal("a", "b") == "verity_Point_equal(a, b)"
    assert kind.render("a") == "verity_Point_text(a)"
    # The runtime has no comparator for an instance, so `sort()` is refused
    # instead of being lowered onto one that does not exist.
    assert kind.before is None
    assert item_is_orderable(point, records) is False
    # Without the unit's records the name says nothing, so nothing is accepted.
    assert item_kind(point) is None


def test_containers_of_records_are_representable():
    registry = TypeRegistry()
    registry.records.declare(
        RecordType("Point", (RecordField("x", VerityType("int")),))
    )
    records = registry.records
    point = VerityType("Point")
    items = VerityType("list", (point,))
    pairs = VerityType("tuple", (point,))
    table = VerityType("dict", (VerityType("str"), point))

    assert is_native_type(point, records) is True
    assert list_element(items, records) == point
    assert tuple_element(pairs, records) == point
    assert dict_types(table, records) == (VerityType("str"), point)
    assert native_type(items, records=records) == items
    assert ctype(items, registry) == "verity_list_Point"
    # A class name is only native through the unit's records: the same
    # annotation is refused when the model is asked on its own.
    assert is_native_type(items) is False
    with pytest.raises(NativeError):
        native_type(items)


def test_a_container_of_instances_calls_the_record_helpers():
    program = compile_source_to_c(
        """
class Point:
    x: int = 0


points: list[Point] = []
point: Point = Point()
points.append(point)
print(len(points), points[0])
""",
        path="module.vty",
    )
    text = program.source
    # The list is one handle table of `verity_Point` items, like a list of strings.
    assert "typedef struct verity_list_Point {" in text
    assert "verity__list_new(sizeof(verity_Point))" in text
    for helper in ("_len", "_get", "_set", "_push", "_equal", "_text"):
        assert f"verity_list_Point{helper}(" in text
    # The container is declared before the records (a record's fields may be
    # containers), so the two helpers it calls are forward declared first.
    prototype = text.index(
        "static inline verity_bool verity_Point_equal(verity_Point left, verity_Point right);"
    )
    definition = text.index(
        "static inline verity_bool verity_Point_equal(verity_Point left, verity_Point right) {"
    )
    assert prototype < text.index("typedef struct verity_list_Point {")
    assert prototype < definition
    assert text.index("verity_Point_text(verity_Point value);") < text.index(
        "verity_list_Point_text("
    )
    # Nothing orders an instance, so no comparator and no sorter are emitted.
    assert "verity__order_Point" not in text
    assert "verity_list_Point_sort(" not in text


def test_dicts_and_tuples_of_instances_get_their_own_helpers():
    program = compile_source_to_c(
        """
class Point:
    x: int = 0


point: Point = Point()
points: dict[str, Point] = {"a": point}
pair: tuple[Point, ...] = (point,)
print(points["a"], pair[0])
""",
        path="module.vty",
    )
    text = program.source
    assert "typedef struct verity_dict_str_Point {" in text
    assert "typedef struct verity_tuple_Point {" in text
    assert "verity_dict_str_Point_set(" in text
    assert "verity_tuple_Point_get(" in text
    # `repr` of an instance is the record's own rendering, in either container.
    assert "verity_Point_text(" in text
    assert "verity_dict_str_Point_text(" in text
    assert "verity_tuple_Point_text(" in text


def test_native_dict_types_are_representable():
    assert dict_types(VerityType("dict", (VerityType("str"), VerityType("int")))) is not None
    assert is_native_type(
        VerityType("dict", (VerityType("str"), VerityType("float")))
    )
    # A native dict is keyed by str, and its values may be containers.
    assert dict_types(VerityType("dict", (VerityType("int"), VerityType("int")))) is None
    nested = VerityType("dict", (VerityType("str"), VerityType("list", (VerityType("int"),))))
    assert dict_types(nested) == (VerityType("str"), VerityType("list", (VerityType("int"),)))
    assert ctype(nested) == "verity_dict_str_list_int"
    # The value still has to be one native item type.
    assert dict_types(
        VerityType("dict", (VerityType("str"), VerityType("Option", (VerityType("int"),))))
    ) is None


@pytest.mark.parametrize(
    "source, expected",
    [
        (
            """
def outer() -> int:
    def inner() -> int:
        return 1
    return inner()
""",
            "nested functions",
        ),
        (
            """
class Point(Node):
    x: int
""",
            "class inheritance cannot be lowered to native code",
        ),
        (
            """
class Box:
    size: int

    @property
    def label(self) -> str:
        return "box"
""",
            "cannot be lowered to native code; @property",
        ),
        (
            """
class Box:
    size: int

    def __repr__(self) -> str:
        return "box"
""",
            "only __init__ is honoured",
        ),
        (
            """
class Box:
    size: int

    def __init__(self, size: int) -> int:
        return size
""",
            "must return None; a constructor returns its instance",
        ),
        (
            """
class Box:
    size: int

    def grow(amount: int) -> None:
        return None
""",
            "must take its instance as the first parameter",
        ),
        (
            """
class Counter:
    names: list[str] = []

    def remember(self, name: str) -> None:
        self.names.append(name)
""",
            "must be a literal or `Nothing`",
        ),
        (
            """
class Point:
    x = 1
""",
            "a class field needs a type annotation",
        ),
        (
            """
class Point:
    x: int


point: Point = Point()
print(point.y)
""",
            "Point has no field 'y' in native code",
        ),
        (
            """
class Point:
    x: int

    def grow(self) -> None:
        self.x += 1


point: Point = Point()
print(point.x())
""",
            "Point.x is a field, not a method",
        ),
        (
            """
class Point:
    x: int

    def grow(self) -> None:
        self.x += 1


point: Point = Point()
moved = point.grow
""",
            "a bound method cannot be lowered to native code",
        ),
        (
            """
class Point:
    x: int


print(Point)
""",
            "first-class use of class 'Point'",
        ),
        (
            """
def add(a: int, b: int) -> int:
    return a + b


extra: dict[str, int] = {"a": 1, "b": 2}
print(add(**extra))
""",
            "`**` unpacking cannot be lowered to native code",
        ),
        (
            """
def add(a: int, b: int) -> int:
    return a + b


extra: list[int] = [1, 2]
print(add(*extra))
""",
            "`*` unpacking cannot be lowered to native code",
        ),
        (
            """
def add(a: int, b: int) -> int:
    return a + b


print(add(1, c=2))
""",
            "add() has no parameter 'c'",
        ),
        (
            """
def add(a: int, b: int) -> int:
    return a + b


print(add(1, a=2))
""",
            "add() got multiple values for argument 'a'",
        ),
        (
            """
def greet(name: str, greeting: str = "hi") -> str:
    return greeting + " " + name


print(greet(greeting="yo"))
""",
            "greet() needs a value for 'name'; it has no default",
        ),
        (
            """
def clamp(value: int, /) -> int:
    return value


print(clamp(value=1))
""",
            "clamp() does not accept 'value' as a keyword; the parameter is "
            "positional-only",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
print(counts.get("b", default=0))
""",
            "get() takes its arguments positionally in native code",
        ),
        (
            """
class Point:
    x: int

    def __init__(self, x: int) -> None:
        self.x = x


point: Point = Point()
""",
            "Point() takes 1 argument(s) but 0 were given",
        ),
        (
            """
flag: bool = True
if flag:
    class Point:
        x: int
""",
            "a class defined inside a block cannot be lowered to native code",
        ),
        (
            """
class Point:
    x: int


one: Point = Point()
two: Point = Point()
print(one < two)
""",
            "instances compare with `==`/`!=`",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
counts.size = 1
""",
            "only a class instance has native fields",
        ),
        (
            """
def risky(value: int) -> int:
    try:
        return value
    except Exception:
        return 0
""",
            "`try`/`except`",
        ),
        (
            """
def fail() -> int:
    raise ValueError("no")
""",
            "`raise`",
        ),
        (
            """
double = lambda value: value
""",
            "`lambda`",
        ),
        (
            """
values: list = []
""",
            "type list cannot be lowered to native code",
        ),
        (
            """
items: int = 0
for item in items:
    print(item)
""",
            "only iterates over range(...)",
        ),
        (
            """
xs: list[list[int]] = []
xs.sort()
""",
            "list.sort() cannot be lowered to native code for list[list[int]]",
        ),
        (
            """
xs: list[list] = []
""",
            "list[list] cannot be lowered to native code",
        ),
        (
            """
items: tuple = (1, 2)
""",
            "type tuple cannot be lowered to native code",
        ),
        (
            """
nested: tuple[tuple[str, int], ...] = (("a", 1),)
""",
            "tuple[tuple[str, int], ...] cannot be lowered to native code",
        ),
        (
            """
items = ()
""",
            "an empty tuple display needs an annotated tuple type",
        ),
        (
            """
items: tuple[int, ...] = (1, 2)
items[0] = 3
""",
            "a tuple cannot be assigned to",
        ),
        (
            """
items: tuple[int, ...] = (1, 2)
items.append(3)
""",
            "has no native method append()",
        ),
        (
            """
items: tuple[int, ...] = (1, 2)
other: tuple[int, ...] = (1, 3)
print(items < other)
""",
            "only `==` and `!=` compare lists and tuples in native code",
        ),
        (
            """
print(tuple(1))
""",
            "tuple() needs a native list or tuple",
        ),
        (
            """
xs: list[int] = [1, 2]
print(xs[::-1])
""",
            "slices with a step cannot be lowered",
        ),
        (
            """
xs: list[int] = [1, 2]
xs[0:1] = [3]
""",
            "assigning to a list slice cannot be lowered",
        ),
        (
            """
xs: list[int] = [1, 2]
print(xs * 2)
""",
            "a list concatenates only with `+`",
        ),
        (
            """
xs = []
""",
            "an empty list display needs an annotated list type",
        ),
        (
            """
counts: dict[int, int] = {1: 2}
""",
            "dict[int, int] cannot be lowered to native code",
        ),
        (
            """
counts: dict[str, dict[int, int]] = {}
""",
            "dict[str, dict[int, int]] cannot be lowered to native code",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
print(counts.keys())
""",
            "dict.keys() cannot be lowered to native code",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
print(counts.items())
""",
            "dict.items() cannot be lowered to native code",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
print(counts.get("b"))
""",
            "dict.get() needs an explicit default",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
print(counts.setdefault("b"))
""",
            "dict.setdefault() needs an explicit default",
        ),
        (
            """
counts = {}
""",
            "an empty dict display needs an annotated dict type",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
print(counts["a":"b"])
""",
            "a dict cannot be sliced",
        ),
        (
            """
counts: dict[str, int] = {"a": 1}
xs: list[int] = [1]
print(counts | xs)
""",
            "a dict merges only with `|`",
        ),
        (
            """
value: int = 0
print(str(value).title())
""",
            "str.title() cannot be lowered",
        ),
        (
            """
class Shape:
    sides: int = 0

    def label(self) -> str:
        return super().label()


shape: Shape = Shape()
""",
            "super() cannot be lowered to native code",
        ),
        (
            """
class Shape:
    sides: int = 0


shape: Shape = Shape()
flag: bool = isinstance(shape, Shape)
""",
            "isinstance() cannot be lowered to native code",
        ),
        (
            """
class Point:
    x: int = 0


points: list[Point] = []
points.append(Point())
points.sort()
""",
            (
                "list.sort() cannot be lowered to native code for list[Point]: the "
                "runtime orders int, float, bool and str items, not Point"
            ),
        ),
    ],
)
def test_unsupported_constructs_are_refused(source: str, expected: str):
    with pytest.raises(NativeError) as caught:
        compile_source_to_c(source, path="module.vty")
    assert expected in str(caught.value)


def test_compile_result_matches_compile_source():
    source = """
def double(value: int) -> int:
    return value * 2


print(double(21))
"""
    result = checked(source)
    from_result = compile_result_to_c(result)
    from_source = compile_source_to_c(source, path=result.path)
    assert from_result.source == from_source.source
    assert from_result.digest == from_source.digest


def test_docstrings_do_not_reach_the_generated_unit():
    program = compile_source_to_c(
        '''
"""A module docstring."""


def identity(value: int) -> int:
    """Return ``value``."""
    return value


print(identity(4))
''',
        path="module.vty",
    )
    assert "A module docstring." not in program.source
    assert "Return" not in program.source

# ---------------------------------------------------------------------------
# Differential execution: the VM and the native binary must agree
# ---------------------------------------------------------------------------

MODULES = {
    "arithmetic": """
def arithmetic(a: int, b: int) -> int:
    return a * b + a // b - a % b


print(arithmetic(7, 2))
print(arithmetic(-7, 2))
print(-7 // 2, -7 % 2, 7 // -2, 7 % -2)
""",
    "floats": """
def average(total: float, count: int) -> float:
    return total / float(count)


print(average(10.0, 4))
print(7 / 2, 1 / 3)
print(float(3), abs(-2.5), 2.0 * 3)
""",
    "strings": """
text: str = "hello"
print(len(text), text[0], text[1:3], text * 2, text + "!")
print(str(42), str(True), str(2.5))
print(int("17") + 1)
print(bool(0), bool(3), bool(""))
print(text[-1], text[:2], text[2:])
""",
    "string_methods": """
def classify(ch: str) -> str:
    if ch.isdigit():
        return "digit"
    if ch.isalpha():
        return "letter"
    if ch.isalnum():
        return "alnum"
    if ch.isspace():
        return "space"
    return "symbol"


text: str = "  Verity 1.5  "
print(f"[{text.strip()}]", f"[{text.lstrip()}]", f"[{text.rstrip()}]")
print(text.strip().upper(), text.strip().lower())
print(len(text), text.count(" "), text.find("1"), text.rfind(" "))
print(classify("7"), classify("q"), classify("_"), classify(" "), classify("4x"))
print("verity".startswith("py"), "verity".endswith("yp"), "verity".startswith("yp"))
print(text.strip().replace("Py", "VerityPy"), "abc".find("z"))
print(int("ff", 16), int("101", 2), int("-1_000", 10), int("z", 36))
print(int("0", 2), int("11", 8), int(" 42 ", 10))
""",
    "string_sequences": """
text: str = "a,b,,c"
parts: list[str] = text.split(",")
print(parts, len(parts), parts[0], parts[2], parts[-1])
print(",".join(parts), "|".join(["x", "y"]))
print(" ".join(("left", "right")))
""",
    "evaluation_order": """
def side_bool(label: str, value: bool) -> bool:
    print(label)
    return value


def side_int(label: str, value: int) -> int:
    print(label)
    return value


def make_list() -> list[int]:
    print("list")
    return [1]


def make_index() -> int:
    print("index")
    return 0


def make_value() -> int:
    print("value")
    return 9


print(side_bool("and", True) and side_bool("skipped_and", True))
print(side_bool("or", True) or side_bool("skipped_or", True))
print(1 > 2 < side_int("skipped_compare", 1))
print(side_int("chosen_branch", 7) if True else side_int("skipped_branch", 8))
make_list()[make_index()] = make_value()
print(make_list()[make_index()])
make_list().append(make_value())
print(make_list())
""",
    "control": """
def classify(value: int) -> str:
    if value < 0:
        return "negative"
    elif value == 0:
        return "zero"
    return "positive"


print(classify(-2), classify(0), classify(5))
""",
    "loops": """
total: int = 0
for index in range(5):
    if index == 3:
        continue
    total += index
print(total)

countdown: int = 3
while countdown > 0:
    print(countdown)
    countdown -= 1

counter: int = 0
for step in range(10):
    if step == 4:
        break
    counter += 1
print(counter)

for back in range(5, 0, -2):
    print(back)
""",
    "recursion": """
def fib(n: int) -> int:
    if n < 2:
        return n
    return fib(n - 1) + fib(n - 2)


print(fib(10))
print(True and False, True or False, not True)
print(1 < 2 <= 3, "a" < "b", 3 == 3.0)
""",
    "algebraic": """
def maybe(flag: bool) -> Option[int]:
    if flag:
        return Some(1)
    return Nothing


def divide(a: int, b: int) -> Result[int, str]:
    if b == 0:
        return Err("division by zero")
    return Ok(a // b)


value: Option[int] = maybe(True)
empty: Option[int] = maybe(False)
print(value.is_some, value.is_none, value.unwrap(), empty.unwrap_or(9))
result: Result[int, str] = divide(9, 3)
print(result.is_ok, result.is_err, result.value)
bad: Result[int, str] = divide(9, 0)
print(bad.is_ok, bad.error)
""",
    "fstrings": """
def label(name: str, score: float) -> str:
    return f"{name}: {score} ({len(name)})"


print(label("ada", 9.5))
print(f"{1 + 2} {True} {None}")
""",
    "printing": """
print(0.1 + 0.2, 1e16, -0.0, 1.0 / 3.0, 100.0, 2.0 * 3)
print("")
print()
""",
    "builtins": """
print(min(3, 7), max(3, 7), abs(-4), abs(-4.5))
print(len("abcd"), len(""))
""",
    "verification_scope": """
with verification_scope():
    checked: int = 5
assert checked == 5, "five"
print(checked)
""",
    "if_expression": """
print("big" if 10 > 3 else "small")
""",
    "powers": """
print(2 ** 3, 2.0 ** 3)
""",
    "augmented": """
total: int = 1
total += 4
total *= 3
total -= 2
total //= 2
print(total)
""",
    "slices": """
text: str = "abcdef"
print(text[1:4], text[4:], text[:2], text[-2:])
""",
    "lists": """
xs: list[int] = [3, 1, 2]
names: list[str] = ["ada", "b'c", "d\\"e"]
print(xs, names)
print(xs[0], xs[-1], len(xs))
print(xs[0:2], xs[:1], xs[1:], xs[:0], xs[-100:100])
xs.append(9)
print(xs.pop(), xs.pop(0), xs)
print(2 in xs, 42 in xs, 2 not in xs)
print(xs == [3, 1, 2, 9], xs != [3, 1, 2, 9])
print(f"list: {xs} and {names}")
for value in [10, 20, 30]:
    print(value)
""",
    "list_methods": """
xs: list[int] = [3, 1, 2]
xs.extend([5, 6])
xs.insert(0, 9)
xs.insert(-1, 8)
xs.remove(9)
print(xs)
print(xs.index(5), xs.count(8), xs.count(99))
xs.reverse()
print(xs)
xs.sort()
print(xs)
copy: list[int] = xs.copy()
copy.append(100)
print(xs, copy)
empty: list[int] = []
print(empty, len(empty), bool(empty), bool(xs))
xs.clear()
print(xs, len(xs))
words: list[str] = ["b", "a", "c"]
words.sort()
words.insert(1, "z")
print(words, words.index("z"), words.pop(0))
xs += [1, 2]
xs += [3]
print(xs)
""",
    "list_items": """
flags: list[bool] = [True, False]
scores: list[float] = [1.5, 2.5]
print(flags, scores, flags.count(True))
print(scores[0] + 1, "a" in ["a", "b"])
scores.sort()
print(scores, scores[1], scores == [1.5, 2.5])
""",
    "list_functions": """
def total(xs: list[int]) -> int:
    acc: int = 0
    for x in xs:
        acc += x
    return acc


def doubled(xs: list[int]) -> list[int]:
    out: list[int] = []
    for x in xs:
        out.append(x * 2)
    return out


def has_negative(xs: list[int]) -> bool:
    for x in xs:
        if x < 0:
            return True
    return False


values: list[int] = [1, -2, 3]
print(total(values), doubled(values), has_negative(values))
print(has_negative([]), total([]))
alias: list[int] = values
alias.append(9)
print(values, values + doubled(values))
counts: list[int] = [1, 2, 3]
counts[1] += 10
counts[0] *= 5
counts[-1] -= 1
print(counts)
words: list[str] = ["a", "b"]
words[0] += "!"
print(words)
growing: list[int] = [1, 2]
for item in growing:
    print(item, len(growing))
    if item == 1:
        growing.append(3)
""",
    "tuples": """
items: tuple[int, ...] = (3, 1, 2)
names: tuple[str, ...] = ("ada", "b'c", 'd"e')
print(items, names)
print(items[0], items[-1], len(items))
print(items[0:2], items[:1], items[1:], items[:0], items[-100:100])
print(1 in items, 42 in items, 42 not in items)
print(items == (3, 1, 2), items != (3, 1, 2))
print(f"tuple: {items} and {names}")
single: tuple[int, ...] = (7,)
empty: tuple[int, ...] = ()
print(single, empty, len(single), len(empty), bool(single), bool(empty))
for value in items:
    print(value)
""",
    "tuple_fields": """
class Config:
    name: str
    tags: tuple[str, ...]

    def __init__(self, name: str) -> None:
        self.name = name
        self.tags = ("a", "b")


def maybe(items: tuple[int, ...]) -> Option[tuple[int, ...]]:
    if len(items) > 0:
        return Some(items)
    return Nothing


config: Config = Config("demo")
print(config.name, config.tags)
empty: Option[tuple[int, ...]] = maybe(())
full: Option[tuple[int, ...]] = maybe((1, 2))
print(empty.is_none, full.is_some, full.unwrap())
""",
    "tuple_functions": """OPERATORS: tuple[str, ...] = ("+", "-", "*")


def total(items: tuple[int, ...]) -> int:
    acc: int = 0
    for item in items:
        acc += item
    return acc


def first(items: tuple[str, ...]) -> str:
    return items[0]


def as_tuple(xs: list[int]) -> tuple[int, ...]:
    return tuple(xs)


def as_text(items: tuple[int, ...]) -> str:
    return str(items)


def pair(seed: int) -> tuple[int, ...]:
    return (seed, seed + 1)


values: tuple[int, ...] = (1, 2, 3)
print(total(values), first(("a", "b")), OPERATORS)
print(total(()), as_tuple([4, 5]), len(as_tuple([])))
print(total(values) + len(OPERATORS))
print(as_text(values), as_text(()))
print(pair(4), len(pair(0)))
alias: tuple[int, ...] = values
print(alias == values, alias[1], values[1:2])
""",
    "nested_lists": """
grid: list[list[int]] = [[1, 2], [3]]
grid.append([4, 5])
print(grid, len(grid), len(grid[1]))
row: list[int] = grid[0]
row.append(9)
print(grid, grid[2][1])
print(grid[0] == row, grid[1] == row, grid[1:])
print([3] in grid, [7] in grid, grid.count([3]), grid.index([4, 5]))
row[0] = 7
print(grid)
for part in grid:
    print(len(part), part)
rows: list[dict[str, int]] = [{"x": 1}]
rows[0]["y"] = 2
print(rows, rows[0]["y"])
copy: list[dict[str, int]] = rows.copy()
copy.append({"z": 3})
print(len(rows), len(copy))
mixed: list[list[str]] = [["a"], []]
for chunk in mixed:
    print(chunk, len(chunk))
""",
    "nested_tuples": """
LEVELS: tuple[tuple[str, ...], ...] = (("*", "/"), ("+", "-"), ())
print(LEVELS, len(LEVELS))
operators: tuple[str, ...] = LEVELS[1]
print(operators, operators[0], len(operators))
for ops in LEVELS:
    print(len(ops), ops)
print(LEVELS.count(("+", "-")), LEVELS.index(("*", "/")))
print(("+", "-") in LEVELS, ("%",) in LEVELS)
held: tuple[list[int], ...] = ([1], [2, 3])
print(held, held[1][0], len(held))
inner: list[int] = held[1]
inner.append(4)
print(held)
buckets: dict[str, list[int]] = {"a": [1]}
buckets["a"].append(2)
buckets["b"] = []
print(buckets, len(buckets["b"]), "b" in buckets)
for name in buckets:
    print(name, len(buckets[name]))
""",
    "nested_items": """
inner: list[list[int]] = [[1], [2, 3]]
maybe: Option[list[list[int]]] = Some(inner)
print(maybe.is_some, maybe.unwrap(), len(maybe.unwrap()[1]))
none: Option[list[list[int]]] = Nothing
print(none.is_none)
result: Result[list[list[int]], str] = Ok(inner)
print(result.is_ok, result.value[0])
tables: dict[str, dict[str, int]] = {"a": {"b": 1}}
tables["a"]["c"] = 2
print(tables, tables["a"]["c"], len(tables["a"]))
pairs: tuple[dict[str, int], ...] = ({"x": 1}, {"y": 2})
print(pairs, pairs[1]["y"], len(pairs))
flat: dict[str, tuple[str, ...]] = {"k": ("a", "b")}
print(flat, flat["k"][1])
grid: list[list[int]] = [[1]]
grid += [[2, 3]]
print(grid, len(grid))
""",

    "nested_functions": """
def rows(seed: int) -> list[list[int]]:
    return [[seed], [seed + 1, seed + 2]]


def flatten(grid: list[list[int]]) -> list[int]:
    flat: list[int] = []
    for part in grid:
        for item in part:
            flat.append(item)
    return flat


def levels() -> tuple[tuple[str, ...], ...]:
    return (("a",), ("b", "c"))


def count_all(groups: tuple[tuple[str, ...], ...]) -> int:
    total: int = 0
    for group in groups:
        total += len(group)
    return total


grid: list[list[int]] = rows(3)
print(grid, flatten(grid), len(flatten(rows(0))))
print(levels(), count_all(levels()), count_all(()))
print(flatten(rows(0)) == [], len(rows(2)[1]))
""",

    "dicts": """
counts: dict[str, int] = {"a": 1, "b": 2}
print(counts, len(counts), bool(counts))
counts["c"] = 3
counts["a"] = 10
print(counts)
print(counts["a"], counts["c"], counts.get("z", -1), counts.get("a", -1))
print("a" in counts, "z" in counts, "z" not in counts)
for key in counts:
    print(key, counts[key])
print(counts.pop("c"), counts, counts.pop("z", 0))
print(counts.setdefault("d", 4), counts, counts.setdefault("a", 99), counts)
copy: dict[str, int] = counts.copy()
copy["e"] = 5
alias: dict[str, int] = counts
alias["f"] = 6
print(counts, copy, alias)
print(counts == {"a": 10, "b": 2, "d": 4, "f": 6}, counts != copy)
merged: dict[str, int] = counts | {"g": 7, "a": 0}
print(merged, counts)
counts.update({"h": 8, "a": 11})
print(counts)
counts.clear()
print(counts, len(counts), bool(counts), bool(copy))
print(counts == {}, counts != {}, copy == {"e": 5, "a": 10, "b": 2, "d": 4, "f": 6})
""",
    "dict_items": """
words: dict[str, str] = {"greeting": "hi", "quote": "it's"}
words["tail"] = "a\\"b"
print(words, words["quote"], words.get("missing", "n/a"))
print(f"{words} {len(words)}")
words.update({"greeting": "hello", "extra": "x"})
print(words)
for word in words:
    print(word, len(words[word]))
scores: dict[str, float] = {"ada": 9.5, "bob": 7.0}
scores["ada"] += 0.5
scores["bob"] *= 2.0
print(scores, scores["ada"] + scores["bob"], scores == {"bob": 14.0, "ada": 10.0})
print(scores.get("zed", 0.0), len(scores), str(scores))
flags: dict[str, bool] = {"on": True, "off": False}
flags["maybe"] = not flags["off"]
print(flags, flags["on"], "off" in flags)
flags.pop("maybe")
print(flags, len(flags))
""",
    "dict_functions": """
def tally(words: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for word in words:
        counts[word] = counts.get(word, 0) + 1
    return counts


def score(counts: dict[str, int], key: str) -> int:
    if key in counts:
        return counts[key] * 2
    return 0


def halves(counts: dict[str, int]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in counts:
        out[key] = counts[key] / 2
    return out


WORDS: list[str] = ["pear", "apple", "pear", "fig", "apple", "pear"]
tallies: dict[str, int] = tally(WORDS)
print(tallies, len(tallies), score(tallies, "pear"), score(tallies, "kiwi"))
print(halves(tallies), halves(tallies)["pear"], halves(tallies).get("kiwi", 0.0))
print(tally([]), len(tally([])), bool(tally([])))
maybe: Option[dict[str, int]] = Some(tallies)
print(maybe.is_some, len(maybe.unwrap()))
empty: Option[dict[str, int]] = Nothing
print(empty.unwrap_or(tallies) == tallies)
labels: dict[str, str] = {"pear": "fruit", "fig": "fruit"}
print(f"labels={labels} pear={labels['pear']}")
count: int = 0
while count < 3:
    labels[f"k{count}"] = f"v{count}"
    count += 1
print(labels, len(labels), labels["k1"] != labels["k2"])
""",
    "dict_order": """
def shout(tag: str) -> str:
    print(f"eval {tag}")
    return tag


def number(tag: str, value: int) -> int:
    print(f"eval {tag}")
    return value


counts: dict[str, int] = {"a": 1, "b": 2}
print(counts, counts.pop("a"))
print(counts)
display: dict[str, int] = {shout("key1"): number("value1", 1), shout("key2"): number("value2", 2)}
print(display)
counts[shout("k3")] = number("v3", 3)
print(counts)
counts[shout("b")] += number("v4", 4)
print(counts)
print(counts.get(shout("a"), number("fallback", 0)))
print(counts.setdefault(shout("z"), number("fresh", 9)))
print(counts)
print(counts.pop(shout("k3")), len(counts))
""",
    "records": """
class Point:
    x: int
    y: int = 0

    def __init__(self, x: int) -> None:
        self.x = x

    def shift(self, dx: int, dy: int) -> None:
        self.x += dx
        self.y += dy

    def moved(self, dx: int, dy: int) -> Point:
        point: Point = Point(self.x + dx)
        point.y = self.y + dy
        return point

    def label(self) -> str:
        return f"({self.x}, {self.y})"


class Segment:
    start: Point
    end: Point
    name: str = "seg"
    tags: list[str]

    def __init__(self, start: Point, end: Point) -> None:
        self.start = start
        self.end = end
        self.tags = ["one"]

    def span(self) -> int:
        return self.end.x - self.start.x

    def tag(self, name: str) -> None:
        self.tags += [name]


origin: Point = Point(0)
print(origin.label(), origin.y)
first: Point = Point(1)
first.shift(2, 3)
print(first.label())
second: Point = first
second.shift(1, 1)
print(first.label(), second.label(), first == second, first == origin)
moved: Point = first.moved(10, 10)
print(moved.label(), first.label(), moved == first)
segment: Segment = Segment(first, moved)
print(segment.span(), segment.name, segment.start.label(), segment)
print(str(segment), f"{segment.end.label()}", segment.end.y)
alias: list[str] = segment.tags
segment.tag("two")
print(segment.tags, alias)
""",
    "augmented_containers": """
class Holder:
    items: list[int]

    def __init__(self) -> None:
        self.items = [1]

    def grow(self, extra: list[int]) -> None:
        self.items += extra


xs: list[int] = [1]
alias: list[int] = xs
xs += [2]
print(xs, alias, xs == alias)
counts: dict[str, int] = {"a": 1}
snapshot: dict[str, int] = counts
counts |= {"b": 2}
print(counts, snapshot, counts == snapshot)
holder: Holder = Holder()
seen: list[int] = holder.items
holder.grow([3])
print(holder.items, seen, holder.items == seen)
xs += [1, 2]
print(xs, len(xs))
""",
    "record_linked_list": """
class Node:
    value: int
    next: Option[Node] = Nothing

    def __init__(self, value: int) -> None:
        self.value = value

    def push(self, value: int) -> Node:
        node: Node = Node(value)
        node.next = Some(self)
        return node

    def length(self) -> int:
        count: int = 1
        cursor: Option[Node] = self.next
        while cursor.is_some:
            count += 1
            cursor = cursor.unwrap().next
        return count

    def total(self) -> int:
        running: int = self.value
        cursor: Option[Node] = self.next
        while cursor.is_some:
            node: Node = cursor.unwrap()
            running += node.value
            cursor = node.next
        return running


head: Node = Node(1)
head = head.push(2).push(3)
print(head.value, head.length(), head.total())
print(head.next.is_some, head.next.unwrap().next.is_none)
print(head.next.unwrap().value, head.next.unwrap().next.unwrap().value)
print(head)
""",
    "record_containers": """
class Point:
    x: int
    y: int

    def __init__(self, x: int, y: int) -> None:
        self.x = x
        self.y = y

    def label(self) -> str:
        return f"({self.x}, {self.y})"


a: Point = Point(1, 2)
b: Point = Point(3, 4)
c: Point = Point(5, 6)
points: list[Point] = [a, b, c]
print(points, len(points))
print(a in points, Point(1, 2) in points, c in points)
print(points.index(b), points.count(a))
copy: list[Point] = points.copy()
copy[0].x = 9
print(a.label(), copy[0].label())
print(copy == points, points == points.copy(), points != copy)
points.append(a)
print(len(points), points.count(a))
points.insert(1, c)
print(len(points), points[1].label(), points[2].label())
points.remove(a)
print(len(points), a in points)
last: Point = points.pop()
print(last.label(), len(points))
stack: list[Point] = []
for index in [0, 1, 2]:
    stack.append(Point(index, index * 2))
print(stack, len(stack))
total: int = 0
for item in stack:
    total += item.x + item.y
print(total)
frozen: tuple[Point, ...] = tuple(stack)
print(frozen, len(frozen), frozen[0].y)
stack += [Point(7, 8)]
print(len(stack), stack[3].label(), frozen == tuple(stack))
table: dict[str, Point] = {"a": a, "b": b}
print(table, table["b"].label(), len(table))
table["c"] = c
print(table["c"].label(), "a" in table, "z" in table)
pair: tuple[Point, ...] = (a, b)
print(pair, pair[0].label(), pair[1].y, len(pair), b in pair)
""",
    "record_containers_nested": """
class Point:
    x: int = 0
    y: int = 0

    def __init__(self, x: int, y: int) -> None:
        self.x = x
        self.y = y


class Path:
    name: str
    points: list[Point]
    lookup: dict[str, Point]

    def __init__(self, name: str) -> None:
        self.name = name
        self.points = []
        self.lookup = {}

    def add(self, point: Point, label: str) -> None:
        self.points.append(point)
        self.lookup[label] = point

    def size(self) -> int:
        return len(self.points) + len(self.lookup)


a: Point = Point(1, 2)
b: Point = Point(3, 4)
path: Path = Path("main")
path.add(a, "start")
path.add(b, "end")
print(path.name, path.size(), path.points, path.lookup)
print(path.lookup["start"].y, path.points[1].x)
alias: list[Point] = path.points
path.add(Point(5, 6), "tail")
print(len(alias), len(path.points), alias == path.points)
print(alias[2].y, path.lookup["tail"].x)
nested: list[list[Point]] = [path.points, alias]
nested.append([a])
print(len(nested), len(nested[0]), nested[1] == path.points)
nested[0].reverse()
print(path.points[2].x, path.points[0].x)
grid: dict[str, list[Point]] = {"row": path.points}
print(grid, len(grid["row"]))
held: Option[list[Point]] = Some(path.points)
print(held.is_some, len(held.unwrap()), held.unwrap() == path.points)
first: list[Point] = path.points[:1]
print(first, len(first), first[0] == a)
""",
    "record_tree": """
class Node:
    value: int
    children: list[Node]

    def __init__(self, value: int) -> None:
        self.value = value
        self.children = []

    def add(self, child: Node) -> None:
        self.children.append(child)

    def total(self) -> int:
        running: int = self.value
        for child in self.children:
            running += child.total()
        return running

    def leaves(self) -> int:
        if not self.children:
            return 1
        count: int = 0
        for child in self.children:
            count += child.leaves()
        return count


root: Node = Node(1)
left: Node = Node(2)
right: Node = Node(3)
root.add(left)
root.add(right)
left.add(Node(10))
right.add(Node(20))
right.add(Node(30))
print(root.total(), root.leaves(), len(root.children))
print(root, root.children[0].total())
print(root.children == root.children, root.children[0] == left)
format_line: str = f"root={root} kids={len(root.children)}"
print(format_line)
empty: Node = Node(0)
print(empty.leaves(), empty.total(), empty.children)
""",
    "record_order": """
class Tally:
    total: int = 0

    def add(self, amount: int) -> int:
        self.total += amount
        print(f"add {amount}")
        return self.total


def make(tag: str) -> Tally:
    print(f"make {tag}")
    return Tally()


def number(tag: str, value: int) -> int:
    print(f"eval {tag}")
    return value


tally: Tally = make("a")
print(tally.add(number("one", 1)))
print(tally.total)
print(make("b").add(number("two", 2)))
spread: int = make("c").add(number("three", 3)) - make("d").add(number("four", 4))
print(spread)
tally.total = number("seven", 7)
tally.total += number("five", 5)
print(tally.total)
""",
    "defaults": """
def greet(name: str, greeting: str = "hello", times: int = 1) -> str:
    out: str = ""
    count: int = 0
    while count < times:
        out = out + greeting + " " + name + ";"
        count += 1
    return out


def offset(base: int, delta: int = -2, scale: float = 1.5) -> float:
    return (base + delta) * scale


def label(prefix: str = "id", suffix: str = "") -> str:
    return prefix + suffix


def shift(value: int, /, by: int = 1) -> int:
    return value + by


print(greet("verity"))
print(greet("verity", "hi"))
print(greet(name="verity", times=2))
print(greet(times=3, greeting="yo", name="x"))
print(offset(10), offset(10, 2), offset(10, scale=2.0))
print(offset(base=1, delta=0, scale=0.5))
print(label(), label("no"), label(suffix="!"), label(suffix="-", prefix="ab"))
print(shift(4), shift(4, 2), shift(4, by=3))
""",
    "keywords": """
def shout(tag: str) -> str:
    print(f"eval {tag}")
    return tag


def mix(first: str, second: str = "b", third: str = "c") -> str:
    return first + second + third


def total(count: int, step: int = 2, offset: int = 0) -> int:
    return count * step + offset


print(mix(shout("one"), third=shout("two"), second=shout("three")))
print(mix(third=shout("four"), first=shout("five")))
print(mix(shout("six"), shout("seven")))
print(total(3), total(step=5, count=2), total(offset=total(1), step=1, count=4))
""",
    "staticmethods": """
class Money:
    cents: int = 0

    def __init__(self, cents: int = 100, fee: int = 5) -> None:
        self.cents = cents - fee

    @staticmethod
    def zero() -> int:
        return 0

    @staticmethod
    def cents_of(cents: int, scale: int = 2) -> int:
        return cents * scale

    def scaled(self, scale: int = 2) -> int:
        return self.cents * scale

    def label(self) -> str:
        return f"{self.cents}c"


wallet: Money = Money()
print(wallet.label(), wallet.scaled(), wallet.scaled(scale=3))
print(Money.zero(), wallet.zero(), Money.cents_of(5), Money.cents_of(5, scale=4))
print(wallet.cents_of(cents=7), Money().label(), Money(fee=0).label())
""",
    "globals": """
TOTAL: int = 0
STEPS: int = 0


def add(amount: int = 1) -> None:
    global TOTAL, STEPS
    TOTAL += amount
    STEPS += 1


def reset() -> None:
    global TOTAL
    TOTAL = 0


count: int = 0
while count < 4:
    add(count)
    count += 1
print(TOTAL, STEPS)
add()
print(TOTAL, STEPS)
reset()
print(TOTAL, STEPS)
add(10)
print(TOTAL, STEPS)
""",
    "shadowing": """
count: int = 10


def local_copy(count: int) -> int:
    count = count + 1
    return count


def rebind() -> int:
    count: int = 5
    return count


def touch() -> int:
    global count
    count = count + 2
    return count


def halves() -> int:
    total: int = 0
    for value in [2, 4]:
        total += value
    return total


print(local_copy(count), count)
print(rebind(), count)
print(touch(), count)
print(local_copy(0), rebind(), halves())
""",
}


@pytest.mark.parametrize("name", sorted(MODULES))
def test_native_output_matches_virtual_machine(compiler, tmp_path: Path, name: str):
    source = MODULES[name]
    expected = emulate(source)
    actual = execute_native(source, tmp_path / name, compiler)
    assert actual == expected


TRAPS = {
    "division by zero": ("print(1 // 0)", "integer division or modulo by zero"),
    "modulo by zero": ("print(1 % 0)", "integer division or modulo by zero"),
    "failed assert": (
        'assert 1 == 2, "value must be two"',
        "value must be two",
    ),
    "unwrap nothing": (
        "empty: Option[int] = Nothing\nprint(empty.unwrap())",
        "cannot unwrap Nothing",
    ),
    "string index": (
        'text: str = "abc"\nprint(text[9])',
        "string index out of range",
    ),
    "list index": (
        "xs: list[int] = [1]\nprint(xs[9])",
        "list index out of range",
    ),
    "tuple index": (
        "items: tuple[int, ...] = (1,)\nprint(items[9])",
        "tuple index out of range",
    ),
    "pop from an empty list": (
        "xs: list[int] = []\nprint(xs.pop())",
        "pop index out of range",
    ),
    "missing list item": (
        "xs: list[int] = [1]\nprint(xs.index(9))",
        "list.index(x): x is not in list",
    ),
    "missing dict key": (
        'counts: dict[str, int] = {"a": 1}\nprint(counts["b"])',
        "dict key is not present",
    ),
    "missing dict key prefix": (
        'counts: dict[str, int] = {"ab": 1}\nprint(counts["a"])',
        "dict key is not present",
    ),
    "pop missing dict key": (
        'counts: dict[str, int] = {"a": 1}\nprint(counts.pop("b"))',
        "dict key is not present",
    ),
    "augment missing dict key": (
        'counts: dict[str, int] = {"a": 1}\ncounts["b"] += 1',
        "dict key is not present",
    ),
    "unassigned dict": (
        "counts: dict[str, int]\ncounts[\"a\"] = 1",
        "dict handle is not live",
    ),
    "dict grows during iteration": (
        'counts: dict[str, int] = {"a": 1}\nfor key in counts:\n    counts["b"] = 2',
        "dict changed size during iteration",
    ),
    "unset record field": (
        "class Box:\n    size: int\n\n\nbox: Box = Box()\nprint(box.size)",
        "attribute 'size' of Box is not set",
    ),
    "unbound record": (
        "class Box:\n    size: int\n\n\nbox: Box\nbox.size = 1",
        "record handle is not live",
    ),
    "unbound record comparison": (
        "class Box:\n    size: int\n\n\nbox: Box\ntwin: Box = box\nprint(box == twin)",
        "record handle is not live",
    ),
    "record printed while unbound": (
        "class Box:\n    size: int\n\n\nbox: Box\nprint(box)",
        "record handle is not live",
    ),
}


@pytest.mark.parametrize("name", sorted(TRAPS))
def test_traps_exit_with_status_seventy(compiler, tmp_path: Path, name: str):
    source, message = TRAPS[name]
    executable = build_native(source, tmp_path / "trap", compiler, name="trap")
    completed = run_executable(executable)
    assert completed.returncode == TRAP_EXIT
    assert "runtime invariant violated" in completed.stderr
    assert message in completed.stderr
    if name == "division by zero":
        assert completed.stdout == ""


def test_trap_keeps_output_written_before_it(compiler, tmp_path: Path):
    source = 'print("before")\nprint(1 // 0)\n'
    assert execute_native(source, tmp_path / "partial", compiler) == (
        TRAP_EXIT,
        "before\n",
    )


def test_no_compiler_is_reported_clearly(tmp_path: Path):
    program = compile_source_to_c("print(1)\n", path="module.vty")
    with pytest.raises(ToolchainError) as caught:
        build_program(program, directory=tmp_path, cc="definitely-not-a-compiler")
    assert "cannot find C compiler" in str(caught.value)

# ---------------------------------------------------------------------------
# Command line integration
# ---------------------------------------------------------------------------

HELLO = 'print("native")\n'


def test_cli_compile_writes_the_unit(tmp_path: Path, capsys):
    path = write(tmp_path, "hello.vty", HELLO)
    assert main(["compile", "--target", "c", str(path)]) == EXIT_OK
    target = tmp_path / "hello.c"
    assert target.exists()
    assert f"wrote {target}" in capsys.readouterr().out
    assert (tmp_path / RUNTIME_HEADER).exists()
    assert "int main(void)" in target.read_text(encoding="utf-8")


def test_cli_compile_output_option(tmp_path: Path, capsys):
    path = write(tmp_path, "hello.vty", HELLO)
    destination = tmp_path / "build" / "custom.c"
    assert (
        main(["compile", "--target", "c", str(path), "-o", str(destination)])
        == EXIT_OK
    )
    assert destination.exists()
    assert (destination.parent / RUNTIME_HEADER).exists()
    assert not (tmp_path / "hello.c").exists()


def test_cli_compile_build_produces_an_executable(
    tmp_path: Path, capsys, compiler
):
    path = write(tmp_path, "hello.vty", HELLO)
    assert main(["compile", "--target", "c", str(path), "--build"]) == EXIT_OK
    output = capsys.readouterr().out
    executable = tmp_path / f"hello{'.exe' if _is_windows() else ''}"
    assert executable.exists()
    assert str(executable) in output
    assert run_executable(executable).stdout == "native\n"


def test_cli_run_executes_natively(tmp_path: Path, capfd, compiler):
    path = write(tmp_path, "hello.vty", HELLO)
    assert main(["run", "--target", "c", str(path)]) == EXIT_OK
    assert _text(capfd.readouterr().out) == "native\n"


def test_cli_run_keeps_the_generated_unit(tmp_path: Path, capfd, compiler):
    path = write(tmp_path, "kept.vty", 'print("kept")\n')
    destination = tmp_path / "artifacts" / "kept.c"
    assert (
        main(
            [
                "run",
                "--target",
                "c",
                str(path),
                "--emit-c",
                str(destination),
            ]
        )
        == EXIT_OK
    )
    captured = capfd.readouterr()
    assert _text(captured.out) == "kept\n"
    assert f"wrote {destination}" in captured.err
    assert destination.exists()
    assert (destination.parent / RUNTIME_HEADER).exists()


def test_cli_run_propagates_the_trap_status(tmp_path: Path, capfd, compiler):
    path = write(tmp_path, "trap.vty", "print(1 // 0)\n")
    assert main(["run", "--target", "c", str(path)]) == TRAP_EXIT
    assert "runtime invariant violated" in capfd.readouterr().err


def test_cli_run_defaults_to_the_virtual_machine(tmp_path: Path, capsys):
    path = write(tmp_path, "hello.vty", HELLO)
    assert main(["run", str(path)]) == EXIT_OK
    assert capsys.readouterr().out == "native\n"


def test_cli_native_flags_need_the_native_target(tmp_path: Path, capsys):
    path = write(tmp_path, "hello.vty", HELLO)
    assert (
        main(["run", str(path), "--emit-c", str(tmp_path / "hello.c")])
        == EXIT_USAGE
    )
    assert "--emit-c needs --target c" in capsys.readouterr().err
    assert main(["compile", str(path), "--build"]) == EXIT_USAGE
    assert "--build needs --target c" in capsys.readouterr().err


def test_cli_native_target_refuses_bytecode(tmp_path: Path, capsys):
    path = write(tmp_path, "hello.vbc", "ignored")
    assert main(["run", "--target", "c", str(path)]) == EXIT_USAGE
    assert "--target c needs Verity source" in capsys.readouterr().err


def test_cli_native_target_refuses_disassembly(tmp_path: Path, capsys):
    path = write(tmp_path, "hello.vty", HELLO)
    assert (
        main(["compile", "--target", "c", "--disassemble", str(path)])
        == EXIT_USAGE
    )
    assert "--disassemble needs --target bytecode" in capsys.readouterr().err


def test_cli_reports_modules_the_backend_cannot_lower(tmp_path: Path, capsys):
    path = write(
        tmp_path,
        "risky.vty",
        """
def risky(value: int) -> int:
    try:
        return value
    except Exception:
        return 0
""",
    )
    assert (
        main(["compile", "--target", "c", "--no-check", str(path)])
        == EXIT_FAILURE
    )
    assert "cannot be lowered to native code" in capsys.readouterr().err
    assert not (tmp_path / "risky.c").exists()


# ---------------------------------------------------------------------------
# Native primitives (Phase 6.1): buffers, sequences, tables, text, IO
# ---------------------------------------------------------------------------
# `PRIMITIVE_MODULE` is both a Python literal and the text of a Verity module, so
# the escapes are doubled: `\\n` here reaches the parser as the escape `\n`.

PRIMITIVE_MODULE = """
buffer: int = buffer_new()
buffer_append(buffer, "hello")
buffer_append_char(buffer, 44)
buffer_append_line(buffer, " world")
print(buffer_len(buffer))
print(buffer_text(buffer))
buffer_clear(buffer)
print(f"[{buffer_text(buffer)}]", buffer_len(buffer))

words: int = sequence_new()
sequence_push(words, "alpha")
sequence_push(words, "beta")
sequence_push(words, "gamma")
print(sequence_len(words), sequence_get(words, 0), sequence_get(words, -1))
sequence_set(words, 1, "BETA")
print(sequence_join(words, "-"))
sequence_clear(words)
print(sequence_len(words), f"[{sequence_join(words, '-')}]")

split: int = text_split("a,b,,c", ",")
print(sequence_len(split), sequence_join(split, "|"))
lines: int = text_lines("one\\r\\ntwo\\nthree\\n")
print(sequence_len(lines), sequence_get(lines, 0), sequence_get(lines, 2))

table: int = table_new()
table_set(table, "b", "2")
table_set(table, "a", "1")
table_set(table, "b", "22")
print(table_len(table), table_get(table, "a"), table_get(table, "b"))
print(table_has(table, "a"), table_has(table, "z"))
print(table_key_at(table, 0), table_value_at(table, 1))
print(table_delete(table, "a"), table_delete(table, "a"), table_len(table))
table_clear(table)
print(table_len(table))

print(text_slice("abcdef", 1, 4), text_slice("abcdef", -2, 99))
print(f"[{text_slice('abc', 2, 1)}]")
print(text_rfind("abcabc", "bc"), text_rfind("abc", "z"))
print(text_count("aaaa", "aa"), text_count("abc", ""))
print(text_replace("a-b-c", "-", "+"), text_replace("abc", "", "."))
print(text_replace("abc", "z", "!"), text_upper("MiXed"), text_lower("MiXed"))
print(f"[{text_lstrip('  x  ')}]", f"[{text_rstrip('  x  ')}]")
print(text_startswith("verity", "ver"), text_endswith("verity", "py"))
print(text_startswith("", ""), text_endswith("a", "ab"))
print(text_is_space("  "), text_is_space(""), text_is_digit("123"))
print(text_is_digit("12a"), text_is_alpha("ab"), text_is_alnum("a1"))
print(text_is_alnum("a-1"), text_is_alpha("a1"))
write_stdout("no newline")
write_stdout("\\n")
"""

PRIMITIVE_OUTPUT = """\
13
hello, world

[] 0
3 alpha gamma
alpha-BETA-gamma
0 []
4 a|b||c
3 one three
2 1 22
True False
b 1
True False 1
0
bcd ef
[]
4 -1
2 4
a+b+c .a.b.c.
abc MIXED mixed
[x  ] [  x]
True False
True False
True False True
False True True
False False
no newline
"""


def test_generated_unit_calls_the_runtime_helpers():
    program = compile_source_to_c(PRIMITIVE_MODULE, path="module.vty")
    text = program.source
    for name in (
        "verity_buf_new",
        "verity_buf_append",
        "verity_buf_append_char",
        "verity_buf_append_line",
        "verity_buf_len",
        "verity_buf_text",
        "verity_buf_clear",
        "verity_seq_new",
        "verity_seq_push",
        "verity_seq_get",
        "verity_seq_set",
        "verity_seq_len",
        "verity_seq_clear",
        "verity_seq_join",
        "verity_str_split",
        "verity_str_lines",
        "verity_table_new",
        "verity_table_set",
        "verity_table_get",
        "verity_table_has",
        "verity_table_delete",
        "verity_table_len",
        "verity_table_key_at",
        "verity_table_value_at",
        "verity_table_clear",
        "verity_str_slice",
        "verity_str_rfind",
        "verity_str_count",
        "verity_str_replace",
        "verity_str_upper",
        "verity_str_lower",
        "verity_str_lstrip",
        "verity_str_rstrip",
        "verity_str_starts_with",
        "verity_str_ends_with",
        "verity_str_is_space",
        "verity_str_is_digit",
        "verity_str_is_alpha",
        "verity_str_is_alnum",
        "verity_write_stdout",
    ):
        assert f"{name}(" in text, name


def test_void_primitives_are_lowered_as_statements():
    program = compile_source_to_c(
        """
buffer: int = buffer_new()
buffer_append(buffer, "x")
buffer_clear(buffer)
""",
        path="module.vty",
    )
    assert "((void)verity_buf_append(" in program.source
    assert "((void)verity_buf_clear(" in program.source


def test_runtime_declares_every_primitive_helper(tmp_path: Path):
    header = write_runtime_header(tmp_path).read_text(encoding="utf-8")
    declared = set(
        re.findall(
            r"static\s+inline\s+[A-Za-z0-9_\s\*]+?\b(verity_[a-z0-9_]+)\s*\(", header
        )
    )
    missing = sorted(
        primitive.function
        for primitive in NATIVE_PRIMITIVES.values()
        if primitive.function not in declared
    )
    assert missing == []


def test_primitives_are_not_available_to_the_virtual_machine(tmp_path: Path, capsys):
    source = """
buffer: int = buffer_new()
buffer_append(buffer, "x")
"""
    assert check_source(source, path="module.vty").ok
    path = write(tmp_path, "primitives.vty", source)
    assert main(["run", str(path)]) == EXIT_FAILURE
    assert "buffer_new" in capsys.readouterr().err


def test_primitive_surface_executes_natively(tmp_path: Path, compiler):
    status, output = execute_native(PRIMITIVE_MODULE, tmp_path / "primitives", compiler)
    assert status == 0
    assert _text(output) == PRIMITIVE_OUTPUT


def test_cli_run_executes_the_primitive_surface(tmp_path: Path, capfd, compiler):
    path = write(tmp_path, "primitives.vty", PRIMITIVE_MODULE)
    assert main(["run", "--target", "c", str(path)]) == EXIT_OK
    assert _text(capfd.readouterr().out) == PRIMITIVE_OUTPUT


FILE_MODULE = """
path: str = "{path}"
folder: str = "{folder}"
print(file_exists(path))
print(make_directory(folder))
print(make_directory(folder))
handle: int = file_open(path, "wb")
print(handle >= 0)
print(file_write(handle, "one\\ntwo\\n"))
print(file_flush(handle), file_close(handle))
print(file_size(path))
print(append_text(path, "three\\n"))
handle = file_open(path, "rb")
line: str = file_read_line(handle)
print(f"[{{line}}]", file_eof(handle))
line = file_read_line(handle)
print(f"[{{line}}]", file_eof(handle))
line = file_read_line(handle)
print(f"[{{line}}]", file_eof(handle))
line = file_read_line(handle)
print(f"[{{line}}]", file_eof(handle))
print(file_close(handle))
handle = file_open(path, "rb")
print(f"[{{file_read(handle)}}]")
print(file_close(handle))
print(remove_file(path), remove_file(path), file_exists(path))
print(file_open(path, "rb"))
"""


def test_file_primitives_execute_natively(tmp_path: Path, compiler):
    folder = tmp_path / "artifacts"
    source = FILE_MODULE.format(
        path=(folder / "sample.txt").as_posix(),
        folder=folder.as_posix(),
    )
    status, output = execute_native(source, tmp_path / "files", compiler)
    assert status == 0
    assert _text(output) == (
        "False\n"
        "True\n"
        "True\n"
        "True\n"
        "True\n"
        "True True\n"
        "8\n"
        "True\n"
        "[one] False\n"
        "[two] False\n"
        "[three] False\n"
        "[] True\n"
        "True\n"
        "[one\ntwo\nthree\n]\n"
        "True\n"
        "True False False\n"
        "-1\n"
    )


def test_stale_buffer_handles_trap(tmp_path: Path, compiler):
    source = """
buffer: int = buffer_new() + 7
buffer_append(buffer, "x")
"""
    status, _ = execute_native(source, tmp_path / "stale", compiler)
    assert status == TRAP_EXIT


STDIN_MODULE = """
first: str = read_stdin_line()
chunk: str = read_stdin(3)
print(f"[{first}]")
print(f"[{chunk}]")
print(f"[{read_stdin_line()}]")
"""


def test_stdin_primitives_execute_natively(tmp_path: Path, compiler):
    executable = build_native(STDIN_MODULE, tmp_path / "stdin", compiler)
    completed = subprocess.run(
        [str(executable)],
        input="one\ntwo\nrest\n",
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    assert _text(completed.stdout) == "[one]\n[two]\n[]\n"


STDIN_ALL_MODULE = """
text: str = read_stdin(0)
print(len(text), text_count(text, "x"))
"""


def test_stdin_read_all_grows_its_buffer(tmp_path: Path, compiler):
    executable = build_native(STDIN_ALL_MODULE, tmp_path / "stdin_all", compiler)
    payload = "x" * 10000
    completed = subprocess.run(
        [str(executable)],
        input=payload,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    assert _text(completed.stdout) == f"{len(payload)} {len(payload)}\n"

