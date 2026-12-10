"""Tests for the Verity static type checker (:mod:`verity.checker`)."""

from __future__ import annotations

import pytest

from verity.ast import VerityType
from verity.checker import (
    ARGUMENT_MISMATCH,
    ARITY_MISMATCH,
    ASSIGNMENT_MISMATCH,
    CONDITION_NOT_BOOL,
    DUPLICATE_DEFINITION,
    ITEM_MISMATCH,
    MISSING_ANNOTATION,
    MISSING_RETURN,
    OPERATOR_MISMATCH,
    REDEFINITION_MISMATCH,
    RETURN_MISMATCH,
    SYNTAX_ERROR,
    UNDEFINED_NAME,
    UNKNOWN_ATTRIBUTE,
    UNSUPPORTED,
    CheckResult,
    TypeChecker,
    check_file,
    check_source,
)
from verity.errors import VerityRuntimeError, VerityTypeError

VALID = '''
LIMIT: int = 3


def add(a: int, b: int) -> int:
    return a + b


def clamp(value: int, low: int = 0, high: int = LIMIT) -> int:
    if value < low:
        return low
    if value > high:
        return high
    return value


def label(value: int) -> str:
    if value > 0:
        return "positive"
    return "other"


class Counter:
    start: int

    def __init__(self, start: int) -> None:
        self.start = start

    def next(self, step: int) -> int:
        return self.start + step


total: int = add(1, 2)
counter: Counter = Counter(total)
second: int = counter.next(step=1)
names: list[str] = ["a", "b"]
sizes: dict[str, int] = {"a": 1}
maybe: int | None = None
ratio: float = 1
flag: bool = True
'''


def codes(result: CheckResult) -> list:
    return [diagnostic.code for diagnostic in result.diagnostics]


def only(result: CheckResult) -> str:
    assert len(result.diagnostics) == 1, result.format()
    return result.diagnostics[0].code


def check(body: str, **kwargs) -> CheckResult:
    return check_source(body, **kwargs)


# ---------------------------------------------------------------------------
# Happy path and interface extraction
# ---------------------------------------------------------------------------


def test_valid_module_checks_clean():
    result = check(VALID, path="valid.vty")

    assert isinstance(result, CheckResult)
    assert result.ok is True
    assert result.diagnostics == ()
    assert result.path == "valid.vty"
    assert result.format() == ""
    assert result.raise_if_errors() is None


def test_valid_module_exposes_interface():
    interface = check(VALID).interface

    assert [fn.name for fn in interface.functions] == ["add", "clamp", "label"]
    add = interface.function("add")
    assert add is not None
    assert add.is_fully_annotated is True
    assert str(add.returns) == "int"
    assert [param.name for param in add.params] == ["a", "b"]
    assert interface.class_("Counter").method("next").returns == VerityType("int")
    assert interface.class_("Counter").field("start").type == VerityType("int")
    assert [variable.name for variable in interface.variables] == [
        "LIMIT",
        "total",
        "counter",
        "second",
        "names",
        "sizes",
        "maybe",
        "ratio",
        "flag",
    ]
    assert str(interface.variables[6].type) == "int | None"


def test_a_static_method_has_no_implicit_receiver():
    result = check(
        '''
class Money:
    cents: int = 0

    @staticmethod
    def cents_of(cents: int, scale: int = 2) -> int:
        return cents * scale

    def scaled(self, scale: int = 2) -> int:
        return self.cents * scale


wallet: Money = Money()
print(Money.cents_of(5), wallet.cents_of(5, scale=4), wallet.scaled(3))
''',
        path="static.vty",
    )

    assert result.ok is True, result.format()
    money = result.interface.class_("Money")
    # Every parameter of a static method is the caller's to pass, while an
    # instance method still takes its receiver implicitly.
    assert money.method("cents_of").is_method is False
    assert [param.name for param in money.method("cents_of").params] == [
        "cents",
        "scale",
    ]
    assert money.method("scaled").is_method is True


