"""Lower a checked Verity module to a standalone C99 translation unit.

:class:`CBackend` walks a :class:`verity.ast.VerityModule` and emits one ``.c`` file
that includes :mod:`verity.native.vty_runtime` and nothing else.  The shape of the
output is deliberately boring, because boring C is reviewable C:

* one ``typedef struct`` per ``Option``/``Result``/``list``/``tuple``/``dict``
  instantiation, plus inline constructors, predicates and trapping accessors
  (:mod:`verity.native.model`);
* one handle ``typedef struct`` per user class, ahead of every other type, plus
  the field struct and the trapping ``get``/``set`` accessors behind it, and one
  ``static`` function per method whose first parameter is the instance;
* one ``static`` forward declaration and one ``static`` definition per ``def``;
* module-level annotated names become file-scope ``static`` globals;
* ``main`` runs the module statements in source order and returns ``0``.

Lowering rules
--------------
* Types map to the primitive ABI (``int`` -> ``verity_int``, ...), so arithmetic is
  machine arithmetic; ``/`` always produces a ``verity_float`` like Python, while
  ``//`` and ``%`` go through the Python floor/mod helpers in the runtime.
* Strings are immutable and arena-allocated; ``+`` concatenates, ``*`` repeats,
  ``text[i]`` and slices allocate.
* Statements keep Python scoping: every local is hoisted to the top of its C
  function so a name assigned inside an ``if``/``while`` stays visible after it.
* ``list[T]`` is a ``verity_list_T`` handle over the runtime's list table: a
  display allocates, ``xs[i] = v`` stores in place, and ``append``/``pop``/...
  are inline accessors emitted per instantiation by :mod:`verity.native.model`.
  ``tuple[T, ...]`` is a ``verity_tuple_T`` handle over the same table but a
  distinct C type, so a tuple cannot be passed where a list is expected; only
  the read side of those helpers is emitted, and a display pushes its items
  before the value is bound.
  ``dict[str, T]`` is the same shape (``verity_dict_str_T``), with keys kept in
  insertion order so a display, an iteration and a ``pop`` see the entries in
  the order Python reports them.  An item may be an instance of a declared
  class: ``list[Point]`` stores the ``verity_Point`` handle, so ``_equal`` and
  ``_text`` are the record's own identity comparison and ``<Point object>``
  rendering, and those two are forward declared beside the handle struct because
  the container is emitted before the record it holds.
* ``print`` is expanded into per-argument ``verity_print_*`` calls, which reproduces
  CPython's output byte for byte (including ``repr(float)``).
* ``assert`` becomes ``VRT_REQUIRE``; ``with verification_scope():`` is a plain
  block, because scoping is a verification construct rather than a runtime one.
* Anything the runtime cannot represent raises :class:`verity.native.NativeError`
  with the offending line, instead of silently emitting wrong C.
"""

from __future__ import annotations

import ast as py_ast
import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from .._paths import source_file
from ..ast import BOOL, FLOAT, INT, NONE, STR, VerityModule, VerityType, option_of
from ..checker import CheckResult
from ..errors import VerityTypeError
from ..primitives import NATIVE_PRIMITIVES, Primitive
from .model import (
    DICT_VALUE_TYPES,
    LIST_ITEM_TYPES,
    TUPLE_ITEM_TYPES,
    NativeError,
    RecordField,
    RecordType,
    TypeRegistry,
    ctype,
    dict_types,
    item_is_orderable,
    list_element,
    mangle,
    native_type,
    tuple_element,
    zero_expression,
)

__all__ = [
    "ENTRY_ARGV",
    "ENTRY_MAIN",
    "RUNTIME_HEADER",
    "CBackend",
    "CProgram",
    "compile_module_to_c",
    "compile_result_to_c",
    "compile_source_to_c",
    "write_runtime_header",
]

#: Name of the runtime header every generated unit includes.
RUNTIME_HEADER = "verity_runtime.h"

#: The usual entry point: ``int main(void)``.
ENTRY_MAIN = "main"

#: A driver entry point: ``int main(int argc, char **argv)`` plus the arguments.
#:
#: A module that calls ``argc()`` or ``argument()`` asks for this entry point on
#: its own; passing it explicitly forces it for a module that does not.
ENTRY_ARGV = "argv"

#: Entry points :class:`CBackend` knows how to emit.
ENTRY_POINTS = (ENTRY_MAIN, ENTRY_ARGV)

#: Smallest and largest ``verity_int`` (exactly ``int64_t``).
INT_MIN = -(2**63)
INT_MAX = 2**63 - 1


# ---------------------------------------------------------------------------
# Literals
# ---------------------------------------------------------------------------

_ESCAPES = {
    0x5C: "\\\\",
    0x22: '\\"',
    0x0A: "\\n",
    0x0D: "\\r",
    0x09: "\\t",
    0x07: "\\a",
    0x08: "\\b",
    0x0C: "\\f",
    0x0B: "\\v",
}


def c_string(text: str) -> str:
    """Return ``text`` as a pure-ASCII C string literal.

    Non-ASCII characters are written as octal escapes of their UTF-8 bytes, so
    the emitted file needs no particular source-charset assumption while the
    program still prints the same bytes CPython prints.
    """
    out = ['"']
    for byte in text.encode("utf-8"):
        escape = _ESCAPES.get(byte)
        if escape is not None:
            out.append(escape)
        elif 0x20 <= byte < 0x7F:
            out.append(chr(byte))
        else:
            out.append(f"\\{byte:03o}")
    out.append('"')
    return "".join(out)


def c_int(value: int, node: object | None = None) -> str:
    """Return ``value`` as a C integer literal, rejecting overflow."""
    if not INT_MIN <= value <= INT_MAX:
        raise NativeError(
            f"integer literal {value} does not fit in 64 bits, which is the "
            "native representation of int",
            node=node,
        )
    if value == INT_MIN:
        # Writing -9223372036854775808 directly would parse the magnitude first.
        return "(-9223372036854775807 - 1)"
    return str(value)


def c_float(value: float) -> str:
    """Return ``value`` as a C ``double`` literal (``INFINITY``/``NAN`` aware)."""
    if math.isnan(value):
        return "(NAN)"
    if math.isinf(value):
        return "(-INFINITY)" if value < 0.0 else "(INFINITY)"
    text = repr(value)
    if "." not in text and "e" not in text and "E" not in text:
        text = f"{text}.0"
    return f"({text})"

# ---------------------------------------------------------------------------
# Compilation unit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CProgram:
    """A generated C99 translation unit.

    Attributes:
        source: The C text.
        path: Source path of the Verity module it was generated from.
        functions: How many ``def`` statements were lowered.
        adts: How many tagged unions the unit declares.
        tuples: How many ``tuple[T, ...]`` instantiations the unit declares.
        dicts: How many ``dict[str, V]`` instantiations the unit declares.
        records: How many user classes the unit declares.
    """

    source: str
    path: str = "<string>"
    functions: int = 0
    adts: int = 0
    tuples: int = 0
    dicts: int = 0
    records: int = 0

    @property
    def digest(self) -> str:
        """SHA-256 of the generated text."""
        return hashlib.sha256(self.source.encode("utf-8")).hexdigest()

    @property
    def lines(self) -> int:
        """Number of lines in the generated text."""
        return len(self.source.splitlines())

    def __str__(self) -> str:
        return self.source

    def __len__(self) -> int:
        return self.lines

    def write(self, target: str | Path, *, runtime: bool = True) -> Path:
        """Write the unit to ``target``, optionally copying the runtime header.

        Args:
            target: Path of the ``.c`` file to write.
            runtime: Also materialise ``verity_runtime.h`` beside it.

        Returns:
            The path written.
        """
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.source, encoding="utf-8", newline="\n")
        if runtime:
            write_runtime_header(path.parent)
        return path


def write_runtime_header(directory: str | Path) -> Path:
    """Copy the bundled runtime header into ``directory``.

    The header is Verity's runtime, not part of the Python package: it lives in
    ``src/runtime`` and is located through :mod:`verity._paths`.

    Returns:
        The path of the header inside ``directory``.
    """
    source = source_file("runtime", RUNTIME_HEADER)
    target = Path(directory) / RUNTIME_HEADER
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.read_bytes() != source.read_bytes():
        target.write_bytes(source.read_bytes())
    return target


# ---------------------------------------------------------------------------
# Operators
# ---------------------------------------------------------------------------

_OPERATOR_SYMBOLS: dict[type, str] = {
    py_ast.Add: "+",
    py_ast.Sub: "-",
    py_ast.Mult: "*",
    py_ast.Div: "/",
    py_ast.FloorDiv: "//",
    py_ast.Mod: "%",
    py_ast.Pow: "**",
    py_ast.LShift: "<<",
    py_ast.RShift: ">>",
    py_ast.BitAnd: "&",
    py_ast.BitOr: "|",
    py_ast.BitXor: "^",
    py_ast.MatMult: "@",
}

#: Operators that map straight onto their C counterpart for ``verity_float``.
_PLAIN_FLOAT: dict[type, str] = {
    py_ast.Add: "+",
    py_ast.Sub: "-",
    py_ast.Mult: "*",
}

#: Operators that map straight onto their C counterpart for ``verity_int``.
_PLAIN_INT: dict[type, str] = {
    py_ast.Add: "+",
    py_ast.Sub: "-",
    py_ast.Mult: "*",
    py_ast.BitAnd: "&",
    py_ast.BitOr: "|",
    py_ast.BitXor: "^",
    py_ast.LShift: "<<",
    py_ast.RShift: ">>",
}

_COMPARE_SYMBOLS: dict[type, str] = {
    py_ast.Eq: "==",
    py_ast.NotEq: "!=",
    py_ast.Lt: "<",
    py_ast.LtE: "<=",
    py_ast.Gt: ">",
    py_ast.GtE: ">=",
}


#: Builtins the checked surface accepts but a native unit cannot express.
#:
#: ``verity check`` verifies ``isinstance`` and ``super()`` against the checker's
#: class table, which a native unit does not carry: a native class is one flat
#: record of fields, with no tag on the value and no bases to walk.  Refusing
#: them by name keeps the reason next to the code that would have emitted it,
#: instead of falling through to the generic "unknown builtin" message.
_UNLOWERABLE_BUILTINS: dict[str, str] = {
    "isinstance": (
        "isinstance() cannot be lowered to native code: a native class is a "
        "flat record with no run-time tag, so nothing on the value says which "
        "class built it; test the value itself instead"
    ),
    "super": (
        "super() cannot be lowered to native code: a native class is a flat "
        "record with no bases to inherit a method from"
    ),
}


def _is_call_to(node: object, name: str) -> bool:
    """``True`` when ``node`` is a call of the bare name ``name``."""
    return (
        isinstance(node, py_ast.Call)
        and isinstance(node.func, py_ast.Name)
        and node.func.id == name
    )


#: A lowered value that already lives in a variable (``verity_t3``, ``g_counts``).
_SIMPLE_IDENTIFIER = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


def _has_call(node: object) -> bool:
    """``True`` when lowering ``node`` may print or mutate.

    A call is the only such construct in the native subset: a display is
    materialised into its own statement, and everything else is arithmetic on
    values.  The answer decides whether an operand next to ``node`` has to be
    pinned to keep Python's evaluation order.  (A subscript can also trap, but a
    trap ends the program, so only the last line of output could differ.)
    """
    return any(isinstance(item, py_ast.Call) for item in py_ast.walk(node))


#: Bare constructors whose type comes from the context they appear in.
HINTED_CONSTRUCTORS: tuple[str, ...] = ("Some", "Nothing", "Ok", "Err")


def _takes_hint(node: object) -> bool:
    """``True`` when ``node`` is a display or constructor that needs a type.

    A comparison lowers the left operand first, so its type is the hint the
    right operand can use: that is what makes ``counts == {}``, ``scores == [1]``
    and ``tokens == ()`` name the container the variable names instead of failing
    for want of an annotation.  A bare ``Nothing`` needs the same hint, since the
    unit variant carries no payload to infer an ``Option`` from.
    """
    if isinstance(node, (py_ast.Dict, py_ast.List, py_ast.Tuple)):
        return True
    if isinstance(node, py_ast.Name):
        return node.id == "Nothing"
    return any(_is_call_to(node, name) for name in HINTED_CONSTRUCTORS)


def _is_number(type_: VerityType) -> bool:
    """``True`` for the native numeric types (``bool`` excluded)."""
    return type_ in (INT, FLOAT)


def _as_float(code: str, type_: VerityType) -> str:
    """Widen a numeric expression to ``verity_float``."""
    return code if type_ == FLOAT else f"((verity_float)({code}))"


def _bound_names(target: py_ast.expr) -> list[str]:
    """Return the names an assignment to ``target`` binds.

    ``name = ...`` and ``for name in ...`` bind one name; a tuple or list
    target binds every name inside it, which is how ``for key, value in
    pairs.items()`` reaches the symbol table.  Attribute and subscript targets
    bind nothing, so ``self.count = 0`` is not a local of the method.
    """
    if isinstance(target, py_ast.Name):
        return [target.id]
    if isinstance(target, (py_ast.Tuple, py_ast.List)):
        names: list[str] = []
        for element in target.elts:
            names.extend(_bound_names(element))
        return names
    return []


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Function:
    """One lowered ``def``, which is either a function or one method.

    Attributes:
        name: The name as written (``Class.method`` for a method).
        cname: The C function every call lowers to.
        params: Parameter name -> type, with ``self`` first for a method.
        returns: The declared result type.
        node: The ``def`` statement, for error positions.
        defaults: One entry per parameter: the literal a call may omit.
        posonly: The parameters written before the ``/`` marker, if any.
    """

    name: str
    cname: str
    params: tuple[tuple[str, VerityType], ...]
    returns: VerityType
    node: py_ast.FunctionDef
    defaults: tuple[object | None, ...] = ()
    posonly: tuple[str, ...] = ()


@dataclass
class _Class:
    """One user class, lowered as a record plus one C function per method.

    Attributes:
        name: The class name, which types its instances.
        fields: The annotated class fields, in declaration order.
        methods: Method name -> the function ``self`` is the first parameter of.
        node: The ``class`` statement, for error positions.
        static_methods: Method name -> the function that takes no ``self``.
    """

    name: str
    fields: tuple[RecordField, ...] = ()
    methods: dict[str, _Function] = field(default_factory=dict)
    node: object | None = None
    static_methods: dict[str, _Function] = field(default_factory=dict)

    @property
    def type(self) -> VerityType:
        """The Verity type of an instance of this class."""
        return VerityType(self.name)

    def field(self, name: str) -> RecordField | None:
        """Return the field called ``name``, or ``None``."""
        for item in self.fields:
            if item.name == name:
                return item
        return None

    def method(self, name: str) -> _Function | None:
        """Return the instance method ``name``, or ``None``."""
        return self.methods.get(name)

    def static(self, name: str) -> _Function | None:
        """Return the static method ``name``, or ``None``."""
        return self.static_methods.get(name)


class _Scope:
    """The locals, declarations and body lines of one C function body."""

    def __init__(self, backend: CBackend, *, function: _Function | None = None) -> None:
        self.backend = backend
        self.function = function
        self.variables: dict[str, tuple[str, VerityType]] = {}
        self.declarations: list[tuple[str, str]] = []
        self.body: list[str] = []
        self.level = 1
        self._temps = 0
        #: Names this scope declared with ``global``, so an assignment writes the
        #: module value instead of quietly creating a local of the same name.
        self.globals_declared: set[str] = set()
        #: Names this function assigns somewhere in its body.  Python decides at
        #: compile time that such a name is local for the whole function, so a
        #: read above the assignment traps instead of seeing the module value.
        self.shadowed: set[str] = set()

    @property
    def module_level(self) -> bool:
        """``True`` for the synthetic scope that becomes ``main``."""
        return self.function is None

    def bind(self, name: str, type_: VerityType, cname: str) -> str:
        """Record a name that already exists in C (a parameter)."""
        self.variables[name] = (cname, type_)
        return cname

    def declare(self, name: str, type_: VerityType, node: object | None = None) -> str:
        """Declare ``name`` if it is new and return its C identifier."""
        existing = self.variables.get(name)
        if existing is not None:
            if existing[1] != type_:
                raise NativeError(
                    f"{name!r} is already bound to {existing[1]}; a native name "
                    f"cannot also hold {type_}",
                    node=node,
                )
            return existing[0]
        if self.module_level:
            cname = self.backend.declare_global(name, type_, node)
        else:
            cname = f"v_{name}"
            self.declarations.append((ctype(type_, self.backend.registry), cname))
        self.variables[name] = (cname, type_)
        return cname

    def lookup(self, name: str, node: object | None = None) -> tuple[str, VerityType]:
        """Return the C identifier and type of ``name``."""
        entry = self.variables.get(name)
        if entry is not None:
            return entry
        if name in self.shadowed:
            raise NativeError(
                f"{name!r} is assigned further down in this function, so Python "
                "treats it as a local everywhere in the body and reading it here "
                "traps; move the assignment up, rename the local, or declare "
                f"`global {name}` to write the module value",
                node=node,
            )
        entry = self.backend.globals.get(name)
        if entry is not None:
            return entry
        if name in self.backend.functions:
            raise NativeError(
                f"first-class use of function {name!r} cannot be lowered to native "
                "code; call it directly instead",
                node=node,
            )
        raise NativeError(f"undefined name {name!r}", node=node)

    def temp(self, type_: VerityType) -> str:
        """Return a fresh hidden variable of ``type_``."""
        self._temps += 1
        cname = f"verity_t{self._temps}"
        self.declarations.append((ctype(type_, self.backend.registry), cname))
        return cname

    # -- emission --------------------------------------------------------

    def emit(self, line: str) -> None:
        """Append ``line`` at the current indentation level."""
        self.body.append("    " * self.level + line)

    def prepend(self, line: str) -> None:
        """Insert ``line`` above everything emitted so far."""
        self.body.insert(0, "    " * self.level + line)

    def open(self, header: str) -> None:
        """Emit ``header {`` and indent."""
        self.emit(f"{header} {{")
        self.level += 1

    def close(self, suffix: str = "") -> None:
        """Dedent and emit ``}suffix``."""
        self.level -= 1
        self.emit("}" + suffix)

    @property
    def declarations_clause(self) -> list[str]:
        """The hoisted local declarations, ready to print after ``{``."""
        return [f"{spelling} {name};" for spelling, name in self.declarations]


