"""Tests for the self-hosted native driver.

``src/driver/driver.vty`` is a second implementation of the command line, written
in Verity and compiled by this backend itself.  One session fixture builds it
through :mod:`verity.toolchain` and hands the resulting binary to every test, so
the driver is exercised exactly as a user would.

The comparisons are behavioural rather than textual: ``check`` has to reach the
same verdict as :func:`verity.checker.check_source` and blame the same line, ``run``
has to print what the virtual machine prints, and a binary built from the
driver's C unit has to behave like one built from the frontend's unit.  The
driver deliberately covers a subset -- it interprets straight-line module bodies
and has no ``**`` operator -- so those refusals are pinned too, with the
diagnostic code they use (``VRT901``).  The last test closes the loop: the driver
lowering its own source has to produce a binary that checks that source.
"""

from __future__ import annotations

import io
import re
import subprocess
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from verity.checker import check_source
from verity.native import (
    DRIVER_SOURCE,
    CProgram,
    NativeError,
    build_program,
    compile_source_to_c,
    discover_compiler,
    run_executable,
)
from verity.primitives import NATIVE_PRIMITIVES
from verity.runner import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, execute
from verity.toolchain import build_driver, build_stage_two


def _text(captured: str) -> str:
    """Normalise captured output, which is CRLF-translated on Windows."""
    return captured.replace("\r\n", "\n")


def write(tmp_path: Path, name: str, text: str) -> Path:
    """Write ``text`` to ``tmp_path / name`` and return the path."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.lstrip("\n"), encoding="utf-8", newline="\n")
    return path


def run_driver(driver: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run the driver binary with ``arguments`` and capture both streams."""
    return subprocess.run(
        [str(driver), *arguments], capture_output=True, text=True, check=False
    )


def emulate(source: str) -> tuple[int, str]:
    """Run ``source`` on the virtual machine and capture ``(exit, stdout)``."""
    result = check_source(source, path="module.vty")
    assert result.ok, [str(item) for item in result.diagnostics]
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        status = execute(result)
    return status, buffer.getvalue()


def blamed_line(stderr: str, path: Path) -> int:
    """The line number of the first diagnostic the driver wrote."""
    first = stderr.splitlines()[0]
    remainder = first.split(str(path) + ":", 1)[1]
    return int(remainder.split(":")[0])


@pytest.fixture(scope="session")
def compiler():
    """A usable host C compiler, or a skip when the machine has none."""
    host = discover_compiler()
    if host is None:
        pytest.skip("no C compiler available (set VERITY_CC to enable)")
    return host


@pytest.fixture(scope="session")
def driver(compiler, tmp_path_factory) -> Path:
    """Build ``driver.vty`` once, through the one-call toolchain helper."""
    return build_driver(
        compiler=compiler, directory=tmp_path_factory.mktemp("driver")
    )


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------


def test_driver_checks_its_own_source(driver: Path) -> None:
    completed = run_driver(driver, "check", str(DRIVER_SOURCE))

    assert completed.returncode == EXIT_OK, completed.stderr
    assert completed.stderr == ""
    assert completed.stdout.strip() == f"{DRIVER_SOURCE}: ok"


def test_frontend_accepts_the_driver_source() -> None:
    text = DRIVER_SOURCE.read_text(encoding="utf-8")
    result = check_source(text, path=str(DRIVER_SOURCE))

    assert result.ok, [str(item) for item in result.diagnostics]


def test_driver_reports_its_version(driver: Path) -> None:
    completed = run_driver(driver, "version")

    assert completed.returncode == EXIT_OK
    assert completed.stdout.strip().startswith("verity ")


@pytest.mark.parametrize("arguments", [(), ("help",), ("--help",)])
def test_driver_prints_its_usage(driver: Path, arguments: tuple[str, ...]) -> None:
    completed = run_driver(driver, *arguments)

    assert completed.returncode == (EXIT_OK if arguments else EXIT_USAGE)
    assert completed.stdout.startswith("usage: verity ")


def test_driver_rejects_an_unknown_command(driver: Path) -> None:
    completed = run_driver(driver, "frobnicate", "module.vty")

    assert completed.returncode == EXIT_USAGE
    assert "unknown command" in completed.stderr


# ---------------------------------------------------------------------------
# check: the same verdict as the frontend
# ---------------------------------------------------------------------------

#: Sources the driver had to learn: trailing commas, implicit concatenation of
#: string literals, calls with several arguments and floor division.
ACCEPTED = [
    pytest.param(
        "def pair(a: int, b: int,) -> int:\n    return a * 10 + b\n",
        id="trailing-comma",
    ),
    pytest.param('label: str = "py" "++"\n', id="implicit-concat"),
    pytest.param(
        """
def concat(a: str, b: str) -> str:
    return a + b


print(concat("a", "b"))
""",
        id="several-arguments",
    ),
    pytest.param("half: int = 7 // 2\n", id="floor-division"),
    pytest.param("print(7 // 2, 7.5 // 2.0, -7 // 2)\n", id="floor-division-values"),
]


@pytest.mark.parametrize("source", ACCEPTED)
def test_driver_check_accepts_what_the_frontend_accepts(
    driver: Path, tmp_path: Path, source: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    result = check_source(source, path=str(path))
    completed = run_driver(driver, "check", str(path))

    assert result.ok, [str(item) for item in result.diagnostics]
    assert completed.returncode == EXIT_OK, completed.stderr


#: Sources that must fail, one per diagnostic family the driver shares with the
#: frontend: a value is missing, a name is undefined, a parameter is untyped and
#: an assignment contradicts its declaration.
REJECTED = [
    pytest.param("x: int = \n", id="missing-value"),
    pytest.param("print(missing)\n", id="undefined-name"),
    pytest.param("def f(a):\n    return a\n", id="untyped-parameter"),
    pytest.param('x: int = "text"\n', id="wrong-assignment"),
]


@pytest.mark.parametrize("source", REJECTED)
def test_driver_check_blames_the_line_the_frontend_blames(
    driver: Path, tmp_path: Path, source: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    result = check_source(source, path=str(path))
    completed = run_driver(driver, "check", str(path))

    assert not result.ok
    assert completed.returncode == EXIT_FAILURE
    assert blamed_line(completed.stderr, path) == result.diagnostics[0].line


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(b"value: int = 2\r\nprint(value * 3)\r\n", id="crlf"),
        pytest.param(b"value: int = 2\r\nprint(value * 3)", id="crlf-no-final-newline"),
        pytest.param(b"value: int = 2\nprint(value * 3)", id="lf-no-final-newline"),
    ],
)
def test_driver_reads_a_module_line_by_line(
    driver: Path, tmp_path: Path, text: bytes
) -> None:
    """The loader takes a stream: CRLF endings and a missing final newline both work."""
    path = tmp_path / "module.vty"
    path.write_bytes(text)
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_OK, completed.stderr
    assert _text(completed.stdout) == "6\n"


# ---------------------------------------------------------------------------
# run: the same output as the virtual machine
# ---------------------------------------------------------------------------

#: Straight-line module bodies, which is the subset ``run`` interprets: values
#: of every native kind, arithmetic (including floor division), locals, and
#: calls to builtins.  Each one must print exactly what the VM prints.
RUNNABLE = [
    pytest.param("print(1 + 2, 7 - 2, 3 * 4, 8 // 3, 7 / 2)\n", id="arithmetic"),
    pytest.param(
        "a: int = 7\nb: int = 2\nprint(a - b, a * b, a // b)\n", id="locals"
    ),
    pytest.param(
        "x: float = 7.5\ny: float = 2.0\nprint(x // y, x / y)\n", id="floats"
    ),
    pytest.param('name: str = "py" "++"\nprint(name + "!")\n', id="concatenation"),
    #: The delimiters of the driver's own bookkeeping, inside a value it keeps.
    pytest.param(
        'text: str = "a;b=c:d"\nprint(text, len(text))\n', id="punctuation"
    ),
    pytest.param("flag: bool = 1 < 2\nprint(flag, 2 == 3, not flag)\n", id="booleans"),
    pytest.param(
        'a: str = "ab"\nb: str = "cd"\nprint(a + b, len(a + b))\n', id="assignments"
    ),
    pytest.param("total: int = 7\nprint(total / 2, total // 2, -total // 2)\n", id="mixed"),
]