def test_a_static_method_still_needs_its_required_arguments():
    result = check(
        '''
class Money:
    cents: int = 0

    @staticmethod
    def cents_of(cents: int) -> int:
        return cents


wallet: Money = Money()
value: int = wallet.cents_of()
''',
        path="static.vty",
    )

    assert only(result) == ARITY_MISMATCH
    assert "missing required argument 'cents'" in result.format()


def test_type_checker_class_is_reusable():
    checker = TypeChecker()

    first = checker.check_source(VALID)
    second = checker.check_source("value: int = 1\n")

    assert first.ok is True
    assert second.ok is True
    assert [variable.name for variable in second.interface.variables] == ["value"]


def test_interface_is_json_friendly():
    payload = check(VALID).as_dict()

    assert payload["ok"] is True
    assert payload["diagnostics"] == []
    assert payload["interface"]["functions"][0]["name"] == "add"


# ---------------------------------------------------------------------------
# Syntax and annotation parsing
# ---------------------------------------------------------------------------


def test_syntax_error_becomes_verity001_diagnostic():
    result = check("def broken(:\n", path="bad.vty")

    assert result.ok is False
    assert only(result) == "VRT001"
    assert result.diagnostics[0].line >= 1
    assert result.diagnostics[0].filename == "bad.vty"


def test_invalid_annotation_is_reported():
    result = check("value: list[int, str] = []\n")

    assert result.ok is False
    assert only(result) == "VRT140"


def test_raise_if_errors_raises_pytypeerror():
    result = check("value: int = 'text'\n")

    with pytest.raises(VerityTypeError) as excinfo:
        result.raise_if_errors()

    assert excinfo.value.diagnostics == result.diagnostics
    assert excinfo.value.code == ASSIGNMENT_MISMATCH


# ---------------------------------------------------------------------------
# Annotations are mandatory
# ---------------------------------------------------------------------------


def test_missing_parameter_annotation():
    result = check("def greet(name) -> str:\n    return 'hi'\n")

    diagnostic = result.diagnostics[0]
    assert diagnostic.code == MISSING_ANNOTATION
    assert "name" in diagnostic.message
    assert diagnostic.line == 1


def test_missing_return_annotation():
    result = check("def greet(name: str):\n    return name\n")

    diagnostic = result.diagnostics[0]
    assert diagnostic.code == MISSING_ANNOTATION
    assert "return" in diagnostic.message
    assert result.interface.function("greet").missing_annotations == ("return",)


def test_missing_module_variable_annotation():
    result = check("answer = 42\n")

    assert only(result) == MISSING_ANNOTATION
    assert "answer" in result.diagnostics[0].message


def test_missing_annotations_are_always_errors():
    result = TypeChecker().check_source("def greet(name):\n    return name\n")

    assert result.ok is False
    assert result.diagnostics
    assert {diagnostic.severity for diagnostic in result.diagnostics} == {"error"}
    assert codes(result) == [MISSING_ANNOTATION, MISSING_ANNOTATION]


def test_self_is_not_required_to_be_annotated():
    result = check(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "    def grow(self, amount: int) -> int:\n"
        "        return self.size + amount\n"
    )

    assert result.ok is True, result.format()


# ---------------------------------------------------------------------------
# Assignments and names
# ---------------------------------------------------------------------------


def test_annotated_assignment_mismatch():
    result = check("value: int = 'text'\n")

    assert only(result) == ASSIGNMENT_MISMATCH
    assert "int" in result.diagnostics[0].message
    assert "str" in result.diagnostics[0].message


def test_reassignment_mismatch():
    result = check("value: int = 1\nvalue = 'text'\n")

    assert codes(result) == [REDEFINITION_MISMATCH]


def test_assignment_widening_to_float():
    assert check("value: float = 1\n").ok is True


