"""Opcode set and bytecode containers for the Verity virtual machine.

Phase 2 splits execution into three layers:

``verity.compiler``
    Lowers a :class:`verity.ast.VerityModule` into a :class:`CodeObject` whose
    instructions are :class:`Opcode` members.
``verity.vm``
    Executes a :class:`CodeObject` on a stack machine while driving the
    verification DAG (``EMIT_TACTIC``, ``CHECK_INVARIANT``, ``ENTER_SCOPE``
    and ``EXIT_SCOPE``).
``.vbc`` files
    A versioned, SHA-256 stamped JSON envelope around a serialised
    ``CodeObject``, so a module can be compiled once and replayed later
    without its source.

The module deliberately mirrors the shape of CPython's ``code`` objects
(constants pool, name tables, line table, absolute jump targets) so bytecode
stays readable in ``verity compile --disassemble`` output.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum
from typing import Any

from .errors import VerityRuntimeError

__all__ = [
    "BYTECODE_SUFFIX",
    "FORMAT_VERSION",
    "MAGIC",
    "CodeObject",
    "Instruction",
    "Opcode",
    "Param",
    "deserialize",
    "disassemble",
    "serialize",
    "stack_effect",
]

#: Suffix used by ``verity compile`` for bytecode files.
BYTECODE_SUFFIX = ".vbc"

#: Magic header of every ``.vbc`` file.
MAGIC = b"VRTBYTECODE\x00"

#: Version of the on-disk bytecode format.
FORMAT_VERSION = 1


class Opcode(str, Enum):
    """Every instruction the Verity VM understands.

    The enum is a ``str`` mixin, so an opcode serialises as its own name and
    compares equal to plain strings in tests and diagnostics.
    """

    # -- constants and names -------------------------------------------------
    LOAD_CONST = "LOAD_CONST"
    LOAD_NAME = "LOAD_NAME"
    STORE_NAME = "STORE_NAME"
    DELETE_NAME = "DELETE_NAME"
    LOAD_FAST = "LOAD_FAST"
    STORE_FAST = "STORE_FAST"
    DELETE_FAST = "DELETE_FAST"
    LOAD_DEREF = "LOAD_DEREF"
    STORE_DEREF = "STORE_DEREF"

    # -- stack shuffling -----------------------------------------------------
    POP_TOP = "POP_TOP"
    DUP_TOP = "DUP_TOP"
    DUP_TOP_TWO = "DUP_TOP_TWO"
    ROT_TWO = "ROT_TWO"
    ROT_THREE = "ROT_THREE"
    NOP = "NOP"

    # -- attributes and subscripts -------------------------------------------
    LOAD_ATTR = "LOAD_ATTR"
    STORE_ATTR = "STORE_ATTR"
    DELETE_ATTR = "DELETE_ATTR"
    LOAD_SUBSCR = "LOAD_SUBSCR"
    STORE_SUBSCR = "STORE_SUBSCR"
    DELETE_SUBSCR = "DELETE_SUBSCR"

    # -- binary operators ----------------------------------------------------
    BINARY_ADD = "BINARY_ADD"
    BINARY_SUBTRACT = "BINARY_SUBTRACT"
    BINARY_MULTIPLY = "BINARY_MULTIPLY"
    BINARY_TRUE_DIVIDE = "BINARY_TRUE_DIVIDE"
    BINARY_FLOOR_DIVIDE = "BINARY_FLOOR_DIVIDE"
    BINARY_MODULO = "BINARY_MODULO"
    BINARY_POWER = "BINARY_POWER"
    BINARY_MATRIX_MULTIPLY = "BINARY_MATRIX_MULTIPLY"
    BINARY_LSHIFT = "BINARY_LSHIFT"
    BINARY_RSHIFT = "BINARY_RSHIFT"
    BINARY_AND = "BINARY_AND"
    BINARY_OR = "BINARY_OR"
    BINARY_XOR = "BINARY_XOR"

    # -- unary operators -----------------------------------------------------
    UNARY_NEGATIVE = "UNARY_NEGATIVE"
    UNARY_POSITIVE = "UNARY_POSITIVE"
    UNARY_INVERT = "UNARY_INVERT"
    UNARY_NOT = "UNARY_NOT"
    COMPARE_OP = "COMPARE_OP"

    # -- control flow --------------------------------------------------------
    JUMP = "JUMP"
    JUMP_IF_FALSE = "JUMP_IF_FALSE"
    JUMP_IF_TRUE = "JUMP_IF_TRUE"
    JUMP_IF_FALSE_OR_POP = "JUMP_IF_FALSE_OR_POP"
    JUMP_IF_TRUE_OR_POP = "JUMP_IF_TRUE_OR_POP"
    GET_ITER = "GET_ITER"
    FOR_ITER = "FOR_ITER"
    UNPACK_SEQUENCE = "UNPACK_SEQUENCE"
    UNPACK_EX = "UNPACK_EX"
    RETURN_VALUE = "RETURN_VALUE"

    # -- container builders --------------------------------------------------
    BUILD_LIST = "BUILD_LIST"
    BUILD_TUPLE = "BUILD_TUPLE"
    BUILD_SET = "BUILD_SET"
    BUILD_MAP = "BUILD_MAP"
    BUILD_SLICE = "BUILD_SLICE"
    BUILD_STRING = "BUILD_STRING"
    LIST_APPEND = "LIST_APPEND"
    LIST_EXTEND = "LIST_EXTEND"
    TUPLE_APPEND = "TUPLE_APPEND"
    TUPLE_EXTEND = "TUPLE_EXTEND"
    SET_ADD = "SET_ADD"
    SET_UPDATE = "SET_UPDATE"
    MAP_SET = "MAP_SET"
    MAP_UPDATE = "MAP_UPDATE"
    FORMAT_VALUE = "FORMAT_VALUE"

    # -- calls, functions and classes ----------------------------------------
    MAKE_FUNCTION = "MAKE_FUNCTION"
    CALL_FUNCTION = "CALL_FUNCTION"
    CALL_FUNCTION_EX = "CALL_FUNCTION_EX"
    BUILD_CLASS = "BUILD_CLASS"

    # -- algebraic data types ------------------------------------------------
    MAKE_OPTION = "MAKE_OPTION"
    MAKE_RESULT = "MAKE_RESULT"
    ADT_TEST = "ADT_TEST"
    ADT_UNWRAP = "ADT_UNWRAP"

    # -- verification --------------------------------------------------------
    ENTER_SCOPE = "ENTER_SCOPE"
    EXIT_SCOPE = "EXIT_SCOPE"
    EMIT_TACTIC = "EMIT_TACTIC"
    CHECK_INVARIANT = "CHECK_INVARIANT"

    # -- statements and imports ---------------------------------------------
    ASSERT = "ASSERT"
    RAISE = "RAISE"
    IMPORT_NAME = "IMPORT_NAME"
    IMPORT_FROM = "IMPORT_FROM"
    IMPORT_STAR = "IMPORT_STAR"

    def __str__(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return f"<Opcode.{self.value}>"


#: Documented stack effect of every opcode (``"-"`` means "net zero").
_STACK_EFFECTS: dict[Opcode, str] = {
    Opcode.LOAD_CONST: "push const",
    Opcode.LOAD_NAME: "push global/builtin",
    Opcode.STORE_NAME: "pop 1",
    Opcode.DELETE_NAME: "-",
    Opcode.LOAD_FAST: "push local",
    Opcode.STORE_FAST: "pop 1",
    Opcode.DELETE_FAST: "-",
    Opcode.LOAD_DEREF: "push closure",
    Opcode.STORE_DEREF: "pop 1",
    Opcode.POP_TOP: "pop 1",
    Opcode.DUP_TOP: "push 1 (copy)",
    Opcode.DUP_TOP_TWO: "push 2 (copies)",
    Opcode.ROT_TWO: "-",
    Opcode.ROT_THREE: "-",
    Opcode.NOP: "-",
    Opcode.LOAD_ATTR: "pop 1, push 1",
    Opcode.STORE_ATTR: "pop 2",
    Opcode.DELETE_ATTR: "pop 1",
    Opcode.LOAD_SUBSCR: "pop 2, push 1",
    Opcode.STORE_SUBSCR: "pop 3",
    Opcode.DELETE_SUBSCR: "pop 2",
    Opcode.COMPARE_OP: "pop 2, push 1",
    Opcode.JUMP: "-",
    Opcode.JUMP_IF_FALSE: "pop 1",
    Opcode.JUMP_IF_TRUE: "pop 1",
    Opcode.JUMP_IF_FALSE_OR_POP: "pop 1 (unless jumping)",
    Opcode.JUMP_IF_TRUE_OR_POP: "pop 1 (unless jumping)",
    Opcode.GET_ITER: "pop 1, push 1",
    Opcode.FOR_ITER: "push 1 / pop 1 (exhausted)",
    Opcode.UNPACK_SEQUENCE: "pop 1, push n",
    Opcode.UNPACK_EX: "pop 1, push n",
    Opcode.RETURN_VALUE: "pop 1 (returns)",
    Opcode.BUILD_LIST: "pop n, push 1",
    Opcode.BUILD_TUPLE: "pop n, push 1",
    Opcode.BUILD_SET: "pop n, push 1",
    Opcode.BUILD_MAP: "pop 2n, push 1",
    Opcode.BUILD_SLICE: "pop 2/3, push 1",
    Opcode.BUILD_STRING: "pop n, push 1",
    Opcode.LIST_APPEND: "pop 1",
    Opcode.LIST_EXTEND: "pop 1",
    Opcode.TUPLE_APPEND: "pop 1, push 1",
    Opcode.TUPLE_EXTEND: "pop 1, push 1",
    Opcode.SET_ADD: "pop 1",
    Opcode.SET_UPDATE: "pop 1",
    Opcode.MAP_SET: "pop 2",
    Opcode.MAP_UPDATE: "pop 1",
    Opcode.FORMAT_VALUE: "pop 1/2, push 1",
    Opcode.MAKE_FUNCTION: "pop n+1, push 1",
    Opcode.CALL_FUNCTION: "pop args+func, push 1",
    Opcode.CALL_FUNCTION_EX: "pop 3, push 1",
    Opcode.BUILD_CLASS: "pop n+1, push 1",
    Opcode.MAKE_OPTION: "pop 1 (when present), push 1",
    Opcode.MAKE_RESULT: "pop 1, push 1",
    Opcode.ADT_TEST: "pop 1, push 1",
    Opcode.ADT_UNWRAP: "pop 1, push 1",
    Opcode.ENTER_SCOPE: "push 1",
    Opcode.EXIT_SCOPE: "-",
    Opcode.EMIT_TACTIC: "pop args+func, push 1",
    Opcode.CHECK_INVARIANT: "pop 1, push 1",
    Opcode.ASSERT: "pop 1/2",
    Opcode.RAISE: "pop 0/1/2 (raises)",
    Opcode.IMPORT_NAME: "push 1",
    Opcode.IMPORT_FROM: "push 1",
    Opcode.IMPORT_STAR: "pop 1",
}


def stack_effect(op: Opcode) -> str:
    """Return the documented stack effect of ``op``."""
    return _STACK_EFFECTS.get(Opcode(op), "-")


@dataclass(frozen=True)
class Param:
    """One formal parameter of a :class:`CodeObject`.

    Attributes:
        name: Parameter name.
        kind: ``"positional_only"``, ``"positional"``, ``"keyword_only"``,
            ``"var_positional"`` or ``"var_keyword"``.
        has_default: Whether a default value is supplied by ``MAKE_FUNCTION``.
    """

    name: str
    kind: str = "positional"
    has_default: bool = False

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this parameter."""
        return {"name": self.name, "kind": self.kind, "has_default": self.has_default}

    @classmethod
    def from_dict(cls, payload: dict) -> Param:
        """Rebuild a parameter from :meth:`as_dict` output."""
        return cls(
            name=str(payload["name"]),
            kind=str(payload.get("kind", "positional")),
            has_default=bool(payload.get("has_default", False)),
        )


