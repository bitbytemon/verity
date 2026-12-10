"""Stack machine executing :mod:`verity.compiler` bytecode.

The VM is a direct-threaded interpreter over :class:`verity.opcodes.CodeObject`
trees.  Every opcode has a handler named ``_op_<OPCODE>``; the dispatch table
is validated at construction time, so a code object can never reach an
unimplemented instruction.

Design notes
------------
* Frames form a chain (``frame.enclosing``), which is all the closure support
  the Verity subset needs: ``LOAD_DEREF``/``STORE_DEREF`` walk the chain.
* ``STORE_NAME`` writes to the frame *namespace*: the module globals for module
  and function frames, the class body dictionary for class frames.
* Verification constructs are executed with the real
  :class:`verity.adt.VerificationScope` machinery, so bytecode and native Verity
  share one definition of "an invariant holds".
* Failures raised by user code keep their original type; the VM only appends a
  source note (``file:line: while executing OPCODE``) unless the fault is a
  bytecode-level problem, which surfaces as
  :class:`verity.errors.VerityRuntimeError` with ``phase="runtime"``.
"""

from __future__ import annotations

import builtins
import operator
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .adt import Err, Nothing, Ok, Option, Result, Some, VerificationScope
from .dag import State, TraceLog, TraceRecorder, tactic_name
from .errors import (
    VerityError,
    VerityRuntimeError,
    VerityTacticError,
    Violation,
)
from .opcodes import CodeObject, Opcode

__all__ = [
    "BoundMethod",
    "Frame",
    "Function",
    "InvariantCheck",
    "VerityClass",
    "VerityInstance",
    "VeritySuper",
    "VerityVM",
    "TacticCall",
    "execute_code",
    "run_code",
]

#: Sentinel distinguishing "attribute absent" from "attribute is ``None``".
_MISSING = object()

#: Maximum number of nested calls before the VM gives up.
DEFAULT_MAX_DEPTH = 200

_COMPARE_OPS: dict[str, Callable[[Any, Any], Any]] = {
    "==": operator.eq,
    "!=": operator.ne,
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "is": operator.is_,
    "is not": operator.is_not,
    "in": lambda value, container: value in container,
    "not in": lambda value, container: value not in container,
}

#: ``FORMAT_VALUE`` conversion codes (the ``ord`` of "s", "r" and "a").
_FORMAT_CONVERSIONS: dict[int, Callable[[Any], str]] = {
    115: str,
    114: repr,
    97: ascii,
}


def _adt_variant(value: Any) -> str:
    """Return the lower-case variant name of an ``Option`` or ``Result``."""
    if isinstance(value, Option):
        return "some" if value.present else "nothing"
    if isinstance(value, Result):
        return "ok" if value.ok else "err"
    return type(value).__name__.lower()



# ---------------------------------------------------------------------------
# Frames
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Frame:
    """One activation record of the stack machine.

    Attributes:
        code: Bytecode executed by this frame.
        globals: Module namespace shared by every frame of one run.
        locals: Fast locals (function parameters and ``STORE_FAST`` targets).
        namespace: Dictionary ``STORE_NAME`` writes to; defaults to ``globals``
            and is the class body dictionary for class frames.
        enclosing: Frame this one was created in (the closure chain).
        stack: Operand stack.
        offset: Index of the next instruction to execute.
        return_value: Value passed to ``RETURN_VALUE``.
        finished: ``True`` once the frame returned.
    """

    code: CodeObject
    globals: dict[str, Any]
    locals: dict[str, Any] = field(default_factory=dict)
    namespace: dict[str, Any] | None = None
    enclosing: Frame | None = None
    stack: list[Any] = field(default_factory=list)
    offset: int = 0
    return_value: Any = None
    finished: bool = False

    def __post_init__(self) -> None:
        if self.namespace is None:
            self.namespace = self.globals

    # -------------------------------------------------------------- location

    @property
    def index(self) -> int:
        """Index of the instruction currently (or last) executed."""
        total = len(self.code.instructions)
        if total == 0:
            return 0
        return min(max(self.offset - 1, 0), total - 1)

    @property
    def line(self) -> int:
        """Source line of the current instruction."""
        table = self.code.linetable
        return table[self.index] if table else 0

    @property
    def location(self) -> str:
        """``"file:line"`` prefix used in runtime diagnostics."""
        return f"{self.code.filename}:{self.line}"

    # ----------------------------------------------------------------- stack

    def push(self, value: Any) -> None:
        """Push ``value`` onto the operand stack."""
        self.stack.append(value)

    def pop(self) -> Any:
        """Pop the top of the operand stack.

        Raises:
            VerityRuntimeError: If the operand stack is empty.
        """
        if not self.stack:
            raise VerityRuntimeError(
                f"{self.location}: stack underflow", phase="runtime"
            )
        return self.stack.pop()

    def popn(self, count: int) -> list[Any]:
        """Pop ``count`` values and return them in push order."""
        if count < 0:
            raise VerityRuntimeError(
                f"{self.location}: negative pop count {count!r}", phase="runtime"
            )
        if len(self.stack) < count:
            raise VerityRuntimeError(
                f"{self.location}: stack underflow (need {count} value(s), "
                f"have {len(self.stack)})",
                phase="runtime",
            )
        if count == 0:
            return []
        values = self.stack[-count:]
        del self.stack[-count:]
        return values

    def require(self, count: int) -> None:
        """Raise unless at least ``count`` values are on the stack."""
        if len(self.stack) < count:
            raise VerityRuntimeError(
                f"{self.location}: stack underflow (need {count} value(s), "
                f"have {len(self.stack)})",
                phase="runtime",
            )

    def peek(self, depth: int = 0) -> Any:
        """Return the value ``depth`` slots below the top of the stack."""
        if depth < 0 or depth >= len(self.stack):
            raise VerityRuntimeError(
                f"{self.location}: stack underflow while peeking depth {depth}",
                phase="runtime",
            )
        return self.stack[-1 - depth]


    def __repr__(self) -> str:
        name = self.code.qualname or self.code.name
        return f"Frame({name!r}, offset={self.offset}, depth={len(self.stack)})"


# ---------------------------------------------------------------------------
# Runtime objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _BindPlan:
    """Signature facts used to bind call arguments, computed once per code.

    Attributes:
        positional: Parameters that take a positional argument, in order.
        names: Names of ``positional``, in the same order.
        positional_only: Names that cannot be passed by keyword.
        keyword_only: Keyword-only parameters.
        keyword_names: Names of ``keyword_only``.
        var_positional: The ``*rest`` parameter, if any.
        var_keyword: The ``**rest`` parameter, if any.
    """

    positional: tuple[Any, ...]
    names: tuple[str, ...]
    positional_only: frozenset[str]
    keyword_only: tuple[Any, ...]
    keyword_names: frozenset[str]
    var_positional: Any = None
    var_keyword: Any = None


#: Argument-binding plans keyed by ``id(code)``; the entry pins ``code`` so the
#: id cannot be recycled while the entry is alive.
_BIND_PLANS: dict[int, tuple[CodeObject, _BindPlan]] = {}


def _bind_plan(code: CodeObject) -> _BindPlan:
    """Return the cached argument-binding plan for ``code``."""
    cached = _BIND_PLANS.get(id(code))
    if cached is not None:
        return cached[1]
    params = tuple(code.params)
    positional = tuple(
        p for p in params if p.kind in ("positional_only", "positional")
    )
    plan = _BindPlan(
        positional=positional,
        names=tuple(p.name for p in positional),
        positional_only=frozenset(
            p.name for p in positional if p.kind == "positional_only"
        ),
        keyword_only=tuple(p for p in params if p.kind == "keyword_only"),
        keyword_names=frozenset(
            p.name for p in params if p.kind == "keyword_only"
        ),
        var_positional=next(
            (p for p in params if p.kind == "var_positional"), None
        ),
        var_keyword=next((p for p in params if p.kind == "var_keyword"), None),
    )
    _BIND_PLANS[id(code)] = (code, plan)
    return plan