def test_union_and_list_assignments():
    assert check("value: int | None = None\nvalue = 3\n").ok is True
    assert check("items: list[int] = []\nitems = [1, 2]\n").ok is True

    bad = check("items: list[int] = ['a']\n")
    assert only(bad) == ASSIGNMENT_MISMATCH


def test_undefined_name():
    result = check("value: int = missing\n")

    assert UNDEFINED_NAME in codes(result)
    assert "missing" in result.format()


def test_bool_is_not_an_int():
    result = check("value: int = True\n")

    assert only(result) == ASSIGNMENT_MISMATCH



# ---------------------------------------------------------------------------
# Return statements
# ---------------------------------------------------------------------------


def test_return_type_mismatch():
    result = check("def give() -> int:\n    return 'no'\n")

    assert only(result) == RETURN_MISMATCH
    assert "int" in result.diagnostics[0].message


def test_bare_return_in_non_none_function():
    result = check("def give() -> int:\n    return\n")

    assert RETURN_MISMATCH in codes(result)


def test_return_none_is_allowed_for_none_annotation():
    assert check("def log() -> None:\n    return\n").ok is True
    assert check("def log() -> None:\n    return None\n").ok is True


def test_missing_return_statement():
    result = check("def give(flag: bool) -> int:\n    if flag:\n        return 1\n")

    assert MISSING_RETURN in codes(result)
    assert "int" in result.format()


def test_complete_branches_need_no_final_return():
    source = (
        "def give(flag: bool) -> int:\n"
        "    if flag:\n"
        "        return 1\n"
        "    else:\n"
        "        return 2\n"
    )

    assert check(source).ok is True


# ---------------------------------------------------------------------------
# Conditions and operators
# ---------------------------------------------------------------------------


def test_condition_must_be_bool():
    result = check("if 1:\n    pass\n")

    assert only(result) == CONDITION_NOT_BOOL
    assert "int" in result.diagnostics[0].message


def test_while_condition_must_be_bool():
    result = check("while 'x':\n    pass\n")

    assert only(result) == CONDITION_NOT_BOOL


def test_operator_mismatch():
    result = check("value: int = 1 + 'a'\n")

    assert OPERATOR_MISMATCH in codes(result)


def test_unary_operator_mismatch():
    result = check("value: int = -'a'\n")

    assert only(result) == OPERATOR_MISMATCH


def test_type_promoting_arithmetic():
    source = (
        "whole: int = 1 + 2\n"
        "fraction: float = 1 / 2\n"
        "floored: int = 7 // 2\n"
        "joined: str = 'a' + 'b'\n"
        "negated: bool = not True\n"
        "compared: bool = 1 < 2\n"
    )

    assert check(source).ok is True


# ---------------------------------------------------------------------------
# Calls
# ---------------------------------------------------------------------------


def test_call_arity_mismatch():
    result = check_source(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "\n"
        "value: int = add(1)\n"
    )

    assert ARITY_MISMATCH in codes(result)
    assert "add" in result.format()


def test_call_argument_mismatch():
    result = check_source(
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "\n"
        "value: int = add(1, 'a')\n"
    )

    assert ARGUMENT_MISMATCH in codes(result)
    assert "b" in result.format()


def test_call_unknown_function():
    result = check("value: int = nope(1)\n")

    assert UNDEFINED_NAME in codes(result)



def test_builtin_calls_are_typed():
    source = (
        "names: list[str] = ['a']\n"
        "size: int = len(names)\n"
        "text: str = str(1)\n"
        "number: int = int('2')\n"
        "decimal: float = float(2)\n"
        "truth: bool = bool(1)\n"
        "total: int = abs(-3)\n"
        "count: int = len('abc')\n"
    )

    assert check(source).ok is True, check(source).format()


def test_builtin_call_argument_mismatch():
    result = check("value: int = len(1)\n")

    assert ARGUMENT_MISMATCH in codes(result)