@dataclass(frozen=True)
class Instruction:
    """A single bytecode instruction.

    Attributes:
        op: The :class:`Opcode` to execute.
        arg: Optional argument: a constant index, name index, absolute jump
            target, operator name, or a small dict for compound instructions.
        line: One-based source line the instruction was lowered from.
        column: One-based source column (``0`` when unknown).
    """

    op: Opcode
    arg: Any = None
    line: int = 0
    column: int = 0

    @property
    def name(self) -> str:
        """Opcode name (``"LOAD_CONST"``)."""
        return self.op.value

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this instruction."""
        return {
            "op": self.op.value,
            "arg": self.arg,
            "line": self.line,
            "column": self.column,
        }

    @classmethod
    def from_dict(cls, payload: dict) -> Instruction:
        """Rebuild an instruction from :meth:`as_dict` output."""
        try:
            op = Opcode(payload["op"])
        except (KeyError, ValueError) as exc:
            raise VerityRuntimeError(
                f"unknown opcode in bytecode: {payload.get('op')!r}", phase="compile"
            ) from exc
        return cls(
            op=op,
            arg=payload.get("arg"),
            line=int(payload.get("line", 0) or 0),
            column=int(payload.get("column", 0) or 0),
        )

    def __str__(self) -> str:
        if self.arg is None:
            return self.op.value
        return f"{self.op.value} {_render_arg(self.arg)}"


def _render_arg(arg: Any) -> str:
    """Render an instruction argument compactly (used by disassembly)."""
    if isinstance(arg, dict):
        parts = ", ".join(f"{key}={_render_arg(value)}" for key, value in arg.items())
        return "{" + parts + "}"
    if isinstance(arg, (list, tuple)):
        return "[" + ", ".join(_render_arg(item) for item in arg) + "]"
    if isinstance(arg, str):
        return arg
    return repr(arg)


#: Opcode pools, used by the compiler, the VM and :meth:`CodeObject.disassemble`.
CONST_OPS = frozenset({Opcode.LOAD_CONST})
NAME_OPS = frozenset(
    {
        Opcode.LOAD_NAME,
        Opcode.STORE_NAME,
        Opcode.DELETE_NAME,
        Opcode.LOAD_DEREF,
        Opcode.STORE_DEREF,
        Opcode.LOAD_ATTR,
        Opcode.STORE_ATTR,
        Opcode.DELETE_ATTR,
        Opcode.IMPORT_FROM,
    }
)
VARNAME_OPS = frozenset({Opcode.LOAD_FAST, Opcode.STORE_FAST, Opcode.DELETE_FAST})
JUMP_OPS = frozenset(
    {
        Opcode.JUMP,
        Opcode.JUMP_IF_FALSE,
        Opcode.JUMP_IF_TRUE,
        Opcode.JUMP_IF_FALSE_OR_POP,
        Opcode.JUMP_IF_TRUE_OR_POP,
        Opcode.FOR_ITER,
    }
)


@dataclass(frozen=True)
class CodeObject:
    """An immutable, serialisable unit of Verity bytecode.

    Every module, function, method and class body becomes one ``CodeObject``;
    nested objects live in :attr:`consts`, so the whole program is a tree.

    Attributes:
        name: Function/class name (``"<module>"`` for a module).
        instructions: Executed in order; jumps use absolute offsets.
        consts: Literal pool; entries may themselves be ``CodeObject`` values.
        names: Global attribute/name pool.
        varnames: Fast-local pool.
        params: Formal parameters (empty outside functions).
        linetable: One source line per instruction.
        columntable: One source column per instruction.
        filename: Source file the object was compiled from.
        kind: ``"module"``, ``"function"`` or ``"class"``.
        qualname: Dotted display name (``"Cls.method"``).
    """

    name: str
    instructions: tuple[Instruction, ...] = ()
    consts: tuple[Any, ...] = ()
    names: tuple[str, ...] = ()
    varnames: tuple[str, ...] = ()
    params: tuple[Param, ...] = ()
    linetable: tuple[int, ...] = ()
    columntable: tuple[int, ...] = ()
    filename: str = "<string>"
    kind: str = "module"
    qualname: str | None = None

    def __post_init__(self) -> None:
        normalised: list[Instruction] = []
        for instruction in self.instructions:
            if not isinstance(instruction, Instruction):
                raise VerityRuntimeError(
                    f"code object {self.name!r} contains a non-instruction: "
                    f"{instruction!r}",
                    phase="compile",
                )
            if not isinstance(instruction.op, Opcode):
                try:
                    instruction = Instruction(
                        op=Opcode(instruction.op),
                        arg=instruction.arg,
                        line=instruction.line,
                        column=instruction.column,
                    )
                except ValueError as exc:
                    raise VerityRuntimeError(
                        f"unknown opcode {instruction.op!r} in {self.name!r}",
                        phase="compile",
                    ) from exc
            normalised.append(instruction)

        object.__setattr__(self, "instructions", tuple(normalised))
        object.__setattr__(self, "consts", tuple(self.consts))
        object.__setattr__(self, "names", tuple(self.names))
        object.__setattr__(self, "varnames", tuple(self.varnames))
        object.__setattr__(
            self,
            "params",
            tuple(
                item if isinstance(item, Param) else Param.from_dict(item)
                for item in self.params
            ),
        )

        lines = tuple(self.linetable)
        if not lines:
            lines = tuple(instruction.line for instruction in normalised)
        elif len(lines) != len(normalised):
            raise VerityRuntimeError(
                f"line table/instruction mismatch in {self.name!r}: "
                f"{len(lines)} line(s) for {len(normalised)} instruction(s)",
                phase="compile",
            )
        object.__setattr__(self, "linetable", lines)

        columns = tuple(self.columntable)
        if not columns:
            columns = tuple(instruction.column for instruction in normalised)
        elif len(columns) != len(normalised):
            raise VerityRuntimeError(
                f"column table/instruction mismatch in {self.name!r}: "
                f"{len(columns)} column(s) for {len(normalised)} instruction(s)",
                phase="compile",
            )
        object.__setattr__(self, "columntable", columns)

    # -------------------------------------------------------------- accessors

    def __len__(self) -> int:
        return len(self.instructions)

    def __iter__(self) -> Iterator[Instruction]:
        return iter(self.instructions)

    def __getitem__(self, offset: int) -> Instruction:
        return self.instructions[offset]

    @property
    def qualified_name(self) -> str:
        """Dotted name of this object."""
        return self.qualname or self.name

    def line_for(self, offset: int) -> int:
        """Source line of the instruction at ``offset`` (``0`` when unknown)."""
        if 0 <= offset < len(self.linetable):
            return self.linetable[offset]
        return 0

    def column_for(self, offset: int) -> int:
        """Source column of the instruction at ``offset`` (``0`` when unknown)."""
        if 0 <= offset < len(self.columntable):
            return self.columntable[offset]
        return 0

    def sourcemap(self) -> tuple[tuple[int, str, int], ...]:
        """Return ``(offset, opcode, line)`` for every instruction."""
        return tuple(
            (offset, instruction.op.value, self.line_for(offset))
            for offset, instruction in enumerate(self.instructions)
        )

    def const(self, index: int) -> Any:
        """Return ``consts[index]`` with a bytecode-level error message."""
        try:
            return self.consts[index]
        except (IndexError, TypeError) as exc:
            raise VerityRuntimeError(
                f"{self.name!r}: constant index {index!r} out of range "
                f"({len(self.consts)} constant(s))",
                phase="runtime",
            ) from exc

    def name_at(self, index: int) -> str:
        """Return ``names[index]`` with a bytecode-level error message."""
        try:
            return self.names[index]
        except (IndexError, TypeError) as exc:
            raise VerityRuntimeError(
                f"{self.name!r}: name index {index!r} out of range "
                f"({len(self.names)} name(s))",
                phase="runtime",
            ) from exc

    def varname_at(self, index: int) -> str:
        """Return ``varnames[index]`` with a bytecode-level error message."""
        try:
            return self.varnames[index]
        except (IndexError, TypeError) as exc:
            raise VerityRuntimeError(
                f"{self.name!r}: local index {index!r} out of range "
                f"({len(self.varnames)} local(s))",
                phase="runtime",
            ) from exc

    # ------------------------------------------------------------- fingerprint

    @property
    def digest(self) -> str:
        """Stable SHA-256 of the whole code object (filename included)."""
        encoded = json.dumps(
            self.to_dict(), sort_keys=True, separators=(",", ":"), default=repr
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @property
    def short_digest(self) -> str:
        """First twelve characters of :attr:`digest`."""
        return self.digest[:12]

    # ------------------------------------------------------------ disassembly

    def disassemble(self, *, show_consts: bool = True) -> str:
        """Render a CPython-style listing of every instruction."""
        header = (
            f"<{self.kind} {self.qualified_name} file={self.filename}, "
            f"{len(self)} instruction(s), consts={len(self.consts)}, "
            f"names={len(self.names)}, varnames={len(self.varnames)}>"
        )
        lines: list[str] = [header]
        for offset, instruction in enumerate(self.instructions):
            arg_text = self._format_arg(instruction)
            row = f"{offset:>4}  {instruction.op.value:<22}"
            if arg_text:
                row = f"{row}{arg_text}"
            lines.append(f"{row}  line {self.line_for(offset)}".rstrip())
        if show_consts and self.consts:
            lines.append("consts:")
            for index, value in enumerate(self.consts):
                lines.append(f"  {index}: {_render_arg(value)}")
        return "\n".join(lines)

    def _format_arg(self, instruction: Instruction) -> str:
        arg = instruction.arg
        if arg is None:
            return ""
        if instruction.op in CONST_OPS and isinstance(arg, int):
            try:
                value = self.consts[arg]
            except (IndexError, TypeError):
                return f"{arg} (?)"
            return f"{arg} ({_render_arg(value)})"
        if instruction.op in NAME_OPS and isinstance(arg, int):
            try:
                return f"{arg} ({self.names[arg]})"
            except (IndexError, TypeError):
                return f"{arg} (?)"
        if instruction.op in VARNAME_OPS and isinstance(arg, int):
            try:
                return f"{arg} ({self.varnames[arg]})"
            except (IndexError, TypeError):
                return f"{arg} (?)"
        if instruction.op in JUMP_OPS and isinstance(arg, int):
            return f"to {arg}"
        return _render_arg(arg)

    # ---------------------------------------------------------- serialisation

    def to_dict(self) -> dict:
        """Return a JSON-friendly representation of the whole tree."""
        return {
            "name": self.name,
            "kind": self.kind,
            "qualname": self.qualname,
            "filename": self.filename,
            "params": [param.as_dict() for param in self.params],
            "instructions": [item.as_dict() for item in self.instructions],
            "consts": [_encode_const(value) for value in self.consts],
            "names": list(self.names),
            "varnames": list(self.varnames),
            "linetable": list(self.linetable),
            "columntable": list(self.columntable),
        }

    #: Alias kept for symmetry with :class:`verity.errors.Diagnostic`.
    as_dict = to_dict

    @classmethod
    def from_dict(cls, payload: dict) -> CodeObject:
        """Rebuild a code object (including nested ones) from :meth:`to_dict`."""
        try:
            return cls(
                name=str(payload["name"]),
                kind=str(payload.get("kind", "module")),
                qualname=payload.get("qualname"),
                filename=str(payload.get("filename", "<string>")),
                params=tuple(
                    Param.from_dict(item) for item in payload.get("params", ())
                ),
                instructions=tuple(
                    Instruction.from_dict(item)
                    for item in payload.get("instructions", ())
                ),
                consts=tuple(_decode_const(item) for item in payload.get("consts", ())),
                names=tuple(payload.get("names", ())),
                varnames=tuple(payload.get("varnames", ())),
                linetable=tuple(payload.get("linetable", ())),
                columntable=tuple(payload.get("columntable", ())),
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise VerityRuntimeError(
                f"malformed code object in bytecode: {exc}", phase="compile"
            ) from exc

    def to_bytes(self) -> bytes:
        """Serialise this object into a ``.vbc`` payload."""
        return serialize(self)

    @classmethod
    def from_bytes(cls, data: bytes) -> CodeObject:
        """Parse a ``.vbc`` payload produced by :meth:`to_bytes`."""
        return deserialize(data)

    def __repr__(self) -> str:
        return (
            f"CodeObject({self.name!r}, kind={self.kind!r}, "
            f"instructions={len(self)}, consts={len(self.consts)}, "
            f"filename={self.filename!r})"
        )


# ---------------------------------------------------------------------------
# Constant encoding
# ---------------------------------------------------------------------------

_CONST_TAGS = ("__code__", "__tuple__", "__bytes__", "__complex__", "__ellipsis__")


def _encode_const(value: Any) -> Any:
    """Encode a constant so ``json.dumps`` round-trips it exactly."""
    if isinstance(value, CodeObject):
        return {"__code__": value.to_dict()}
    if isinstance(value, tuple):
        return {"__tuple__": [_encode_const(item) for item in value]}
    if isinstance(value, (bytes, bytearray)):
        return {"__bytes__": bytes(value).hex()}
    if isinstance(value, complex):
        return {"__complex__": [value.real, value.imag]}
    if value is Ellipsis:
        return {"__ellipsis__": True}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise VerityRuntimeError(
        f"cannot serialise constant of type {type(value).__name__!r}", phase="compile"
    )


def _decode_const(payload: Any) -> Any:
    """Inverse of :func:`_encode_const`."""
    if not isinstance(payload, dict):
        return payload
    tag = next((name for name in _CONST_TAGS if name in payload), None)
    if tag is None:
        return payload
    body = payload[tag]
    if tag == "__code__":
        return CodeObject.from_dict(body)
    if tag == "__tuple__":
        return tuple(_decode_const(item) for item in body)
    if tag == "__bytes__":
        try:
            return bytes.fromhex(body)
        except (TypeError, ValueError) as exc:
            raise VerityRuntimeError(
                f"malformed bytes constant in bytecode: {body!r}", phase="compile"
            ) from exc
    if tag == "__complex__":
        return complex(body[0], body[1])
    return Ellipsis


# ---------------------------------------------------------------------------
# ``.vbc`` envelope
# ---------------------------------------------------------------------------


def serialize(code: CodeObject) -> bytes:
    """Wrap ``code`` in the versioned ``.vbc`` envelope."""
    if not isinstance(code, CodeObject):
        raise VerityRuntimeError(
            f"serialize() expects a CodeObject, got {type(code).__name__!r}",
            phase="compile",
        )
    payload = {"magic": "verity", "version": FORMAT_VERSION, "code": code.to_dict()}
    body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return MAGIC + body


def deserialize(data: bytes) -> CodeObject:
    """Parse a ``.vbc`` payload back into a :class:`CodeObject`.

    Raises:
        VerityRuntimeError: If the payload is not Verity bytecode, uses another
            format version, or is truncated/corrupted.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise VerityRuntimeError(
            f"bytecode must be bytes, got {type(data).__name__!r}", phase="compile"
        )
    raw = bytes(data)
    if not raw.startswith(MAGIC):
        raise VerityRuntimeError(
            "not a Verity bytecode file (bad magic header)", phase="compile"
        )
    try:
        payload = json.loads(raw[len(MAGIC) :].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise VerityRuntimeError(
            f"corrupted Verity bytecode: {exc}", phase="compile"
        ) from exc
    if not isinstance(payload, dict) or "code" not in payload:
        raise VerityRuntimeError(
            "corrupted Verity bytecode: missing code object", phase="compile"
        )
    version = payload.get("version")
    if version != FORMAT_VERSION:
        raise VerityRuntimeError(
            f"unsupported bytecode version {version!r} "
            f"(this interpreter understands {FORMAT_VERSION})",
            phase="compile",
        )
    return CodeObject.from_dict(payload["code"])


def disassemble(code: CodeObject, *, show_consts: bool = True) -> str:
    """Module-level shortcut for :meth:`CodeObject.disassemble`."""
    return code.disassemble(show_consts=show_consts)