@dataclass(eq=False)
class Function:
    """A user-defined function produced by ``MAKE_FUNCTION``.

    Attributes:
        code: Bytecode of the function body.
        globals: Module namespace the function resolves free names against.
        defaults: Positional defaults, in parameter order.
        kw_defaults: Keyword-only defaults keyed by parameter name.
        closure: Frame the function literal was evaluated in.
        vm: The machine that created the function; used by :meth:`__call__`.
    """

    code: CodeObject
    globals: dict[str, Any]
    defaults: tuple[Any, ...] = ()
    kw_defaults: dict[str, Any] = field(default_factory=dict)
    closure: Frame | None = None
    vm: VerityVM | None = None

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Call the function through the machine that created it.

        This makes VM functions usable from host Python, which is what the
        ``@tactic``/``@invariant`` decorators and :func:`functools.wraps` need.
        """
        if self.vm is None:
            raise VerityRuntimeError(
                f"function {self.qualname!r} is not bound to a virtual machine",
                phase="runtime",
            )
        return self.vm.call(self, tuple(args), dict(kwargs))

    def __getattr__(self, name: str) -> Any:
        """Expose ``__name__``/``__qualname__`` to the decorator protocol."""
        if name == "__qualname__":
            return self.qualname
        if name == "__name__":
            return self.name
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )

    @property
    def name(self) -> str:
        """Bare function name."""
        return self.code.name

    @property
    def qualname(self) -> str:
        """Dotted name of the function."""
        return self.code.qualname or self.code.name

    @property
    def params(self) -> tuple[Any, ...]:
        """Formal parameters of the function."""
        return self.code.params

    def signature(self) -> str:
        """Render the parameter list, e.g. ``"(a, b=..., *rest)"``."""
        params = list(self.code.params)
        positional = [
            p for p in params if p.kind in ("positional_only", "positional")
        ]
        first_default = max(0, len(positional) - len(self.defaults))
        only_count = sum(1 for p in positional if p.kind == "positional_only")
        parts: list[str] = []
        for index, parameter in enumerate(positional):
            if index >= first_default:
                parts.append(f"{parameter.name}=...")
            else:
                parts.append(parameter.name)
            if only_count and index == only_count - 1:
                parts.append("/")
        var_positional = [p for p in params if p.kind == "var_positional"]
        for parameter in var_positional:
            parts.append(f"*{parameter.name}")
        keyword_only = [p for p in params if p.kind == "keyword_only"]
        if keyword_only and not var_positional:
            parts.append("*")
        for parameter in keyword_only:
            suffix = "=..." if parameter.has_default else ""
            parts.append(f"{parameter.name}{suffix}")
        for parameter in params:
            if parameter.kind == "var_keyword":
                parts.append(f"**{parameter.name}")
        return f"({', '.join(parts)})"

    def bind(
        self, args: Sequence[Any], kwargs: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Map call arguments onto parameter names.

        Args:
            args: Positional arguments of the call.
            kwargs: Keyword arguments of the call.

        Returns:
            The local namespace of a fresh frame.

        Raises:
            TypeError: If the arguments do not fit the signature.
        """
        plan = _bind_plan(self.code)
        positional = plan.positional
        var_positional = plan.var_positional
        var_keyword = plan.var_keyword
        if (
            not kwargs
            and var_positional is None
            and var_keyword is None
            and not plan.keyword_only
            and len(args) == len(positional)
        ):
            # Exact arity, no keywords, no defaults to fill in and no rest
            # parameters: the call cannot fail, so skip all validation.
            return dict(zip(plan.names, args))

        if len(args) > len(positional) and var_positional is None:
            raise TypeError(
                f"{self.qualname}{self.signature()} takes {len(positional)} "
                f"positional argument(s) but {len(args)} were given"
            )

        bound: dict[str, Any] = {}
        for index, parameter in enumerate(positional):
            if index < len(args):
                bound[parameter.name] = args[index]
        if var_positional is not None:
            bound[var_positional.name] = tuple(args[len(positional) :])

        extras: dict[str, Any] = {}
        for key, value in kwargs.items():
            if key in plan.positional_only:
                raise TypeError(
                    f"{self.qualname}() got a positional-only argument passed "
                    f"as keyword: {key!r}"
                )
            if key in plan.names or key in plan.keyword_names:
                if key in bound:
                    raise TypeError(
                        f"{self.qualname}() got multiple values for "
                        f"argument {key!r}"
                    )
                bound[key] = value
            elif var_keyword is not None:
                extras[key] = value
            else:
                raise TypeError(
                    f"{self.qualname}() got an unexpected keyword "
                    f"argument {key!r}"
                )
        for parameter in plan.keyword_only:
            if parameter.name not in bound and parameter.name in self.kw_defaults:
                bound[parameter.name] = self.kw_defaults[parameter.name]
        if self.defaults:
            trailing = positional[len(positional) - len(self.defaults) :]
            for parameter, value in zip(trailing, self.defaults):
                if parameter.name not in bound:
                    bound[parameter.name] = value
        if var_keyword is not None:
            bound[var_keyword.name] = extras

        for parameter in positional:
            if parameter.name not in bound and not parameter.has_default:
                raise TypeError(
                    f"{self.qualname}() missing required positional "
                    f"argument: {parameter.name!r}"
                )
        for parameter in plan.keyword_only:
            if parameter.name not in bound and not parameter.has_default:
                raise TypeError(
                    f"{self.qualname}() missing required keyword-only "
                    f"argument: {parameter.name!r}"
                )
        return bound


    def __repr__(self) -> str:
        return f"<function {self.qualname}{self.signature()}>"


@dataclass(eq=False)
class VerityClass:
    """A class created by ``BUILD_CLASS``.

    Attributes:
        name: Bare class name.
        qualname: Dotted class name.
        namespace: Class body dictionary (the class attributes).
        bases: Base classes, in declaration order.
    """

    name: str
    qualname: str = ""
    namespace: dict[str, Any] = field(default_factory=dict)
    bases: tuple[Any, ...] = ()

    @property
    def mro(self) -> tuple[VerityClass, ...]:
        """This class followed by the bases it inherits from."""
        order: list[VerityClass] = [self]
        for base in self.bases:
            candidates = base.mro if isinstance(base, VerityClass) else ()
            for candidate in candidates:
                if candidate not in order:
                    order.append(candidate)
        return tuple(order)

    def lookup(self, name: str) -> Any:
        """Return the attribute ``name`` from the MRO, or ``_MISSING``."""
        for klass in self.mro:
            if name in klass.namespace:
                return klass.namespace[name]
        return _MISSING

    def __repr__(self) -> str:
        return f"<class {self.qualname or self.name}>"