def test_native_primitives_are_typed():
    source = (
        "buffer: int = buffer_new()\n"
        "buffer_append(buffer, 'x')\n"
        "buffer_append_char(buffer, 44)\n"
        "buffer_append_line(buffer, 'x')\n"
        "size: int = buffer_len(buffer)\n"
        "body: str = buffer_text(buffer)\n"
        "items: int = sequence_new()\n"
        "sequence_push(items, body)\n"
        "sequence_set(items, 0, 'y')\n"
        "head: str = sequence_get(items, 0)\n"
        "joined: str = sequence_join(items, '-')\n"
        "fields: int = text_split(joined, '-')\n"
        "rows: int = text_lines(body)\n"
        "table: int = table_new()\n"
        "table_set(table, 'k', joined)\n"
        "stored: str = table_get(table, 'k')\n"
        "known: bool = table_has(table, 'k')\n"
        "dropped: bool = table_delete(table, 'k')\n"
        "print(size, head, sequence_len(fields), sequence_len(rows))\n"
        "print(stored, known, dropped)\n"
        "print(text_upper(body), text_lower(body), text_slice(body, 0, 2))\n"
        "print(text_rfind(body, 'a'), text_count(body, 'a'))\n"
        "print(text_replace(body, 'a', 'b'), f'[{text_lstrip(body)}]')\n"
        "print(text_startswith(body, 'a'), text_endswith(body, 'a'))\n"
        "print(text_is_space(body), text_is_digit(body), text_is_alpha(body))\n"
        "print(text_is_alnum(body))\n"
        "stream: int = file_open('x', 'r')\n"
        "print(file_eof(stream), file_size('x'), file_close(stream))\n"
        "print(file_write(stream, 'x'), file_flush(stream))\n"
        "line: str = file_read_line(stream)\n"
        "print(line, file_read(stream), append_text('x', 'y'))\n"
        "print(file_exists('x'), remove_file('x'), make_directory('x'))\n"
        "write_stdout('x')\n"
        "buffer_clear(buffer)\n"
        "sequence_clear(items)\n"
        "table_clear(table)\n"
        "print(table_len(table), table_key_at(table, 0), table_value_at(table, 0))\n"
        "print(read_stdin_line(), buffer_len(buffer), sequence_len(items))\n"
    )

    assert check(source).ok is True, check(source).format()


def test_native_primitive_arity_mismatch():
    missing = check("buffer_append(buffer_new())\n")

    assert ARITY_MISMATCH in codes(missing)
    assert "buffer_append" in missing.format()

    # A surplus argument has no declared parameter, so blaming it must not walk
    # past the signature: before this was pinned, three arguments to a
    # two-argument primitive raised IndexError out of the checker itself.
    surplus = check("buffer_append(buffer_new(), 'x', 'y')\n")

    assert only(surplus) == ARITY_MISMATCH
    assert "at most 2" in surplus.format()


def test_native_primitive_argument_mismatch():
    result = check("buffer_append(0, 1)\n")

    assert ARGUMENT_MISMATCH in codes(result)


def test_native_primitive_result_type_mismatch():
    result = check("value: str = buffer_len(buffer_new())\n")

    assert ASSIGNMENT_MISMATCH in codes(result)


def test_native_primitive_unit_cannot_be_a_value():
    result = check("value: int = buffer_clear(buffer_new())\n")

    assert only(result) == ASSIGNMENT_MISMATCH


def test_stdin_primitives_are_typed():
    source = "line: str = read_stdin_line()\ntext: str = read_stdin(64)\n"

    assert check(source).ok is True, check(source).format()


def test_list_methods_are_typed():
    good = (
        "names: list[str] = []\n"
        "names.append('a')\n"
        "names.extend(['b'])\n"
        "first: str = names.pop()\n"
        "where: int = names.index('a')\n"
    )
    assert check(good).ok is True, check(good).format()

    bad = check("names: list[str] = []\nnames.append(1)\n")
    assert ARGUMENT_MISMATCH in codes(bad)