@pytest.mark.parametrize("source", RUNNABLE)
def test_driver_run_matches_the_virtual_machine(
    driver: Path, tmp_path: Path, source: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    status, expected = emulate(source)
    completed = run_driver(driver, "run", str(path))

    assert status == EXIT_OK
    assert completed.returncode == EXIT_OK, completed.stderr
    assert _text(completed.stdout) == expected


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("if True:\n    print(1)\n", id="if"),
        pytest.param(
            "count: int = 0\nwhile count < 2:\n    count = count + 1\n", id="while"
        ),
    ],
)
def test_driver_run_refuses_a_block_it_cannot_interpret(
    driver: Path, tmp_path: Path, source: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr


def test_driver_reports_a_power_it_cannot_lower(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "base: int = 2\nprint(base ** 3)\n")
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "**" in completed.stderr


def test_driver_lowers_an_any_binding_through_the_runtime(
    driver: Path, tmp_path: Path
) -> None:
    source = 'value: Any = 1\nprint(value)\nvalue = "text"\nprint(value == "text")\n'
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "dynamic_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # A module value starts as the zero the runtime reads as `None`, because a
    # constructor call is not a constant initializer.
    assert 'static verity_any g_value = {VRT_ANY_UNIT, (verity_int)0, 0.0, ""};' in emitted
    assert "g_value = verity_any_of_int(1);" in emitted
    assert 'g_value = verity_any_of_str("text");' in emitted
    assert "verity_print_any(g_value);" in emitted
    assert 'verity_any_equal(g_value, verity_any_of_str("text"))' in emitted


def test_driver_wraps_an_any_argument_at_the_call_site(
    driver: Path, tmp_path: Path
) -> None:
    source = "def identity(item: Any) -> Any:\n    return item\n\nprint(identity(1))\n"
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "identity_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    assert "static verity_any verity_fn_identity(verity_any v_item);" in emitted
    assert "verity_print_any(verity_fn_identity(verity_any_of_int(1)));" in emitted


def test_driver_run_refuses_an_any_binding(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "value: Any = 1\nprint(value)\n")
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`Any`" in completed.stderr


# ---------------------------------------------------------------------------
# compile: C that builds into the program the frontend builds
# ---------------------------------------------------------------------------

#: A module with the constructs the driver had to learn: a two-argument call, a
#: trailing comma, implicit concatenation, floor division, a loop and a function
#: whose signature has to be recorded before the module body is walked.
UNIT_SOURCE = """
def pair(a: int, b: int,) -> int:
    return a * 10 + b


def label() -> str:
    return "ver" "ity"


total: int = 0
step: int = 0
while step < 3:
    total = total + step
    step = step + 1
print(label(), pair(1, 2,), 7 // 2, 7.5 // 2.0, total)
"""

#: What :data:`UNIT_SOURCE` prints, pinned so the binary comparisons are anchored.
UNIT_OUTPUT = "verity 12 3 3.0 3\n"


def test_driver_compiles_the_unit_the_frontend_compiles(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", UNIT_SOURCE)
    unit = tmp_path / "driver_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    assert unit.exists()
    assert completed.stdout.strip() == f"wrote {unit}"

    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(UNIT_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == UNIT_OUTPUT
    assert _text(frontend_run.stdout) == UNIT_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


#: A class lowers to the record storage the seed backend emits, so both paths
#: have to build the same program: a handle, a field struct, trapping accessors,
#: identity, the `<Point object>` rendering, and a constructor that runs
#: `__init__`.  The module exercises every one of them.
CLASS_SOURCE = """
class Point:
    x: int
    y: int

    def __init__(self, x: int, y: int) -> None:
        self.x = x
        self.y = y

    def total(self) -> int:
        return self.x + self.y

    def shift(self, step: int) -> None:
        self.x = self.x + step


point: Point = Point(1, 2)
print(point.total())
point.shift(10)
print(point.x)
print(point)
print(point == point)
print(point == Point(1, 2))
print(Point(3, 4).total())
point.shift(Point(0, 0).total() + 1)
print(point.x)
"""

#: What :data:`CLASS_SOURCE` prints, pinned like :data:`UNIT_OUTPUT`.
CLASS_OUTPUT = "3\n11\n<Point object>\nTrue\nFalse\n7\n12\n"

#: Exit status a native trap uses (``VRT_EXIT_TRAP`` in the runtime header).
TRAP_EXIT = 70


def test_driver_compiles_a_class_the_frontend_compiles(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", CLASS_SOURCE)
    unit = tmp_path / "class_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(CLASS_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == CLASS_OUTPUT
    assert _text(frontend_run.stdout) == CLASS_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


def test_driver_emits_the_record_storage_a_class_becomes(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", CLASS_SOURCE)
    unit = tmp_path / "class_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # A record value is one `verity_int`, and the runtime owns the storage.
    assert "typedef struct verity_Point {" in emitted
    assert "result.handle = verity__record_new(sizeof(verity__Point_data));" in emitted
    # A field remembers whether it was ever set, and reading it traps if not.
    assert "unsigned char verity__set_x;" in emitted
    assert "static inline verity_int verity_Point_get_x(verity_Point value) {" in emitted
    assert '"attribute \'x\' of Point is not set"' in emitted
    assert (
        "static inline void verity_Point_set_x(verity_Point value, verity_int item) {"
        in emitted
    )
    # Identity, the rendering, and the helper `Point(1, 2)` becomes: the call is
    # an expression, so the allocation cannot be hoisted into statements.
    assert "return left.handle == right.handle;" in emitted
    assert 'return "<Point object>";' in emitted
    assert (
        "static inline verity_Point verity_Point_construct(verity_int v_x,"
        " verity_int v_y) {"
        in emitted
    )
    assert "verity_fn_Point___init__(result, v_x, v_y);" in emitted
    # The class block has to precede the module value that names it.
    assert emitted.index("typedef struct verity_Point {") < emitted.index(
        "static verity_Point g_point"
    )


def test_driver_traps_on_a_field_the_constructor_never_set(
    driver: Path, compiler, tmp_path: Path
) -> None:
    source = """
class Point:
    x: int
    y: int

    def __init__(self, x: int) -> None:
        self.x = x


point: Point = Point(1)
print(point.y)
"""
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "trap_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    program = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "program",
        name="program",
    )
    finished = run_executable(program)

    assert finished.returncode == TRAP_EXIT
    assert "is not set" in (finished.stdout or "") + (finished.stderr or "")


def test_driver_lowers_the_truth_value_of_an_instance(
    driver: Path, compiler, tmp_path: Path
) -> None:
    """An instance is always true, which the seed backend cannot say yet."""
    source = """
class Flag:
    name: str

    def __init__(self, name: str) -> None:
        self.name = name


def shown(flag: Flag) -> str:
    if flag:
        return "live " + flag.name
    return "unset"


print(shown(Flag("go")))
"""
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "truth_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    assert "static inline verity_bool verity_Flag_truth(verity_Flag value) {" in emitted
    assert "if (verity_Flag_truth(" in emitted
    program = build_program(
        CProgram(source=emitted, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "program",
        name="program",
    )
    finished = run_executable(program)

    assert finished.returncode == EXIT_OK
    assert _text(finished.stdout) == "live go\n"


def test_driver_run_refuses_a_class(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "class Point:\n    x: int\n\nprint(1)\n")
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`class`" in completed.stderr


#: A class that inherits: a base with fields and a method of its own, a subclass
#: that composes them and hands itself to the base's `__init__`.  The seed
#: backend refuses inheritance outright -- "a native class is a flat record with
#: no bases to inherit a method from" -- so there is no second program to diff
#: against here: the driver leads, and the output is pinned instead.
INHERITANCE_SOURCE = """
class Node:
    kind: str
    line: int

    def __init__(self, kind: str, line: int) -> None:
        self.kind = kind
        self.line = line

    def where(self) -> str:
        return self.kind + "@" + str(self.line)


class Module(Node):
    body: list[Any]

    def __init__(self, line: int) -> None:
        Node.__init__(self, "Module", line)
        self.body = []


def described(node: Node) -> str:
    return node.where()


module: Module = Module(7)
print(module.kind)
print(module.where())
print(described(module))
module.line = 9
print(module.where())
print(str(module))
"""

#: What :data:`INHERITANCE_SOURCE` prints, pinned like :data:`CLASS_OUTPUT`.
INHERITANCE_OUTPUT = "Module\nModule@7\nModule@7\nModule@9\n<Module object>\n"


def test_driver_emits_the_fields_a_subclass_inherits(
    driver: Path, tmp_path: Path
) -> None:
    """A subclass records its base's fields first, and answers for all of them."""
    path = write(tmp_path, "module.vty", INHERITANCE_SOURCE)
    unit = tmp_path / "inherit_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # The inherited fields open the subclass's struct, which is what makes the
    # base's own struct a byte-identical prefix of it.
    start = emitted.index("typedef struct verity__Module_data {")
    fields = emitted[start:emitted.index("} verity__Module_data;", start)]
    assert fields.index("verity__set_kind;") < fields.index("verity__set_line;")
    assert fields.index("verity__set_line;") < fields.index("verity__set_body;")
    # Each class answers for the whole chain: `module.kind` is the subclass's
    # own accessor, and the base's accessors read a subclass record directly.
    assert (
        "static inline verity_str verity_Module_get_kind(verity_Module value) {"
        in emitted
    )
    assert "verity__record_prefix(value.handle, sizeof(verity__Node_data))" in emitted
    assert "verity__record_bytes(value.handle, sizeof(verity__Module_data))" in emitted
    # Every handover of a subclass value to its base is one conversion.
    assert (
        "static inline verity_Node verity_Module_as_Node(verity_Module value) {"
        in emitted
    )
    assert (
        'verity_fn_Node___init__(verity_Module_as_Node(v_self), "Module", v_line));'
        in emitted
    )
    assert "verity_fn_described(verity_Module_as_Node(g_module))" in emitted
    assert "verity_fn_Node_where(verity_Module_as_Node(g_module))" in emitted


def test_driver_runs_a_class_that_inherits(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", INHERITANCE_SOURCE)
    unit = tmp_path / "inherit_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    program = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "program",
        name="program",
    )
    finished = run_executable(program)

    assert finished.returncode == EXIT_OK
    assert _text(finished.stdout) == INHERITANCE_OUTPUT


#: Every inheritance shape the driver stops at, with the phrase it stops with.
#: One base per class, declared before its subclass, is the whole of what a
#: native record composes, so anything else is a diagnostic rather than a
#: half-lowered record.
BASE_CLASS_REFUSALS = [
    (
        "class Child(Base):\n    x: int\n",
        "`Base` is not a class declared before `Child`",
    ),
    ("class Child(Child):\n    x: int\n", "cannot inherit from itself"),
    (
        "class A:\n    x: int\n\n\nclass B:\n    y: int\n\n\n"
        "class Child(A, B):\n    z: int\n",
        "multiple inheritance",
    ),
    (
        "class A:\n    x: int\n\n\nclass B(A):\n    x: int\n",
        "inherits the field `x` from `A`",
    ),
]


@pytest.mark.parametrize(("source", "expected"), BASE_CLASS_REFUSALS)
def test_driver_refuses_an_inheritance_it_cannot_lower(
    driver: Path, tmp_path: Path, source: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert expected in completed.stderr


def test_driver_refuses_a_class_field_default(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "class Point:\n    x: int = 0\n")
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "field default" in completed.stderr


#: A module whose defs default their tail parameters.  A native function has no
#: place to keep a default, so both backends write the literal at each call that
#: leaves the argument out -- one C parameter per parameter, one signature.  That
#: makes this rung parity rather than a place where the driver leads, so the two
#: programs are built and their output compared.
DEFAULT_SOURCE = """
def offset(step: int = 1) -> int:
    return step + 10


def label(text: str = "x", tag: str = "!") -> str:
    return text + tag


class Point:
    x: int

    def __init__(self, x: int = 3) -> None:
        self.x = x

    def shifted(self, step: int = 2) -> int:
        return self.x + step


print(offset())
print(offset(4))
print(label())
print(label("a", "?"))
point: Point = Point()
print(point.x)
print(point.shifted())
print(Point(9).shifted())
"""

#: What :data:`DEFAULT_SOURCE` prints, pinned like :data:`CLASS_OUTPUT`.
DEFAULT_OUTPUT = "11\n14\nx!\na?\n3\n5\n11\n"


def test_driver_fills_a_parameter_default_at_the_call(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", DEFAULT_SOURCE)
    unit = tmp_path / "default_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # The def keeps every parameter it declares: a default is not a second
    # signature, it is the argument a call is allowed to leave out.
    assert "static verity_int verity_fn_offset(verity_int v_step) {" in emitted
    assert (
        "static verity_str verity_fn_label(verity_str v_text, verity_str v_tag) {"
        in emitted
    )
    # Every call that leaves an argument out carries the literal instead.
    assert "verity_print_int(verity_fn_offset(1));" in emitted
    assert "verity_fn_offset(4)" in emitted
    assert 'verity_print_str(verity_fn_label("x", "!"));' in emitted
    assert "verity_Point_construct(3);" in emitted
    assert "verity_fn_Point_shifted(g_point, 2)" in emitted

    from_driver = build_program(
        CProgram(source=emitted, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(DEFAULT_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert driver_run.returncode == frontend_run.returncode == EXIT_OK
    assert _text(driver_run.stdout) == DEFAULT_OUTPUT
    assert _text(frontend_run.stdout) == DEFAULT_OUTPUT


def test_driver_defaults_an_any_parameter_to_none(
    driver: Path, tmp_path: Path
) -> None:
    """`names: Any = None` becomes the `Any` tag `None` is, at the call."""
    source = """
def widen(value: Any = None) -> str:
    if value == None:
        return "none"
    return "some"


print(widen())
print(widen("text"))
"""
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "any_default_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    assert "verity_fn_widen(verity_any_of_unit())" in emitted
    assert 'verity_fn_widen(verity_any_of_str("text"))' in emitted


#: Defaults the driver cannot fill, with the code and phrase it stops with: a
#: default that is no literal cannot be evaluated at the call (VRT901, a shape
#: outside the subset), and a parameter without one has to be written there
#: (VRT900, the arity every call had before defaults existed).
DEFAULT_REFUSALS = [
    (
        "def f(value: int = 1 + 1) -> int:\n    return value\n",
        "VRT901",
        "a parameter default has to be a literal",
    ),
    (
        'def f(value: str = 0) -> str:\n    return value\n\n\nprint(f())\n',
        "VRT901",
        "has no native representation",
    ),
    (
        "def f(first: int, second: int) -> int:\n    return first\n\n\nprint(f(1))\n",
        "VRT900",
        "needs argument 2, which has no default",
    ),
    (
        "def f(first: int, second: int = 2) -> int:\n    return first\n\n\nprint(f())\n",
        "VRT900",
        "needs argument 1, which has no default",
    ),
]


@pytest.mark.parametrize(("source", "code", "expected"), DEFAULT_REFUSALS)
def test_driver_refuses_a_default_it_cannot_fill(
    driver: Path, tmp_path: Path, source: str, code: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert code in completed.stderr
    assert expected in completed.stderr


# ---------------------------------------------------------------------------
# list[str]: the container the driver lowers, and its edges
# ---------------------------------------------------------------------------

#: A `list[str]` built inside a def, returned, grown, indexed, measured, walked
#: with a `for`, tested with `in` and truth, and cleared -- the whole of what a
#: container means to the driver.
LIST_SOURCE = """
def build(prefix: str) -> list[str]:
    names: list[str] = []
    names.append(prefix + "1")
    names.append(prefix + "2")
    return names


def longest(names: list[str]) -> int:
    return len(names)


names: list[str] = build("item-")
names.append("tail")
print(len(names))
print(names[1])
print(longest(names))
for name in names:
    print(name)
print("tail" in names)
print("nope" in names)
if names:
    print("full")
names.clear()
print(len(names))
"""

#: What :data:`LIST_SOURCE` prints, pinned like :data:`UNIT_OUTPUT`.
LIST_OUTPUT = "3\nitem-2\n3\nitem-1\nitem-2\ntail\nTrue\nFalse\nfull\n0\n"


def test_driver_compiles_a_list_the_frontend_compiles(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", LIST_SOURCE)
    unit = tmp_path / "list_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(LIST_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == LIST_OUTPUT
    assert _text(frontend_run.stdout) == LIST_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


def test_driver_emits_the_sequence_a_list_becomes(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", LIST_SOURCE)
    unit = tmp_path / "list_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # A list is a sequence handle with a C type of its own, so a parameter list
    # recorded as text still reads back as the right kind.
    assert "static verity_strlist g_names = (verity_int)-1;" in emitted
    assert "static verity_strlist verity_fn_build(verity_str v_prefix);" in emitted
    assert "static verity_int verity_fn_longest(verity_strlist v_names);" in emitted
    # An empty sequence is the zero of the kind; `[]` means the same thing.
    assert "verity_strlist v_names = verity_seq_new();" in emitted
    # Growth and reads go through the runtime's sequence helpers.
    assert 'verity_seq_push(v_names, verity_str_concat(v_prefix, "1"));' in emitted
    assert 'verity_seq_push(g_names, "tail");' in emitted
    assert "verity_print_int(((verity_int)verity_seq_len(g_names)));" in emitted
    assert "verity_print_str(verity_seq_get(g_names, 1));" in emitted
    assert "if ((verity_seq_len(g_names) > 0)) {" in emitted
    assert "verity_seq_clear(g_names);" in emitted


def test_driver_run_refuses_a_list(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "names: list[str] = []\n")
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`list[str]`" in completed.stderr


def test_driver_run_refuses_a_list_of_any(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "items: list[Any] = []\n")
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`list[Any]`" in completed.stderr


# ---------------------------------------------------------------------------
# tuple[str, ...]: the read-only container, the loop that walks it, and `in`
# ---------------------------------------------------------------------------

#: One module's worth of tuples: a display with two items and one with a single
#: item (the trailing comma), a subscript, `index`, `count`, `len`, membership,
#: and a `for` over a def's answer -- the whole of what a tuple means.
TUPLE_SOURCE = """
STOPS: tuple[str, ...] = (";", ",")
ONE: tuple[str, ...] = ("solo",)


def stops() -> tuple[str, ...]:
    return STOPS


def is_stop(text: str) -> bool:
    return text in stops()


def rank(text: str) -> int:
    if text in stops():
        return stops().index(text)
    return -1


def walk() -> int:
    total: int = 0
    for stop in stops():
        total = total + len(stop)
    return total


print(len(STOPS))
print(ONE[0])
print(STOPS.index(","))
print(STOPS.count(";"))
print(is_stop(","))
print(is_stop("+"))
print(rank(","))
print(walk())
for stop in STOPS:
    print(stop)
"""

#: What :data:`TUPLE_SOURCE` prints.  The seed's native backend lowers the same
#: program, so this rung is parity too and the test compares the two programs.
TUPLE_OUTPUT = "2\nsolo\n1\n1\nTrue\nFalse\n1\n2\n;\n,\n"


def test_driver_walks_a_tuple_the_frontend_walks(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", TUPLE_SOURCE)
    unit = tmp_path / "tuple_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(TUPLE_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == TUPLE_OUTPUT
    assert _text(frontend_run.stdout) == TUPLE_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


def test_driver_emits_the_tuple_a_display_becomes(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", TUPLE_SOURCE)
    unit = tmp_path / "tuple_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # A tuple is a struct over the handle, so its C type is a type of its own and
    # the dead handle a module value starts from needs braces.
    assert "static verity_tuple g_STOPS = {(verity_int)-1};" in emitted
    assert "static verity_tuple verity_fn_stops(void);" in emitted
    # The display is one call, whatever it holds -- including the one-item form.
    assert 'g_STOPS = verity_tuple_of(2, ";", ",");' in emitted
    assert 'g_ONE = verity_tuple_of(1, "solo");' in emitted
    # Reads go through the tuple family, never the sequence one.
    assert "verity_print_int(((verity_int)verity_tuple_len(g_STOPS)));" in emitted
    assert "verity_print_str(verity_tuple_get(g_ONE, 0));" in emitted
    assert 'verity_print_int(verity_tuple_index(g_STOPS, ","));' in emitted
    assert 'verity_print_int(verity_tuple_count(g_STOPS, ";"));' in emitted
    assert "verity_tuple_contains(verity_fn_stops(), v_text)" in emitted
    # A `for` copies the container once and walks it by index.
    assert "verity_tuple verity_loop1 = verity_fn_stops();" in emitted
    assert (
        "for (verity_int verity_index1 = 0; verity_index1 < "
        "verity_tuple_len(verity_loop1); verity_index1 = verity_index1 + 1) {"
    ) in emitted
    assert "v_stop = verity_tuple_get(verity_loop1, verity_index1);" in emitted


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("TABLE: tuple[str, ...] = ()\\n", "empty tuple"),
        ('TABLE: tuple[str, ...] = (1, 2)\\n', "holds `str` items only"),
        ('TABLE: tuple[str, ...] = ("a",)\nTABLE.append("b")\n', "immutable"),
        ("count: int = 0\nfor count in 5:\n    print(count)\n", "walks a container"),
        ('text: str = "abc"\nprint("a" in text)\n', "substring"),
    ],
)
def test_driver_refuses_a_tuple_it_cannot_lower(
    driver: Path, tmp_path: Path, source: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert expected in completed.stderr


def test_driver_run_refuses_a_tuple(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", 'TABLE: tuple[str, ...] = ("a",)\n')
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`tuple[str, ...]`" in completed.stderr


# ---------------------------------------------------------------------------
# dict[str, int]: one handle-backed table, keyed by text
# ---------------------------------------------------------------------------

#: One module's worth of dicts: an empty literal, a write from a def through a
#: `dict[str, int]` parameter, a read, `len`, `in` and `not in`, the print, a
#: `for` over the keys, and a second dict whose keys a loop computes.  That is
#: the whole of what `dict[str, int]` means in the driver.
DICT_SOURCE = """
COUNTS: dict[str, int] = {}


def add(tally: dict[str, int], key: str) -> None:
    if key in tally:
        tally[key] = tally[key] + 1
    else:
        tally[key] = 1


def total(tally: dict[str, int]) -> int:
    running: int = 0
    for key in tally:
        running = running + tally[key]
    return running


add(COUNTS, "a")
add(COUNTS, "a")
add(COUNTS, "b")
print(len(COUNTS))
print(COUNTS["a"])
print(total(COUNTS))
print("b" in COUNTS)
print("z" in COUNTS)
print("z" not in COUNTS)
print(COUNTS)
for key in COUNTS:
    print(key + "=" + str(COUNTS[key]))

squares: dict[str, int] = {}
index: int = 1
while index <= 3:
    squares["n" + str(index)] = index * index
    index = index + 1
print(squares)
print(total(squares))
"""

#: What :data:`DICT_SOURCE` prints.  The seed's native backend lowers the same
#: program -- `dict[str, int]` is the one instantiation it carries -- so this
#: rung is parity too and the test compares the two programs.
DICT_OUTPUT = (
    "2\n2\n3\nTrue\nFalse\nTrue\n{'a': 2, 'b': 1}\n"
    "a=2\nb=1\n{'n1': 1, 'n2': 4, 'n3': 9}\n14\n"
)


def test_driver_walks_a_dict_the_frontend_walks(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", DICT_SOURCE)
    unit = tmp_path / "dict_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(DICT_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == DICT_OUTPUT
    assert _text(frontend_run.stdout) == DICT_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


#: A dict display is one *expression*, so it lowers to one variadic call: the
#: pairs arrive in source order and the handle answers once they are stored.
#: This module writes one at module level, in a `return`, as an argument, with a
#: key computed by concatenation, with a key repeated, and with a trailing comma
#: -- and stores one into a field, since a field may be a dict.
DICT_DISPLAY_SOURCE = """
PRECEDENCE: dict[str, int] = {
    "|": 0,
    "^": 1,
    "+": 4,
    "*": 5,
}


def total(tally: dict[str, int]) -> int:
    running: int = 0
    for key in tally:
        running = running + tally[key]
    return running


def scan() -> dict[str, int]:
    return {"a": 1, "b": 2}


def tightest() -> str:
    best: str = ""
    top: int = 0
    for key in PRECEDENCE:
        if PRECEDENCE[key] > top:
            top = PRECEDENCE[key]
            best = key
    return best


class Board:
    scores: dict[str, int]

    def __init__(self) -> None:
        self.scores = {"ada": 3}


print(len(PRECEDENCE))
print(PRECEDENCE["*"])
print(total(PRECEDENCE))
print(PRECEDENCE)
print(tightest())
print(total({"one": 1, "two": 2}))
print({"n" + str(1): 7})
print({"dup": 1, "dup": 2})
print({"last": 3,})
print(scan())
board: Board = Board()
print(board.scores)
"""

#: What :data:`DICT_DISPLAY_SOURCE` prints.  `{'dup': 2}` is Python's answer to a
#: repeated key -- the last pair wins -- and every other line keeps the order the
#: display was written in.
DICT_DISPLAY_OUTPUT = (
    "4\n5\n10\n{'|': 0, '^': 1, '+': 4, '*': 5}\n*\n3\n"
    "{'n1': 7}\n{'dup': 2}\n{'last': 3}\n{'a': 1, 'b': 2}\n{'ada': 3}\n"
)


def test_driver_lowers_a_dict_display(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", DICT_DISPLAY_SOURCE)
    unit = tmp_path / "dict_display_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(DICT_DISPLAY_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == DICT_DISPLAY_OUTPUT
    assert _text(frontend_run.stdout) == DICT_DISPLAY_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


def test_driver_emits_one_call_for_a_dict_display(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", DICT_DISPLAY_SOURCE)
    unit = tmp_path / "dict_display_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")

    # The display is the count followed by every pair, spelled `key, item` and in
    # the order the source wrote them, which is what keeps Python's order.
    assert (
        'g_PRECEDENCE = verity_dict_str_int_of(4, "|", ((verity_int)(0)), '
        '"^", ((verity_int)(1)), "+", ((verity_int)(4)), '
        '"*", ((verity_int)(5)));' in emitted
    )
    assert (
        'return verity_dict_str_int_of(2, "a", ((verity_int)(1)), '
        '"b", ((verity_int)(2)));' in emitted
    )
    # A computed key is lowered where it stands, and a repeated one is stored
    # twice: the runtime's table is what decides that the second wins.
    assert 'verity_str_concat("n", verity_str_from_int(1))' in emitted
    assert (
        'verity_dict_str_int_of(2, "dup", ((verity_int)(1)), '
        '"dup", ((verity_int)(2)))' in emitted
    )
    # The trailing comma is a comma, not a third pair.
    assert 'verity_dict_str_int_of(1, "last", ((verity_int)(3)))' in emitted
    # The variadic helper is emitted with the rest of the dict block, and the
    # item is read back at the width `va_arg` reads it at.
    assert (
        "static inline verity_dict_str_int verity_dict_str_int_of"
        "(verity_int count, ...) {" in emitted
    )
    assert "key = va_arg(items, verity_str);" in emitted
    assert "item = va_arg(items, verity_int);" in emitted


def test_driver_emits_the_accessors_a_dict_needs(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", DICT_SOURCE)
    unit = tmp_path / "dict_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # A dict is a handle struct, so it is a C type of its own and a module value
    # starts from the dead handle, which needs braces.
    assert "typedef struct verity_dict_str_int {" in emitted
    assert "static verity_dict_str_int g_COUNTS = {(verity_int)-1};" in emitted
    assert (
        "static verity_unit verity_fn_add(verity_dict_str_int v_tally,"
        " verity_str v_key);"
    ) in emitted
    # One accessor block serves every dict in the module, over the runtime's dict
    # table: no helper is added to the header for it.
    assert "result.handle = verity__dict_new(sizeof(verity_int));" in emitted
    assert "return (verity_int)verity__dict_at(value.handle)->length;" in emitted
    assert '"dict key is not present"' in emitted
    assert "verity__dict_set(verity__dict_at(value.handle), key, &item);" in emitted
    assert '"dict key index out of range"' in emitted
    # A write, a read and `in`, each one call.
    assert (
        "verity_dict_str_int_set(v_tally, v_key, "
        "(verity_dict_str_int_get(v_tally, v_key) + 1));"
    ) in emitted
    assert "if (verity_dict_str_int_has(v_tally, v_key)) {" in emitted
    assert 'verity_print_int(verity_dict_str_int_get(g_COUNTS, "a"));' in emitted
    assert 'verity_print_bool(verity_dict_str_int_has(g_COUNTS, "b"));' in emitted
    # `not in` is the same call, negated, as it is over a container.
    assert (
        'verity_print_bool((!verity_dict_str_int_has(g_COUNTS, "z")));'
    ) in emitted
    # `len`, the print and the `for` have accessors of their own: the print
    # renders `{'a': 2}` the way Python does, and the loop binds the *key*.
    assert (
        "verity_print_int(((verity_int)verity_dict_str_int_len(g_COUNTS)));"
    ) in emitted
    assert "verity_print_str(verity_dict_str_int_text(g_COUNTS));" in emitted
    assert "verity_dict_str_int verity_loop2 = g_COUNTS;" in emitted
    assert (
        "verity__dict_step(verity_dict_str_int_len(verity_loop2), verity_size2)"
    ) in emitted
    assert "g_key = verity_dict_str_int_key_at(verity_loop2, verity_index2);" in emitted
    # A key may be computed, so the subscript takes any `str` expression.
    assert (
        'verity_dict_str_int_set(g_squares, verity_str_concat("n", '
        "verity_str_from_int(g_index)), (g_index * g_index));"
    ) in emitted


def test_driver_traps_on_a_key_the_module_never_stored(
    driver: Path, compiler, tmp_path: Path
) -> None:
    source = """
counts: dict[str, int] = {}
print(counts["missing"])
"""
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "trap_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    program = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "program",
        name="program",
    )
    finished = run_executable(program)

    assert finished.returncode == TRAP_EXIT
    assert "dict key is not present" in (finished.stdout or "") + (
        finished.stderr or ""
    )


def test_driver_keeps_the_dict_block_out_of_a_unit_without_one(
    driver: Path, tmp_path: Path
) -> None:
    """A module with no dict emits what it emitted before dicts were lowered."""
    source = """
names: list[str] = []
names.append("a")
print(len(names))
"""
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "plain_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    assert "verity_dict_str_int" not in unit.read_text(encoding="utf-8")


def test_driver_puts_the_dict_block_before_the_classes(
    driver: Path, tmp_path: Path
) -> None:
    """A field may be a dict, so the accessors have to come before the records."""
    source = """
class Bag:
    tally: dict[str, int]

    def __init__(self) -> None:
        self.tally = {}

    def put(self, key: str) -> None:
        self.tally[key] = 1

    def size(self) -> int:
        return len(self.tally)


bag: Bag = Bag()
bag.put("a")
bag.put("b")
print(bag.size())
print(bag.tally)
"""
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "bag_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    assert "verity_dict_str_int tally;" in emitted
    assert (
        "verity_dict_str_int_set(verity_Bag_get_tally(v_self), v_key, 1);"
    ) in emitted
    assert emitted.index("typedef struct verity_dict_str_int {") < emitted.index(
        "typedef struct verity_Bag {"
    )


#: Dicts the driver cannot lower, with the code and phrase it stops with: a
#: display that is not spelled right is a parse error (VRT900), while a dict
#: whose shape is outside the subset is refused by name (VRT901).
DICT_REFUSALS = [
    ("x: int = {}\n", "VRT901", "cannot hold the empty dict literal `{}`"),
    ("counts = {}\n", "VRT901", "needs an annotation"),
    ('counts: dict[str, int] = {1: 1}\n', "VRT901", "is keyed by str"),
    (
        'counts: dict[str, int] = {"a": "b"}\n',
        "VRT901",
        "cannot hold a dict[str, Any]",
    ),
    (
        'counts: dict[str, Any] = {"a": {}}\n',
        "VRT901",
        "is the widest a display lowers to",
    ),
    ('counts: dict[str, int] = {"a" 1}\n', "VRT900", "missing `:` in a dict display"),
    ('counts: dict[str, int] = {"a": 1\n', "VRT900", "missing `}` in a dict display"),
    ("print({})\n", "VRT901", "has nothing to print"),
    (
        'counts: dict[str, int] = {}\nprint(counts.get("a"))\n',
        "VRT901",
        "is read with a subscript",
    ),
    ("counts: dict[str, int] = {}\ncounts[1] = 2\n", "VRT901", "is keyed by str"),
    (
        'counts: dict[str, int] = {}\ncounts["a"] = "b"\n',
        "VRT901",
        "holds int values",
    ),
    (
        'counts: dict[str, int] = {}\ncounts["a"] += 1\n',
        "VRT901",
        "augmented assignment is outside the driver's subset",
    ),
    (
        "counts: dict[str, int] = {}\ncounts[:] = 1\n",
        "VRT901",
        "a slice of a `dict[str, int]`",
    ),
    ("counts: dict[str, str] = {}\n", "VRT901", "`dict[str, str]` has no native"),
    ("counts: dict[Any, int] = {}\n", "VRT901", "`dict[Any, int]` has no native"),
    ("counts: dict[str, Any] = {}\ncounts[1] = 2\n", "VRT901", "is keyed by str"),
    (
        "counts: dict[str, int] = {}\nprint(1 in counts)\n",
        "VRT901",
        "never one of its keys",
    ),
    (
        "counts: dict[str, int] = {}\nprint(1 not in counts)\n",
        "VRT901",
        "never one of its keys",
    ),
]


@pytest.mark.parametrize(("source", "code", "expected"), DICT_REFUSALS)
def test_driver_refuses_a_dict_it_cannot_lower(
    driver: Path, tmp_path: Path, source: str, code: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert code in completed.stderr
    assert expected in completed.stderr


def test_driver_run_refuses_a_dict(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "counts: dict[str, int] = {}\n")
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`dict[str, int]`" in completed.stderr


#: `dict[str, Any]` is the second instantiation the driver lowers: the same
#: `str` keys, a `verity_any` item.  The runtime's item-size-typed storage
#: carries a `verity_any` unchanged, so the only thing that differs from
#: `dict[str, int]` is the accessor block, which `dict_family` parameterises
#: now.  The seed's native backend refuses the annotation, so the driver leads
#: here and the emitted C is pinned rather than compared.
DICT_ANY_SOURCE = """
REGISTRY: dict[str, Any] = {}


def put(table: dict[str, Any], key: str, value: Any) -> None:
    table[key] = value


def fetch(table: dict[str, Any], key: str) -> Any:
    return table[key]


def size(table: dict[str, Any]) -> int:
    return len(table)


put(REGISTRY, "count", 3)
put(REGISTRY, "name", "verity")
print(size(REGISTRY))
print(fetch(REGISTRY, "name"))
print("count" in REGISTRY)
print(REGISTRY)
for key in REGISTRY:
    print(key)
FLAGS: dict[str, Any] = {"on": 1, "name": "verity"}
print(FLAGS)
"""


def test_driver_emits_the_dict_of_any_a_display_becomes(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", DICT_ANY_SOURCE)
    unit = tmp_path / "dict_any_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # The block is a struct over the runtime's table handle, and only the
    # instantiation the module actually names is written.
    assert "typedef struct verity_dict_str_any {" in emitted
    assert "verity_dict_str_int" not in emitted
    # The item is a `verity_any`: the storage is sized for one and `va_arg`
    # reads one back out of a display.
    assert "result.handle = verity__dict_new(sizeof(verity_any));" in emitted
    assert "item = va_arg(items, verity_any);" in emitted
    assert (
        "static inline verity_any verity_dict_str_any_get(verity_dict_str_any"
        " value, verity_str key) {" in emitted
    )
    # A store, a read, `in` and the `for` all name the `Any` family.
    assert "verity_dict_str_any_set(v_table, v_key, v_value);" in emitted
    assert "return verity_dict_str_any_get(v_table, v_key);" in emitted
    assert 'verity_dict_str_any_has(g_REGISTRY, "count")' in emitted
    assert "verity_dict_str_any verity_loop1 = g_REGISTRY;" in emitted
    assert "g_key = verity_dict_str_any_key_at(verity_loop1, verity_index1);" in emitted
    # A `str` value is printed with its quotes, the way Python's `repr` renders
    # one inside a container.
    assert "item.tag == VRT_ANY_STR" in emitted
    assert "verity_str_repr(item.text)" in emitted
    # A mixed display is the `Any` instantiation; an all-`int` one stays `int`.
    assert (
        "g_FLAGS = verity_dict_str_any_of(2, "
        '"on", verity_any_of_int(1), "name", verity_any_of_str("verity"));'
        in emitted
    )


def test_driver_runs_a_dict_of_any(driver: Path, compiler, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", DICT_ANY_SOURCE)
    unit = tmp_path / "dict_any_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    program = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "program",
        name="program",
    )
    finished = run_executable(program)

    assert finished.returncode == EXIT_OK
    assert _text(finished.stdout) == (
        "2\nverity\nTrue\n"
        "{'count': 3, 'name': 'verity'}\n"
        "count\nname\n"
        "{'on': 1, 'name': 'verity'}\n"
    )


def test_the_seed_still_refuses_a_dict_of_any() -> None:
    """The driver leads here: the seed's native backend names the annotation."""
    with pytest.raises(NativeError) as caught:
        compile_source_to_c("counts: dict[str, Any] = {}\n", path="module.vty")

    assert "dict[str, Any]" in str(caught.value)


def test_driver_run_refuses_a_dict_of_any(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", "counts: dict[str, Any] = {}\n")
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "`dict[str, Any]`" in completed.stderr


#: `not in` is the same membership test with the answer negated, so it takes the
#: same coercion.  The seed's native backend lowers it too, over a container and
#: over a dict, so the two programs are compared rather than pinned.
NOT_IN_SOURCE = """
names: list[str] = []
names.append("ada")
if "bob" not in names:
    print("no bob")
print("ada" not in names)
print(not "ada" in names)
counts: dict[str, int] = {}
counts["ada"] = 1
if "bob" not in counts:
    print("no bob in counts")
print("ada" not in counts)
print("bob" not in counts)
"""

#: What :data:`NOT_IN_SOURCE` prints.
NOT_IN_OUTPUT = "no bob\nFalse\nFalse\nno bob in counts\nFalse\nTrue\n"


def test_driver_negates_membership_the_way_the_frontend_does(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", NOT_IN_SOURCE)
    unit = tmp_path / "not_in_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    from_driver = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(NOT_IN_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == NOT_IN_OUTPUT
    assert _text(frontend_run.stdout) == NOT_IN_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


def test_driver_refuses_a_not_that_does_not_belong_to_not_in(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", "flag: bool = 1 not 2\n")
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT900" in completed.stderr
    assert "only `not in`" in completed.stderr


# ---------------------------------------------------------------------------
# list[Any]: the container the seed still refuses, so the driver leads
# ---------------------------------------------------------------------------

#: A `list[Any]` holding one value of every scalar kind the runtime tags, then
#: measured, indexed, tested for truth and cleared.  The seed's native backend
#: refuses the annotation outright, so there is nothing to compare against: the
#: driver leads here and the output below is the pin.
ANY_LIST_SOURCE = """
def build(prefix: str) -> list[Any]:
    items: list[Any] = []
    items.append(1)
    items.append(prefix + "x")
    items.append(2.5)
    items.append(True)
    return items


def count(items: list[Any]) -> int:
    return len(items)


items: list[Any] = build("p-")
print(len(items))
print(items[0])
print(items[1])
print(items[2])
print(items[3])
print(count(items))
if items:
    print("full")
items.clear()
print(len(items))
if not items:
    print("empty")
"""

#: What :data:`ANY_LIST_SOURCE` prints.
ANY_LIST_OUTPUT = "4\n1\np-x\n2.5\nTrue\n4\nfull\n0\nempty\n"


def test_driver_runs_a_list_of_any(driver: Path, compiler, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", ANY_LIST_SOURCE)
    unit = tmp_path / "any_list_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    program = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    finished = run_executable(program)

    assert _text(finished.stdout) == ANY_LIST_OUTPUT
    assert finished.returncode == EXIT_OK


def test_driver_emits_the_list_of_any_the_container_becomes(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", ANY_LIST_SOURCE)
    unit = tmp_path / "any_list_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # A `list[Any]` is a handle of its own type, so a parameter list recorded as
    # text reads back as `list[Any]` rather than as `list[str]`.
    assert "static verity_anylist g_items = (verity_int)-1;" in emitted
    assert "static verity_anylist verity_fn_build(verity_str v_prefix);" in emitted
    assert "static verity_int verity_fn_count(verity_anylist v_items);" in emitted
    # Every item is wrapped, which is what lets one list hold all four kinds.
    assert "verity_anylist v_items = verity_anylist_new();" in emitted
    assert "verity_anylist_push(v_items, verity_any_of_int(1));" in emitted
    assert (
        "verity_anylist_push(v_items, verity_any_of_str("
        'verity_str_concat(v_prefix, "x")));' in emitted
    )
    assert "verity_anylist_push(v_items, verity_any_of_float(2.5));" in emitted
    assert "verity_anylist_push(v_items, verity_any_of_bool(1));" in emitted
    # Reads, measurements, truth and clearing are the runtime's own helpers.
    assert "verity_print_any(verity_anylist_get(g_items, 2));" in emitted
    assert "verity_print_int(((verity_int)verity_anylist_len(g_items)));" in emitted
    assert "if ((verity_anylist_len(g_items) > 0)) {" in emitted
    assert "verity_anylist_clear(g_items);" in emitted


#: Every container shape the driver stops at, with the phrase it stops with.  A
#: list that half-lowered would break the fixpoint, so each one is a diagnostic.
CONTAINER_REFUSALS = [
    ('names: list[str] = ["a"]\n', "only the empty list literal"),
    ("names: list[str] = []\nprint(names)\n", "printing a `list[str]`"),
    (
        "names: list[str] = []\nfirst: list[str] = names[0:1]\n",
        "slice of a `list[str]`",
    ),
    ("names: list[str] = []\nnames.append(1)\n", "holds strings"),
    ('names: list[str] = []\nnames.index("a")\n', "`index()` on a `list[str]` is outside"),
    ("items: list[int] = []\n", "`list[int]` has no native representation"),
    ("items: list[Any] = []\nprint(items)\n", "printing a `list[Any]`"),
    (
        "items: list[Any] = []\nfirst: list[Any] = items[0:1]\n",
        "slice of a `list[Any]`",
    ),
    (
        "items: list[Any] = []\nfirst: list[str] = items\n",
        "so it cannot hold a list[Any]",
    ),
    (
        "items: list[Any] = []\nitems.append(items)\n",
        "a `list[Any]` holds one tagged value per item",
    ),
    ("items = []\n", "needs an annotation such as `items: list[Any]`"),
    ("items: Any = []\n", "so it cannot hold the empty list literal `[]`"),
    (
        "items: list[Any] = []\ncounts: dict[str, int] = {\"a\": 1}\n"
        "items.append(counts)\n",
        "a `list[Any]` holds one tagged value per item",
    ),
]


@pytest.mark.parametrize(("source", "expected"), CONTAINER_REFUSALS)
def test_driver_refuses_a_container_it_cannot_lower(
    driver: Path, tmp_path: Path, source: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert expected in completed.stderr


# ---------------------------------------------------------------------------
# str methods, container methods on a field, and keyword arguments
# ---------------------------------------------------------------------------

#: A `str` method is one runtime helper with the receiver first, a `list[str]`
#: field is changed where it stands because it already holds the handle, and an
#: argument may name the parameter it fills.  The seed's native backend lowers
#: the same program, so the two units are compared rather than pinned.
METHODS_SOURCE = """
class Bag:
    names: list[str]

    def __init__(self) -> None:
        self.names = []

    def add(self, name: str) -> None:
        self.names.append(name)

    def label(self, sep: str) -> str:
        return sep.join(self.names)


def describe(name: str, count: int, sep: str) -> str:
    return name + sep + str(count)


class Step:
    opcode: str
    argument: int

    def __init__(self, opcode: str, argument: int) -> None:
        self.opcode = opcode
        self.argument = argument

    def render(self) -> str:
        return self.opcode + " " + str(self.argument)


bag: Bag = Bag()
bag.add("alpha")
bag.add("beta")
print(bag.label(", "))
print(bag.names.pop())
print(str(len(bag.names)))
print("  Step 3  ".strip().upper())
print(str("abc".startswith("ab")))
print(str("abc".find("c")))
print(describe(name="total", count=3, sep=" = "))
# A construction names its parameters the same way a `def` does.
step: Step = Step(opcode="LOAD", argument=3)
print(step.render())
"""

#: What :data:`METHODS_SOURCE` prints.
METHODS_OUTPUT = (
    "alpha, beta\nbeta\n1\nSTEP 3\nTrue\n2\ntotal = 3\nLOAD 3\n"
)


def test_driver_lowers_the_methods_the_frontend_does(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", METHODS_SOURCE)
    unit = tmp_path / "methods_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # The receiver is the first argument of the helper, and `join` swaps sides
    # because the runtime takes the container first.
    assert "verity_str_strip(" in emitted
    assert "verity_str_upper(" in emitted
    assert "verity_seq_join(" in emitted
    # A `list[str]` answers the three methods that write, in place.
    assert "verity_seq_push(" in emitted
    assert "verity_seq_pop(" in emitted
    from_driver = build_program(
        CProgram(source=emitted, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(METHODS_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == METHODS_OUTPUT
    assert _text(frontend_run.stdout) == METHODS_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


#: A `list[Any]` of strings joined into one message: the shape the frontend's own
#: `errors` list has.  The seed's native backend refuses the annotation, so the
#: driver leads here and the output below is the pin.
ANY_JOIN_SOURCE = """
class Log:
    errors: list[Any]

    def __init__(self) -> None:
        self.errors = []

    def fail(self, message: str) -> None:
        self.errors.append(message)

    def report(self) -> str:
        return "; ".join(self.errors)


log: Log = Log()
log.fail("first")
log.fail("second")
print(log.report())
print(str(len(log.errors)))
print(str(log.errors.pop()))
print(str(len(log.errors)))
print(str(log.errors.pop(0)))
print(str(len(log.errors)))
"""

#: What :data:`ANY_JOIN_SOURCE` prints.
ANY_JOIN_OUTPUT = "first; second\n2\nsecond\n1\nfirst\n0\n"


def test_driver_joins_a_list_of_any(driver: Path, compiler, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", ANY_JOIN_SOURCE)
    unit = tmp_path / "any_join_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # One helper joins the items by their own text, and `pop()` names the last
    # item with `-1` because the runtime counts from the end.
    assert "verity_anylist_join(" in emitted
    assert "verity_anylist_pop(" in emitted
    program = build_program(
        CProgram(source=emitted, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    finished = run_executable(program)

    assert _text(finished.stdout) == ANY_JOIN_OUTPUT
    assert finished.returncode == EXIT_OK


#: `isinstance()` over every scalar and over a record: an `Any` carries the tag
#: that decides the first, and a record's class kind decides the second.  The
#: seed's native backend refuses the call outright ("a native class is a flat
#: record with no run-time tag"), so the driver leads here and the output below
#: is the pin -- `verity run` prints the same scalar lines and refuses the class
#: queries, which need the tag the record carries.
ISINSTANCE_SOURCE = """
class Payload:
    label: str

    def __init__(self) -> None:
        self.label = "payload"


class Note(Payload):
    pitch: int

    def __init__(self) -> None:
        self.label = "note"
        self.pitch = 1


def describe(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, Payload):
        return "payload"
    return "other"


holds: Any = 1
print(describe(holds))
holds = 2.5
print(describe(holds))
holds = "three"
print(describe(holds))
holds = True
print(describe(holds))
holds = Payload()
print(describe(holds))
holds = Note()
print(describe(holds))
# The tag numbers the class, so a base answers for what inherits from it.
print(str(isinstance(holds, Note)))
print(str(isinstance(holds, Payload)))
print(str(isinstance(holds, int)))
read_back: Payload = holds
print(read_back.label)
payload: Payload = Payload()
print(str(isinstance(payload, Payload)))
print(str(isinstance(payload, str)))
print(str(isinstance(True, int)))
print(str(isinstance(1, bool)))
"""

#: What :data:`ISINSTANCE_SOURCE` prints.
ISINSTANCE_OUTPUT = (
    "int\nfloat\nstr\nbool\npayload\npayload\nTrue\nTrue\nFalse\nnote\n"
    "True\nFalse\nTrue\nFalse\n"
)


def test_driver_compares_the_tag_for_isinstance(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", ISINSTANCE_SOURCE)
    unit = tmp_path / "isinstance_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # One comparison with the tag the value carries, and `int` is the one that
    # answers two tags because `bool` subclasses it.
    assert "verity_any_is_int(" in emitted
    assert "verity_any_is(" in emitted
    assert "VRT_ANY_STR" in emitted
    # A record is the handle and the class the prescan numbered, and reading one
    # back out of an `Any` is those two words again.
    assert "verity_any_of_record((verity_Payload_construct()).handle, 0)" in emitted
    assert "verity_Payload_of_handle(verity_any_as_record(g_holds))" in emitted
    # `isinstance()` stays one comparison per class the type names -- and a base
    # class answers for what inherits from it, so `Payload` names two.
    assert "verity_any_is_record(g_holds, 1)" in emitted
    assert (
        "(verity_any_is_record(g_holds, 0) || verity_any_is_record(g_holds, 1))"
        in emitted
    )
    program = build_program(
        CProgram(source=emitted, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    finished = run_executable(program)

    assert _text(finished.stdout) == ISINSTANCE_OUTPUT
    assert finished.returncode == EXIT_OK


def test_the_seed_still_refuses_an_isinstance() -> None:
    """The driver leads here: the seed's lowering names the tag it has not got."""
    with pytest.raises(NativeError) as caught:
        compile_source_to_c(
            'label: str = "text"\nprint(str(isinstance(label, str)))\n',
            path="module.vty",
        )

    assert "isinstance() cannot be lowered to native code" in str(caught.value)
    assert "no run-time tag" in str(caught.value)


#: The `isinstance()` calls the driver still stops at, with the phrase it stops
#: with: a type that is not declared, a missing type, and a type name no value
#: inhabits.  A record behind an `Any` used to be the first of them; it is
#: lowered now that the tag numbers a class.
ISINSTANCE_REFUSALS = [
    (
        "print(str(isinstance(1, Widget)))\n",
        "VRT902",
        "undefined type `Widget`",
    ),
    (
        "print(str(isinstance(1)))\n",
        "VRT900",
        "`isinstance()` takes a value and a type",
    ),
    (
        "print(str(isinstance(1, None)))\n",
        "VRT901",
        "`isinstance()` of `None` is outside the driver's subset",
    ),
    (
        "holds: Any = 1\nprint(str(isinstance(holds, Any)))\n",
        "VRT901",
        "`isinstance()` of `Any` is outside the driver's subset",
    ),
]


@pytest.mark.parametrize(("source", "code", "expected"), ISINSTANCE_REFUSALS)
def test_driver_refuses_an_isinstance_it_cannot_lower(
    driver: Path, tmp_path: Path, source: str, code: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert completed.stdout == ""
    assert code in completed.stderr
    assert expected in completed.stderr


#: `str()` of a record behind an `Any`, which the runtime has to refuse: a record
#: is `<Payload object>` in Python, and that text is the class's own, emitted in
#: the unit -- the runtime holds the handle and the class's number, not its name.
ANY_RECORD_TEXT_SOURCE = """
class Payload:
    label: str

    def __init__(self) -> None:
        self.label = "payload"


holds: Any = Payload()
print(holds)
"""


def test_driver_traps_on_the_text_of_a_record_behind_an_any(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", ANY_RECORD_TEXT_SOURCE)
    unit = tmp_path / "record_text_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    program = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "program",
        name="program",
    )
    finished = run_executable(program)

    assert finished.returncode == TRAP_EXIT
    assert "holds a record" in (finished.stdout or "") + (finished.stderr or "")


def test_driver_refuses_more_classes_than_a_tag_can_number(
    driver: Path, tmp_path: Path
) -> None:
    """A class's `Any` tag is one byte, so 240 classes is what fits."""
    source = ""
    index = 0
    while index < 241:
        source = (
            source
            + "class C"
            + str(index)
            + ":\n    tag: int\n\n    def __init__(self) -> None:\n"
            "        self.tag = "
            + str(index)
            + "\n\n\n"
        )
        index = index + 1
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "at most 240 classes" in completed.stderr


#: The methods and the arguments the driver still stops at, with the phrase it
#: stops with: a `str` name outside the set it lowers, a `split()` that names no
#: separator, an arity the frontend would have caught, and a keyword that does
#: not name the parameter at its position.
METHOD_REFUSALS = [
    (
        'print("x".title())\n',
        "VRT901",
        "`title()` on a `str` is outside the driver's subset",
    ),
    (
        'print("a b".split())\n',
        "VRT901",
        "`split()` with no separator is outside the driver's subset",
    ),
    (
        'print(str("abc".find("a", 1)))\n',
        "VRT900",
        "`find()` on a `str` takes 1 argument(s), not 2",
    ),
    (
        'print("abc".replace(1, "a"))\n',
        "VRT901",
        "`replace()` on a `str` takes a `str`",
    ),
    (
        "def pair(left: int, right: int) -> int:\n    return left + right\n\n\n"
        "print(pair(right=1, left=2))\n",
        "VRT901",
        "`right=` is not the parameter at position 1 of pair()",
    ),
    (
        "def pair(left: int, right: int) -> int:\n    return left + right\n\n\n"
        "print(pair(left=1, 2))\n",
        "VRT900",
        "a positional argument cannot follow a keyword argument",
    ),
    (
        'sep: str = ","\nprint(sep.join("abc"))\n',
        "VRT901",
        "`join()` joins the items of a `list[str]`",
    ),
]


@pytest.mark.parametrize(("source", "code", "expected"), METHOD_REFUSALS)
def test_driver_refuses_a_method_it_cannot_lower(
    driver: Path, tmp_path: Path, source: str, code: str, expected: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert code in completed.stderr
    assert expected in completed.stderr


#: Two defs that declare locals, so each body needs its declarations in front of
#: its first statement: C refuses a declaration once a statement has run.
LOCAL_SOURCE = """
def total(a: int) -> int:
    sum: int = a + 1
    if sum > 3:
        return sum
    return 0


def twice(a: int) -> int:
    sum: int = a * 2
    return sum


print(total(2), twice(4))
"""


def test_driver_puts_each_defs_locals_before_its_statements(
    driver: Path, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", LOCAL_SOURCE)
    unit = tmp_path / "unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    text = unit.read_text(encoding="utf-8")
    header = "static verity_int verity_fn_total(verity_int v_a) {\n"
    assert header in text
    # The declarations open the body, ahead of the statements that use them.
    assert text.split(header, 1)[1].startswith(
        "    verity_int v_sum = 0;\n    v_sum = (v_a + 1);\n"
    )
    # Each def keeps the blank line that separates it from the next one.
    assert text.count("}\n\nstatic verity_int verity_fn_twice(") == 1


# ---------------------------------------------------------------------------
# The native primitive surface: one table, checked and lowered like the frontend
# ---------------------------------------------------------------------------

#: A module over the primitive surface that stays inside the driver's own
#: subset, so the comparisons below are about the primitives and nothing else.
PRIMITIVE_SOURCE = """
buffer: int = buffer_new()
buffer_append(buffer, "ab")
buffer_append_char(buffer, 99)
buffer_append_line(buffer, "de")
print(buffer_len(buffer))
print(buffer_text(buffer))

items: int = sequence_new()
sequence_push(items, "a")
sequence_push(items, "b")
sequence_set(items, 0, "z")
print(sequence_len(items), sequence_get(items, 0), sequence_join(items, "-"))

table: int = table_new()
table_set(table, "name", "verity")
print(table_get(table, "name"), table_has(table, "name"), table_len(table))
print(table_delete(table, "name"), table_len(table))

print(text_upper("abc"), text_lower("ABC"), text_slice("hello", 1, 3))
print(text_replace("aXa", "a", "b"), text_count("aa", "a"), text_rfind("abc", "b"))
print(text_startswith("abc", "ab"), text_is_digit("12"), text_is_space(" "))
print(text_is_alpha("ab"), text_is_alnum("a1"), text_endswith("abc", "bc"))
"""

#: What :data:`PRIMITIVE_SOURCE` prints, pinned so the binary comparison is
#: anchored: the driver's unit and the frontend's unit have to agree on it.
PRIMITIVE_OUTPUT = (
    "6\nabcde\n\n"
    "2 z z-b\n"
    "verity True 1\n"
    "True 0\n"
    "ABC abc el\n"
    "bXb 2 1\n"
    "True True True\n"
    "True True True\n"
)

#: The letters `driver.vty` uses for the declared kinds, keyed by type name.
LETTERS = {"int": "i", "float": "f", "str": "s", "bool": "b", "None": "u"}


def driver_primitives() -> dict[str, tuple[str, str, str]]:
    """The driver's `PRIMITIVES` table, read back out of its own source."""
    text = DRIVER_SOURCE.read_text(encoding="utf-8")
    block = re.search(
        r"^PRIMITIVES: str = \((.*?)^\)", text, re.DOTALL | re.MULTILINE
    )
    assert block is not None, "driver.vty declares no PRIMITIVES table"
    entries = "".join(re.findall(r'"([^"]*)"', block.group(1))).split(";")
    parsed: dict[str, tuple[str, str, str]] = {}
    for entry in entries:
        if entry == "":
            continue
        name, fields = entry.split("=", 1)
        parameters, result, helper = fields.split(">")
        parsed[name] = (parameters, result, helper)
    return parsed


def test_driver_primitive_table_matches_the_backend() -> None:
    expected = {
        primitive.name: (
            "".join(LETTERS[str(item)] for item in primitive.parameters),
            LETTERS[str(primitive.returns)],
            primitive.function,
        )
        for primitive in NATIVE_PRIMITIVES.values()
    }

    assert driver_primitives() == expected


def test_driver_checks_the_primitive_surface(driver: Path, tmp_path: Path) -> None:
    path = write(tmp_path, "module.vty", PRIMITIVE_SOURCE)
    result = check_source(PRIMITIVE_SOURCE, path=str(path))
    completed = run_driver(driver, "check", str(path))

    assert result.ok, [str(item) for item in result.diagnostics]
    assert completed.returncode == EXIT_OK, completed.stderr
    assert completed.stderr == ""
    assert completed.stdout.strip() == f"{path}: ok"


def test_driver_compiles_the_primitive_surface(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", PRIMITIVE_SOURCE)
    unit = tmp_path / "primitive_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    text = unit.read_text(encoding="utf-8")
    for helper in ("verity_buf_append(", "verity_seq_join(", "verity_table_set("):
        assert helper in text, helper

    from_driver = build_program(
        CProgram(source=text, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "driver",
        name="program",
    )
    from_frontend = build_program(
        compile_source_to_c(PRIMITIVE_SOURCE, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "frontend",
        name="program",
    )

    driver_run = run_executable(from_driver)
    frontend_run = run_executable(from_frontend)

    assert _text(driver_run.stdout) == PRIMITIVE_OUTPUT
    assert _text(frontend_run.stdout) == PRIMITIVE_OUTPUT
    assert driver_run.returncode == frontend_run.returncode == EXIT_OK


#: Primitive calls that must fail in both frontends: an argument missing, one
#: too many, an argument of the wrong kind, and the `None` a statement-style
#: primitive answers where a value is required.
PRIMITIVE_REJECTED = [
    pytest.param("buffer: int = buffer_new()\nbuffer_append(buffer)\n", id="too-few"),
    pytest.param(
        'buffer: int = buffer_new()\nbuffer_append(buffer, "a", "b")\n',
        id="too-many",
    ),
    pytest.param(
        "buffer: int = buffer_new()\nbuffer_append(buffer, 1)\n", id="wrong-kind"
    ),
    pytest.param(
        "buffer: int = buffer_new()\nvalue: int = buffer_clear(buffer)\n",
        id="none-as-value",
    ),
]


@pytest.mark.parametrize("source", PRIMITIVE_REJECTED)
def test_driver_blames_the_primitive_line_the_frontend_blames(
    driver: Path, tmp_path: Path, source: str
) -> None:
    path = write(tmp_path, "module.vty", source)
    result = check_source(source, path=str(path))
    completed = run_driver(driver, "check", str(path))

    assert not result.ok, "the frontend has to reject this"
    assert completed.returncode == EXIT_FAILURE
    assert blamed_line(completed.stderr, path) == result.diagnostics[0].line


def test_driver_run_refuses_a_native_primitive(driver: Path, tmp_path: Path) -> None:
    path = write(
        tmp_path,
        "module.vty",
        "buffer: int = buffer_new()\nprint(buffer_len(buffer))\n",
    )
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert "VRT901" in completed.stderr
    assert "buffer_new" in completed.stderr


#: Modules whose own `def` shares a name with the builtin surface -- a primitive
#: and a conversion.  The frontend lets the definition win, so the driver has to
#: lower the call to it; the alternative is a binary that runs different code.
SHADOWED = [
    pytest.param(
        'def text_upper(text: str) -> str:\n'
        '    return text + "!"\n'
        "\n"
        'print(text_upper("abc"))\n',
        "verity_fn_text_upper(",
        "verity_str_upper(",
        "abc!\n",
        id="primitive",
    ),
    pytest.param(
        'def len(text: str) -> int:\n    return 7\n\nprint(len("abc"))\n',
        "verity_fn_len(",
        "verity_str_len(",
        "7\n",
        id="conversion",
    ),
]


@pytest.mark.parametrize(("source", "called", "shadowed", "output"), SHADOWED)
def test_driver_lets_a_definition_shadow_a_builtin(
    driver: Path,
    compiler,
    tmp_path: Path,
    source: str,
    called: str,
    shadowed: str,
    output: str,
) -> None:
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "shadow.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    text = unit.read_text(encoding="utf-8")
    assert called in text
    assert shadowed not in text

    built = build_program(
        CProgram(source=text, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "shadow",
        name="program",
    )

    result = run_executable(built)

    assert result.returncode == EXIT_OK
    assert _text(result.stdout) == output


#: A module that writes a module value from inside a def.  The driver keeps the
#: `global` names of the def being lowered in a table of its own, so a name left
#: over from the def before it would lower `factor` as a local, not as `g_factor`.
GLOBAL_SOURCE = """\
factor: int = 2


def bump(step: int) -> int:
    global factor
    factor = factor + step
    return factor


def label() -> str:
    text: str = "pv"
    return text


print(bump(3), bump(4), label(), factor)
"""

#: What :data:`GLOBAL_SOURCE` prints, pinned so the binary comparison is anchored.
GLOBAL_OUTPUT = "5 9 pv 9\n"


def test_driver_lowers_a_global_statement(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", GLOBAL_SOURCE)
    unit = tmp_path / "global.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    text = unit.read_text(encoding="utf-8")
    assert "g_factor" in text
    assert "v_factor" not in text
    # Statics and prototypes keep the order the module first mentions each name.
    assert text.index("g_factor") < text.index("verity_fn_bump(")
    assert text.index("verity_fn_bump(") < text.index("verity_fn_label(")

    built = build_program(
        CProgram(source=text, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "global",
        name="program",
    )
    result = run_executable(built)
    status, printed = emulate(GLOBAL_SOURCE)

    assert result.returncode == status == EXIT_OK
    assert _text(result.stdout) == printed == GLOBAL_OUTPUT


#: A module that raises when its argument is out of range.  Verity has no `try`,
#: so nothing can catch what a `raise` throws: the driver lowers it to the trap a
#: failed invariant reaches too, which prints the message and the position.
RAISE_SOURCE = """\
def label(count: int) -> str:
    if count < 0:
        raise VerityRuntimeError("count must not be negative", phase="bootstrap")
    return "ok"


print(label(4))
"""

#: What :data:`RAISE_SOURCE` prints, pinned so the comparison is anchored.
RAISE_OUTPUT = "ok\n"


def test_driver_lowers_a_raise_to_the_runtime_trap(
    driver: Path, compiler, tmp_path: Path
) -> None:
    path = write(tmp_path, "module.vty", RAISE_SOURCE)
    unit = tmp_path / "raise_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    emitted = unit.read_text(encoding="utf-8")
    # The message is the whole of what a trap prints, so the class and the
    # `phase=` label are checked and then dropped.
    assert 'verity_trap("count must not be negative", ' in emitted
    assert "VerityRuntimeError" not in emitted
    assert "phase" not in emitted

    built = build_program(
        CProgram(source=emitted, path=str(path)),
        compiler=compiler,
        directory=tmp_path / "raise",
        name="program",
    )
    result = run_executable(built)

    assert result.returncode == EXIT_OK
    assert _text(result.stdout) == RAISE_OUTPUT


def test_driver_traps_where_the_raise_stands(
    driver: Path, compiler, tmp_path: Path
) -> None:
    source = RAISE_SOURCE.replace("print(label(4))", "print(label(-1))")
    path = write(tmp_path, "module.vty", source)
    unit = tmp_path / "trap_unit.c"
    completed = run_driver(driver, "compile", str(path), "-o", str(unit))

    assert completed.returncode == EXIT_OK, completed.stderr
    built = build_program(
        CProgram(source=unit.read_text(encoding="utf-8"), path=str(path)),
        compiler=compiler,
        directory=tmp_path / "trap",
        name="program",
    )
    result = run_executable(built)

    assert result.returncode == TRAP_EXIT
    assert _text(result.stdout) == ""
    assert "count must not be negative" in _text(result.stderr)
    # The trap blames the `raise`, which is the third line of the module.
    assert f"({path}:3)" in _text(result.stderr)


@pytest.mark.parametrize(
    "statement, complaint",
    [
        ("raise", "a bare `raise` re-raises the active exception"),
        (
            'raise ValueError("x")',
            "names a `verity.errors` class -- `VerityRuntimeError` is the one",
        ),
        (
            'raise VerityRuntimeError("x", verbose="y")',
            "carries only the `phase=` label, not `verbose=`",
        ),
        (
            'raise VerityRuntimeError("x", phase=phase)',
            "the trap drops the `phase=` label, so it has to be a string literal",
        ),
        ('raise VerityRuntimeError("x",)', "carries the message positionally"),
        ('raise VerityRuntimeError("x", "y")', "carries the message positionally"),
        (
            "raise VerityRuntimeError()",
            "needs the message a trap would print",
        ),
    ],
)
def test_driver_refuses_a_raise_it_cannot_lower(
    driver: Path, tmp_path: Path, statement: str, complaint: str
) -> None:
    source = (
        'phase: str = "compile"\n\ndef f() -> int:\n'
        f"    {statement}\n    return 1\n"
    )
    path = write(tmp_path, "module.vty", source)
    completed = run_driver(driver, "check", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert completed.stdout == ""
    assert complaint in completed.stderr


def test_driver_refuses_a_raise_in_a_module_body_it_interprets(
    driver: Path, tmp_path: Path
) -> None:
    path = write(
        tmp_path, "module.vty", 'raise VerityRuntimeError("boom", phase="runtime")\n'
    )
    completed = run_driver(driver, "run", str(path))

    assert completed.returncode == EXIT_FAILURE
    assert completed.stdout == ""
    assert "has no trap to fall into" in completed.stderr


def test_the_seed_still_refuses_a_raise() -> None:
    """The driver leads here: the seed's lowering names the trap it has not got."""
    with pytest.raises(NativeError) as caught:
        compile_source_to_c(RAISE_SOURCE, path="module.vty")

    assert "`raise`" in str(caught.value)
    assert "a failed trap exits 70 instead" in str(caught.value)


# ---------------------------------------------------------------------------
# Self-hosting: the driver compiles the driver
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def stage_two(driver: Path, compiler, tmp_path_factory) -> Path:
    """Let the driver compile its own source, build that and return it."""
    return build_stage_two(
        driver,
        compiler=compiler,
        directory=tmp_path_factory.mktemp("stage-two"),
    )


def test_driver_compiles_itself(stage_two: Path) -> None:
    completed = run_driver(stage_two, "check", str(DRIVER_SOURCE))

    assert completed.returncode == EXIT_OK, completed.stderr
    assert completed.stderr == ""
    assert completed.stdout.strip() == f"{DRIVER_SOURCE}: ok"


def test_driver_keeps_its_bookkeeping_in_native_tables() -> None:
    """The driver's own unit keeps its symbol table and store in `table_*`."""
    text = compile_source_to_c(
        DRIVER_SOURCE.read_text(encoding="utf-8"), path=str(DRIVER_SOURCE)
    ).source

    assert "g_SYMBOLS = verity_table_new();" in text
    assert "g_STORE = verity_table_new();" in text
    assert "verity_table_get(g_SYMBOLS, " in text
    assert "verity_table_set(g_SYMBOLS, " in text
    assert "verity_table_delete(g_SYMBOLS, " in text
    assert "verity_table_get(g_STORE, " in text
    assert "verity_table_set(g_STORE, " in text


def test_driver_assembles_the_unit_in_native_buffers() -> None:
    """The driver builds the C unit in `buffer_*` buffers, one per region."""
    text = compile_source_to_c(
        DRIVER_SOURCE.read_text(encoding="utf-8"), path=str(DRIVER_SOURCE)
    ).source

    assert "g_BODY_MAIN = verity_buf_new();" in text
    assert "g_BODY_FUNCS = verity_buf_new();" in text
    assert "g_FUNC_BODY = verity_buf_new();" in text
    assert "g_OUTPUT = verity_buf_new();" in text
    # A statement goes through `buffer_append_line`, and the finished body is
    # copied out of the def's own buffer when the def closes.
    assert "verity_buf_append_line(g_FUNC_BODY, " in text
    assert "verity_buf_append(g_BODY_FUNCS, verity_buf_text(g_FUNC_BODY))" in text
    assert "verity_write_text(v_target, verity_buf_text(g_OUTPUT))" in text


def test_driver_reads_its_module_through_the_file_primitives() -> None:
    """The loader streams the source with `file_*` instead of holding it whole."""
    text = compile_source_to_c(
        DRIVER_SOURCE.read_text(encoding="utf-8"), path=str(DRIVER_SOURCE)
    ).source

    assert 'g_SOURCE_HANDLE = verity_file_open(g_SOURCE_NAME, "r");' in text
    assert "g_LINE = verity_file_read_line(g_SOURCE_HANDLE);" in text
    assert "verity_file_eof(g_SOURCE_HANDLE)" in text
    assert "verity_file_close(g_SOURCE_HANDLE)" in text
    # The whole module is never a module-level string: no register holds it, and
    # no offset walks it.
    assert "static verity_str g_SOURCE;" not in text
    assert "static verity_int g_SOURCE_POS;" not in text