@dataclass(eq=False)
class VerityInstance:
    """An instance of a :class:`VerityClass`.

    Attributes:
        cls: The class this object was instantiated from.
        attrs: Per-instance attribute dictionary.
    """

    cls: VerityClass
    attrs: dict[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"<{self.cls.qualname or self.cls.name} object>"


@dataclass(frozen=True)
class VeritySuper:
    """The view of ``instance`` produced by ``super()`` inside a method.

    Attribute lookup starts *after* ``owner`` in the MRO of ``instance``, which
    is exactly the ``super()`` semantics of the language.

    Attributes:
        owner: The class whose method called ``super()``.
        instance: The receiver the resulting attributes are bound to.
    """

    owner: VerityClass
    instance: Any

    def lookup(self, name: str) -> Any:
        """Return ``name`` from the MRO after :attr:`owner`, or ``_MISSING``."""
        mro = self.owner.mro
        for klass in mro[1:]:
            if name in klass.namespace:
                return klass.namespace[name]
        return _MISSING

    def __repr__(self) -> str:
        owner = self.owner.qualname or self.owner.name
        return f"<super: {owner}, {self.instance!r}>"


@dataclass(frozen=True)
class BoundMethod:
    """A method looked up on an instance, carrying its receiver."""

    function: Any
    instance: Any

    @property
    def name(self) -> str:
        """Name of the underlying function."""
        return getattr(self.function, "name", type(self.function).__name__)

    def __repr__(self) -> str:
        return f"<bound method {self.name} of {self.instance!r}>"


def _is_instance(value: Any, expected: Any) -> bool:
    """``isinstance`` for the values a Verity module can hold.

    The host ``isinstance`` only accepts a host type as its second argument, so
    ``isinstance(point, Point)`` would raise ``TypeError`` for every class the
    VM builds.  A Verity class is a :class:`VerityClass`: an instance belongs to it
    when the class appears in the MRO of the instance's class.
    """
    if isinstance(expected, VerityClass):
        cls = value.cls if isinstance(value, VerityInstance) else None
        return cls is not None and expected in cls.mro
    if isinstance(expected, tuple):
        return any(_is_instance(value, item) for item in expected)
    return builtins.isinstance(value, expected)


#: Names the VM answers itself, before the host builtins get a say.
_VM_NAMES: dict[str, Any] = {"isinstance": _is_instance}


@dataclass(frozen=True)
class InvariantCheck:
    """One ``scope.check``/``scope.require`` call performed by the VM.

    Attributes:
        scope: Label of the verification scope that performed the check.
        required: ``True`` for ``require`` (which raises on violation).
        violations: Violations produced by this call alone.
    """

    scope: str
    required: bool = False
    violations: tuple[Violation, ...] = ()

    @property
    def ok(self) -> bool:
        """``True`` when the checked state satisfied the scope."""
        return not self.violations

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this check."""
        return {
            "scope": self.scope,
            "required": self.required,
            "ok": self.ok,
            "violations": [violation.as_dict() for violation in self.violations],
        }


@dataclass(frozen=True)
class TacticCall:
    """A ``@tactic`` function invoked through ``EMIT_TACTIC``.

    Attributes:
        label: Tactic label recorded by the compiler.
        args: Positional arguments of the call.
        kwargs: Keyword arguments of the call.
        result: Value the tactic returned.
    """

    label: str
    args: tuple[Any, ...] = ()
    kwargs: tuple[tuple[str, Any], ...] = ()
    result: Any = None

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this call."""
        return {
            "label": self.label,
            "args": list(self.args),
            "kwargs": {key: value for key, value in self.kwargs},
        }

    def __repr__(self) -> str:
        return f"TacticCall({self.label!r}, {len(self.args)} argument(s))"


# ---------------------------------------------------------------------------
# The virtual machine
# ---------------------------------------------------------------------------


class VerityVM:
    """Execute :class:`~verity.opcodes.CodeObject` trees.

    Args:
        namespace: Initial module namespace; a fresh dictionary is used when
            omitted.
        path: Source path reported in diagnostics and trace logs.
        trace: Attach a :class:`~verity.dag.TraceRecorder` for the whole run.
        max_depth: Maximum number of nested calls before ``RecursionError``.

    Attributes:
        globals: The module namespace executed code reads and writes.
        frames: Active call stack, innermost frame last.
        scopes: Active verification scopes, innermost last.
        checks: Every invariant check performed, in execution order.
        tactics: Every tactic invocation, in execution order.
        instructions_run: Number of instructions retired so far.
    """

    def __init__(
        self,
        *,
        namespace: dict[str, Any] | None = None,
        path: str | None = None,
        trace: bool = False,
        max_depth: int = DEFAULT_MAX_DEPTH,
    ) -> None:
        self.globals: dict[str, Any] = dict(namespace) if namespace else {}
        self.globals.setdefault("__builtins__", builtins)
        self.path = str(path) if path else "<bytecode>"
        self.max_depth = max(1, int(max_depth))
        self.frames: list[Frame] = []
        self.scopes: list[VerificationScope] = []
        self.checks: list[InvariantCheck] = []
        self.tactics: list[TacticCall] = []
        self.instructions_run = 0
        self.recorder: TraceRecorder | None = (
            TraceRecorder(path=self.path) if trace else None
        )
        self._handlers: dict[Opcode, Callable[[Frame, Any], None]] = (
            self._build_handlers()
        )
        #: Per-code-object ``(code, instructions, handler table)`` triples.
        self._programs: dict[int, tuple[CodeObject, tuple[Instruction, ...], list[Any]]] = {}

    # ------------------------------------------------------------------ setup

    def _build_handlers(self) -> dict[Opcode, Callable[[Frame, Any], None]]:
        """Collect ``_op_*`` methods and verify every opcode is implemented."""
        handlers: dict[Opcode, Callable[[Frame, Any], None]] = {}
        for opcode in Opcode:
            handler = getattr(self, f"_op_{opcode.value}", None)
            if handler is not None:
                handlers[opcode] = handler
        missing = [opcode.value for opcode in Opcode if opcode not in handlers]
        if missing:
            raise VerityRuntimeError(
                "the VM has no handler for: " + ", ".join(sorted(missing)),
                phase="compile",
            )
        return handlers

    # ------------------------------------------------------------------- entry

    def run(self, code: CodeObject) -> dict[str, Any]:
        """Execute a module-level ``code`` object.

        Args:
            code: Bytecode whose kind is ``"module"``.

        Returns:
            The module namespace after execution.

        Raises:
            VerityRuntimeError: If ``code`` is not a module code object.
        """
        if not isinstance(code, CodeObject):
            raise VerityRuntimeError(
                f"expected a CodeObject, got {type(code).__name__!r}",
                phase="runtime",
            )
        if code.kind != "module":
            raise VerityRuntimeError(
                f"cannot run a {code.kind!r} code object; compile a module "
                "instead",
                phase="runtime",
            )
        frame = Frame(
            code=code,
            globals=self.globals,
            locals=self.globals,
            namespace=self.globals,
        )
        self._execute_frame(frame)
        return self.globals

    def trace_log(
        self, goal: Any = None, *, path: str | None = None
    ) -> TraceLog:
        """Return the trace captured by this VM.

        Raises:
            VerityRuntimeError: If the VM was created with ``trace=False``.
        """
        if self.recorder is None:
            raise VerityRuntimeError(
                "tracing is disabled for this VM; pass trace=True",
                phase="runtime",
            )
        return self.recorder.log(goal, path=path or self.path)

    # -------------------------------------------------------------- execution

    def _execute_frame(self, frame: Frame) -> Any:
        """Run ``frame`` until it returns and hand back its return value."""
        if len(self.frames) > self.max_depth:
            raise RecursionError(
                f"maximum VM call depth ({self.max_depth}) exceeded in "
                f"{frame.code.qualname or frame.code.name}()"
            )
        self.frames.append(frame)
        recorder = self.recorder
        entered = False
        if recorder is not None and not recorder.active:
            recorder.__enter__()
            entered = True
        try:
            return self._run(frame)
        finally:
            self.frames.pop()
            if entered:
                recorder.stop()

    def _run(self, frame: Frame) -> Any:
        """Interpret ``frame`` until it returns or runs out of instructions.

        The loop is the hot path of the whole toolchain, so it carries four
        deliberate micro-optimisations that do not change the semantics: the
        per-code-object handler table is cached (:meth:`_program`), the
        instruction count is accumulated in a local and flushed once per frame,
        the instruction pointer lives in a local instead of on the frame, and
        ``RETURN_VALUE`` moves the pointer past the end of the code object, so
        the end-of-code test needs no separate ``finished`` flag.
        """
        instructions, table = self._program(frame.code)
        total = len(instructions)
        offset = frame.offset
        retired = 0
        try:
            while offset < total:
                instruction = instructions[offset]
                frame.offset = offset + 1
                retired += 1
                try:
                    table[offset](frame, instruction.arg)
                except (VerityError, SystemExit, KeyboardInterrupt):
                    raise
                except BaseException as exc:
                    self._annotate(exc, frame, instruction)
                    raise
                offset = frame.offset
            if offset > total:
                raise VerityRuntimeError(
                    f"{frame.location}: instruction pointer {offset} is "
                    "outside the code object",
                    phase="runtime",
                )
            frame.finished = True
        finally:
            self.instructions_run += retired
        return frame.return_value

    def _program(self, code: CodeObject) -> tuple[tuple[Instruction, ...], list[Any]]:
        """Return ``code``'s instructions and one handler per instruction.

        The table is built once per code object and kept on the machine, so a
        function called a million times resolves its handlers once.  The entry
        holds ``code`` itself, which pins the object for the lifetime of the
        cache: an ``id`` can therefore never be recycled underneath an entry.
        """
        cached = self._programs.get(id(code))
        if cached is not None:
            return cached[1], cached[2]
        instructions = code.instructions
        handlers = self._handlers
        table: list[Any] = []
        for instruction in instructions:
            handler = handlers.get(instruction.op)
            if handler is None:
                raise VerityRuntimeError(
                    f"{code.filename}:{instruction.line}: unsupported opcode "
                    f"{instruction.name}",
                    phase="runtime",
                )
            table.append(handler)
        self._programs[id(code)] = (code, instructions, table)
        return instructions, table

    @staticmethod
    def _annotate(exc: BaseException, frame: Frame, instruction: Any) -> None:
        """Append a ``file:line`` note to a user-level exception."""
        add_note = getattr(exc, "add_note", None)
        if not callable(add_note):
            return
        name = frame.code.qualname or frame.code.name
        note = (
            f"{frame.code.filename}:{getattr(instruction, 'line', 0)}: while "
            f"executing {getattr(instruction, 'name', '?')} in {name}"
        )
        try:
            add_note(note)
        except Exception:  # pragma: no cover - notes are cosmetic
            pass

    # ---------------------------------------------------------------- helpers

    @classmethod
    def _indexed(
        cls, frame: Frame, pool: Sequence[Any], index: Any, kind: str
    ) -> Any:
        """Return ``pool[index]``, validating ``index`` first."""
        if isinstance(index, bool) or not isinstance(index, int):
            raise VerityRuntimeError(
                f"{frame.location}: {kind} index must be an integer, got "
                f"{type(index).__name__!r}",
                phase="runtime",
            )
        if not 0 <= index < len(pool):
            raise VerityRuntimeError(
                f"{frame.location}: {kind} index {index} is out of range "
                f"(0..{len(pool) - 1})",
                phase="runtime",
            )
        return pool[index]

    @classmethod
    def _resolve(
        cls, frame: Frame, pool: Sequence[Any], index: Any, kind: str
    ) -> Any:
        """Return ``pool[index]``: direct read, validated error path.

        The handlers call this for every constant, name and fast local they
        touch, so the common case is a single subscript and the validation in
        :meth:`_indexed` only runs when the read itself fails.
        """
        try:
            return pool[index]
        except (IndexError, TypeError):
            return cls._indexed(frame, pool, index, kind)

    def _const(self, frame: Frame, arg: Any) -> Any:
        """Resolve a constant-pool reference."""
        return self._resolve(frame, frame.code.consts, arg, "constant")

    def _name(self, frame: Frame, arg: Any) -> str:
        """Resolve a name-pool reference."""
        return str(self._resolve(frame, frame.code.names, arg, "name"))

    def _varname(self, frame: Frame, arg: Any) -> str:
        """Resolve a local-variable-pool reference."""
        return str(self._resolve(frame, frame.code.varnames, arg, "variable"))

    def _payload(self, frame: Frame, arg: Any, kind: str) -> dict[str, Any]:
        """Validate and return a compound instruction payload."""
        if not isinstance(arg, dict):
            raise VerityRuntimeError(
                f"{frame.location}: {kind} expects a dict argument, got "
                f"{type(arg).__name__!r}",
                phase="runtime",
            )
        return arg

    def _count(self, frame: Frame, arg: Any, kind: str) -> int:
        """Validate a non-negative integer argument."""
        if isinstance(arg, bool) or not isinstance(arg, int) or arg < 0:
            raise VerityRuntimeError(
                f"{frame.location}: {kind} expects a non-negative integer, "
                f"got {arg!r}",
                phase="runtime",
            )
        return arg

    def _take(self, frame: Frame, count: Any, kind: str) -> list[Any]:
        """Pop ``count`` values from ``frame``, validating only on failure."""
        stack = frame.stack
        if type(count) is int and 0 <= count <= len(stack):
            if count == 0:
                return []
            items = stack[-count:]
            del stack[-count:]
            return items
        return frame.popn(self._count(frame, count, kind))

    def _jump(self, frame: Frame, target: Any) -> None:
        """Move the instruction pointer, validating the target first."""
        if isinstance(target, bool) or not isinstance(target, int):
            raise VerityRuntimeError(
                f"{frame.location}: jump target must be an integer, got "
                f"{type(target).__name__!r}",
                phase="runtime",
            )
        total = len(frame.code.instructions)
        if not 0 <= target <= total:
            raise VerityRuntimeError(
                f"{frame.location}: jump target {target} is outside the code "
                f"object (0..{total})",
                phase="runtime",
            )
        frame.offset = target

    @staticmethod
    def _lookup_name(frame: Frame, name: str) -> Any:
        """Resolve ``name`` like ``LOAD_NAME``: locals, namespace, globals."""
        local_map = frame.locals
        namespace = frame.namespace
        if local_map is not None:
            try:
                return local_map[name]
            except KeyError:
                if namespace is local_map:
                    namespace = None
        if namespace is not None:
            try:
                return namespace[name]
            except KeyError:
                pass
        global_map = frame.globals
        if global_map is not namespace and global_map is not local_map:
            try:
                return global_map[name]
            except KeyError:
                pass
        if name in _VM_NAMES:
            return _VM_NAMES[name]
        if hasattr(builtins, name):
            return getattr(builtins, name)
        raise NameError(f"name {name!r} is not defined")

    def _load_deref(self, frame: Frame, name: str) -> Any:
        """Resolve a cell variable through the closure chain."""
        owner = self._find_closure_frame(frame, name)
        if owner is not None:
            return owner.locals[name]
        if name in self.globals:
            return self.globals[name]
        if name in _VM_NAMES:
            return _VM_NAMES[name]
        if hasattr(builtins, name):
            return getattr(builtins, name)
        raise NameError(f"free variable {name!r} is not defined")

    @staticmethod
    def _find_closure_frame(frame: Frame, name: str) -> Frame | None:
        """Return the frame owning the cell variable ``name``, if any."""
        current = frame.enclosing
        while current is not None:
            if name in current.locals:
                return current
            current = current.enclosing
        return None

    # ----------------------------------------------------------- object model

    @staticmethod
    def _bind(value: Any, instance: Any) -> Any:
        """Bind ``value`` to ``instance`` when it is a plain function."""
        if isinstance(value, Function):
            return BoundMethod(value, instance)
        if isinstance(value, staticmethod):
            return value.__func__
        if isinstance(value, classmethod):
            owner = instance.cls if isinstance(instance, VerityInstance) else instance
            return BoundMethod(value.__func__, owner)
        return value

    def _getattr(self, obj: Any, name: str) -> Any:
        """Read ``obj.name`` with Verity class semantics."""
        if isinstance(obj, VerityInstance):
            attrs = obj.attrs
            try:
                return attrs[name]
            except KeyError:
                value = obj.cls.lookup(name)
                if value is _MISSING:
                    raise AttributeError(
                        f"{type(obj).__name__!r} object has no attribute {name!r}"
                    ) from None
                return self._bind(value, obj)
        if isinstance(obj, VerityClass):
            value = obj.lookup(name)
            if value is not _MISSING:
                return value
            raise AttributeError(
                f"class {obj.qualname or obj.name!r} has no attribute {name!r}"
            )
        if isinstance(obj, VeritySuper):
            value = obj.lookup(name)
            if value is _MISSING:
                owner = obj.owner.qualname or obj.owner.name
                raise AttributeError(
                    f"'super' object of {owner!r} has no attribute {name!r}"
                )
            return self._bind(value, obj.instance)
        return getattr(obj, name)

    @staticmethod
    def _setattr(obj: Any, name: str, value: Any) -> None:
        """Write ``obj.name`` with Verity class semantics."""
        if isinstance(obj, VerityInstance):
            obj.attrs[name] = value
            return
        if isinstance(obj, VerityClass):
            obj.namespace[name] = value
            return
        setattr(obj, name, value)

    @staticmethod
    def _delattr(obj: Any, name: str) -> None:
        """Delete ``obj.name`` with Verity class semantics."""
        if isinstance(obj, VerityInstance) and name in obj.attrs:
            del obj.attrs[name]
            return
        if isinstance(obj, VerityClass) and name in obj.namespace:
            del obj.namespace[name]
            return
        delattr(obj, name)

    @staticmethod
    def _to_state(value: Any, frame: Frame) -> State:
        """Wrap a verified value in a :class:`~verity.dag.State`."""
        if isinstance(value, State):
            return value
        return State(value, op=frame.code.qualname or frame.code.name)

    def _find_scope(self, label: str, frame: Frame) -> VerificationScope:
        """Return the innermost active scope named ``label``.

        Raises:
            VerityTacticError: If no scope with that label is active.
        """
        for scope in reversed(self.scopes):
            if scope.name == label:
                return scope
        raise VerityTacticError(
            f"{frame.location}: verification scope {label!r} is not active"
        )

    # ------------------------------------------------------------------ calls

    def _make_super(self, frame: Frame, args: tuple[Any, ...]) -> VeritySuper:
        """Build the object ``super()`` yields inside ``frame``."""
        if len(args) == 2:
            owner, instance = args
            if isinstance(owner, VerityInstance):
                owner = owner.cls
            if not isinstance(owner, VerityClass):
                raise TypeError(
                    "super() expects a class as its first argument, got "
                    f"{type(args[0]).__name__!r}"
                )
            if not isinstance(instance, VerityInstance):
                raise TypeError(
                    "super() expects an instance as its second argument, got "
                    f"{type(args[1]).__name__!r}"
                )
            return VeritySuper(owner=owner, instance=instance)
        if args:
            raise TypeError(
                f"super() takes 0 or 2 arguments but {len(args)} were given"
            )
        params = frame.code.params
        if not params:
            raise TypeError("super() with no arguments used outside a method")
        receiver = frame.locals.get(params[0].name, _MISSING)
        if not isinstance(receiver, VerityInstance):
            raise TypeError(
                f"super(): the first argument {params[0].name!r} of "
                f"{frame.code.name!r} is not an instance"
            )
        return VeritySuper(owner=self._owner_class(receiver, frame.code), instance=receiver)

    @staticmethod
    def _owner_class(instance: VerityInstance, code: CodeObject) -> VerityClass:
        """Find the class in ``instance``'s MRO that defined ``code``."""
        for klass in instance.cls.mro:
            for value in klass.namespace.values():
                if isinstance(value, Function) and value.code is code:
                    return klass
        return instance.cls

    def call(
        self,
        func: Any,
        args: Sequence[Any] = (),
        kwargs: Mapping[str, Any] | None = None,
    ) -> Any:
        """Call ``func`` with positional ``args`` and keyword ``kwargs``."""
        return self._dispatch(func, tuple(args), dict(kwargs or {}))

    def _dispatch(
        self, func: Any, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        """Call ``func``; ``args`` and ``kwargs`` are already normalised.

        This is the shared call path of the interpreter, so it takes the
        conversions :meth:`call` performs as a precondition instead of
        repeating them for every call.
        """
        if isinstance(func, Function):
            return self._call_function(func, args, kwargs)
        if isinstance(func, BoundMethod):
            return self._dispatch(
                func.function, (func.instance, *args), kwargs
            )
        if isinstance(func, VerityClass):
            return self._instantiate(func, args, kwargs)
        if isinstance(func, VerityInstance):
            method = func.cls.lookup("__call__")
            if method is _MISSING:
                raise TypeError(f"{type(func).__name__!r} object is not callable")
            return self._dispatch(self._bind(method, func), args, kwargs)
        if isinstance(func, VeritySuper):
            raise TypeError("'super' object is not callable")
        if callable(func):
            return func(*args, **kwargs)
        raise TypeError(f"{type(func).__name__!r} object is not callable")

    def _call_function(
        self, func: Function, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> Any:
        """Execute a user-defined function in a fresh frame."""
        code = func.code
        frame = Frame(
            code=code,
            globals=func.globals,
            locals=func.bind(args, kwargs),
            enclosing=func.closure,
        )
        if self.recorder is not None:
            return self._execute_frame(frame)
        # Untraced runs are the hot path: inline what :meth:`_execute_frame`
        # does so a call costs one interpreter frame instead of two.
        frames = self.frames
        if len(frames) > self.max_depth:
            raise RecursionError(
                f"maximum VM call depth ({self.max_depth}) exceeded in "
                f"{code.qualname or code.name}()"
            )
        frames.append(frame)
        try:
            return self._run(frame)
        finally:
            frames.pop()

    def _instantiate(
        self, cls: VerityClass, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> VerityInstance:
        """Instantiate ``cls``, running ``__init__`` when it exists."""
        instance = VerityInstance(cls=cls)
        initialiser = cls.lookup("__init__")
        if initialiser is _MISSING:
            if args or kwargs:
                raise TypeError(
                    f"{cls.qualname or cls.name}() takes no arguments"
                )
            return instance
        self._dispatch(self._bind(initialiser, instance), args, kwargs)
        return instance

    def _build_class(
        self,
        frame: Frame,
        code: Any,
        payload: dict[str, Any],
        bases: Sequence[Any],
    ) -> VerityClass:
        """Run a class body and assemble the resulting class."""
        if not isinstance(code, CodeObject):
            raise VerityRuntimeError(
                f"{frame.location}: BUILD_CLASS expects a code object, got "
                f"{type(code).__name__!r}",
                phase="runtime",
            )
        name = str(payload.get("name") or code.name)
        qualname = str(payload.get("qualname") or name)
        namespace: dict[str, Any] = {}
        body = Frame(
            code=code,
            globals=frame.globals,
            locals=namespace,
            namespace=namespace,
            enclosing=frame,
        )
        self._execute_frame(body)
        return VerityClass(
            name=name,
            qualname=qualname,
            namespace=dict(namespace),
            bases=tuple(bases),
        )

    # ------------------------------------------------------- loads and stores

    def _op_NOP(self, frame: Frame, arg: Any) -> None:
        """No operation."""

    def _op_LOAD_CONST(self, frame: Frame, arg: Any) -> None:
        """Push a constant from the pool."""
        try:
            value = frame.code.consts[arg]
        except (IndexError, TypeError):
            value = self._const(frame, arg)
        frame.stack.append(value)

    def _op_LOAD_NAME(self, frame: Frame, arg: Any) -> None:
        """Push the value of a name."""
        try:
            name = frame.code.names[arg]
        except (IndexError, TypeError):
            name = self._name(frame, arg)
        frame.stack.append(self._lookup_name(frame, name))

    def _op_STORE_NAME(self, frame: Frame, arg: Any) -> None:
        """Pop a value and bind it in the frame namespace."""
        try:
            name = frame.code.names[arg]
        except (IndexError, TypeError):
            name = self._name(frame, arg)
        frame.namespace[name] = frame.pop()

    def _op_DELETE_NAME(self, frame: Frame, arg: Any) -> None:
        """Remove a name from the frame namespace."""
        name = self._name(frame, arg)
        if name not in frame.namespace:
            raise NameError(f"name {name!r} is not defined")
        del frame.namespace[name]

    def _op_LOAD_FAST(self, frame: Frame, arg: Any) -> None:
        """Push a fast local."""
        try:
            name = frame.code.varnames[arg]
        except (IndexError, TypeError):
            name = self._varname(frame, arg)
        try:
            value = frame.locals[name]
        except KeyError:
            raise UnboundLocalError(
                f"{frame.location}: local variable {name!r} is not bound"
            ) from None
        frame.stack.append(value)

    def _op_STORE_FAST(self, frame: Frame, arg: Any) -> None:
        """Pop a value into a fast local."""
        try:
            name = frame.code.varnames[arg]
        except (IndexError, TypeError):
            name = self._varname(frame, arg)
        try:
            value = frame.stack.pop()
        except IndexError:
            frame.pop()  # raises the canonical stack-underflow error
        frame.locals[name] = value

    def _op_DELETE_FAST(self, frame: Frame, arg: Any) -> None:
        """Remove a fast local."""
        name = self._varname(frame, arg)
        if name not in frame.locals:
            raise UnboundLocalError(
                f"{frame.location}: local variable {name!r} is not bound"
            )
        del frame.locals[name]

    def _op_LOAD_DEREF(self, frame: Frame, arg: Any) -> None:
        """Push a cell variable from an enclosing frame."""
        frame.push(self._load_deref(frame, self._name(frame, arg)))

    def _op_STORE_DEREF(self, frame: Frame, arg: Any) -> None:
        """Pop a value into the enclosing frame that owns the cell."""
        name = self._name(frame, arg)
        value = frame.pop()
        owner = self._find_closure_frame(frame, name)
        if owner is None:
            if name not in self.globals and not hasattr(builtins, name):
                raise NameError(f"free variable {name!r} is not defined")
            self.globals[name] = value
            return
        owner.locals[name] = value

    def _op_POP_TOP(self, frame: Frame, arg: Any) -> None:
        """Discard the top of the stack."""
        try:
            frame.stack.pop()
        except IndexError:
            frame.pop()  # raises the canonical stack-underflow error

    def _op_DUP_TOP(self, frame: Frame, arg: Any) -> None:
        """Duplicate the top of the stack."""
        frame.push(frame.peek())

    def _op_DUP_TOP_TWO(self, frame: Frame, arg: Any) -> None:
        """Duplicate the top two stack values."""
        frame.require(2)
        frame.push(frame.peek(1))
        frame.push(frame.peek(1))

    def _op_ROT_TWO(self, frame: Frame, arg: Any) -> None:
        """Swap the top two stack values."""
        frame.require(2)
        frame.stack[-2], frame.stack[-1] = frame.stack[-1], frame.stack[-2]

    def _op_ROT_THREE(self, frame: Frame, arg: Any) -> None:
        """Roll the top three stack values one slot upwards."""
        frame.require(3)
        first, second, third = frame.stack[-3:]
        frame.stack[-3:] = [third, first, second]

    # ------------------------------------------------- attributes and indices

    def _op_LOAD_ATTR(self, frame: Frame, arg: Any) -> None:
        """Replace the top of the stack with one of its attributes."""
        try:
            name = frame.code.names[arg]
        except (IndexError, TypeError):
            name = self._name(frame, arg)
        obj = frame.pop()
        stack = frame.stack
        if isinstance(obj, VerityInstance):
            # Instance attributes are the overwhelmingly common case, so read
            # the instance dictionary before paying for a method call.
            try:
                stack.append(obj.attrs[name])
                return
            except KeyError:
                pass
        stack.append(self._getattr(obj, name))

    def _op_STORE_ATTR(self, frame: Frame, arg: Any) -> None:
        """Store a value into an attribute of an object below it."""
        obj = frame.pop()
        value = frame.pop()
        self._setattr(obj, self._name(frame, arg), value)

    def _op_DELETE_ATTR(self, frame: Frame, arg: Any) -> None:
        """Delete an attribute of the object on top of the stack."""
        self._delattr(frame.pop(), self._name(frame, arg))

    def _op_LOAD_SUBSCR(self, frame: Frame, arg: Any) -> None:
        """Replace ``obj, key`` with ``obj[key]``."""
        key = frame.pop()
        obj = frame.pop()
        frame.push(obj[key])

    def _op_STORE_SUBSCR(self, frame: Frame, arg: Any) -> None:
        """Store ``value`` at ``obj[key]``."""
        key = frame.pop()
        obj = frame.pop()
        value = frame.pop()
        obj[key] = value

    def _op_DELETE_SUBSCR(self, frame: Frame, arg: Any) -> None:
        """Delete ``obj[key]``."""
        key = frame.pop()
        obj = frame.pop()
        del obj[key]

    # ------------------------------------------------------------- arithmetic

    @staticmethod
    def _binary(
        frame: Frame, operation: Callable[[Any, Any], Any]
    ) -> None:
        """Apply ``operation`` to the top two stack values."""
        stack = frame.stack
        try:
            right = stack.pop()
            left = stack.pop()
        except IndexError:
            frame.pop()  # raises the canonical underflow error
            raise
        stack.append(operation(left, right))

    @staticmethod
    def _unary(frame: Frame, operation: Callable[[Any], Any]) -> None:
        """Apply ``operation`` to the top of the stack."""
        frame.stack.append(operation(frame.pop()))

    def _op_BINARY_ADD(self, frame: Frame, arg: Any) -> None:
        """``left + right``."""
        self._binary(frame, operator.add)

    def _op_BINARY_SUBTRACT(self, frame: Frame, arg: Any) -> None:
        """``left - right``."""
        self._binary(frame, operator.sub)

    def _op_BINARY_MULTIPLY(self, frame: Frame, arg: Any) -> None:
        """``left * right``."""
        self._binary(frame, operator.mul)

    def _op_BINARY_TRUE_DIVIDE(self, frame: Frame, arg: Any) -> None:
        """``left / right``."""
        self._binary(frame, operator.truediv)

    def _op_BINARY_FLOOR_DIVIDE(self, frame: Frame, arg: Any) -> None:
        """``left // right``."""
        self._binary(frame, operator.floordiv)

    def _op_BINARY_MODULO(self, frame: Frame, arg: Any) -> None:
        """``left % right``."""
        self._binary(frame, operator.mod)

    def _op_BINARY_POWER(self, frame: Frame, arg: Any) -> None:
        """``left ** right``."""
        self._binary(frame, operator.pow)

    def _op_BINARY_MATRIX_MULTIPLY(self, frame: Frame, arg: Any) -> None:
        """``left @ right``."""
        self._binary(frame, operator.matmul)

    def _op_BINARY_LSHIFT(self, frame: Frame, arg: Any) -> None:
        """``left << right``."""
        self._binary(frame, operator.lshift)

    def _op_BINARY_RSHIFT(self, frame: Frame, arg: Any) -> None:
        """``left >> right``."""
        self._binary(frame, operator.rshift)

    def _op_BINARY_AND(self, frame: Frame, arg: Any) -> None:
        """``left & right``."""
        self._binary(frame, operator.and_)

    def _op_BINARY_OR(self, frame: Frame, arg: Any) -> None:
        """``left | right``."""
        self._binary(frame, operator.or_)

    def _op_BINARY_XOR(self, frame: Frame, arg: Any) -> None:
        """``left ^ right``."""
        self._binary(frame, operator.xor)

    def _op_UNARY_NEGATIVE(self, frame: Frame, arg: Any) -> None:
        """``-value``."""
        self._unary(frame, operator.neg)

    def _op_UNARY_POSITIVE(self, frame: Frame, arg: Any) -> None:
        """``+value``."""
        self._unary(frame, operator.pos)

    def _op_UNARY_INVERT(self, frame: Frame, arg: Any) -> None:
        """``~value``."""
        self._unary(frame, operator.invert)

    def _op_UNARY_NOT(self, frame: Frame, arg: Any) -> None:
        """``not value``."""
        self._unary(frame, operator.not_)

    # --------------------------------------------------------------- control

    def _op_COMPARE_OP(self, frame: Frame, arg: Any) -> None:
        """Compare the top two stack values."""
        try:
            compare = _COMPARE_OPS[arg]
        except (KeyError, TypeError):
            name = arg if isinstance(arg, str) else str(arg)
            compare = _COMPARE_OPS.get(name)
            if compare is None:
                raise VerityRuntimeError(
                    f"{frame.location}: unknown comparison {name!r}",
                    phase="runtime",
                ) from None
        stack = frame.stack
        try:
            right = stack.pop()
            left = stack.pop()
        except IndexError:
            frame.pop()
            raise
        stack.append(compare(left, right))

    def _op_JUMP(self, frame: Frame, arg: Any) -> None:
        """Jump to an absolute instruction offset."""
        self._jump(frame, arg)

    def _op_JUMP_IF_FALSE(self, frame: Frame, arg: Any) -> None:
        """Pop a value and jump when it is falsy."""
        try:
            value = frame.stack.pop()
        except IndexError:
            frame.pop()  # raises the canonical stack-underflow error
        if not value:
            self._jump(frame, arg)

    def _op_JUMP_IF_TRUE(self, frame: Frame, arg: Any) -> None:
        """Pop a value and jump when it is truthy."""
        try:
            value = frame.stack.pop()
        except IndexError:
            frame.pop()  # raises the canonical stack-underflow error
        if value:
            self._jump(frame, arg)

    def _op_JUMP_IF_FALSE_OR_POP(self, frame: Frame, arg: Any) -> None:
        """Jump on falsiness, keeping the value; otherwise discard it."""
        if not frame.peek():
            self._jump(frame, arg)
        else:
            frame.pop()

    def _op_JUMP_IF_TRUE_OR_POP(self, frame: Frame, arg: Any) -> None:
        """Jump on truthiness, keeping the value; otherwise discard it."""
        if frame.peek():
            self._jump(frame, arg)
        else:
            frame.pop()

    def _op_GET_ITER(self, frame: Frame, arg: Any) -> None:
        """Replace the top of the stack with an iterator over it."""
        frame.push(iter(frame.pop()))

    def _op_FOR_ITER(self, frame: Frame, arg: Any) -> None:
        """Advance the iterator on top of the stack, or jump when exhausted."""
        iterator = frame.peek()
        try:
            value = next(iterator)
        except StopIteration:
            frame.pop()
            self._jump(frame, arg)
            return
        frame.push(value)

    def _op_UNPACK_SEQUENCE(self, frame: Frame, arg: Any) -> None:
        """Unpack the top of the stack into ``arg`` values."""
        count = self._count(frame, arg, "UNPACK_SEQUENCE")
        values = self._sequence(frame, frame.pop())
        if len(values) != count:
            raise ValueError(
                f"not enough values to unpack (expected {count}, "
                f"got {len(values)})"
                if len(values) < count
                else f"too many values to unpack (expected {count})"
            )
        for value in reversed(values):
            frame.push(value)

    def _op_UNPACK_EX(self, frame: Frame, arg: Any) -> None:
        """Unpack with a starred element bound to the middle of the sequence."""
        payload = self._payload(frame, arg, "UNPACK_EX")
        before = self._count(frame, payload.get("before", 0), "UNPACK_EX")
        after = self._count(frame, payload.get("after", 0), "UNPACK_EX")
        values = self._sequence(frame, frame.pop())
        if len(values) < before + after:
            raise ValueError(
                f"not enough values to unpack (expected at least "
                f"{before + after}, got {len(values)})"
            )
        head = values[:before]
        tail = values[len(values) - after :] if after else []
        middle = values[before : len(values) - after] if after else values[before:]
        for value in reversed([*head, middle, *tail]):
            frame.push(value)

    def _sequence(self, frame: Frame, value: Any) -> list[Any]:
        """Materialise an unpackable value as a list."""
        try:
            return list(value)
        except TypeError as exc:
            raise TypeError(
                f"{frame.location}: cannot unpack {type(value).__name__!r} "
                "object"
            ) from exc

    def _op_RETURN_VALUE(self, frame: Frame, arg: Any) -> None:
        """Return the top of the stack from the current frame."""
        try:
            frame.return_value = frame.stack.pop()
        except IndexError:
            frame.pop()  # raises the canonical stack-underflow error
        frame.finished = True
        # Park the instruction pointer past the end of the code object so the
        # interpreter loop stops without testing a separate flag.
        frame.offset = len(frame.code.instructions)

    # -------------------------------------------------------------- literals

    def _build(self, frame: Frame, arg: Any, kind: str, factory: Any) -> Any:
        """Pop ``arg`` values and build a ``factory`` container from them."""
        return factory(self._take(frame, arg, kind))

    def _op_BUILD_LIST(self, frame: Frame, arg: Any) -> None:
        """Build a list from the top of the stack."""
        frame.stack.append(self._take(frame, arg, "BUILD_LIST"))

    def _op_BUILD_TUPLE(self, frame: Frame, arg: Any) -> None:
        """Build a tuple from the top of the stack."""
        frame.stack.append(tuple(self._take(frame, arg, "BUILD_TUPLE")))

    def _op_BUILD_SET(self, frame: Frame, arg: Any) -> None:
        """Build a set from the top of the stack."""
        frame.stack.append(set(self._take(frame, arg, "BUILD_SET")))

    def _op_BUILD_MAP(self, frame: Frame, arg: Any) -> None:
        """Build a dict from ``key, value`` pairs on the stack."""
        count = self._count(frame, arg, "BUILD_MAP")
        items = frame.popn(count * 2)
        frame.push(dict(zip(items[0::2], items[1::2])))

    def _op_BUILD_SLICE(self, frame: Frame, arg: Any) -> None:
        """Build a slice from two or three stack values."""
        count = self._count(frame, arg, "BUILD_SLICE")
        if count == 2:
            start, stop = frame.popn(2)
            frame.push(slice(start, stop))
            return
        if count == 3:
            start, stop, step = frame.popn(3)
            frame.push(slice(start, stop, step))
            return
        raise VerityRuntimeError(
            f"{frame.location}: BUILD_SLICE expects 2 or 3 values, got {count}",
            phase="runtime",
        )

    def _op_BUILD_STRING(self, frame: Frame, arg: Any) -> None:
        """Concatenate ``arg`` strings from the stack."""
        count = self._count(frame, arg, "BUILD_STRING")
        frame.push("".join(frame.popn(count)))

    def _op_LIST_APPEND(self, frame: Frame, arg: Any) -> None:
        """Append a value to the list below it on the stack."""
        value = frame.pop()
        frame.peek().append(value)

    def _op_SET_ADD(self, frame: Frame, arg: Any) -> None:
        """Add a value to the set below it on the stack."""
        value = frame.pop()
        frame.peek().add(value)

    def _op_MAP_SET(self, frame: Frame, arg: Any) -> None:
        """Insert ``key: value`` into the dict below it on the stack."""
        value = frame.pop()
        key = frame.pop()
        frame.peek()[key] = value

    def _op_MAP_UPDATE(self, frame: Frame, arg: Any) -> None:
        """Merge the mapping on top of the stack into the one below it."""
        value = frame.pop()
        frame.peek().update(value)

    def _op_TUPLE_APPEND(self, frame: Frame, arg: Any) -> None:
        """Return a new tuple with a value appended."""
        value = frame.pop()
        frame.push((*frame.pop(), value))

    def _op_FORMAT_VALUE(self, frame: Frame, arg: Any) -> None:
        """Convert and format the top of the stack."""
        payload = self._payload(frame, arg, "FORMAT_VALUE")
        conversion = payload.get("conversion", -1)
        spec = frame.pop() if payload.get("format_spec") else ""
        value = frame.pop()
        converter = _FORMAT_CONVERSIONS.get(conversion, lambda item: item)
        frame.push(format(converter(value), spec))

    # ---------------------------------------------- calls, functions, classes

    def _op_MAKE_FUNCTION(self, frame: Frame, arg: Any) -> None:
        """Pop a code object plus its defaults and push a function."""
        payload = self._payload(frame, arg, "MAKE_FUNCTION")
        defaults_count = self._count(
            frame, payload.get("defaults", 0), "MAKE_FUNCTION"
        )
        kw_count = self._count(
            frame, payload.get("kw_defaults", 0), "MAKE_FUNCTION"
        )
        code = frame.pop()
        if not isinstance(code, CodeObject):
            raise VerityRuntimeError(
                f"{frame.location}: MAKE_FUNCTION expects a code object, got "
                f"{type(code).__name__!r}",
                phase="runtime",
            )
        keyword_values = tuple(frame.popn(kw_count))
        keyword_names = [
            parameter.name
            for parameter in code.params
            if parameter.kind == "keyword_only" and parameter.has_default
        ]
        kw_defaults = dict(zip(keyword_names, keyword_values))
        defaults = tuple(frame.popn(defaults_count))
        frame.push(
            Function(
                code=code,
                globals=frame.globals,
                defaults=defaults,
                kw_defaults=kw_defaults,
                closure=frame,
                vm=self,
            )
        )

    def _op_CALL_FUNCTION(self, frame: Frame, arg: Any) -> None:
        """Call a function with positional and keyword arguments."""
        if isinstance(arg, dict):
            positional_count = arg.get("pos", 0)
            if type(positional_count) is not int or positional_count < 0:
                positional_count = self._count(
                    frame, positional_count, "CALL_FUNCTION"
                )
            keyword_count = arg.get("kw", 0)
            if type(keyword_count) is not int or keyword_count < 0:
                keyword_count = self._count(frame, keyword_count, "CALL_FUNCTION")
        elif type(arg) is int and arg >= 0:
            positional_count = arg
            keyword_count = 0
        else:
            positional_count = self._count(frame, arg, "CALL_FUNCTION")
            keyword_count = 0
        if keyword_count:
            frame.require(positional_count + 2 * keyword_count + 1)
            pairs = frame.popn(2 * keyword_count)
            kwargs = dict(zip(pairs[0::2], pairs[1::2]))
        else:
            kwargs = {}
        stack = frame.stack
        needed = positional_count + 1
        if len(stack) < needed:
            frame.require(needed)  # raises the canonical underflow error
        if positional_count == 0:
            args: tuple[Any, ...] = ()
        elif positional_count == 1:
            args = (stack.pop(),)
        else:
            args = tuple(stack[-positional_count:])
            del stack[-positional_count:]
        func = stack.pop()
        if func is super:
            frame.push(self._make_super(frame, args))
            return
        frame.push(self._dispatch(func, args, kwargs))

    def _op_CALL_FUNCTION_EX(self, frame: Frame, arg: Any) -> None:
        """Call a function with an argument tuple and optional keyword dict."""
        payload = self._payload(frame, arg, "CALL_FUNCTION_EX")
        kwargs: dict[str, Any] = {}
        if payload.get("kw"):
            value = frame.pop()
            if not isinstance(value, dict):
                raise TypeError("argument after ** must be a mapping")
            kwargs = dict(value)
        args = frame.pop()
        func = frame.pop()
        if args is None:
            args = ()
        if func is super:
            frame.push(self._make_super(frame, tuple(args)))
            return
        frame.push(self.call(func, tuple(args), kwargs))

    def _op_BUILD_CLASS(self, frame: Frame, arg: Any) -> None:
        """Create a class from a body code object and its bases."""
        payload = self._payload(frame, arg, "BUILD_CLASS")
        count = self._count(frame, payload.get("bases", 0), "BUILD_CLASS")
        code = frame.pop()
        bases = tuple(frame.popn(count))
        frame.push(self._build_class(frame, code, payload, bases))

    # ------------------------------------------------ containers built in place

    def _op_LIST_EXTEND(self, frame: Frame, arg: Any) -> None:
        """Extend the list below it on the stack."""
        values = frame.pop()
        frame.peek().extend(values)

    def _op_SET_UPDATE(self, frame: Frame, arg: Any) -> None:
        """Update the set below it on the stack."""
        values = frame.pop()
        frame.peek().update(values)

    def _op_TUPLE_EXTEND(self, frame: Frame, arg: Any) -> None:
        """Return a new tuple with the values of an iterable appended."""
        values = frame.pop()
        frame.push((*frame.pop(), *values))

    # -------------------------------------------------- options and results

    def _op_MAKE_OPTION(self, frame: Frame, arg: Any) -> None:
        """Wrap the top of the stack in :class:`~verity.adt.Option`."""
        present = arg if isinstance(arg, bool) else bool(
            self._payload(frame, arg, "MAKE_OPTION").get("some", True)
        )
        frame.push(Some(frame.pop()) if present else Nothing)

    def _op_MAKE_RESULT(self, frame: Frame, arg: Any) -> None:
        """Wrap the top of the stack in :class:`~verity.adt.Result`."""
        if isinstance(arg, bool):
            ok = arg
        else:
            ok = bool(self._payload(frame, arg, "MAKE_RESULT").get("ok", True))
        value = frame.pop()
        frame.push(Ok(value) if ok else Err(value))

    def _op_ADT_TEST(self, frame: Frame, arg: Any) -> None:
        """Push whether the top of the stack belongs to a named variant."""
        payload = self._payload(frame, arg, "ADT_TEST")
        variant = payload.get("variant") or payload.get("name") or ""
        value = frame.pop()
        frame.push(_adt_variant(value) == str(variant).lower())

    def _op_ADT_UNWRAP(self, frame: Frame, arg: Any) -> None:
        """Replace the top of the stack with the payload of a variant."""
        payload = self._payload(frame, arg, "ADT_UNWRAP")
        field = payload.get("field", "value")
        value = frame.pop()
        if isinstance(value, Option):
            frame.push(value.unwrap())
            return
        if isinstance(value, Result):
            frame.push(value.value if value.ok else value.error)
            return
        try:
            frame.push(getattr(value, str(field)))
        except AttributeError as exc:
            raise VerityRuntimeError(
                f"{frame.location}: {type(value).__name__!r} has no payload "
                f"{field!r}",
                phase="runtime",
            ) from exc

    # ------------------------------------------------ verification constructs

    def _op_ENTER_SCOPE(self, frame: Frame, arg: Any) -> None:
        """Open a ``verification_scope`` block and push the scope object."""
        payload = self._payload(frame, arg, "ENTER_SCOPE")
        invariants: Any = frame.pop() if payload.get("invariants") else ()
        scope = VerificationScope(
            invariants,
            strict=payload.get("strict"),
            name=payload.get("name") or "scope",
        )
        scope.__enter__()
        self.scopes.append(scope)
        frame.push(scope)

    def _op_EXIT_SCOPE(self, frame: Frame, arg: Any) -> None:
        """Close the innermost verification scope called ``label``."""
        label = (
            arg
            if isinstance(arg, str)
            else str(self._payload(frame, arg, "EXIT_SCOPE").get("name", "scope"))
        )
        for index in range(len(self.scopes) - 1, -1, -1):
            if self.scopes[index].name == label:
                scope = self.scopes.pop(index)
                break
        else:
            raise VerityTacticError(
                f"{frame.location}: verification scope {label!r} is not active"
            )
        scope.__exit__(None, None, None)

    def _op_CHECK_INVARIANT(self, frame: Frame, arg: Any) -> None:
        """Check the value on top of the stack against a verification scope."""
        payload = self._payload(frame, arg, "CHECK_INVARIANT")
        label = str(payload.get("name") or "scope")
        required = bool(payload.get("raise"))
        description = payload.get("invariant")
        scope = self._find_scope(label, frame)
        state = self._to_state(frame.pop(), frame)
        if isinstance(description, str):
            state = State(state.data, prev=(state,), op=description)
        before = len(scope.violations)
        if required:
            scope.require(state)
        else:
            scope.check(state)
        self.checks.append(
            InvariantCheck(
                scope=label,
                required=required,
                violations=tuple(scope.violations[before:]),
            )
        )
        frame.push(state)

    def _op_EMIT_TACTIC(self, frame: Frame, arg: Any) -> None:
        """Call a ``@tactic`` function and record the invocation."""
        payload = self._payload(frame, arg, "EMIT_TACTIC")
        if payload.get("ex"):
            keywords: dict[str, Any] = {}
            if payload.get("kw"):
                value = frame.pop()
                keywords = dict(value) if isinstance(value, dict) else {}
            positional = frame.pop()
            arguments: tuple[Any, ...] = tuple(positional or ())
        else:
            count = self._count(frame, payload.get("pos", 0), "EMIT_TACTIC")
            keywords_count = self._count(frame, payload.get("kw", 0), "EMIT_TACTIC")
            pairs = frame.popn(2 * keywords_count)
            keywords = dict(zip(pairs[0::2], pairs[1::2]))
            arguments = tuple(frame.popn(count))
        func = frame.pop()
        label = (
            payload.get("tactic")
            or tactic_name(func)
            or getattr(func, "__name__", "tactic")
        )
        result = self.call(func, arguments, keywords)
        self.tactics.append(
            TacticCall(
                label=str(label),
                args=arguments,
                kwargs=tuple(keywords.items()),
                result=result,
            )
        )
        frame.push(result)

    # ---------------------------------------------- assertions and exceptions

    def _op_ASSERT(self, frame: Frame, arg: Any) -> None:
        """Raise ``AssertionError`` when the condition is falsy."""
        payload = self._payload(frame, arg, "ASSERT")
        message = frame.pop() if payload.get("message") else None
        condition = frame.pop()
        if not condition:
            if message is None:
                raise AssertionError
            raise AssertionError(message)

    def _op_RAISE(self, frame: Frame, arg: Any) -> None:
        """Raise the exception on top of the stack."""
        payload = self._payload(frame, arg, "RAISE")
        cause = frame.pop() if payload.get("cause") else None
        if not payload.get("exc"):
            raise VerityRuntimeError(
                f"{frame.location}: no active exception to re-raise",
                phase="runtime",
            )
        exception = frame.pop()
        if isinstance(exception, type) and issubclass(exception, BaseException):
            exception = exception()
        if not isinstance(exception, BaseException):
            raise TypeError(
                "exceptions must derive from BaseException, got "
                f"{type(exception).__name__!r}"
            )
        if payload.get("cause"):
            exception.__cause__ = cause
            exception.__suppress_context__ = True
        raise exception

    # ---------------------------------------------------------------- imports

    def _op_IMPORT_NAME(self, frame: Frame, arg: Any) -> None:
        """Import a module and push it."""
        payload = self._payload(frame, arg, "IMPORT_NAME")
        module = __import__(
            str(payload.get("name") or ""),
            globals=frame.globals,
            locals=frame.namespace,
            fromlist=list(payload.get("fromlist") or []),
            level=int(payload.get("level") or 0),
        )
        frame.push(module)

    def _op_IMPORT_FROM(self, frame: Frame, arg: Any) -> None:
        """Push an attribute of the module on top of the stack."""
        name = self._name(frame, arg)
        module = frame.peek()
        try:
            frame.push(getattr(module, name))
        except AttributeError as exc:
            owner = getattr(module, "__name__", module)
            raise ImportError(
                f"cannot import name {name!r} from {owner!r}"
            ) from exc

    def _op_IMPORT_STAR(self, frame: Frame, arg: Any) -> None:
        """Bind every public name of the module on top of the stack."""
        module = frame.pop()
        exported = getattr(module, "__all__", None)
        names = list(exported) if exported is not None else dir(module)
        for name in names:
            if exported is None and name.startswith("_"):
                continue
            frame.namespace[name] = getattr(module, name)


# ---------------------------------------------------------------------------
# Convenience entry points
# ---------------------------------------------------------------------------


def execute_code(
    code: CodeObject,
    *,
    namespace: dict[str, Any] | None = None,
    path: str | None = None,
    trace: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> dict[str, Any]:
    """Execute a module ``code`` object and return the resulting namespace.

    Args:
        code: Bytecode produced by :func:`verity.compiler.compile_module`.
        namespace: Initial module namespace (``__name__``, ambient helpers...).
        path: Source path used in diagnostics and trace logs.
        trace: Capture every state produced by tactics in a trace log.
        max_depth: Maximum number of nested calls.

    Returns:
        The module namespace after execution, including every name the module
        bound.
    """
    return run_code(
        code,
        namespace=namespace,
        path=path,
        trace=trace,
        max_depth=max_depth,
    ).globals


def run_code(
    code: CodeObject,
    *,
    namespace: dict[str, Any] | None = None,
    path: str | None = None,
    trace: bool = False,
    max_depth: int = DEFAULT_MAX_DEPTH,
) -> VerityVM:
    """Execute ``code`` and return the :class:`VerityVM` that ran it.

    Unlike :func:`execute_code` this keeps the machine around, so callers can
    inspect :attr:`VerityVM.checks`, :attr:`VerityVM.tactics`,
    :attr:`VerityVM.instructions_run` and :meth:`VerityVM.trace_log`.
    """
    vm = VerityVM(
        namespace=namespace,
        path=path,
        trace=trace,
        max_depth=max_depth,
    )
    vm.run(code)
    return vm


