def test_dict_methods_are_typed():
    good = (
        "sizes: dict[str, int] = {'a': 1}\n"
        "value: int | None = sizes.get('a')\n"
        "keys: list[str] = sizes.keys()\n"
        "values: list[int] = sizes.values()\n"
    )
    assert check(good).ok is True, check(good).format()

    bad = check("sizes: dict[str, int] = {}\nsizes.get(1)\n")
    assert ARGUMENT_MISMATCH in codes(bad)


def test_tuple_methods_are_the_two_read_only_ones():
    good = (
        "items: tuple[int, ...] = (1, 2)\n"
        "seen: int = items.count(1)\n"
        "where: int = items.index(2)\n"
    )
    assert check(good).ok is True, check(good).format()

    bad = check("items: tuple[int, ...] = (1, 2)\nitems.index('a')\n")
    assert ARGUMENT_MISMATCH in codes(bad)

    # A tuple never mutates, so the list methods have no spelling for it.
    mutating = check("items: tuple[int, ...] = (1, 2)\nitems.append(3)\n")
    assert UNKNOWN_ATTRIBUTE in codes(mutating)


def test_string_methods_are_typed():
    good = (
        "names: list[str] = ['a']\n"
        "shout: str = names[0].upper()\n"
        "parts: list[str] = names[0].split(',')\n"
        "starts: bool = names[0].startswith('a')\n"
        "digit: bool = names[0].isdigit()\n"
        "letter: bool = names[0].isalpha()\n"
        "alnum: bool = names[0].isalnum()\n"
        "space: bool = names[0].isspace()\n"
        "where: int = names[0].find('a')\n"
        "swapped: str = names[0].replace('a', 'b')\n"
    )
    assert check(good).ok is True, check(good).format()

    wrong_result = check("count: int = 'a'.isdigit()\n")
    assert ASSIGNMENT_MISMATCH in codes(wrong_result)

    too_many = check("count: bool = 'a'.isdigit('b')\n")
    assert ARITY_MISMATCH in codes(too_many)


def test_int_parses_a_base():
    good = "hex: int = int('ff', 16)\ndecimal: int = int('10')\n"
    assert check(good).ok is True, check(good).format()

    wrong_text = check("value: int = int(1, 16)\n")
    assert ARGUMENT_MISMATCH in codes(wrong_text)

    wrong_base = check("value: int = int('10', '2')\n")
    assert ARGUMENT_MISMATCH in codes(wrong_base)

    too_many = check("value: int = int('10', 2, 3)\n")
    assert ARITY_MISMATCH in codes(too_many)


# ---------------------------------------------------------------------------
# Containers
# ---------------------------------------------------------------------------


def test_list_indexing_and_item_types():
    good = "items: list[int] = [1, 2]\nfirst: int = items[0]\n"
    assert check(good).ok is True

    wrong_item = check("items: list[int] = [1]\ntext: str = items[0]\n")
    assert ASSIGNMENT_MISMATCH in codes(wrong_item)

    wrong_index = check("items: list[int] = [1]\nfirst: int = items['a']\n")
    assert ITEM_MISMATCH in codes(wrong_index)


def test_dict_indexing_and_item_types():
    good = "sizes: dict[str, int] = {'a': 1}\nvalue: int = sizes['a']\n"
    assert check(good).ok is True

    wrong_key = check("sizes: dict[str, int] = {}\nvalue: int = sizes[1]\n")
    assert ITEM_MISMATCH in codes(wrong_key)

    wrong_value = check("sizes: dict[str, int] = {}\nvalue: str = sizes['a']\n")
    assert ASSIGNMENT_MISMATCH in codes(wrong_value)


def test_for_loop_binds_element_type():
    good = (
        "names: list[str] = ['a']\n"
        "shouted: list[str] = []\n"
        "for name in names:\n"
        "    shouted.append(name.upper())\n"
    )
    assert check(good).ok is True, check(good).format()

    bad = check("for name in 5:\n    pass\n")
    assert ITEM_MISMATCH in codes(bad)