def _block(head: str, scope: _Scope, tail: str) -> str:
    """Render ``head {`` followed by declarations, body, ``tail`` and ``}``."""
    lines = [f"{head} {{"]
    lines.extend(f"    {line}" for line in scope.declarations_clause)
    lines.extend(scope.body)
    lines.append(f"    {tail}")
    lines.append("}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class CBackend:
    """Lower one parsed module to C99.

    A backend is single use: create it, call :meth:`generate`, and keep the
    returned :class:`CProgram`.

    Args:
        module: The parsed module to lower.
        path: Source path for the banner; defaults to the module's own path.
        version: Tool version for the banner.
        entry: :data:`ENTRY_MAIN` for ``int main(void)``, or
            :data:`ENTRY_ARGV` for a driver entry point that captures
            ``argc``/``argv`` for ``argc()``/``argument()``.  A module that
            calls ``argc()`` or ``argument()`` gets the driver entry point
            either way, so the arguments it reads are the real ones.
    """

    def __init__(
        self,
        module: VerityModule,
        *,
        path: str | None = None,
        version: str = "",
        entry: str = ENTRY_MAIN,
    ) -> None:
        if entry not in ENTRY_POINTS:
            raise NativeError(
                f"unknown entry point {entry!r}; expected one of "
                + ", ".join(ENTRY_POINTS)
            )
        self.module = module
        self.path = path or module.path
        self.version = version
        self.entry = entry
        #: ``True`` once the module reads its own command line.  ``argc()`` and
        #: ``argument()`` only answer correctly when ``main`` captured the
        #: process arguments, so lowering either call asks for that entry point.
        self._reads_arguments = entry == ENTRY_ARGV
        self.registry = TypeRegistry()
        self.functions: dict[str, _Function] = {}
        self.classes: dict[str, _Class] = {}
        #: Method functions, keyed ``Class.method``: rendered after the module
        #: functions, and never reachable by a bare name.
        self.methods: dict[str, _Function] = {}
        self.globals: dict[str, tuple[str, VerityType]] = {}
        self._global_order: list[str] = []
        self._scope: _Scope | None = None

    # -- driver ----------------------------------------------------------

    def generate(self) -> CProgram:
        """Lower the module and return the finished translation unit."""
        body = self.module.body
        # Classes are named first, so a field or a signature may mention one that
        # is declared further down (a class may even hold an instance of itself).
        for statement in body:
            if isinstance(statement, py_ast.ClassDef):
                self._name_class(statement)
        for statement in body:
            if isinstance(statement, py_ast.FunctionDef):
                self._register_function(statement)
            elif isinstance(statement, py_ast.AsyncFunctionDef):
                raise NativeError(
                    "async functions cannot be lowered to native code", node=statement
                )
            elif isinstance(statement, py_ast.ClassDef):
                self._register_class(statement)
            elif isinstance(statement, py_ast.AnnAssign) and isinstance(
                statement.target, py_ast.Name
            ):
                self.declare_global(
                    statement.target.id,
                    self._annotation(
                        statement.annotation,
                        f"annotation of {statement.target.id!r}",
                    ),
                    statement,
                )

        main = _Scope(self)
        self._scope = main
        for statement in body:
            if isinstance(
                statement, (py_ast.FunctionDef, py_ast.ClassDef, py_ast.AsyncFunctionDef)
            ):
                continue
            self._stmt(statement)
        self._scope = None

        # Render the bodies first: lowering them registers the tagged unions the
        # unit needs, and the typedef block has to precede every use.
        functions = [self._render_function(item) for item in self.functions.values()]
        functions.extend(
            self._render_function(item) for item in self.methods.values()
        )
        if self._reads_arguments:
            main.prepend("verity_set_args(argc, argv);")
        main_body = self._render_main(main)
        globals_section = self._globals_section() if self.globals else ""
        prototypes = self._prototypes_section()

        sections = [
            self._banner(),
            f'#include "{RUNTIME_HEADER}"',
            # A record is one integer, so its struct is complete before the
            # containers and unions its fields may name.
            self.registry.handles(),
            self.registry.definitions(),
            globals_section,
            prototypes,
            *functions,
            main_body,
        ]
        return CProgram(
            source="\n\n".join(section for section in sections if section) + "\n",
            path=self.path,
            functions=len(self.functions),
            adts=len(self.registry.adts),
            tuples=len(self.registry.tuples),
            dicts=len(self.registry.dicts),
            records=len(self.registry.records),
        )

    # -- declarations ----------------------------------------------------

    def _register_function(self, node: py_ast.FunctionDef) -> None:
        """Record the C signature of one ``def``."""
        if node.decorator_list:
            raise NativeError(
                "decorated functions cannot be lowered to native code; the native "
                "backend has no notion of @tactic or @invariant",
                node=node,
            )
        arguments = node.args
        if (
            arguments.vararg
            or arguments.kwarg
            or arguments.kwonlyargs
            or arguments.kw_defaults
        ):
            raise NativeError(
                f"{node.name}(): keyword-only parameters and *args/**kwargs are "
                "outside the native subset",
                node=node,
            )
        positional = list(arguments.posonlyargs) + list(arguments.args)
        defaults: list[object | None] = [None] * (
            len(positional) - len(arguments.defaults)
        ) + list(arguments.defaults)
        parameters: list[tuple[str, VerityType]] = []
        values: list[object | None] = []
        for argument, default in zip(positional, defaults):
            if argument.annotation is None:
                raise NativeError(
                    f"{node.name}(): parameter {argument.arg!r} needs a type "
                    "annotation to be lowered to native code",
                    node=argument,
                )
            parameters.append(
                (
                    argument.arg,
                    self._annotation(
                        argument.annotation,
                        f"annotation of parameter {argument.arg!r}",
                    ),
                )
            )
            values.append(self._default_literal(argument.arg, default))
        self.functions[node.name] = _Function(
            name=node.name,
            cname=f"verity_fn_{node.name}",
            params=tuple(parameters),
            returns=self._annotation(
                node.returns, f"return annotation of {node.name}()"
            ),
            node=node,
            defaults=tuple(values),
            posonly=tuple(argument.arg for argument in arguments.posonlyargs),
        )

    def _default_literal(
        self, name: str, default: object | None
    ) -> object | None:
        """Return a parameter default, refusing anything an inlining cannot copy.

        Python evaluates a default once, when the ``def`` runs, and every call
        that leaves the argument out sees that same object.  A literal has no
        identity to share, so repeating it at the call site is exactly what
        Python does; a display or a call would have to be evaluated somewhere the
        native subset has no place for, and is refused rather than re-run.
        """
        if default is None:
            return None
        if isinstance(default, py_ast.Constant):
            return default
        if (
            isinstance(default, py_ast.UnaryOp)
            and isinstance(default.op, (py_ast.USub, py_ast.UAdd))
            and isinstance(default.operand, py_ast.Constant)
            and isinstance(default.operand.value, (int, float))
        ):
            return default
        raise NativeError(
            f"the default of parameter {name!r} must be a literal value in "
            "native code; assign it inside the function instead",
            node=default,
        )

    def _name_class(self, node: py_ast.ClassDef) -> None:
        """Announce a class name, so types may mention it before it is lowered.

        The record has no fields yet: this pass only makes ``Point`` a type the
        unit can spell, which is what lets ``class Node`` hold a ``Node`` and lets
        a field or a signature name a class declared further down.
        """
        if node.name in self.classes:
            return
        self.classes[node.name] = _Class(name=node.name, node=node)
        self.registry.records.declare(RecordType(node.name))

    def _register_class(self, node: py_ast.ClassDef) -> None:
        """Lower one ``class`` into a record: its fields plus its methods."""
        owner = self.classes.get(node.name) or _Class(name=node.name, node=node)
        self.classes[node.name] = owner
        if node.keywords:
            raise NativeError(
                "class keyword arguments cannot be lowered to native code", node=node
            )
        if node.decorator_list:
            raise NativeError(
                "decorated classes cannot be lowered to native code", node=node
            )
        if node.bases:
            raise NativeError(
                "class inheritance cannot be lowered to native code; a native "
                "class is a flat record, so give it the fields it needs",
                node=node,
            )
        fields: list[RecordField] = []
        methods: list[py_ast.FunctionDef] = []
        for statement in node.body:
            if isinstance(statement, py_ast.AnnAssign):
                if not isinstance(statement.target, py_ast.Name):
                    raise NativeError(
                        "a native class only annotates plain field names",
                        node=statement,
                    )
                name = statement.target.id
                if any(item.name == name for item in fields):
                    raise NativeError(
                        f"class field {name!r} is already declared", node=statement
                    )
                declared = self._annotation(
                    statement.annotation, f"annotation of field {name!r}"
                )
                fields.append(
                    RecordField(
                        name, declared, self._field_default(name, declared, statement)
                    )
                )
            elif isinstance(statement, py_ast.Assign):
                raise NativeError(
                    "a class field needs a type annotation to be lowered to native "
                    "code; write `name: type = value`",
                    node=statement,
                )
            elif isinstance(statement, py_ast.FunctionDef):
                methods.append(statement)
            elif isinstance(statement, py_ast.Pass) or (
                isinstance(statement, py_ast.Expr)
                and isinstance(statement.value, py_ast.Constant)
            ):
                continue
            else:
                raise NativeError(
                    f"`{type(statement).__name__}` statements in a class body "
                    "cannot be lowered to native code",
                    node=statement,
                )
        owner.fields = tuple(fields)
        self.registry.records.declare(RecordType(node.name, owner.fields))
        for statement in methods:
            self._register_method(owner, statement)

    def _field_default(
        self, name: str, declared: VerityType, node: py_ast.AnnAssign
    ) -> str | None:
        """Return the C expression of a class-level field default.

        Python evaluates the expression once, when the class is built, and every
        instance sees the result until it assigns the field.  The native lowering
        applies the default in the record allocator instead, which is only
        observable if the expression has an effect of its own -- so only literals
        are accepted, and anything else is refused rather than silently
        re-evaluated on every construction.
        """
        if node.value is None:
            return None
        literal = isinstance(node.value, py_ast.Constant) or (
            isinstance(node.value, py_ast.Name) and node.value.id == "Nothing"
        )
        if not literal:
            raise NativeError(
                f"the default of class field {name!r} must be a literal or "
                "`Nothing` in native code; assign the value in __init__ instead",
                node=node.value,
            )
        code, type_ = self._expr(node.value, expect=declared)
        return self._coerce(code, type_, declared, node.value)

    def _register_method(self, owner: _Class, node: py_ast.FunctionDef) -> None:
        """Record the C signature of one method.

        A method takes its instance as its first parameter and is called as
        ``self.m(...)``; a ``@staticmethod`` takes no instance and is spelled
        ``Class.m(...)`` (an instance may call it too, which only evaluates the
        receiver).
        """
        label = f"{owner.name}.{node.name}"
        dunder = node.name.startswith("__") and node.name.endswith("__")
        if dunder and node.name != "__init__":
            raise NativeError(
                f"{label}() cannot be lowered to native code: the native backend "
                "has no operator protocol, so only __init__ is honoured",
                node=node,
            )
        static = self._is_static(node, label)
        if static and node.name == "__init__":
            raise NativeError(
                f"{label}() cannot be lowered to native code; a constructor needs "
                "its instance, so it cannot be static",
                node=node,
            )
        arguments = node.args
        if (
            arguments.vararg
            or arguments.kwarg
            or arguments.kwonlyargs
            or arguments.kw_defaults
        ):
            raise NativeError(
                f"{label}(): keyword-only parameters and *args/**kwargs are "
                "outside the native subset",
                node=node,
            )
        positional = list(arguments.posonlyargs) + list(arguments.args)
        defaults: list[object | None] = [None] * (
            len(positional) - len(arguments.defaults)
        ) + list(arguments.defaults)
        parameters: list[tuple[str, VerityType]] = []
        values: list[object | None] = []
        if not static:
            if not positional or positional[0].arg not in ("self", "cls"):
                raise NativeError(
                    f"{label}() must take its instance as the first parameter, "
                    "named `self`; decorate it with @staticmethod to take none",
                    node=node,
                )
            parameters.append(("self", owner.type))
            values.append(None)
            positional = positional[1:]
            defaults = defaults[1:]
        for argument, default in zip(positional, defaults):
            if argument.annotation is None:
                raise NativeError(
                    f"{label}(): parameter {argument.arg!r} needs a type annotation "
                    "to be lowered to native code",
                    node=argument,
                )
            parameters.append(
                (
                    argument.arg,
                    self._annotation(
                        argument.annotation,
                        f"annotation of parameter {argument.arg!r}",
                    ),
                )
            )
            values.append(self._default_literal(argument.arg, default))
        returns = self._annotation(node.returns, f"return annotation of {label}()")
        if node.name == "__init__" and not returns.is_none:
            raise NativeError(
                f"{label}() must return None; a constructor returns its instance",
                node=node,
            )
        function = _Function(
            name=label,
            cname=f"verity_fn_{owner.name}_{node.name}",
            params=tuple(parameters),
            returns=returns,
            node=node,
            defaults=tuple(values),
            posonly=tuple(argument.arg for argument in arguments.posonlyargs),
        )
        if static:
            owner.static_methods[node.name] = function
        else:
            owner.methods[node.name] = function
        self.methods[label] = function

    def _is_static(self, node: py_ast.FunctionDef, label: str) -> bool:
        """``True`` when ``node`` is decorated with ``@staticmethod``.

        The other decorators have no native form: ``@property`` is a language
        feature the backend does not implement, and ``@classmethod`` would take
        the class itself as a value.
        """
        for decorator in node.decorator_list:
            name = py_ast.unparse(decorator)
            if name == "staticmethod":
                continue
            raise NativeError(
                f"{label}() cannot be lowered to native code; @property and "
                "@classmethod have no native form, and only a bare "
                "@staticmethod is accepted",
                node=node,
            )
        return bool(node.decorator_list)

    def _target_entry(
        self, name: str, node: object | None = None
    ) -> tuple[str, VerityType] | None:
        """Return the C name an assignment to ``name`` writes, if there is one.

        At module level that is whatever the module already binds.  Inside a
        function it is a local, or the module value a ``global name`` statement
        names -- never a module value that merely happens to share the name, so
        that ``x = 5`` in a function stays a local, exactly as in Python.
        """
        scope = self._scope
        entry = scope.variables.get(name)
        if entry is not None:
            return entry
        if not scope.module_level and name not in scope.globals_declared:
            return None
        return self.globals.get(name)

    def _assign_name(
        self, name: str, type_: VerityType, node: object | None = None
    ) -> str:
        """Return the C identifier an assignment to ``name`` writes.

        A fresh name becomes a module value at module level and a local inside a
        function; a name that already has a home keeps its type.
        """
        scope = self._scope
        entry = self._target_entry(name, node)
        if entry is None:
            if not scope.module_level and name in scope.globals_declared:
                raise NativeError(
                    f"`global {name}` names no module value; declare "
                    f"`{name}: T = ...` at module level",
                    node=node,
                )
            return scope.declare(name, type_, node)
        if entry[1] != type_:
            raise NativeError(
                f"{name!r} is already bound to {entry[1]} here", node=node
            )
        return entry[0]

    def declare_global(
        self, name: str, type_: VerityType, node: object | None = None
    ) -> str:
        """Declare a module-level variable and return its C identifier."""
        existing = self.globals.get(name)
        if existing is not None:
            if existing[1] != type_:
                raise NativeError(
                    f"module value {name!r} is used with two different native types "
                    f"({existing[1]} and {type_})",
                    node=node,
                )
            return existing[0]
        cname = f"g_{name}"
        self.globals[name] = (cname, type_)
        self._global_order.append(name)
        return cname

    def _annotation(self, node: object | None, what: str = "annotation") -> VerityType:
        """Turn an annotation node into a native :class:`VerityType`."""
        if node is None:
            return NONE
        try:
            declared = VerityType.from_ast(node)  # type: ignore[arg-type]
        except VerityTypeError as error:
            raise NativeError(f"invalid {what}: {error}", node=node) from error
        return self._native_type(declared, node=node, what=what)

    def _native_type(
        self, type_: VerityType, *, node: object | None = None, what: str = "value"
    ) -> VerityType:
        """Return ``type_`` when it lowers natively, a class included.

        A user class is native here and nowhere else: the model cannot know which
        names a unit declares a record for, so the check happens against the
        classes this backend has registered.  ``Option[Box]`` and
        ``Result[Box, str]`` are native for the same reason -- a record is a
        fixed-size handle, so it fits a union payload like any other value -- and
        so is a container of them, which is why ``records`` travels with the
        check.
        """
        if not type_.args and type_.name in self.classes:
            return type_
        if type_.is_adt and all(self._is_native_argument(item) for item in type_.args):
            return type_
        return native_type(
            type_, records=self.registry.records, node=node, what=what
        )

    def _is_native_argument(self, type_: VerityType) -> bool:
        """``True`` when ``type_`` may be a union payload in this unit."""
        if not type_.args and self._is_record(type_):
            return True
        try:
            native_type(type_, records=self.registry.records)
        except NativeError:
            return type_.is_adt and all(
                self._is_native_argument(item) for item in type_.args
            )
        return True

    # -- container item types --------------------------------------------

    def _list_element(self, type_: VerityType) -> VerityType | None:
        """``T`` for a ``list[T]`` this unit lowers, a class item included."""
        return list_element(type_, self.registry.records)

    def _tuple_element(self, type_: VerityType) -> VerityType | None:
        """``T`` for a ``tuple[T, ...]`` this unit lowers, class items included."""
        return tuple_element(type_, self.registry.records)

    def _dict_types(self, type_: VerityType) -> tuple[VerityType, VerityType] | None:
        """``(str, V)`` for a ``dict[str, V]`` this unit lowers, classes included."""
        return dict_types(type_, self.registry.records)

    def _sequence_element(self, type_: VerityType) -> VerityType | None:
        """Return ``T`` for ``list[T]`` and ``tuple[T, ...]``, else ``None``.

        Both containers are one runtime sequence with the same read helpers
        (``_len``, ``_get``, ``_slice``, ``_contains``, ``_equal``, ``_text``), so
        the lowering names the spelling and treats them alike wherever nothing is
        written to them.
        """
        element = self._list_element(type_)
        return element if element is not None else self._tuple_element(type_)

    # -- sections --------------------------------------------------------

    def _banner(self) -> str:
        """Return the leading comment of the generated unit."""
        origin = f" Verity {self.version}" if self.version else ""
        return "\n".join(
            [
                "/*",
                f" * Generated{origin} from {self.path} -- do not edit.",
                " *",
                " * Native (C99) lowering of a Verity module.  The only dependency is",
                f" * {RUNTIME_HEADER}, a header-only runtime shipped with Verity.",
                " */",
            ]
        )

    def _globals_section(self) -> str:
        """Return the file-scope declarations of the module values."""
        lines = ["/* Module values (zero-initialised, like a fresh module). */"]
        for name in self._global_order:
            cname, type_ = self.globals[name]
            lines.append(f"static {ctype(type_, self.registry)} {cname};")
        return "\n".join(lines)

    def _prototypes_section(self) -> str:
        """Return forward declarations so ``def`` order does not matter."""
        if not self.functions and not self.methods:
            return ""
        lines = ["/* Forward declarations. */"]
        for function in [*self.functions.values(), *self.methods.values()]:
            parameters = ", ".join(
                f"{ctype(type_, self.registry)} v_{name}"
                for name, type_ in function.params
            )
            lines.append(
                f"static {ctype(function.returns, self.registry)} "
                f"{function.cname}({parameters or 'void'});"
            )
        return "\n".join(lines)

    def _render_function(self, function: _Function) -> str:
        """Emit the C definition of one ``def``."""
        scope = _Scope(self, function=function)
        for name, type_ in function.params:
            scope.bind(name, type_, f"v_{name}")
        self._scope = scope
        self._prepare_function(scope, function)
        self._emit_block(function.node.body)
        self._scope = None
        parameters = ", ".join(
            f"{ctype(type_, self.registry)} v_{name}"
            for name, type_ in function.params
        )
        if function.returns.is_none:
            tail = "return VRT_UNIT;"
        else:
            tail = (
                'VRT_UNREACHABLE("control reached the end of a value-returning'
                ' function");'
            )
        head = (
            f"static {ctype(function.returns, self.registry)} "
            f"{function.cname}({parameters or 'void'})"
        )
        return _block(head, scope, tail)

    def _prepare_function(self, scope: _Scope, function: _Function) -> None:
        """Read the declarations ``function``'s body makes about its names.

        Two sets come out of the walk, both before any statement is lowered,
        because Python's symbol table decides them for the whole function:

        * ``global`` names, which reassign a module value rather than create a
          local -- so the module value must already exist, and the name cannot
          also be a parameter;
        * assigned names, which are local everywhere in the body.  A name a
          function assigns is therefore *not* the module value above the
          assignment; Python traps there, and :meth:`_Scope.lookup` refuses the
          read instead of quietly producing a different program.
        """
        for item in py_ast.walk(function.node):
            if isinstance(item, py_ast.Global):
                for name in item.names:
                    if name in scope.variables:
                        raise NativeError(
                            f"`global {name}` names a parameter of "
                            f"{function.name}(); drop one of the two",
                            node=item,
                        )
                    if name not in self.globals:
                        raise NativeError(
                            f"`global {name}` names no module value; declare "
                            f"`{name}: T = ...` at module level",
                            node=item,
                        )
                    scope.globals_declared.add(name)
            elif isinstance(
                item, (py_ast.Assign, py_ast.AnnAssign, py_ast.AugAssign, py_ast.For)
            ):
                targets = (
                    item.targets if isinstance(item, py_ast.Assign) else [item.target]
                )
                for target in targets:
                    scope.shadowed.update(_bound_names(target))
        scope.shadowed -= scope.globals_declared
        scope.shadowed -= set(scope.variables)

    def _render_main(self, scope: _Scope) -> str:
        """Emit ``main``, which runs the module body in source order."""
        if self._reads_arguments:
            head = (
                "/* Entry point: the module body, in source order. */\n"
                "int main(int argc, char **argv)"
            )
        else:
            head = "/* Entry point: the module body, in source order. */\nint main(void)"
        return _block(head, scope, "verity_flush();\n    return 0;")

    # -- statements ------------------------------------------------------

    #: Statements the native subset rejects, with a short explanation.
    UNSUPPORTED_STATEMENTS: ClassVar[dict[str, str]] = {
        "AsyncFor": "`async for`",
        "AsyncWith": "`async with`",
        "Delete": "`del` (nothing is ever freed natively)",
        "Match": "`match` statements",
        "Raise": "`raise` (a failed trap exits 70 instead)",
        "Try": "`try`/`except` (a failed trap exits 70 instead)",
        "TypeAlias": "`type` aliases",
        "TryStar": "`try`/`except*`",
    }

    def _emit_block(self, statements: list) -> None:
        """Emit a suite; C requires a statement, so empty suites get a comment."""
        if not statements:
            self._scope.emit("/* empty */")
            return
        for statement in statements:
            self._stmt(statement)

    def _stmt(self, node: object) -> None:
        """Emit one statement."""
        name = type(node).__name__
        handler = getattr(self, f"_stmt_{name}", None)
        if handler is not None:
            handler(node)
            return
        reason = self.UNSUPPORTED_STATEMENTS.get(name)
        if reason is not None:
            raise NativeError(f"{reason} cannot be lowered to native code", node=node)
        raise NativeError(
            f"`{name}` statements cannot be lowered to native code", node=node
        )

    def _stmt_FunctionDef(self, node: object) -> None:
        raise NativeError(
            "nested functions cannot be lowered to native code; move the "
            "definition to module level",
            node=node,
        )

    def _stmt_AsyncFunctionDef(self, node: object) -> None:
        raise NativeError(
            "async functions cannot be lowered to native code", node=node
        )

    def _stmt_ClassDef(self, node: object) -> None:
        raise NativeError(
            "a class defined inside a block cannot be lowered to native code; move "
            "the class to module level",
            node=node,
        )

    def _stmt_Pass(self, node: object) -> None:
        self._scope.emit("/* pass */")

    def _stmt_Break(self, node: object) -> None:
        self._scope.emit("break;")

    def _stmt_Continue(self, node: object) -> None:
        self._scope.emit("continue;")

    def _stmt_Global(self, node: object) -> None:
        """Emit ``global name``: the declaration itself was collected up front.

        The names are already in ``scope.globals_declared``, so every assignment
        in this function writes the module value; the statement only leaves a
        trace in the generated C.
        """
        self._scope.emit("/* global " + ", ".join(node.names) + " */")

    def _stmt_Nonlocal(self, node: object) -> None:
        raise NativeError(
            "`nonlocal` needs an enclosing function, and nested functions cannot "
            "be lowered to native code",
            node=node,
        )

    def _stmt_Import(self, node: object) -> None:
        names = ", ".join(alias.name for alias in node.names)
        self._scope.emit(f"/* import {names}: not linked natively */")

    def _stmt_ImportFrom(self, node: object) -> None:
        names = ", ".join(alias.name for alias in node.names)
        self._scope.emit(
            f"/* from {node.module or '.'} import {names}: not linked natively */"
        )

    def _stmt_Expr(self, node: py_ast.Expr) -> None:
        """Emit an expression statement (``print`` becomes real output)."""
        if isinstance(node.value, py_ast.Constant):
            # A docstring (or any bare literal): no runtime effect.
            return
        if isinstance(node.value, py_ast.Call) and _is_call_to(node.value, "print"):
            self._emit_print(node.value)
            return
        code, _ = self._expr(node.value)
        self._scope.emit(f"(void)({code});")

    def _stmt_AnnAssign(self, node: py_ast.AnnAssign) -> None:
        """Emit an annotated assignment (``x: int = 1``)."""
        if not isinstance(node.target, py_ast.Name):
            raise NativeError("native code only annotates plain names", node=node)
        declared = self._annotation(
            node.annotation, f"annotation of {node.target.id!r}"
        )
        if node.target.id in self._scope.globals_declared:
            raise NativeError(
                f"`{node.target.id}` is a module value declared `global` here, so "
                f"annotating it again is a syntax error in Python; drop the "
                f"`: {py_ast.unparse(node.annotation)}` or the `global` statement",
                node=node,
            )
        cname = self._scope.declare(node.target.id, declared, node)
        if node.value is None:
            if self._is_record(declared):
                # A record annotation without a value binds nothing, so the name
                # starts as the dead handle every accessor traps on.
                self._scope.emit(
                    f"{cname} = {zero_expression(declared, self.registry)};"
                )
            return
        code, type_ = self._expr(node.value, expect=declared)
        value = self._coerce(code, type_, declared, node.value)
        self._scope.emit(f"{cname} = {value};")

    def _stmt_Assign(self, node: py_ast.Assign) -> None:
        """Emit ``name = value``, declaring the name on first sight."""
        if len(node.targets) != 1:
            raise NativeError(
                "native code only assigns to a single target", node=node
            )
        target = node.targets[0]
        if isinstance(target, py_ast.Subscript):
            self._assign_item(target, node.value, node)
            return
        if isinstance(target, py_ast.Attribute):
            self._assign_attribute(target, node.value, node)
            return
        if not isinstance(target, py_ast.Name):
            raise NativeError(
                "native code only assigns to a plain name, a class field or a "
                "list item",
                node=node,
            )
        name = target.id
        existing = self._target_entry(name, node)
        code, type_ = self._expr(
            node.value, expect=existing[1] if existing is not None else None
        )
        if existing is None:
            declared = self._native_type(type_, node=node.value, what="assigned value")
            cname = self._assign_name(name, declared, node)
        else:
            cname, declared = existing
        value = self._coerce(code, type_, declared, node.value)
        self._scope.emit(f"{cname} = {value};")

    def _assign_attribute(
        self, target: py_ast.Attribute, value_node: object, node: object
    ) -> None:
        """Emit ``box.field = value`` for a user class.

        Python evaluates the value before the target, so the value is read into a
        hidden variable first -- except when it is a bare ``Some``/``Ok``/
        ``Nothing`` or a display, which needs the field's type to exist, and then
        the receiver expression has to be lowered first.
        """
        if _takes_hint(value_node):
            code, owner = self._expr(target.value)
            item = self._record_field(owner, target.attr, node)
            value_code, value_type = self._expr(value_node, expect=item.type)
        else:
            value_code, value_type = self._keep(value_node)
            code, owner = self._expr(target.value)
            item = self._record_field(owner, target.attr, node)
        value = self._coerce(value_code, value_type, item.type, value_node)
        self._scope.emit(
            f"{self._spell(owner)}_set_{target.attr}({code}, {value});"
        )

    def _keep(self, node: object, expect: VerityType | None = None) -> tuple[str, VerityType]:
        """Lower ``node``, copying it into a hidden variable unless it is a name.

        Pinning a value is what keeps the generated C evaluating operands in
        source order: C leaves the order of a call's arguments to the compiler,
        while Python fixes it.  ``keep`` is always safe: a handle or a scalar is
        copied, never a container's contents.
        """
        code, type_ = self._expr(node, expect=expect)
        if isinstance(node, (py_ast.Constant, py_ast.Name)):
            return code, type_
        temp = self._scope.temp(type_)
        self._scope.emit(f"{temp} = {code};")
        return temp, type_

    def _assign_item(
        self, target: py_ast.Subscript, value_node: object, node: object
    ) -> None:
        """Emit ``xs[i] = value`` for a native list, or ``d[key] = value``.

        Python evaluates the value before the target, so the value is read into
        a hidden variable first; the index or key follows, and the emitted store
        then only reads variables.
        """
        empty_display = (
            isinstance(value_node, py_ast.List)
            and not value_node.elts
        ) or (
            isinstance(value_node, py_ast.Tuple)
            and not value_node.elts
        ) or (
            isinstance(value_node, py_ast.Dict)
            and not value_node.keys
        )
        if empty_display:
            code, owner = self._keep(target.value)
            if self._dict_types(owner) is not None:
                self._assign_dict_item(
                    code, owner, target, None, None, value_node, node
                )
                return
            if self._tuple_element(owner) is not None:
                raise NativeError(
                    f"a tuple cannot be assigned to: {owner} is immutable in native "
                    "code, so build the new value as a tuple display",
                    node=node,
                )
            element = self._list_element(owner)
            if element is None:
                raise NativeError(
                    f"assigning into {owner} cannot be lowered to native code; only "
                    "list[T] items and dict[str, T] values can be replaced natively",
                    node=node,
                )
            item_code, item_type = self._keep(value_node, expect=element)
            item = self._coerce(item_code, item_type, element, value_node)
            position = self._int_operand(target.slice)
            self._scope.emit(
                f"{self._spell(owner)}_set({code}, {position}, {item});"
            )
            return

        item_code, item_type = self._keep(value_node)
        code, owner = self._keep(target.value)
        if self._dict_types(owner) is not None:
            self._assign_dict_item(
                code, owner, target, item_code, item_type, value_node, node
            )
            return
        if self._tuple_element(owner) is not None:
            raise NativeError(
                f"a tuple cannot be assigned to: {owner} is immutable in native "
                "code, so build the new value as a tuple display",
                node=node,
            )
        element = self._list_element(owner)
        if element is None:
            raise NativeError(
                f"assigning into {owner} cannot be lowered to native code; only "
                "list[T] items and dict[str, T] values can be replaced natively",
                node=node,
            )
        if isinstance(target.slice, py_ast.Slice):
            raise NativeError(
                "assigning to a list slice cannot be lowered to native code; "
                "assign one item at a time",
                node=node,
            )
        item = self._coerce(item_code, item_type, element, value_node)
        position = self._int_operand(target.slice)
        self._scope.emit(f"{self._spell(owner)}_set({code}, {position}, {item});")

    def _assign_dict_item(
        self,
        code: str,
        owner: VerityType,
        target: py_ast.Subscript,
        item_code: str | None,
        item_type: VerityType | None,
        value_node: object,
        node: object,
    ) -> None:
        """Emit ``d[key] = value``: insert a new entry or overwrite one in place."""
        if isinstance(target.slice, py_ast.Slice):
            raise NativeError(
                "a dict cannot be sliced; assign one key at a time", node=node
            )
        value = self._dict_types(owner)
        assert value is not None
        if item_code is None or item_type is None:
            item_code, item_type = self._keep(value_node, expect=value[1])
        item = self._coerce(item_code, item_type, value[1], value_node)
        key_code, key_type = self._keep(target.slice)
        key = self._coerce(key_code, key_type, STR, target.slice)
        self._scope.emit(f"{self._spell(owner)}_set({code}, {key}, {item});")

    def _stmt_AugAssign(self, node: py_ast.AugAssign) -> None:
        """Emit ``name op= value`` as ``name = name op value``."""
        if isinstance(node.target, py_ast.Subscript):
            self._augment_item(node.target, node)
            return
        if isinstance(node.target, py_ast.Attribute):
            self._augment_attribute(node.target, node)
            return
        if not isinstance(node.target, py_ast.Name):
            raise NativeError(
                "native code only augments a plain name, a class field or a list "
                "item",
                node=node,
            )
        cname, declared = self._augment_target(node)
        right = self._operand(node.value)
        code, type_ = self._binary(node.op, (cname, declared), right, node)
        self._scope.emit(f"{cname} = {self._coerce(code, type_, declared, node)};")

    def _augment_target(self, node: py_ast.AugAssign) -> tuple[str, VerityType]:
        """Return the C name ``name op= value`` reads and writes.

        Python makes the name local for the whole function, so an augmented
        assignment to a name that is neither a local nor a declared global reads
        an unbound local and traps.  A native local starts out zeroed instead, so
        the lowering refuses the program rather than inventing a value.
        """
        entry = self._target_entry(node.target.id, node)
        if entry is None:
            raise NativeError(
                f"`{node.target.id} {py_ast.unparse(node.op)}= ...` needs "
                f"{node.target.id!r} to be a local or a module value declared "
                f"with `global {node.target.id}`",
                node=node,
            )
        return entry

    def _augment_item(
        self, target: py_ast.Subscript, node: py_ast.AugAssign
    ) -> None:
        """Emit ``xs[i] op= value``: read the item, combine it, store it back.

        The list expression and the index are evaluated once into hidden
        variables, so ``xs[i] += 1`` runs each of them exactly as often as the
        virtual machine does.
        """
        code, owner = self._expr(target.value)
        if self._dict_types(owner) is not None:
            self._augment_dict_item(code, owner, target, node)
            return
        element = self._list_element(owner)
        if element is None or isinstance(target.slice, py_ast.Slice):
            raise NativeError(
                "native code only augments one list item; "
                f"`{py_ast.unparse(target)}` has no native in-place form",
                node=node,
            )
        spelling = self._spell(owner)
        scope = self._scope
        sequence = scope.temp(owner)
        scope.emit(f"{sequence} = {code};")
        position = scope.temp(INT)
        scope.emit(f"{position} = {self._int_operand(target.slice)};")
        item = scope.temp(element)
        scope.emit(f"{item} = {spelling}_get({sequence}, {position});")
        value = self._expr(node.value, expect=element)
        combined, result = self._binary(node.op, (item, element), value, node)
        stored = self._coerce(combined, result, element, node.value)
        scope.emit(f"{spelling}_set({sequence}, {position}, {stored});")

    def _augment_dict_item(
        self,
        code: str,
        owner: VerityType,
        target: py_ast.Subscript,
        node: py_ast.AugAssign,
    ) -> None:
        """Emit ``d[key] op= value``: read the value, combine it, store it back.

        The dict expression and the key are evaluated once into hidden
        variables, so each of them runs exactly as often as it does on the VM.
        """
        value = self._dict_types(owner)
        if value is None or isinstance(target.slice, py_ast.Slice):
            raise NativeError(
                "native code only augments one dict value; "
                f"`{py_ast.unparse(target)}` has no native in-place form",
                node=node,
            )
        spelling = self._spell(owner)
        scope = self._scope
        mapping = scope.temp(owner)
        scope.emit(f"{mapping} = {code};")
        key_code, key_type = self._expr(target.slice)
        key = self._coerce(key_code, key_type, STR, target.slice)
        if not isinstance(target.slice, (py_ast.Constant, py_ast.Name)):
            slot = scope.temp(STR)
            scope.emit(f"{slot} = {key};")
            key = slot
        item = scope.temp(value[1])
        scope.emit(f"{item} = {spelling}_get({mapping}, {key});")
        right = self._expr(node.value, expect=value[1])
        combined, result = self._binary(node.op, (item, value[1]), right, node)
        stored = self._coerce(combined, result, value[1], node.value)
        scope.emit(f"{spelling}_set({mapping}, {key}, {stored});")

    def _augment_attribute(self, target: py_ast.Attribute, node: py_ast.AugAssign) -> None:
        """Emit ``box.field op= value``: read the field, combine, store it back.

        The receiver and the field are read exactly once, in the order Python uses
        (target first, then the right operand), so a receiver expression with an
        effect of its own runs as often as it does on the VM.  A container field
        follows the VM, not CPython: ``self.tags += [...]`` stores the concatenated
        list, so a name that aliased the old list keeps it, which is what the VM
        does (and what ``==`` and a later read of the alias observe).
        """
        code, owner = self._expr(target.value)
        item = self._record_field(owner, target.attr, node)
        spelling = self._spell(owner)
        scope = self._scope
        receiver = scope.temp(owner)
        scope.emit(f"{receiver} = {code};")
        current = scope.temp(item.type)
        scope.emit(f"{current} = {spelling}_get_{target.attr}({receiver});")
        right = self._expr(node.value, expect=item.type)
        combined, result = self._binary(node.op, (current, item.type), right, node)
        stored = self._coerce(combined, result, item.type, node.value)
        scope.emit(f"{spelling}_set_{target.attr}({receiver}, {stored});")

    def _stmt_Return(self, node: py_ast.Return) -> None:
        """Emit ``return value`` / ``return``."""
        function = self._scope.function
        if function is None:
            raise NativeError(
                "`return` at module level cannot be lowered to native code",
                node=node,
            )
        if node.value is None:
            if not function.returns.is_none:
                raise NativeError(
                    f"{function.name}() returns {function.returns}, so `return` "
                    "needs a value",
                    node=node,
                )
            self._scope.emit("return VRT_UNIT;")
            return
        code, type_ = self._expr(node.value, expect=function.returns)
        value = self._coerce(code, type_, function.returns, node.value)
        self._scope.emit(f"return {value};")

    def _stmt_Assert(self, node: py_ast.Assert) -> None:
        """Emit ``assert`` as a trapping ``VRT_REQUIRE``."""
        condition = self._condition(node.test)
        message = f"assert {py_ast.unparse(node.test)}"
        if node.msg is not None:
            message = f"{message}: {py_ast.unparse(node.msg)}"
        self._scope.emit(f"VRT_REQUIRE({condition}, {c_string(message)});")

    def _stmt_If(self, node: py_ast.If) -> None:
        """Emit ``if``/``elif``/``else`` chains as one C ``if`` ladder."""
        scope = self._scope
        scope.emit(f"if ({self._condition(node.test)}) {{")
        scope.level += 1
        self._emit_block(node.body)
        scope.level -= 1
        orelse = node.orelse
        if orelse:
            scope.emit("} else {")
            scope.level += 1
            if len(orelse) == 1 and isinstance(orelse[0], py_ast.If):
                self._stmt_If(orelse[0])
            else:
                self._emit_block(orelse)
            scope.level -= 1
            scope.emit("}")
        else:
            scope.emit("}")

    def _stmt_While(self, node: py_ast.While) -> None:
        """Emit ``while`` as ``for (;;)`` plus an explicit test.

        The test is re-evaluated on every iteration (Python semantics), which a
        ``while (expr)`` head cannot guarantee once the condition needs hidden
        temporaries for things like chained comparisons.
        """
        if node.orelse:
            raise NativeError(
                "`while ... else` cannot be lowered to native code", node=node
            )
        scope = self._scope
        scope.emit("for (;;) {")
        scope.level += 1
        scope.emit(f"if (!({self._condition(node.test)})) {{")
        scope.level += 1
        scope.emit("break;")
        scope.level -= 1
        scope.emit("}")
        self._emit_block(node.body)
        scope.level -= 1
        scope.emit("}")

    def _stmt_For(self, node: py_ast.For) -> None:
        """Emit ``for name in range(...)`` / ``for item in xs`` as a C loop."""
        if node.orelse:
            raise NativeError(
                "`for ... else` cannot be lowered to native code", node=node
            )
        if not isinstance(node.target, py_ast.Name):
            raise NativeError(
                "native code only iterates into a plain name", node=node
            )
        if _is_call_to(node.iter, "range"):
            self._for_range(node)
            return
        self._for_list(node)

    def _for_range(self, node: py_ast.For) -> None:
        """Emit ``for name in range(...)`` as a counting C ``for``."""
        arguments = list(node.iter.args)
        if not 1 <= len(arguments) <= 3:
            raise NativeError(
                f"range() takes between 1 and 3 arguments, got {len(arguments)}",
                node=node,
            )
        if len(arguments) == 1:
            start, step = "0", "1"
            stop = self._int_operand(arguments[0])
        else:
            start = self._int_operand(arguments[0])
            stop = self._int_operand(arguments[1])
            step = self._int_operand(arguments[2]) if len(arguments) == 3 else "1"
        index = self._assign_name(node.target.id, INT, node)
        scope = self._scope
        test = f"({step} > 0 ? {index} < {stop} : {index} > {stop})"
        scope.emit(f"for ({index} = {start}; {test}; {index} += {step}) {{")
        scope.level += 1
        self._emit_block(node.body)
        scope.level -= 1
        scope.emit("}")

    def _for_list(self, node: py_ast.For) -> None:
        """Emit ``for item in xs`` as an index scan of a native list or tuple.

        Python's list iterator counts up and re-reads the list on every step, so
        the loop uses the same shape: appending inside the body lengthens the
        very scan that is running.  A tuple never changes length, and the same
        scan reads it without the question coming up.
        """
        code, owner = self._expr(node.iter)
        if self._dict_types(owner) is not None:
            self._for_dict(node, code, owner)
            return
        element = self._sequence_element(owner)
        if element is None:
            raise NativeError(
                "native code only iterates over range(...), list[T], tuple[T, ...] "
                f"and dict[str, T]; {owner} has no native iteration",
                node=node,
            )
        spelling = self._spell(owner)
        scope = self._scope
        sequence = scope.temp(owner)
        scope.emit(f"{sequence} = {code};")
        index = scope.temp(INT)
        target = self._assign_name(node.target.id, element, node)
        scope.emit(
            f"for ({index} = 0; {index} < {spelling}_len({sequence}); {index} += 1) {{"
        )
        scope.level += 1
        scope.emit(f"{target} = {spelling}_get({sequence}, {index});")
        self._emit_block(node.body)
        scope.level -= 1
        scope.emit("}")

    def _for_dict(self, node: py_ast.For, code: str, owner: VerityType) -> None:
        """Emit ``for key in counts`` as an index scan of a native dict's keys.

        Python walks a dict in insertion order, which is the order the runtime
        keeps its entries in, so the scan reads one key per step.  Python also
        refuses to iterate a dict whose size changes meanwhile, so the scan
        re-checks the size it started with before every entry.
        """
        spelling = self._spell(owner)
        scope = self._scope
        mapping = scope.temp(owner)
        scope.emit(f"{mapping} = {code};")
        size = scope.temp(INT)
        scope.emit(f"{size} = {spelling}_len({mapping});")
        index = scope.temp(INT)
        target = self._assign_name(node.target.id, STR, node)
        # The size check sits in the loop head, so it also runs for the step
        # that ends the loop -- which is where Python raises for a dict that
        # grew during the last iteration.
        scope.emit(
            f"for ({index} = 0; "
            f"verity__dict_step({spelling}_len({mapping}), {size}) && "
            f"{index} < {size}; {index} += 1) {{"
        )
        scope.level += 1
        scope.emit(f"{target} = {spelling}_key_at({mapping}, {index});")
        self._emit_block(node.body)
        scope.level -= 1
        scope.emit("}")

    def _stmt_With(self, node: py_ast.With) -> None:
        """Emit ``with verification_scope():`` as a plain block."""
        if len(node.items) != 1:
            raise NativeError(
                "native code supports a single `with` item", node=node
            )
        item = node.items[0]
        if item.optional_vars is not None:
            raise NativeError(
                "`with ... as name` cannot be lowered to native code", node=node
            )
        if not _is_call_to(item.context_expr, "verification_scope"):
            raise NativeError(
                "only `with verification_scope():` can be lowered to native code: "
                "scoping is verified, not run",
                node=node,
            )
        scope = self._scope
        scope.emit("/* verification_scope(): scoping is checked, not run */")
        scope.emit("{")
        scope.level += 1
        self._emit_block(node.body)
        scope.level -= 1
        scope.emit("}")

    # -- expressions -----------------------------------------------------

    #: Expressions the native subset rejects, with a short explanation.
    UNSUPPORTED_EXPRESSIONS: ClassVar[dict[str, str]] = {
        "Await": "`await`",
        "DictComp": "dict comprehensions",
        "GeneratorExp": "generator expressions",
        "Lambda": "`lambda`",
        "ListComp": "list comprehensions",
        "NamedExpr": "the walrus operator",
        "Set": "set displays",
        "SetComp": "set comprehensions",
        "Starred": "starred expressions",
        "Yield": "`yield`",
        "YieldFrom": "`yield from`",
    }

    def _expr(self, node: object, expect: VerityType | None = None) -> tuple[str, VerityType]:
        """Lower one expression to ``(C code, Verity type)``.

        Args:
            node: The expression node.
            expect: The type the surrounding context wants, when it is known.
                It disambiguates bare constructors such as ``Nothing``.

        Returns:
            The C expression and the Verity type it produces.
        """
        name = type(node).__name__
        handler = getattr(self, f"_expr_{name}", None)
        if handler is not None:
            return handler(node, expect)
        reason = self.UNSUPPORTED_EXPRESSIONS.get(name)
        if reason is not None:
            raise NativeError(f"{reason} cannot be lowered to native code", node=node)
        raise NativeError(
            f"`{name}` expressions cannot be lowered to native code", node=node
        )

    def _operand(self, node: object) -> tuple[str, VerityType]:
        """Lower ``node`` with no expected type."""
        return self._expr(node)

    def _expr_Constant(
        self, node: py_ast.Constant, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower ``int``, ``float``, ``bool``, ``str`` and ``None`` literals."""
        del expect
        value = node.value
        if isinstance(value, bool):
            return ("true" if value else "false"), BOOL
        if isinstance(value, int):
            return c_int(value, node), INT
        if isinstance(value, float):
            return c_float(value), FLOAT
        if isinstance(value, str):
            return c_string(value), STR
        if value is None:
            return "VRT_UNIT", NONE
        raise NativeError(
            f"{type(value).__name__} literals cannot be lowered to native code",
            node=node,
        )

    def _expr_Name(
        self, node: py_ast.Name, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a variable reference (or the ``Nothing`` unit variant)."""
        if node.id == "Nothing":
            target = expect if expect is not None and expect.is_option else None
            if target is None:
                raise NativeError(
                    "bare `Nothing` needs an Option annotation to be lowered; "
                    "write `x: Option[int] = Nothing`",
                    node=node,
                )
            self.registry.register(target)
            return f"verity_nothing_{mangle(target)}()", target
        if node.id in self.classes:
            raise NativeError(
                f"first-class use of class {node.id!r} cannot be lowered to native "
                f"code; construct an instance with `{node.id}(...)`",
                node=node,
            )
        return self._scope.lookup(node.id, node)

    def _expr_BinOp(
        self, node: py_ast.BinOp, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a binary operator, evaluating the left operand first.

        C may evaluate the two operands of an operator in either order, while
        Python always runs the left one first, so a left operand that can print,
        trap or mutate is copied into a hidden variable before the right one is
        lowered whenever the right one has effects of its own.
        """
        del expect
        left = self._expr(node.left)
        if _has_call(node.right):
            left = self._pin_effects(left, node.left)
        return self._binary(node.op, left, self._expr(node.right), node)

    def _pin_effects(
        self, lowered: tuple[str, VerityType], node: object
    ) -> tuple[str, VerityType]:
        """Copy an effectful operand into a hidden local, so it runs now.

        A constant or a plain name has no effect to order, and a value that was
        already computed into a variable by an earlier statement is ordered
        already, so neither is copied.
        """
        code, type_ = lowered
        if not _has_call(node) or _SIMPLE_IDENTIFIER.match(code):
            return code, type_
        temp = self._scope.temp(type_)
        self._scope.emit(f"{temp} = {code};")
        return temp, type_

    def _binary(
        self,
        op: py_ast.operator,
        left: tuple[str, VerityType],
        right: tuple[str, VerityType],
        node: object,
    ) -> tuple[str, VerityType]:
        """Lower one binary operator, widening ``int`` to ``verity_float`` as needed."""
        left_code, left_type = left
        right_code, right_type = right
        operator = type(op)
        spelling = _OPERATOR_SYMBOLS.get(operator, "?")
        if self._dict_types(left_type) is not None or self._dict_types(right_type) is not None:
            return self._merge_dicts(op, left, right, node)
        if self._list_element(left_type) is not None or self._list_element(right_type) is not None:
            return self._concat_lists(op, left, right, node)
        if left_type == STR:
            if operator is py_ast.Add and right_type == STR:
                return f"verity_str_concat({left_code}, {right_code})", STR
            if operator is py_ast.Mult and right_type == INT:
                return f"verity_str_repeat({left_code}, {right_code})", STR
            raise NativeError(
                f"`{spelling}` is not supported between {left_type} and "
                f"{right_type} in native code",
                node=node,
            )
        if right_type == STR:
            if operator is py_ast.Mult and left_type == INT:
                return f"verity_str_repeat({right_code}, {left_code})", STR
            raise NativeError(
                f"`{spelling}` is not supported between {left_type} and "
                f"{right_type} in native code",
                node=node,
            )
        if not _is_number(left_type) or not _is_number(right_type):
            raise NativeError(
                f"`{spelling}` is not supported between {left_type} and "
                f"{right_type} in native code",
                node=node,
            )
        if left_type == FLOAT or right_type == FLOAT:
            first = _as_float(left_code, left_type)
            second = _as_float(right_code, right_type)
            if operator in _PLAIN_FLOAT:
                return f"({first} {_PLAIN_FLOAT[operator]} {second})", FLOAT
            if operator is py_ast.Div:
                return f"verity_fdiv({first}, {second})", FLOAT
            if operator is py_ast.FloorDiv:
                return f"verity_fdiv_floor({first}, {second})", FLOAT
            if operator is py_ast.Mod:
                return f"verity_fmod({first}, {second})", FLOAT
            if operator is py_ast.Pow:
                return f"pow({first}, {second})", FLOAT
            raise NativeError(
                f"`{spelling}` is not supported for float in native code", node=node
            )
        if operator in _PLAIN_INT:
            return f"({left_code} {_PLAIN_INT[operator]} {right_code})", INT
        if operator is py_ast.Div:
            return (
                f"verity_fdiv((verity_float)({left_code}), (verity_float)({right_code}))",
                FLOAT,
            )
        if operator is py_ast.FloorDiv:
            return f"verity_idiv_floor({left_code}, {right_code})", INT
        if operator is py_ast.Mod:
            return f"verity_imod({left_code}, {right_code})", INT
        if operator is py_ast.Pow:
            return f"verity_ipow({left_code}, {right_code})", INT
        raise NativeError(
            f"`{spelling}` is not supported for int in native code", node=node
        )

    def _expr_UnaryOp(
        self, node: py_ast.UnaryOp, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower ``not``, unary ``+``/``-`` and ``~``."""
        del expect
        code, type_ = self._expr(node.operand)
        if isinstance(node.op, py_ast.Not):
            return f"(!({self._truth(code, type_, node)}))", BOOL
        if isinstance(node.op, py_ast.USub) and type_ in (INT, FLOAT):
            return f"(-({code}))", type_
        elif isinstance(node.op, py_ast.UAdd) and type_ in (INT, FLOAT):
            return f"(+({code}))", type_
        elif isinstance(node.op, py_ast.Invert) and type_ == INT:
            return f"(~({code}))", INT
        raise NativeError(
            f"unary `{type(node.op).__name__}` is not supported for {type_} in "
            "native code",
            node=node,
        )

    def _expr_BoolOp(
        self, node: py_ast.BoolOp, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower ``and``/``or`` (the result is used as a condition, so ``bool``)."""
        del expect
        result = self._scope.temp(BOOL)
        if isinstance(node.op, py_ast.And):
            self._scope.emit(f"{result} = true;")
            for operand in node.values:
                self._scope.emit(f"if ({result}) {{")
                self._scope.level += 1
                code, type_ = self._expr(operand)
                piece = self._truth(code, type_, node=operand)
                self._scope.emit(f"{result} = {piece};")
                self._scope.level -= 1
                self._scope.emit("}")
        else:
            self._scope.emit(f"{result} = false;")
            for operand in node.values:
                self._scope.emit(f"if (!{result}) {{")
                self._scope.level += 1
                code, type_ = self._expr(operand)
                piece = self._truth(code, type_, node=operand)
                self._scope.emit(f"{result} = {piece};")
                self._scope.level -= 1
                self._scope.emit("}")
        return result, BOOL

    def _expr_Compare(
        self, node: py_ast.Compare, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower comparisons, chaining ``a < b < c`` with ``&&``."""
        del expect
        if len(node.ops) == 1:
            hint = None
            left_code, left_type = self._keep(
                node.left,
                hint if _takes_hint(node.left) else None,
            )
            comparator = node.comparators[0]
            right_hint = left_type if _takes_hint(comparator) else None
            right_code, right_type = self._keep(comparator, right_hint)
            return self._compare(
                node.ops[0],
                (left_code, left_type),
                (right_code, right_type),
                node,
            ), BOOL

        operands = [node.left, *node.comparators]
        hint = None if not _takes_hint(node.left) else None
        left = self._keep(node.left, hint)
        result = self._scope.temp(BOOL)
        self._scope.emit(f"{result} = true;")
        previous = left
        for op, comparator in zip(node.ops, node.comparators):
            self._scope.emit(f"if ({result}) {{")
            self._scope.level += 1
            hint = previous[1] if _takes_hint(comparator) else None
            right = self._keep(comparator, hint)
            piece = self._compare(op, previous, right, node)
            self._scope.emit(f"{result} = {piece};")
            previous = right
            self._scope.level -= 1
            self._scope.emit("}")
        return result, BOOL

    def _compare(
        self,
        op: py_ast.cmpop,
        left: tuple[str, VerityType],
        right: tuple[str, VerityType],
        node: object,
    ) -> str:
        """Lower one comparison operator to a C boolean expression."""
        left_code, left_type = left
        right_code, right_type = right
        symbol = _COMPARE_SYMBOLS.get(type(op), "?")
        if isinstance(op, (py_ast.Is, py_ast.IsNot)):
            raise NativeError(
                "`is`/`is not` cannot be lowered to native code; compare with `==` "
                "or use `.is_none` / `.is_ok`",
                node=node,
            )
        if isinstance(op, (py_ast.In, py_ast.NotIn)):
            test = self._membership(left, right, node)
            return f"(!{test})" if isinstance(op, py_ast.NotIn) else test
        if self._is_record(left_type) or self._is_record(right_type):
            if left_type != right_type:
                raise NativeError(
                    f"`{symbol}` between {left_type} and {right_type} cannot be "
                    "lowered to native code",
                    node=node,
                )
            if isinstance(op, py_ast.NotEq):
                return f"(!{self._spell(left_type)}_equal({left_code}, {right_code}))"
            if isinstance(op, py_ast.Eq):
                return f"{self._spell(left_type)}_equal({left_code}, {right_code})"
            raise NativeError(
                f"`{symbol}` between two {left_type} instances cannot be lowered to "
                "native code; instances compare with `==`/`!=`, which is identity",
                node=node,
            )
        if self._sequence_element(left_type) is not None or (
            self._sequence_element(right_type) is not None
        ):
            return self._compare_sequences(op, left, right, node)
        if self._dict_types(left_type) is not None or self._dict_types(right_type) is not None:
            return self._compare_dicts(op, left, right, node)
        if _is_number(left_type) and _is_number(right_type):
            if left_type == FLOAT or right_type == FLOAT:
                first = _as_float(left_code, left_type)
                second = _as_float(right_code, right_type)
                return f"({first} {symbol} {second})"
            return f"({left_code} {symbol} {right_code})"
        if left_type == STR and right_type == STR:
            comparisons = {
                py_ast.Eq: f"verity_str_eq({left_code}, {right_code})",
                py_ast.NotEq: f"(!verity_str_eq({left_code}, {right_code}))",
                py_ast.Lt: f"(verity_str_compare({left_code}, {right_code}) < 0)",
                py_ast.LtE: f"(verity_str_compare({left_code}, {right_code}) <= 0)",
                py_ast.Gt: f"(verity_str_compare({left_code}, {right_code}) > 0)",
                py_ast.GtE: f"(verity_str_compare({left_code}, {right_code}) >= 0)",
            }
            for candidate, code in comparisons.items():
                if isinstance(op, candidate):
                    return code
        if left_type == BOOL and right_type == BOOL and symbol in ("==", "!="):
            return f"({left_code} {symbol} {right_code})"
        if left_type.is_none and right_type.is_none:
            return "true" if isinstance(op, py_ast.Eq) else "false"
        raise NativeError(
            f"`{symbol}` between {left_type} and {right_type} cannot be lowered to "
            "native code",
            node=node,
        )

    def _expr_IfExp(
        self, node: py_ast.IfExp, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a conditional expression to C's ``?:``."""
        condition = self._condition(node.test)

        body_start = len(self._scope.body)
        body_code, body_type = self._expr(node.body, expect=expect)
        body_lines = self._scope.body[body_start:]
        del self._scope.body[body_start:]

        else_start = len(self._scope.body)
        else_code, else_type = self._expr(node.orelse, expect=expect)
        else_lines = self._scope.body[else_start:]
        del self._scope.body[else_start:]

        if expect is not None:
            result = expect
        elif body_type == else_type:
            result = body_type
        elif {body_type.name, else_type.name} == {"int", "float"}:
            result = FLOAT
        else:
            raise NativeError(
                "the branches of this conditional expression have different "
                f"native types ({body_type} and {else_type})",
                node=node,
            )
        first = self._coerce(body_code, body_type, result, node.body)
        second = self._coerce(else_code, else_type, result, node.orelse)
        output = self._scope.temp(result)

        def branch(lines: list[str], expression: str) -> None:
            for line in lines:
                leading = len(line) - len(line.lstrip(" "))
                self._scope.body.append(" " * (leading + 4) + line.lstrip(" "))
            self._scope.body.append(
                " " * (4 * (self._scope.level + 1)) + f"{output} = {expression};"
            )

        self._scope.emit(f"if ({condition}) {{")
        branch(body_lines, first)
        self._scope.emit("} else {")
        branch(else_lines, second)
        self._scope.emit("}")
        return output, result

    def _expr_Call(
        self, node: py_ast.Call, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a call: a class, a ``def``, an ADT constructor or a builtin."""
        function = node.func
        if isinstance(function, py_ast.Name):
            name = function.id
            if name in self.functions:
                return self._call_user(self.functions[name], node)
            if name in self.classes:
                return self._construct_record(self.classes[name], node)
            if name in ("Some", "Ok", "Err"):
                return self._construct(name, node, expect)
            return self._builtin(name, node)
        if isinstance(function, py_ast.Attribute):
            target = function.value
            if isinstance(target, py_ast.Name) and target.id in self.classes:
                return self._class_method(self.classes[target.id], function, node)
            return self._method(function, node)
        raise NativeError(
            "this call target cannot be lowered to native code", node=node
        )

    def _class_method(
        self, owner: _Class, function: py_ast.Attribute, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower ``Box.origin()``: a static method called through its class."""
        name = function.attr
        static = owner.static(name)
        if static is None:
            if owner.method(name) is not None or name in owner.methods:
                raise NativeError(
                    f"{owner.name}.{name}() is an instance method, so it needs a "
                    f"receiver; call it as `instance.{name}(...)`",
                    node=node,
                )
            raise NativeError(
                f"{owner.name} has no static method {name}() in native code",
                node=node,
            )
        arguments = self._call_arguments(static, node, label=f"{owner.name}.{name}()")
        return f"{static.cname}({', '.join(arguments)})", static.returns

    def _no_keywords(self, node: py_ast.Call, what: str) -> None:
        """Refuse keyword arguments for a callee that only takes positions.

        A ``def``, a constructor and a method all bind keywords by name; the
        runtime helpers and the builtins do not, so a keyword handed to one of
        them would be silently dropped.
        """
        if node.keywords:
            raise NativeError(
                f"{what} takes its arguments positionally in native code; pass "
                f"{node.keywords[0].arg!r} by position",
                node=node,
            )

    def _bind_arguments(
        self,
        function: _Function,
        node: py_ast.Call,
        *,
        skip: int = 0,
        label: str | None = None,
    ) -> list[tuple[int, object, VerityType]]:
        """Match a call's arguments to ``function``'s parameters.

        Returns one ``(slot, expression, type)`` entry per argument, in the order
        Python evaluates them: the positional arguments in source order, then the
        keyword values in source order, then the defaults of the parameters
        nothing was passed for.  Defaults are literals, so lowering them last is
        invisible; everything else keeps its place in the call.
        """
        name = label or f"{function.name}()"
        params = list(function.params)[skip:]
        defaults = list(function.defaults)[skip:]
        bound: list[object | None] = [None] * len(params)
        if any(isinstance(argument, py_ast.Starred) for argument in node.args):
            raise NativeError(
                "`*` unpacking cannot be lowered to native code; pass each "
                "argument by position",
                node=node,
            )
        if len(node.args) > len(params):
            raise NativeError(
                f"{name} takes {len(params)} argument(s) but {len(node.args)} "
                "were given",
                node=node,
            )
        entries: list[tuple[int, object, VerityType]] = []
        for slot, argument in enumerate(node.args):
            bound[slot] = argument
            entries.append((slot, argument, params[slot][1]))
        index_of = {param[0]: slot for slot, param in enumerate(params)}
        for keyword in node.keywords:
            if keyword.arg is None:
                raise NativeError(
                    "`**` unpacking cannot be lowered to native code; pass each "
                    "argument by name",
                    node=node,
                )
            slot = index_of.get(keyword.arg)
            if slot is None:
                raise NativeError(
                    f"{name} has no parameter {keyword.arg!r}", node=node
                )
            if keyword.arg in function.posonly:
                # Python checks this before it checks for a duplicate value, and
                # a positional-only parameter is never reachable by name.
                raise NativeError(
                    f"{name} does not accept {keyword.arg!r} as a keyword; the "
                    "parameter is positional-only",
                    node=node,
                )
            if bound[slot] is not None:
                raise NativeError(
                    f"{name} got multiple values for argument {keyword.arg!r}",
                    node=node,
                )
            bound[slot] = keyword.value
            entries.append((slot, keyword.value, params[slot][1]))
        for slot, value in enumerate(bound):
            if value is not None:
                continue
            default = defaults[slot]
            if default is None:
                required = sum(1 for item in defaults if item is None)
                if required == len(params):
                    raise NativeError(
                        f"{name} takes {len(params)} argument(s) but "
                        f"{len(node.args) + len(node.keywords)} were given",
                        node=node,
                    )
                raise NativeError(
                    f"{name} needs a value for {params[slot][0]!r}; it has no "
                    "default",
                    node=node,
                )
            entries.append((slot, default, params[slot][1]))
        return entries

    def _call_arguments(
        self,
        function: _Function,
        node: py_ast.Call,
        *,
        skip: int = 0,
        label: str | None = None,
    ) -> list[str]:
        """Lower the arguments of a call, evaluating them in source order.

        C leaves the order of a call's arguments to the compiler, while Python
        fixes it, so every argument that is not a literal or a name is pinned in a
        hidden variable first.  The lowered values are then handed to the C call
        in parameter order, which is not the order a call may spell them in.
        """
        total = len(function.params) - skip
        lowered: dict[int, str] = {}
        for slot, value, declared in self._bind_arguments(
            function, node, skip=skip, label=label
        ):
            code, type_ = self._keep(value, expect=declared)
            lowered[slot] = self._coerce(code, type_, declared, value)
        return [lowered[slot] for slot in range(total)]

    def _call_user(self, function: _Function, node: py_ast.Call) -> tuple[str, VerityType]:
        """Lower a call to a module-level ``def``."""
        arguments = self._call_arguments(function, node)
        return f"{function.cname}({', '.join(arguments)})", function.returns

    def _is_record(self, type_: VerityType) -> bool:
        """``True`` when ``type_`` is a user class this unit lowers."""
        return self.registry.records.holds(type_)

    def _record_field(
        self, type_: VerityType, name: str, node: object
    ) -> RecordField:
        """Return the field ``name`` of the class ``type_``, or refuse the access."""
        if not self._is_record(type_):
            raise NativeError(
                f"attribute {name} of {type_} cannot be lowered to native code; "
                "only a class instance has native fields",
                node=node,
            )
        owner = self.classes[type_.name]
        item = owner.field(name)
        if item is not None:
            return item
        if name in owner.methods or name in owner.static_methods:
            raise NativeError(
                f"{type_.name}.{name} is a method, and a bound method cannot be "
                "lowered to native code; call it directly",
                node=node,
            )
        raise NativeError(
            f"{type_.name} has no field {name!r} in native code", node=node
        )

    def _construct_record(
        self, owner: _Class, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower ``Point(x, y)``: allocate the record, then run its ``__init__``.

        Python allocates the instance, then calls the initialiser with it, so the
        emitted code does the same: the allocation is a hidden variable that the
        initialiser mutates.  A class without ``__init__`` takes no arguments.
        """
        initialiser = owner.methods.get("__init__")
        if initialiser is None:
            if node.args or node.keywords:
                raise NativeError(
                    f"{owner.name}() takes no arguments in native code; give the "
                    f"class an __init__ to accept {len(node.args)}",
                    node=node,
                )
            record = self.registry.records.record(owner.type)
            temp = self._scope.temp(owner.type)
            self._scope.emit(f"{temp} = {record.struct}_new();")
            return temp, owner.type
        record = self.registry.records.record(owner.type)
        temp = self._scope.temp(owner.type)
        self._scope.emit(f"{temp} = {record.struct}_new();")
        arguments = [
            temp,
            *self._call_arguments(
                initialiser, node, skip=1, label=f"{owner.name}()"
            ),
        ]
        self._scope.emit(f"{initialiser.cname}({', '.join(arguments)});")
        return temp, owner.type

    def _record_method(
        self, code: str, owner: VerityType, name: str, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower ``box.grow(2)`` to the method's C function, ``self`` first."""
        klass = self.classes[owner.name]
        static = klass.static(name)
        if static is not None:
            # An instance may call a static method: Python evaluates the receiver
            # and then drops it, which the pinned value has already done.
            arguments = self._call_arguments(
                static, node, label=f"{owner.name}.{name}()"
            )
            return f"{static.cname}({', '.join(arguments)})", static.returns
        function = klass.method(name)
        if function is None:
            if self._is_record(owner) and klass.field(name):
                raise NativeError(
                    f"{owner.name}.{name} is a field, not a method; drop the "
                    "parentheses",
                    node=node,
                )
            raise NativeError(
                f"{owner.name} has no method {name}() in native code", node=node
            )
        label = f"{owner.name}.{name}()"
        arguments = [
            code,
            *self._call_arguments(function, node, skip=1, label=label),
        ]
        return f"{function.cname}({', '.join(arguments)})", function.returns

    def _construct(
        self, name: str, node: py_ast.Call, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower ``Some(x)``, ``Ok(x)`` or ``Err(e)``."""
        if len(node.args) != 1:
            raise NativeError(
                f"{name}() takes exactly one argument in native code", node=node
            )
        if node.keywords:
            raise NativeError(
                f"{name}(...) takes its payload positionally in native code",
                node=node,
            )
        if name == "Some":
            if expect is not None and expect.is_option:
                target = expect
            else:
                payload, payload_type = self._expr(node.args[0])
                del payload
                target = option_of(
                    self._native_type(
                        payload_type, node=node.args[0], what="payload"
                    )
                )
            payload_type = target.payload_type
        else:
            if expect is not None and expect.is_result:
                target = expect
            else:
                raise NativeError(
                    f"{name}(...) needs an annotated Result[T, E] target to be "
                    "lowered; write `x: Result[int, str] = Ok(1)`",
                    node=node,
                )
            payload_type = target.ok_type if name == "Ok" else target.error_type
        code, type_ = self._expr(node.args[0], expect=payload_type)
        value = self._coerce(code, type_, payload_type, node.args[0])
        self.registry.register(target)
        prefix = {"Some": "some", "Ok": "ok", "Err": "err"}[name]
        return f"verity_{prefix}_{mangle(target)}({value})", target

    def _method(
        self, function: py_ast.Attribute, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower the ``Option``/``Result``/``list``/``dict``/class methods."""
        name = function.attr
        code, owner = self._expr(function.value)
        if self._is_record(owner):
            # The receiver is the first argument of the C call, so it has to be
            # pinned for the arguments to run after it, as Python orders them.
            if not isinstance(function.value, (py_ast.Constant, py_ast.Name)):
                receiver = self._scope.temp(owner)
                self._scope.emit(f"{receiver} = {code};")
                code = receiver
            return self._record_method(code, owner, name, node)
        self._no_keywords(node, f"{name}()")
        if self._list_element(owner) is not None:
            if not isinstance(function.value, (py_ast.Constant, py_ast.Name)):
                receiver = self._scope.temp(owner)
                self._scope.emit(f"{receiver} = {code};")
                code = receiver
            return self._list_method(code, owner, name, node)
        if self._tuple_element(owner) is not None:
            if not isinstance(function.value, (py_ast.Constant, py_ast.Name)):
                receiver = self._scope.temp(owner)
                self._scope.emit(f"{receiver} = {code};")
                code = receiver
            return self._tuple_method(code, owner, name, node)
        if self._dict_types(owner) is not None:
            if not isinstance(function.value, (py_ast.Constant, py_ast.Name)):
                receiver = self._scope.temp(owner)
                self._scope.emit(f"{receiver} = {code};")
                code = receiver
            return self._dict_method(code, owner, name, node)
        if owner == STR:
            # The receiver is the first argument of the C call, so a receiver
            # with a side effect (`xs.pop()[0].upper()`) has to run first.
            if not isinstance(function.value, (py_ast.Constant, py_ast.Name)):
                receiver = self._scope.temp(STR)
                self._scope.emit(f"{receiver} = {code};")
                code = receiver
            return self._str_method(code, name, node)
        if not owner.is_adt:
            raise NativeError(
                f"method {name}() of {owner} cannot be lowered to native code",
                node=node,
            )
        self.registry.register(owner)
        suffix = mangle(owner)
        if owner.is_option:
            payload = owner.payload_type
            if name == "unwrap":
                self._arity(node, 0, "unwrap")
                return f"verity_unwrap_{suffix}({code})", payload
            if name == "unwrap_or":
                self._arity(node, 1, "unwrap_or")
                fallback, fallback_type = self._expr(node.args[0], expect=payload)
                value = self._coerce(fallback, fallback_type, payload, node.args[0])
                return f"verity_unwrap_or_{suffix}({code}, {value})", payload
            raise NativeError(
                f"Option.{name}() cannot be lowered to native code; available: "
                "is_some, is_none, unwrap and unwrap_or",
                node=node,
            )
        ok = owner.ok_type
        error = owner.error_type
        if name == "unwrap":
            self._arity(node, 0, "unwrap")
            return f"verity_unwrap_{suffix}({code})", ok
        if name == "unwrap_error":
            self._arity(node, 0, "unwrap_error")
            return f"verity_unwrap_error_{suffix}({code})", error
        if name == "unwrap_or":
            self._arity(node, 1, "unwrap_or")
            fallback, fallback_type = self._expr(node.args[0], expect=ok)
            value = self._coerce(fallback, fallback_type, ok, node.args[0])
            return f"verity_unwrap_or_{suffix}({code}, {value})", ok
        raise NativeError(
            f"Result.{name}() cannot be lowered to native code; available: is_ok, "
            "is_err, unwrap, unwrap_error and unwrap_or",
            node=node,
        )

    def _str_method(
        self, code: str, name: str, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower the ``str`` methods the runtime header implements."""
        simple = {
            "upper": ("verity_str_upper", STR),
            "lower": ("verity_str_lower", STR),
            "strip": ("verity_str_strip", STR),
            "lstrip": ("verity_str_lstrip", STR),
            "rstrip": ("verity_str_rstrip", STR),
            "isalpha": ("verity_str_is_alpha", BOOL),
            "isalnum": ("verity_str_is_alnum", BOOL),
            "isdigit": ("verity_str_is_digit", BOOL),
            "isspace": ("verity_str_is_space", BOOL),
        }
        plain = simple.get(name)
        if plain is not None:
            self._arity(node, 0, name)
            return f"{plain[0]}({code})", plain[1]

        if name in ("startswith", "endswith"):
            self._arity(node, 1, name)
            helper = (
                "verity_str_starts_with" if name == "startswith" else "verity_str_ends_with"
            )
            return f"{helper}({code}, {self._str_argument(node, 0)})", BOOL

        if name == "find":
            self._arity(node, 1, name)
            # `str.find` takes a start offset; the checker's spelling does not,
            # so the search begins at the beginning of the text.
            return f"verity_str_find({code}, {self._str_argument(node, 0)}, 0)", INT

        if name in ("rfind", "count"):
            self._arity(node, 1, name)
            helper = "verity_str_rfind" if name == "rfind" else "verity_str_count"
            return f"{helper}({code}, {self._str_argument(node, 0)})", INT

        if name == "replace":
            self._arity(node, 2, name)
            old = self._str_argument(node, 0)
            new_text = self._str_argument(node, 1)
            return f"verity_str_replace({code}, {old}, {new_text})", STR

        if name == "split":
            self._arity(node, 1, name)
            separator = self._str_argument(node, 0)
            sequence = self._scope.temp(INT)
            self._scope.emit(
                f"{sequence} = verity_str_split({code}, {separator});"
            )
            result = VerityType("list", (STR,))
            result_spelling = self._spell(result)
            output = self._scope.temp(result)
            self._scope.emit(f"{output} = {result_spelling}_new();")
            index = self._scope.temp(INT)
            self._scope.emit(
                f"for ({index} = 0; {index} < verity_seq_len({sequence}); "
                f"{index} += 1) {{"
            )
            self._scope.level += 1
            self._scope.emit(
                f"{result_spelling}_push({output}, verity_seq_get({sequence}, {index}));"
            )
            self._scope.level -= 1
            self._scope.emit("}")
            return output, result

        if name == "join":
            self._arity(node, 1, name)
            separator = code
            other, other_type = self._expr(node.args[0])
            element = self._sequence_element(other_type)
            if element != STR:
                raise NativeError(
                    f"str.join() needs a native list or tuple of str, not "
                    f"{other_type}",
                    node=node.args[0],
                )
            container = self._scope.temp(other_type)
            self._scope.emit(f"{container} = {other};")
            sequence = self._scope.temp(INT)
            self._scope.emit(f"{sequence} = verity_seq_new();")
            spelling = self._spell(other_type)
            index = self._scope.temp(INT)
            self._scope.emit(
                f"for ({index} = 0; {index} < {spelling}_len({container}); "
                f"{index} += 1) {{"
            )
            self._scope.level += 1
            self._scope.emit(
                f"verity_seq_push({sequence}, "
                f"{spelling}_get({container}, {index}));"
            )
            self._scope.level -= 1
            self._scope.emit("}")
            return f"verity_seq_join({sequence}, {separator})", STR

        raise NativeError(
            f"str.{name}() cannot be lowered to native code; available: upper, "
            "lower, strip, lstrip, rstrip, startswith, endswith, isalpha, "
            "isalnum, isdigit, isspace, find, rfind, count, replace, split "
            "and join",
            node=node,
        )

    def _str_argument(self, node: py_ast.Call, position: int) -> str:
        """Lower argument ``position`` of ``node`` as a native ``str``."""
        argument = node.args[position]
        code, type_ = self._expr(argument, expect=STR)
        return self._coerce(code, type_, STR, argument)

    def _expr_Attribute(
        self, node: py_ast.Attribute, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a class field read, or the ``Option``/``Result`` attributes."""
        del expect
        code, owner = self._expr(node.value)
        name = node.attr
        if self._is_record(owner):
            item = self._record_field(owner, name, node)
            return f"{self._spell(owner)}_get_{name}({code})", item.type
        if not owner.is_adt:
            raise NativeError(
                f"attribute {name} of {owner} cannot be lowered to native code",
                node=node,
            )
        self.registry.register(owner)
        suffix = mangle(owner)
        if owner.is_option:
            if name in ("is_some", "present"):
                return f"verity_is_some_{suffix}({code})", BOOL
            if name == "is_none":
                return f"verity_is_none_{suffix}({code})", BOOL
            if name == "value":
                return f"verity_unwrap_{suffix}({code})", owner.payload_type
            raise NativeError(
                f"Option.{name} cannot be lowered to native code; available: "
                "is_some, present, is_none, value, unwrap() and unwrap_or()",
                node=node,
            )
        if name == "is_ok":
            return f"verity_is_ok_{suffix}({code})", BOOL
        if name == "is_err":
            return f"verity_is_err_{suffix}({code})", BOOL
        if name == "ok":
            return f"verity_is_ok_{suffix}({code})", BOOL
        if name == "value":
            return f"verity_unwrap_{suffix}({code})", owner.ok_type
        if name == "error":
            return f"verity_unwrap_error_{suffix}({code})", owner.error_type
        raise NativeError(
            f"Result.{name} cannot be lowered to native code; available: is_ok, "
            "is_err, ok, value, error, unwrap(), unwrap_error() and unwrap_or()",
            node=node,
        )

    def _expr_Subscript(
        self, node: py_ast.Subscript, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower ``text[i]``, list and tuple subscripts and ``d[key]``."""
        del expect
        code, owner = self._keep(node.value)
        if self._sequence_element(owner) is not None:
            return self._subscript_sequence(code, owner, node)
        if self._dict_types(owner) is not None:
            return self._subscript_dict(code, owner, node)
        if owner != STR:
            raise NativeError(
                f"indexing {owner} cannot be lowered to native code; only str, "
                "list[T], tuple[T, ...] and dict[str, T] support subscripts "
                "natively",
                node=node,
            )
        index = node.slice
        if isinstance(index, py_ast.Slice):
            start, stop = self._slice_bounds(index, node)
            return f"verity_str_slice({code}, {start}, {stop})", STR
        position = self._int_operand(index)
        return f"verity_str_char({code}, {position})", STR

    def _slice_bounds(
        self, index: py_ast.Slice, node: object
    ) -> tuple[str, str]:
        """Lower the bounds of a slice, defaulting to "start" and "past the end"."""
        if index.step is not None:
            constant = index.step
            if not (isinstance(constant, py_ast.Constant) and constant.value == 1):
                raise NativeError(
                    "slices with a step cannot be lowered to native code", node=node
                )
        start = "0" if index.lower is None else self._int_operand(index.lower)
        stop = str(INT_MAX) if index.upper is None else self._int_operand(index.upper)
        return start, stop

    def _subscript_sequence(
        self, code: str, owner: VerityType, node: py_ast.Subscript
    ) -> tuple[str, VerityType]:
        """Lower ``xs[i]`` and ``xs[a:b]`` for a native list or tuple.

        A slice keeps the container it came from -- ``xs[1:]`` of a list is a
        list and of a tuple a tuple -- which is what the runtime helper returns:
        another handle into a fresh sequence of the same shape.
        """
        element = self._sequence_element(owner)
        assert element is not None
        spelling = self._spell(owner)
        index = node.slice
        if isinstance(index, py_ast.Slice):
            start, stop = self._slice_bounds(index, node)
            return f"{spelling}_slice({code}, {start}, {stop})", owner
        return f"{spelling}_get({code}, {self._int_operand(index)})", element

    def _subscript_dict(
        self, code: str, owner: VerityType, node: py_ast.Subscript
    ) -> tuple[str, VerityType]:
        """Lower ``d[key]`` for a native dict; a missing key traps."""
        value = self._dict_types(owner)
        assert value is not None
        simple = isinstance(node.slice, (py_ast.Constant, py_ast.Name))
        if isinstance(node.slice, py_ast.Slice):
            raise NativeError(
                "a dict cannot be sliced; index a native dict by key", node=node
            )
        if not simple:
            # Python evaluates the dict before the key; C does not promise an
            # order for a call's arguments, so the dict is read out first.
            held = self._scope.temp(owner)
            self._scope.emit(f"{held} = {code};")
            code = held
        key_code, key_type = self._keep(node.slice)
        key = self._coerce(key_code, key_type, STR, node.slice)
        return f"{self._spell(owner)}_get({code}, {key})", value[1]

    def _expr_List(
        self, node: py_ast.List, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a list display by pushing each item into a fresh list.

        The item type comes from the annotation the display is bound to
        (``rows: list[list[int]] = []``) when there is one, so a nested empty
        display has a type to fill in, and from the items themselves otherwise.
        """
        element = self._list_element(expect) if expect is not None else None
        items = [self._expr(value, element) for value in node.elts]
        if element is None:
            element = self._common_item(items, node)
        type_ = self._list_type(element, node)
        spelling = self._spell(type_)
        self.registry.lists.register(type_)
        result = self._scope.temp(type_)
        self._scope.emit(f"{result} = {spelling}_new();")
        for value, (code, actual) in zip(node.elts, items):
            item = self._coerce(code, actual, element, value)
            self._scope.emit(f"{spelling}_push({result}, {item});")
        return result, type_

    def _expr_Tuple(
        self, node: py_ast.Tuple, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a tuple display by pushing each item into a fresh tuple.

        The items are lowered in source order, and everything but a literal is
        pinned into a hidden variable as it is lowered, so a call (or a trap) in
        one item happens before the next item is looked at -- the order Python
        promises for a display.  The item type comes from the annotation the
        display is bound to (``items: tuple[str, ...] = ()``) when there is one,
        and from the items themselves otherwise; an empty display needs the
        annotation, since it carries nothing to infer a type from.
        """
        element = self._tuple_element(expect) if expect is not None else None
        items = [
            self._expr(value, element)
            if isinstance(value, py_ast.Constant)
            else self._materialize(value, element)
            for value in node.elts
        ]
        if element is None:
            element = self._common_item(items, node, "tuple")
        type_ = self._tuple_type(element, node)
        spelling = self._spell(type_)
        result = self._scope.temp(type_)
        self._scope.emit(f"{result} = {spelling}_new();")
        for value, (code, actual) in zip(node.elts, items):
            item = self._coerce(code, actual, element, value)
            self._scope.emit(f"{spelling}_push({result}, {item});")
        return result, type_

    def _expr_Dict(
        self, node: py_ast.Dict, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a dict display by inserting each pair into a fresh dict.

        Pairs are evaluated in source order -- key, then value, pair by pair --
        exactly as Python does.  Each pair is pinned into hidden variables,
        because the value type has to be known before any value is coerced into
        the new dict, and because C leaves the order of a call's arguments to the
        compiler.
        """
        if any(key is None for key in node.keys):
            raise NativeError(
                "`**` unpacking in a dict display cannot be lowered to native code",
                node=node,
            )
        pairs: list[tuple[tuple[str, VerityType], tuple[str, VerityType]]] = []
        for key_node, value_node in zip(node.keys, node.values):
            key = self._keep(key_node)
            value = self._keep(value_node)
            pairs.append((key, value))
        expected = self._dict_types(expect) if expect is not None else None
        if expected is not None:
            value_type = expected[1]
        else:
            value_type = self._common_value(pairs, node)
        for position, key_node in enumerate(node.keys):
            key_type = pairs[position][0][1]
            if key_type != STR:
                raise NativeError(
                    f"a native dict is keyed by str, not {key_type}; the runtime "
                    "lowers dict[str, T]",
                    node=key_node,
                )
        type_ = self._dict_type(value_type, node)
        spelling = self._spell(type_)
        result = self._scope.temp(type_)
        self._scope.emit(f"{result} = {spelling}_new();")
        for position, value_node in enumerate(node.values):
            key = pairs[position][0][0]
            item_code, item_type = pairs[position][1]
            item = self._coerce(item_code, item_type, value_type, value_node)
            self._scope.emit(f"{spelling}_set({result}, {key}, {item});")
        return result, type_

    def _common_value(
        self,
        pairs: list[tuple[tuple[str, VerityType], tuple[str, VerityType]]],
        node: object,
    ) -> VerityType:
        """Return the value type the values of a dict display share."""
        values = [value for _, value in pairs]
        if not values:
            raise NativeError(
                "an empty dict display needs an annotated dict type; write "
                "`counts: dict[str, int] = {}`",
                node=node,
            )
        value = values[0][1]
        for _, type_ in values[1:]:
            if type_ == value:
                continue
            if {type_.name, value.name} == {"int", "float"}:
                value = FLOAT
                continue
            raise NativeError(
                f"a native dict cannot hold both {value} and {type_} values; "
                "annotate the dict with one value type",
                node=node,
            )
        return value

    def _dict_type(self, value: VerityType, node: object | None = None) -> VerityType:
        """Return ``dict[str, value]``; raise when that dict is not native."""
        type_ = VerityType("dict", (STR, value))
        if self._dict_types(type_) is None:
            raise NativeError(
                f"dict[str, {value}] cannot be lowered to native code: a native "
                "dict is keyed by str and holds "
                + ", ".join(DICT_VALUE_TYPES)
                + " values",
                node=node,
            )
        return type_

    def _common_item(
        self, items: list[tuple[str, VerityType]], node: object, noun: str = "list"
    ) -> VerityType:
        """Return the item type the values of a sequence display share.

        Args:
            items: The lowered items, in source order.
            node: The display, for the error position.
            noun: ``list`` or ``tuple`` -- the container the messages name.
        """
        if not items:
            example = (
                "`xs: list[int] = []`"
                if noun == "list"
                else "`items: tuple[str, ...] = ()`"
            )
            raise NativeError(
                f"an empty {noun} display needs an annotated {noun} type; write "
                + example,
                node=node,
            )
        element = items[0][1]
        for _, type_ in items[1:]:
            if type_ == element:
                continue
            if {type_.name, element.name} == {"int", "float"}:
                element = FLOAT
                continue
            raise NativeError(
                f"a native {noun} cannot hold both {element} and {type_}; annotate "
                f"the {noun} with one item type",
                node=node,
            )
        return element

    def _expr_JoinedStr(
        self, node: py_ast.JoinedStr, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower an f-string to a chain of ``verity_str_concat`` calls."""
        del expect
        pieces: list[str] = []
        for value in node.values:
            if isinstance(value, py_ast.Constant):
                pieces.append(c_string(str(value.value)))
                continue
            if isinstance(value, py_ast.FormattedValue):
                if value.format_spec is not None:
                    raise NativeError(
                        "format specifications in f-strings cannot be lowered to "
                        "native code",
                        node=value,
                    )
                if value.conversion not in (-1, 115):
                    raise NativeError(
                        "only plain and ``!s`` f-string conversions can be lowered "
                        "to native code",
                        node=value,
                    )
                code, type_ = self._expr(value.value)
                text = self._to_str(code, type_, value.value)
                if _has_call(value.value):
                    # The pieces are joined by nested calls, which C may
                    # evaluate in any order; pin each effectful one.
                    held = self._scope.temp(STR)
                    self._scope.emit(f"{held} = {text};")
                    text = held
                pieces.append(text)
                continue
            raise NativeError(
                "this f-string part cannot be lowered to native code", node=value
            )
        if not pieces:
            return c_string(""), STR
        result = pieces[0]
        for piece in pieces[1:]:
            result = f"verity_str_concat({result}, {piece})"
        return result, STR

    def _expr_FormattedValue(
        self, node: py_ast.FormattedValue, expect: VerityType | None
    ) -> tuple[str, VerityType]:
        """Lower a bare ``FormattedValue`` (only valid inside an f-string)."""
        del expect
        if node.format_spec is not None:
            raise NativeError(
                "format specifications in f-strings cannot be lowered to native code",
                node=node,
            )
        code, type_ = self._expr(node.value)
        return self._to_str(code, type_, node.value), STR

    # -- lists -----------------------------------------------------------

    def _spell(self, type_: VerityType) -> str:
        """Record ``type_`` in the unit and return the C spelling of its struct.

        Every helper a ``list[T]`` needs is named after that spelling, so
        ``xs: list[int]`` calls ``verity_list_int_push`` and so on.
        """
        return ctype(type_, self.registry)

    def _list_type(self, element: VerityType, node: object | None = None) -> VerityType:
        """Return ``list[element]``; raise when that list is not native."""
        type_ = VerityType("list", (element,))
        if self._list_element(type_) is None:
            raise NativeError(
                f"list[{element}] cannot be lowered to native code: a native list "
                "holds " + ", ".join(LIST_ITEM_TYPES) + " items",
                node=node,
            )
        return type_

    def _tuple_type(self, element: VerityType, node: object | None = None) -> VerityType:
        """Return ``tuple[element, ...]``; raise when that tuple is not native."""
        type_ = VerityType("tuple", (element,))
        if self._tuple_element(type_) is None:
            raise NativeError(
                f"tuple[{element}, ...] cannot be lowered to native code: a native "
                "tuple holds " + ", ".join(TUPLE_ITEM_TYPES) + " items",
                node=node,
            )
        return type_

    def _list_item(self, node: object, element: VerityType) -> str:
        """Lower ``node`` as one item of a ``list[element]``."""
        code, type_ = self._expr(node, expect=element)
        return self._coerce(code, type_, element, node)

    def _list_method(
        self, code: str, owner: VerityType, name: str, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower one ``list`` method call.

        The mutating methods call a ``void`` helper, so the call is wrapped in a
        comma expression whose value is ``VRT_UNIT``: that is what the other
        unit-returning host services do, and it keeps the call usable as a plain
        expression statement.  ``pop``, ``index``, ``count`` and ``copy`` keep
        their real result.
        """
        element = self._list_element(owner)
        if element is None:
            raise NativeError(
                f"method {name}() of {owner} cannot be lowered to native code",
                node=node,
            )
        spelling = self._spell(owner)
        if name == "append":
            self._arity(node, 1, "append")
            item = self._list_item(node.args[0], element)
            return f"((void){spelling}_push({code}, {item}), VRT_UNIT)", NONE
        if name == "extend":
            self._arity(node, 1, "extend")
            other, other_type = self._expr(node.args[0], expect=owner)
            if other_type != owner:
                raise NativeError(
                    f"extend() needs another {owner}, not {other_type}", node=node
                )
            return f"((void){spelling}_extend({code}, {other}), VRT_UNIT)", NONE
        if name == "insert":
            self._arity(node, 2, "insert")
            position = self._int_operand(node.args[0])
            item = self._list_item(node.args[1], element)
            return (
                f"((void){spelling}_insert({code}, {position}, {item}), VRT_UNIT)",
                NONE,
            )
        if name == "remove":
            self._arity(node, 1, "remove")
            item = self._list_item(node.args[0], element)
            return f"((void){spelling}_remove({code}, {item}), VRT_UNIT)", NONE
        if name == "pop":
            if not node.args:
                return f"{spelling}_pop({code}, -1)", element
            self._arity(node, 1, "pop")
            position = self._int_operand(node.args[0])
            return f"{spelling}_pop({code}, {position})", element
        if name == "index":
            self._arity(node, 1, "index")
            item = self._list_item(node.args[0], element)
            return f"{spelling}_index({code}, {item})", INT
        if name == "count":
            self._arity(node, 1, "count")
            item = self._list_item(node.args[0], element)
            return f"{spelling}_count({code}, {item})", INT
        if name in ("reverse", "clear"):
            self._arity(node, 0, name)
            return f"((void){spelling}_{name}({code}), VRT_UNIT)", NONE
        if name == "sort":
            self._arity(node, 0, name)
            if not item_is_orderable(element, self.registry.records):
                raise NativeError(
                    f"list.sort() cannot be lowered to native code for {owner}: the "
                    f"runtime orders int, float, bool and str items, not {element}",
                    node=node,
                )
            return f"((void){spelling}_sort({code}), VRT_UNIT)", NONE
        if name == "copy":
            self._arity(node, 0, "copy")
            return f"{spelling}_copy({code})", owner
        raise NativeError(
            f"list.{name}() cannot be lowered to native code; available: append, "
            "pop, insert, remove, extend, index, count, reverse, sort, copy and "
            "clear",
            node=node,
        )

    def _tuple_method(
        self, code: str, owner: VerityType, name: str, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower one ``tuple`` method call.

        A tuple has exactly the read-only methods Python gives it -- ``count``
        and ``index``; everything a list adds mutates the sequence, and a tuple
        has no native spelling for that, so the call is refused rather than
        lowered onto the list helpers.
        """
        element = self._tuple_element(owner)
        if element is None:
            raise NativeError(
                f"method {name}() of {owner} cannot be lowered to native code",
                node=node,
            )
        spelling = self._spell(owner)
        if name == "index":
            self._arity(node, 1, "index")
            item = self._list_item(node.args[0], element)
            return f"{spelling}_index({code}, {item})", INT
        if name == "count":
            self._arity(node, 1, "count")
            item = self._list_item(node.args[0], element)
            return f"{spelling}_count({code}, {item})", INT
        raise NativeError(
            f"{owner} has no native method {name}(); a tuple is immutable and "
            "only count() and index() read it",
            node=node,
        )

    def _dict_method(
        self, code: str, owner: VerityType, name: str, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower one ``dict`` method call.

        ``get``, ``pop`` and ``setdefault`` lower to genuine ``V`` accessors, so
        the one-argument ``get``/``setdefault`` forms are refused: the VM returns
        ``None`` for a missing key and a native ``dict[str, V]`` has no ``None``
        to put there.  ``keys``, ``values`` and ``items`` are refused as well --
        the VM returns the view objects, which print as ``dict_keys([...])`` and
        are not the list the checker's type promises.
        """
        pair = self._dict_types(owner)
        if pair is None:
            raise NativeError(
                f"method {name}() of {owner} cannot be lowered to native code",
                node=node,
            )
        value = pair[1]
        spelling = self._spell(owner)
        if name in ("keys", "values", "items"):
            raise NativeError(
                f"dict.{name}() cannot be lowered to native code: the VM returns a "
                f"view that prints as dict_{name}([...]), not as a list; build the "
                "list you need explicitly",
                node=node,
            )
        if name in ("get", "setdefault"):
            if len(node.args) == 1:
                raise NativeError(
                    f"dict.{name}() needs an explicit default in native code: the VM "
                    "returns None for a missing key, and a native dict value cannot "
                    f"hold None instead of {value}",
                    node=node,
                )
            self._arity(node, 2, name)
            key_code, key_type = self._keep(node.args[0])
            if key_type != STR:
                raise NativeError(
                    f"a native dict is keyed by str, not {key_type}", node=node.args[0]
                )
            fallback = self._dict_value(node.args[1], value)
            helper = "get_or" if name == "get" else "setdefault"
            return f"{spelling}_{helper}({code}, {key_code}, {fallback})", value
        if name == "pop":
            if not node.args:
                raise NativeError(
                    "dict.pop() needs a key in native code", node=node
                )
            if len(node.args) == 1:
                key = self._dict_key(node.args[0])
                return f"{spelling}_pop({code}, {key})", value
            self._arity(node, 2, "pop")
            key_code, key_type = self._keep(node.args[0])
            if key_type != STR:
                raise NativeError(
                    f"a native dict is keyed by str, not {key_type}", node=node.args[0]
                )
            fallback = self._dict_value(node.args[1], value)
            return f"{spelling}_pop_or({code}, {key_code}, {fallback})", value
        if name == "update":
            self._arity(node, 1, "update")
            other, other_type = self._expr(node.args[0], expect=owner)
            if other_type != owner:
                raise NativeError(
                    f"update() needs another {owner}, not {other_type}", node=node
                )
            return f"((void){spelling}_update({code}, {other}), VRT_UNIT)", NONE
        if name == "clear":
            self._arity(node, 0, "clear")
            return f"((void){spelling}_clear({code}), VRT_UNIT)", NONE
        if name == "copy":
            self._arity(node, 0, "copy")
            return f"{spelling}_copy({code})", owner
        raise NativeError(
            f"dict.{name}() cannot be lowered to native code; available: get, pop, "
            "setdefault, update, copy and clear",
            node=node,
        )

    def _dict_key(self, node: object) -> str:
        """Lower ``node`` as the key of a native dict."""
        code, type_ = self._expr(node)
        if type_ != STR:
            raise NativeError(
                f"a native dict is keyed by str, not {type_}", node=node
            )
        return code

    def _dict_value(self, node: object, value: VerityType) -> str:
        """Lower ``node`` as one value of a native dict."""
        code, type_ = self._expr(node, expect=value)
        return self._coerce(code, type_, value, node)

    def _merge_dicts(
        self,
        op: object,
        left: tuple[str, VerityType],
        right: tuple[str, VerityType],
        node: object,
    ) -> tuple[str, VerityType]:
        """Lower ``d | other`` by copying ``d`` and merging ``other`` into the copy.

        The copy is stored in a hidden variable first, so ``other`` is evaluated
        after ``d``, the way Python orders the two operands.
        """
        left_code, left_type = left
        right_code, right_type = right
        symbol = _OPERATOR_SYMBOLS.get(type(op), "?")
        if not isinstance(op, py_ast.BitOr) or left_type != right_type:
            raise NativeError(
                f"`{symbol}` is not supported between {left_type} and "
                f"{right_type} in native code; a dict merges only with `|` and "
                "another dict of the same type",
                node=node,
            )
        spelling = self._spell(left_type)
        result = self._scope.temp(left_type)
        self._scope.emit(f"{result} = {spelling}_copy({left_code});")
        self._scope.emit(f"{spelling}_update({result}, {right_code});")
        return result, left_type

    def _concat_lists(
        self,
        op: object,
        left: tuple[str, VerityType],
        right: tuple[str, VerityType],
        node: object,
    ) -> tuple[str, VerityType]:
        """Lower ``xs + ys`` by copying ``xs`` and extending the copy."""
        left_code, left_type = left
        right_code, right_type = right
        symbol = _OPERATOR_SYMBOLS.get(type(op), "?")
        if not isinstance(op, py_ast.Add) or left_type != right_type:
            raise NativeError(
                f"`{symbol}` is not supported between {left_type} and "
                f"{right_type} in native code; a list concatenates only with "
                "`+` and another list of the same type",
                node=node,
            )
        spelling = self._spell(left_type)
        result = self._scope.temp(left_type)
        self._scope.emit(f"{result} = {spelling}_copy({left_code});")
        self._scope.emit(f"{spelling}_extend({result}, {right_code});")
        return result, left_type

    def _compare_sequences(
        self,
        op: object,
        left: tuple[str, VerityType],
        right: tuple[str, VerityType],
        node: object,
    ) -> str:
        """Lower ``xs == ys`` / ``xs != ys`` between two native lists or tuples."""
        left_code, left_type = left
        right_code, right_type = right
        if left_type != right_type:
            raise NativeError(
                f"{left_type} and {right_type} cannot be compared in native code",
                node=node,
            )
        call = f"{self._spell(left_type)}_equal({left_code}, {right_code})"
        if isinstance(op, py_ast.Eq):
            return call
        if isinstance(op, py_ast.NotEq):
            return f"(!{call})"
        raise NativeError(
            "only `==` and `!=` compare lists and tuples in native code",
            node=node,
        )

    def _compare_dicts(
        self,
        op: object,
        left: tuple[str, VerityType],
        right: tuple[str, VerityType],
        node: object,
    ) -> str:
        """Lower ``left == right`` / ``left != right`` between two native dicts.

        Python compares dicts by content, not by order, which is what the
        runtime's ``_equal`` helper does.
        """
        left_code, left_type = left
        right_code, right_type = right
        if left_type != right_type:
            raise NativeError(
                f"{left_type} and {right_type} cannot be compared in native code",
                node=node,
            )
        call = f"{self._spell(left_type)}_equal({left_code}, {right_code})"
        if isinstance(op, py_ast.Eq):
            return call
        if isinstance(op, py_ast.NotEq):
            return f"(!{call})"
        raise NativeError(
            "only `==` and `!=` compare dicts in native code",
            node=node,
        )

    def _membership(
        self, left: tuple[str, VerityType], right: tuple[str, VerityType], node: object
    ) -> str:
        """Lower ``item in xs`` to a scan of a native sequence, or ``key in d``."""
        item_code, item_type = left
        container_code, container_type = right
        pair = self._dict_types(container_type)
        if pair is not None:
            if item_type != STR:
                raise NativeError(
                    f"`in` against {container_type} needs a str key, not {item_type}",
                    node=node,
                )
            return f"{self._spell(container_type)}_has({container_code}, {item_code})"
        element = self._sequence_element(container_type)
        if element is None:
            raise NativeError(
                "`in` needs a native list, tuple or dict on the right, not "
                + str(container_type),
                node=node,
            )
        item = self._coerce(item_code, item_type, element, node)
        return f"{self._spell(container_type)}_contains({container_code}, {item})"

    # -- builtins --------------------------------------------------------

    def _builtin(self, name: str, node: py_ast.Call) -> tuple[str, VerityType]:
        """Lower one supported builtin call."""
        unlowerable = _UNLOWERABLE_BUILTINS.get(name)
        if unlowerable is not None:
            raise NativeError(unlowerable, node=node)
        self._no_keywords(node, f"{name}()")
        host = self._host_builtin(name, node)
        if host is not None:
            return host
        if name == "print":
            raise NativeError(
                "print() is a statement in native code; call it on its own line",
                node=node,
            )
        if name == "len":
            self._arity(node, 1, "len")
            code, type_ = self._expr(node.args[0])
            if self._sequence_element(type_) is not None:
                return f"((verity_int){self._spell(type_)}_len({code}))", INT
            if self._dict_types(type_) is not None:
                return f"((verity_int){self._spell(type_)}_len({code}))", INT
            if type_ != STR:
                raise NativeError(
                    f"len() of {type_} cannot be lowered to native code; only str, "
                    "list[T], tuple[T, ...] and dict[str, T] have a native length",
                    node=node,
                )
            return f"((verity_int)verity_str_len({code}))", INT
        if name == "tuple":
            return self._convert_to_tuple(node)
        if name == "str":
            self._arity(node, 1, "str")
            code, type_ = self._expr(node.args[0])
            return self._to_str(code, type_, node.args[0]), STR
        if name == "int":
            if len(node.args) == 2:
                # `int(text, base)`: the only conversion that reads digits in
                # a radix, so it takes the pair the runtime helper expects.
                text = self._str_argument(node, 0)
                base_code, base_type = self._expr(node.args[1], expect=INT)
                base = self._coerce(base_code, base_type, INT, node.args[1])
                return f"verity_str_to_int_base({text}, {base})", INT
            self._arity(node, 1, "int")
            code, type_ = self._expr(node.args[0])
            return self._to_int(code, type_, node.args[0]), INT
        if name == "float":
            self._arity(node, 1, "float")
            code, type_ = self._expr(node.args[0])
            return self._to_float(code, type_, node.args[0]), FLOAT
        if name == "bool":
            self._arity(node, 1, "bool")
            code, type_ = self._expr(node.args[0])
            return f"({self._truth(code, type_, node.args[0])})", BOOL
        if name == "abs":
            self._arity(node, 1, "abs")
            code, type_ = self._expr(node.args[0])
            if type_ == INT:
                return f"verity_iabs({code})", INT
            if type_ == FLOAT:
                return f"verity_fabs({code})", FLOAT
            raise NativeError(
                f"abs() of {type_} cannot be lowered to native code", node=node
            )
        if name in ("min", "max"):
            return self._minmax(name, node)
        raise NativeError(f"{name}() cannot be lowered to native code", node=node)

    def _host_builtin(self, name: str, node: py_ast.Call) -> tuple[str, VerityType] | None:
        """Lower a host-service builtin, or return ``None`` for other names.

        The host services are the primitive layer a native driver is written
        against: they read the process arguments, move whole files, read the
        environment, run child processes and write diagnostics to stderr.  The
        rest of the surface -- buffers, sequences, tables, the text helpers,
        file streams and the standard streams -- is declared in
        :data:`verity.primitives.NATIVE_PRIMITIVES` and lowered by
        :meth:`_primitive`, so adding a primitive never touches this method.
        ``None`` means "not a host builtin", so :meth:`_builtin` can continue
        with the pure builtins.
        """
        primitive = NATIVE_PRIMITIVES.get(name)
        if primitive is not None:
            return self._primitive(primitive, node)
        if name == "argc":
            self._arity(node, 0, "argc")
            self._reads_arguments = True
            return "verity_argc()", INT
        if name == "argument":
            self._arity(node, 1, "argument")
            code, type_ = self._expr(node.args[0])
            self._reads_arguments = True
            return f"verity_arg({self._to_int(code, type_, node.args[0])})", STR
        if name == "read_text":
            self._arity(node, 1, "read_text")
            code, type_ = self._expr(node.args[0])
            return f"verity_read_text({self._to_str(code, type_, node.args[0])})", STR
        if name == "write_text":
            self._arity(node, 2, "write_text")
            path_code, path_type = self._expr(node.args[0])
            text_code, text_type = self._expr(node.args[1])
            path = self._to_str(path_code, path_type, node.args[0])
            text = self._to_str(text_code, text_type, node.args[1])
            return f"verity_write_text({path}, {text})", BOOL
        if name == "file_exists":
            self._arity(node, 1, "file_exists")
            code, type_ = self._expr(node.args[0])
            return f"verity_file_exists({self._to_str(code, type_, node.args[0])})", BOOL
        if name == "run_command":
            self._arity(node, 1, "run_command")
            code, type_ = self._expr(node.args[0])
            return f"verity_run_command({self._to_str(code, type_, node.args[0])})", INT
        if name == "binary_stdio":
            self._arity(node, 0, "binary_stdio")
            return "((void)verity_binary_stdio(), VRT_UNIT)", NONE
        if name == "print_error":
            self._arity(node, 1, "print_error")
            code, type_ = self._expr(node.args[0])
            message = self._to_str(code, type_, node.args[0])
            return f"((void)verity_print_error({message}), VRT_UNIT)", NONE
        if name == "text_find":
            self._arity(node, 3, "text_find")
            haystack, haystack_type = self._expr(node.args[0])
            needle, needle_type = self._expr(node.args[1])
            start, start_type = self._expr(node.args[2])
            text = self._to_str(haystack, haystack_type, node.args[0])
            pattern = self._to_str(needle, needle_type, node.args[1])
            offset = self._to_int(start, start_type, node.args[2])
            return f"verity_str_find({text}, {pattern}, {offset})", INT
        if name == "text_strip":
            self._arity(node, 1, "text_strip")
            code, type_ = self._expr(node.args[0])
            return f"verity_str_strip({self._to_str(code, type_, node.args[0])})", STR
        if name == "text_ord":
            self._arity(node, 1, "text_ord")
            code, type_ = self._expr(node.args[0])
            return f"verity_str_ord({self._to_str(code, type_, node.args[0])}, 0)", INT
        if name == "env_var":
            self._arity(node, 1, "env_var")
            code, type_ = self._expr(node.args[0])
            return f"verity_env({self._to_str(code, type_, node.args[0])})", STR
        if name == "exit_with":
            self._arity(node, 1, "exit_with")
            code, type_ = self._expr(node.args[0])
            status = self._to_int(code, type_, node.args[0])
            return f"((void)verity_exit({status}), VRT_UNIT)", NONE
        return None

    def _primitive(
        self, primitive: Primitive, node: py_ast.Call
    ) -> tuple[str, VerityType]:
        """Lower one table-driven native primitive call.

        ``verity.primitives`` declares the signature and the runtime helper, so
        lowering is a single pass over the arguments: convert each one to its
        declared type and call the helper.  Primitives that return ``None``
        become a comma expression so the result still has ``VRT_UNIT`` as its
        value, the way the other unit-returning host services do.
        """
        self._arity(node, primitive.arity, primitive.name)
        arguments: list[str] = []
        for parameter, argument in zip(primitive.parameters, node.args):
            code, type_ = self._expr(argument)
            if parameter == STR:
                arguments.append(self._to_str(code, type_, argument))
            else:
                arguments.append(self._to_int(code, type_, argument))
        call = f"{primitive.function}({', '.join(arguments)})"
        if primitive.returns.is_none:
            return f"((void){call}, VRT_UNIT)", NONE
        return call, primitive.returns

    def _convert_to_tuple(self, node: py_ast.Call) -> tuple[str, VerityType]:
        """Lower ``tuple(xs)``: copy a native list or tuple into a tuple.

        ``xs`` is read once into a hidden variable, so a call such as
        ``tuple(make())`` runs exactly once, and the copy is written with the
        same index scan a ``for`` loop uses.  ``tuple(t)`` of a tuple is ``t``
        itself in Python -- a tuple never changes, so a copy could not be told
        apart from it.
        """
        self._arity(node, 1, "tuple")
        if isinstance(node.args[0], (py_ast.Constant, py_ast.Name)):
            source, source_type = self._expr(node.args[0])
        else:
            source, source_type = self._materialize(node.args[0])
        element = self._sequence_element(source_type)
        if element is None:
            raise NativeError(
                "tuple() needs a native list or tuple, not "
                f"{source_type}; a tuple holds "
                + ", ".join(TUPLE_ITEM_TYPES)
                + " items",
                node=node,
            )
        type_ = self._tuple_type(element, node)
        if source_type == type_:
            return source, type_
        target_spelling = self._spell(type_)
        source_spelling = self._spell(source_type)
        scope = self._scope
        result = scope.temp(type_)
        scope.emit(f"{result} = {target_spelling}_new();")
        index = scope.temp(INT)
        scope.open(
            f"for ({index} = 0; {index} < {source_spelling}_len({source}); "
            f"{index} += 1)"
        )
        scope.emit(
            f"{target_spelling}_push({result}, "
            f"{source_spelling}_get({source}, {index}));"
        )
        scope.close()
        return result, type_

    def _minmax(self, name: str, node: py_ast.Call) -> tuple[str, VerityType]:
        """Lower the two-argument ``min()`` and ``max()``."""
        self._arity(node, 2, name)
        left_code, left_type = self._keep(node.args[0])
        right_code, right_type = self._keep(node.args[1])
        if not _is_number(left_type) or not _is_number(right_type):
            raise NativeError(
                f"{name}() of {left_type} and {right_type} cannot be lowered to "
                "native code; only numbers are ordered natively",
                node=node,
            )
        result = FLOAT if FLOAT in (left_type, right_type) else INT
        first = self._coerce(left_code, left_type, result, node.args[0])
        second = self._coerce(right_code, right_type, result, node.args[1])
        function = "verity_fmin" if result == FLOAT else "verity_imin"
        if name == "max":
            function = "verity_fmax" if result == FLOAT else "verity_imax"
        return f"{function}({first}, {second})", result

    @staticmethod
    def _arity(node: py_ast.Call, expected: int, name: str) -> None:
        """Require ``expected`` positional arguments in ``node``."""
        if len(node.args) != expected or node.keywords:
            raise NativeError(
                f"{name}() takes exactly {expected} argument(s) in native code",
                node=node,
            )

    # -- coercions -------------------------------------------------------

    def _condition(self, node: object) -> str:
        """Lower ``node`` into a C condition."""
        code, type_ = self._expr(node)
        return self._truth(code, type_, node)

    def _truth(self, code: str, type_: VerityType, node: object) -> str:
        """Return a C boolean expression for the truth value of ``code``."""
        if type_ == BOOL:
            return f"({code})"
        if type_ == INT:
            return f"(({code}) != 0)"
        if type_ == FLOAT:
            return f"(({code}) != 0.0)"
        if type_ == STR:
            return f"(verity_str_len({code}) != 0u)"
        if type_.is_none:
            return "false"
        if self._sequence_element(type_) is not None:
            return f"({self._spell(type_)}_len({code}) != 0)"
        if self._dict_types(type_) is not None:
            return f"({self._spell(type_)}_len({code}) != 0)"
        raise NativeError(f"{type_} has no native truth value", node=node)

    def _coerce(
        self, code: str, source: VerityType, target: VerityType, node: object
    ) -> str:
        """Convert ``code`` from ``source`` to ``target`` when needed."""
        if source == target:
            return code
        if source == INT and target == FLOAT:
            return f"((verity_float)({code}))"
        if source == BOOL and target in (INT, FLOAT):
            return f"(({ctype(target, self.registry)})({code}))"
        if self._list_element(source) is not None and self._tuple_element(target) is not None:
            # Reusing the handle would let a later `append` to the list show
            # through the tuple, so the copy is written out instead.
            raise NativeError(
                f"{source} cannot be used where {target} is expected in native "
                f"code; write `tuple(...)` to copy it into a tuple",
                node=node,
            )
        raise NativeError(
            f"{source} cannot be used where {target} is expected in native code; "
            "convert it explicitly",
            node=node,
        )

    def _materialize(
        self, node: object, expect: VerityType | None = None
    ) -> tuple[str, VerityType]:
        """Lower ``node`` once into a hidden local and return that local."""
        code, type_ = self._expr(node, expect)
        temp = self._scope.temp(type_)
        self._scope.emit(f"{temp} = {code};")
        return temp, type_

    def _int_operand(self, node: object) -> str:
        """Lower ``node`` as a C integer expression, evaluating it once.

        Counts, bounds and steps must not be re-evaluated by the generated loop
        head, so anything that is not a literal or a plain variable is copied
        into a temporary first.
        """
        code, type_ = self._expr(node)
        code = self._coerce(code, type_, INT, node)
        if isinstance(node, (py_ast.Constant, py_ast.Name)):
            return code
        temp = self._scope.temp(INT)
        self._scope.emit(f"{temp} = {code};")
        return temp

    # -- conversions -----------------------------------------------------

    def _to_str(self, code: str, type_: VerityType, node: object) -> str:
        """Return a C expression for ``str(code)``."""
        if type_ == STR:
            return code
        if type_ == INT:
            return f"verity_str_from_int({code})"
        if type_ == FLOAT:
            return f"verity_str_from_double({code})"
        if type_ == BOOL:
            return f"verity_str_from_bool({code})"
        if type_.is_none:
            return f"verity_str_from_unit({code})"
        if self._sequence_element(type_) is not None:
            return f"{self._spell(type_)}_text({code})"
        if self._dict_types(type_) is not None:
            return f"{self._spell(type_)}_text({code})"
        if self._is_record(type_):
            return f"{self._spell(type_)}_text({code})"
        raise NativeError(
            f"str() of {type_} cannot be lowered to native code", node=node
        )

    def _to_int(self, code: str, type_: VerityType, node: object) -> str:
        """Return a C expression for ``int(code)``."""
        if type_ == INT:
            return code
        if type_ == BOOL:
            return f"((verity_int)({code}))"
        if type_ == STR:
            return f"verity_str_to_int({code})"
        raise NativeError(
            f"int() of {type_} cannot be lowered to native code; Python truncates "
            "a float with int(), so that conversion is not implicit here",
            node=node,
        )

    def _to_float(self, code: str, type_: VerityType, node: object) -> str:
        """Return a C expression for ``float(code)``."""
        if type_ == FLOAT:
            return code
        if type_ in (INT, BOOL):
            return f"((verity_float)({code}))"
        if type_ == STR:
            return f"verity_str_to_double({code})"
        raise NativeError(
            f"float() of {type_} cannot be lowered to native code", node=node
        )

    # -- print -----------------------------------------------------------

    def _emit_print(self, node: py_ast.Call) -> None:
        """Expand ``print(...)`` into per-argument runtime calls."""
        if node.keywords:
            keyword = node.keywords[0].arg
            if keyword in ("sep", "end", "file", "flush"):
                raise NativeError(
                    f"print({keyword}=...) cannot be lowered to native code; the "
                    "native runtime always writes space-separated values followed "
                    "by a newline",
                    node=node,
                )
            raise NativeError(
                "keyword arguments in print() cannot be lowered to native code",
                node=node,
            )
        if any(isinstance(argument, py_ast.Starred) for argument in node.args):
            raise NativeError(
                "print(*args) cannot be lowered to native code", node=node
            )
        if not node.args:
            self._scope.emit("verity_print_newline();")
            return
        # Every argument is evaluated before any of them is formatted, so a
        # call in a later argument (`print(xs, xs.pop())`) is seen by the value
        # in an earlier one, exactly as it is in Python.
        if len(node.args) == 1:
            values = [self._expr(node.args[0])]
        else:
            values = [self._materialize(argument) for argument in node.args]
        for position, (code, type_) in enumerate(values):
            if position:
                self._scope.emit("verity_print_space();")
            argument = node.args[position]
            self._scope.emit(f"{self._print_call(code, type_, argument)};")
        self._scope.emit("verity_print_newline();")

    def _print_call(self, code: str, type_: VerityType, node: object) -> str:
        """Return the runtime print call for one value."""
        if type_ == STR:
            return f"verity_print_str({code})"
        if type_ == INT:
            return f"verity_print_int({code})"
        if type_ == FLOAT:
            return f"verity_print_double({code})"
        if type_ == BOOL:
            return f"verity_print_bool({code})"
        if type_.is_none:
            return f"verity_print_unit({code})"
        if self._sequence_element(type_) is not None:
            return f"verity_print_str({self._spell(type_)}_text({code}))"
        if self._dict_types(type_) is not None:
            return f"verity_print_str({self._spell(type_)}_text({code}))"
        if self._is_record(type_):
            return f"verity_print_str({self._spell(type_)}_text({code}))"
        raise NativeError(
            f"print() of {type_} cannot be lowered to native code", node=node
        )


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def compile_module_to_c(
    module: VerityModule,
    *,
    path: str | None = None,
    version: str = "",
    entry: str = ENTRY_MAIN,
) -> CProgram:
    """Lower a parsed module to C99."""
    return CBackend(module, path=path, version=version, entry=entry).generate()


def compile_source_to_c(
    source: str,
    *,
    path: str = "<string>",
    version: str = "",
    entry: str = ENTRY_MAIN,
) -> CProgram:
    """Parse ``source`` and lower it to C99.

    Raises:
        NativeError: When the module leaves the native subset.
        VerityTypeError: When ``source`` does not parse.
    """
    module = VerityModule.parse(source, path=path)
    return compile_module_to_c(module, path=path, version=version, entry=entry)


def compile_result_to_c(
    result: CheckResult, *, version: str = "", entry: str = ENTRY_MAIN
) -> CProgram:
    """Lower the source stored on a :class:`verity.checker.CheckResult`."""
    return compile_source_to_c(
        result.source, path=result.path, version=version, entry=entry
    )