def test_branch_scopes_merge_into_union():
    source = (
        "flag: bool = True\n"
        "if flag:\n"
        "    label: str = 'yes'\n"
        "else:\n"
        "    label: int = 0\n"
        "value: int | str = label\n"
    )

    assert check(source).ok is True, check(source).format()


# ---------------------------------------------------------------------------
# Classes
# ---------------------------------------------------------------------------


def test_unknown_attribute_and_method():
    missing_field = check_source(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "box: Box = Box()\n"
        "value: int = box.missing\n"
    )
    assert UNKNOWN_ATTRIBUTE in codes(missing_field)

    missing_method = check_source(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "box: Box = Box()\n"
        "box.bogus()\n"
    )
    assert UNKNOWN_ATTRIBUTE in codes(missing_method)


def test_constructor_and_method_arity():
    empty = check_source("class Box:\n    size: int\n\nbox: Box = Box()\n")
    assert empty.ok is True

    result = check_source(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "    def __init__(self, size: int) -> None:\n"
        "        self.size = size\n"
        "\n"
        "box: Box = Box()\n"
    )
    assert ARITY_MISMATCH in codes(result)


def test_method_argument_mismatch():
    result = check_source(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "    def grow(self, amount: int) -> int:\n"
        "        return self.size + amount\n"
        "\n"
        "box: Box = Box()\n"
        "value: int = box.grow('a')\n"
    )

    assert ARGUMENT_MISMATCH in codes(result)


def test_attribute_assignment_is_checked():
    result = check_source(
        "class Box:\n"
        "    size: int\n"
        "\n"
        "    def reset(self) -> None:\n"
        "        self.size = 'big'\n"
    )

    assert ASSIGNMENT_MISMATCH in codes(result)


# ---------------------------------------------------------------------------
# Classes and inheritance
# ---------------------------------------------------------------------------

SHAPES = '''
class Shape:

    """A closed figure."""

    sides: int = 0

    def __init__(self, sides: int) -> None:
        self.sides = sides

    def scaled(self, factor: int) -> int:
        return self.sides * factor

    def label(self) -> str:
        return "shape"


class Square(Shape):
    edge: int = 0

    def __init__(self, edge: int) -> None:
        super().__init__(4)
        self.edge = edge

    def label(self) -> str:
        return super().label() + "!"
'''


def test_a_subclass_satisfies_its_base_annotation():
    result = check(
        SHAPES
        + '''
def area(shape: Shape) -> int:
    return shape.scaled(2)


square: Square = Square(3)
shape: Shape = square
value: int = area(square)
'''
    )

    assert result.ok is True, result.format()


def test_a_base_does_not_satisfy_a_subclass_annotation():
    result = check(
        SHAPES
        + '''
shape: Shape = Shape(4)
square: Square = shape
'''
    )

    assert only(result) == ASSIGNMENT_MISMATCH
    assert "'square' is declared as Square but assigned Shape" in result.format()


def test_inherited_fields_and_methods_resolve_through_the_bases():
    result = check(
        SHAPES
        + '''
square: Square = Square(3)
sides: int = square.sides
doubled: int = square.scaled(2)
'''
    )

    assert result.ok is True, result.format()


def test_an_inherited_field_is_written_with_its_declared_type():
    result = check(
        SHAPES
        + '''
class Wide(Square):
    def widen(self) -> None:
        self.sides = 6
        self.sides = "wide"
'''
    )

    assert only(result) == ASSIGNMENT_MISMATCH
    assert "'sides' is declared as int but assigned str" in result.format()


def test_a_subclass_runs_the_constructor_it_inherits():
    inherited = check(
        '''
class Shape:
    sides: int

    def __init__(self, sides: int) -> None:
        self.sides = sides


class Square(Shape):
    edge: int = 0


square: Square = Square(4)
'''
    )
    assert inherited.ok is True, inherited.format()

    missing = check(
        '''
class Shape:
    sides: int

    def __init__(self, sides: int) -> None:
        self.sides = sides


class Square(Shape):
    edge: int = 0


square: Square = Square()
'''
    )
    assert only(missing) == ARITY_MISMATCH
    assert "Square() is missing required argument 'sides'" in missing.format()


def test_an_override_replaces_the_inherited_signature():
    result = check(
        SHAPES
        + '''
class Tall(Square):
    def label(self, width: int) -> str:
        return "tall"


tall: Tall = Tall(2)
text: str = tall.label()
'''
    )

    assert only(result) == ARITY_MISMATCH
    assert "Tall.label() is missing required argument 'width'" in result.format()


def test_super_delegates_to_the_base_and_keeps_its_types():
    result = check(
        SHAPES + "\nsquare: Square = Square(3)\ntext: str = square.label()\n"
    )

    assert result.ok is True, result.format()


def test_super_checks_the_arguments_of_the_base_method():
    result = check(
        SHAPES
        + '''
class Round(Square):
    def scaled(self, factor: int) -> int:
        return super().scaled("two")
'''
    )

    assert only(result) == ARGUMENT_MISMATCH
    assert "Round.scaled() argument 'factor' expects int, got str" in result.format()


def test_super_without_an_inherited_method_is_unknown():
    result = check(
        '''
class Shape:
    sides: int


class Square(Shape):
    def rotate(self) -> str:
        return super().rotate()
'''
    )

    assert only(result) == UNKNOWN_ATTRIBUTE
    assert "no base of Square declares a method 'rotate'" in result.format()


@pytest.mark.parametrize(
    "body", ["parent = super()", "first: str = super('a')"]
)
def test_super_is_verifiable_only_as_a_receiver(body):
    result = check(
        "class Shape:\n"
        "    def label(self) -> str:\n"
        '        return "shape"\n'
        "\n\n"
        "class Square(Shape):\n"
        "    def label(self) -> str:\n"
        f"        {body}\n"
        '        return "square"\n'
    )

    assert only(result) == UNSUPPORTED


def test_super_outside_a_method_is_unsupported():
    result = check(
        '''
class Shape:
    sides: int


def label() -> str:
    return super().label()
'''
    )

    assert only(result) == UNSUPPORTED
    assert "super() is verifiable only inside a method" in result.format()


def test_a_base_must_be_a_class_of_the_module():
    primitive = check("class Square(int):\n    sides: int = 0\n")
    assert only(primitive) == UNSUPPORTED
    assert "cannot inherit 'int'" in primitive.format()

    variable = check("base: int = 0\n\n\nclass Square(base):\n    sides: int = 0\n")
    assert only(variable) == UNSUPPORTED

    missing = check("class Square(Missing):\n    sides: int = 0\n")
    assert only(missing) == UNDEFINED_NAME
    assert "undefined base class 'Missing'" in missing.format()


def test_a_base_declared_below_the_subclass_is_not_reachable():
    result = check(
        '''
class Square(Shape):
    sides: int = 0


class Shape:
    edge: int = 0
'''
    )

    assert only(result) == UNDEFINED_NAME


def test_a_duplicate_base_is_rejected():
    result = check(
        '''
class Shape:
    sides: int = 0


class Square(Shape, Shape):
    edge: int = 0
'''
    )

    assert only(result) == DUPLICATE_DEFINITION
    assert "class 'Square' already inherits 'Shape'" in result.format()


def test_a_diamond_shares_one_base():
    result = check(
        '''
class Root:
    depth: int = 0


class Left(Root):
    left: int = 0


class Right(Root):
    right: int = 0


class Leaf(Left, Right):
    leaf: int = 0


leaf: Leaf = Leaf()
value: int = leaf.depth + leaf.left + leaf.right + leaf.leaf
'''
    )

    assert result.ok is True, result.format()
    # `Root` is reachable from both bases but appears in the MRO once.
    names = [cls.name for cls in result.interface.mro("Leaf")]
    assert names == ["Leaf", "Left", "Root", "Right"]


def test_a_class_member_call_names_its_own_receiver():
    result = check(
        SHAPES
        + '''
square: Square = Square(3)
value: int = Shape.scaled(square, 2)
text: str = Shape.label(square)
'''
    )

    assert result.ok is True, result.format()


def test_the_interface_records_the_bases():
    interface = check(SHAPES).interface

    assert interface.class_("Shape").bases == ()
    assert interface.class_("Square").bases == ("Shape",)
    assert [cls.name for cls in interface.mro("Square")] == ["Square", "Shape"]
    declared = interface.as_dict()["classes"]
    square = next(item for item in declared if item["name"] == "Square")
    assert square["bases"] == ["Shape"]


# ---------------------------------------------------------------------------
# Unsupported constructs, duplicates, imports
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "with open('x') as handle:\n    pass\n",
        "try:\n    pass\nexcept ValueError:\n    pass\n",
        "async def fetch() -> None:\n    pass\n",
        "match 1:\n    case 1:\n        pass\n",
    ],
)
def test_unsupported_constructs_are_rejected(source):
    result = check(source)

    assert result.ok is False
    assert UNSUPPORTED in codes(result)


def test_duplicate_definition_is_rejected():
    result = check_source(
        "def twice() -> int:\n"
        "    return 1\n"
        "\n"
        "def twice() -> int:\n"
        "    return 2\n"
    )

    assert DUPLICATE_DEFINITION in codes(result)


def test_imports_are_allowed_and_typed_as_any():
    result = check(
        "import math\n"
        "from os import path\n"
        "value: Any = math.pi\n"
        "joined: Any = path.join('a', 'b')\n"
    )

    assert result.ok is True, result.format()


def test_imported_names_do_not_become_module_variables():
    interface = check("import math\n").interface

    assert interface.variables == ()
    assert interface.functions == ()


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def test_check_file_reads_and_checks(tmp_path):
    path = tmp_path / "module.vty"
    path.write_text("value: int = 1\n", encoding="utf-8")

    result = check_file(path)

    assert result.ok is True
    assert result.path == str(path)
    assert result.interface.variables[0].name == "value"


def test_check_file_reports_syntax_errors(tmp_path):
    path = tmp_path / "broken.vty"
    path.write_text("value: int = (\n", encoding="utf-8")

    result = check_file(path)

    assert result.ok is False
    assert codes(result) == ["VRT001"]


def test_check_file_tolerates_utf8_bom(tmp_path):
    path = tmp_path / "bom.vty"
    path.write_text("value: int = 1\n", encoding="utf-8-sig")

    result = check_file(path)

    assert result.ok is True
    assert result.codes == ()


def test_syntax_error_message_does_not_repeat_the_location():
    result = check("value: int = (\n", path="broken.vty")

    diagnostic = result.diagnostics[0]
    assert diagnostic.code == SYNTAX_ERROR
    assert "broken.vty" not in diagnostic.message
    assert "syntax error" in diagnostic.message


def test_check_file_missing_raises_pyruntimeerror(tmp_path):
    with pytest.raises(VerityRuntimeError) as excinfo:
        check_file(tmp_path / "absent.vty")

    assert excinfo.value.phase == "compile"


def test_diagnostics_render_with_location():
    result = check_source("value: int = 'text'\n", path="demo.vty")
    rendered = str(result.diagnostics[0])

    assert rendered.startswith("demo.vty:1: error VRT200:")
    assert result.diagnostics[0].as_dict()["line"] == 1


def test_check_result_helpers():
    result = check_source("value: missing\n", path="demo.vty")

    assert result.ok is False
    assert result.errors == result.diagnostics
    assert result.warnings == ()
    assert result.has(UNDEFINED_NAME) is True
    assert result.has("VRT999") is False

