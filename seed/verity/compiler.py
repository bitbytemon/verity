"""Bytecode compiler for the Verity subset.

The compiler walks a :class:`verity.ast.VerityModule` (or a plain :class:`ast.Module`)
and produces a single :class:`verity.opcodes.CodeObject` tree, which the stack VM
in :mod:`verity.vm` executes.

Design notes
------------
* Jump arguments are *absolute* instruction offsets, so a code object can be
  serialised and reloaded without relocation.
* Nested code objects (functions, classes, comprehensions) live in ``consts``
  and are pushed with ``LOAD_CONST`` + ``MAKE_FUNCTION``.
* Verification constructs are lowered to dedicated opcodes:
  ``verification_scope`` -> ``ENTER_SCOPE``/``EXIT_SCOPE``,
  ``scope.check()`` -> ``CHECK_INVARIANT``, ``@tactic`` definitions and their
  calls -> ``EMIT_TACTIC``.
* The compiler is deliberately strict: anything outside the Verity surface raises
  :class:`verity.errors.VerityRuntimeError` with ``phase="compile"``.
"""

from __future__ import annotations

import ast as py_ast
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ast import VerityModule
from .errors import VerityRuntimeError, VerityTypeError
from .opcodes import (
    BYTECODE_SUFFIX,
    CodeObject,
    Instruction,
    Opcode,
    Param,
    deserialize,
    serialize,
)

__all__ = [
    "Compiler",
    "bytecode_path",
    "compile_file",
    "compile_module",
    "compile_result",
    "compile_source",
    "dump_code",
    "load_code",
    "parse_code",
    "save_code",
]


# ---------------------------------------------------------------------------
# Operator tables
# ---------------------------------------------------------------------------

_BINARY_OPS: dict[type, Opcode] = {
    py_ast.Add: Opcode.BINARY_ADD,
    py_ast.Sub: Opcode.BINARY_SUBTRACT,
    py_ast.Mult: Opcode.BINARY_MULTIPLY,
    py_ast.Div: Opcode.BINARY_TRUE_DIVIDE,
    py_ast.FloorDiv: Opcode.BINARY_FLOOR_DIVIDE,
    py_ast.Mod: Opcode.BINARY_MODULO,
    py_ast.Pow: Opcode.BINARY_POWER,
    py_ast.MatMult: Opcode.BINARY_MATRIX_MULTIPLY,
    py_ast.LShift: Opcode.BINARY_LSHIFT,
    py_ast.RShift: Opcode.BINARY_RSHIFT,
    py_ast.BitAnd: Opcode.BINARY_AND,
    py_ast.BitOr: Opcode.BINARY_OR,
    py_ast.BitXor: Opcode.BINARY_XOR,
}

_UNARY_OPS: dict[type, Opcode] = {
    py_ast.USub: Opcode.UNARY_NEGATIVE,
    py_ast.UAdd: Opcode.UNARY_POSITIVE,
    py_ast.Invert: Opcode.UNARY_INVERT,
    py_ast.Not: Opcode.UNARY_NOT,
}

_COMPARE_OPS: dict[type, str] = {
    py_ast.Eq: "==",
    py_ast.NotEq: "!=",
    py_ast.Lt: "<",
    py_ast.LtE: "<=",
    py_ast.Gt: ">",
    py_ast.GtE: ">=",
    py_ast.Is: "is",
    py_ast.IsNot: "is not",
    py_ast.In: "in",
    py_ast.NotIn: "not in",
}

_OPERATOR_NAMES: dict[type, str] = {
    py_ast.Add: "+",
    py_ast.Sub: "-",
    py_ast.Mult: "*",
    py_ast.Div: "/",
    py_ast.FloorDiv: "//",
    py_ast.Mod: "%",
    py_ast.Pow: "**",
    py_ast.MatMult: "@",
    py_ast.LShift: "<<",
    py_ast.RShift: ">>",
    py_ast.BitAnd: "&",
    py_ast.BitOr: "|",
    py_ast.BitXor: "^",
}

#: ``Some(...)`` is the present variant of ``Option``.
_OPTION_CTORS: dict[str, bool] = {"Some": True, "Nothing": False}
#: ``Ok(...)``/``Err(...)`` are the two variants of ``Result``.
_RESULT_CTORS: dict[str, bool] = {"Ok": True, "Err": False}
#: ``scope.check(...)`` warns, ``scope.require(...)`` errors.
_SCOPE_METHODS: dict[str, bool] = {"check": False, "require": True}
#: Names that create a verification scope (aliases in ``verity.adt``/``verity.dag``).
_SCOPE_BUILDERS = frozenset({"verification_scope", "VerificationScope"})
#: Decorator names marking a function as a tactic.
_TACTIC_DECORATORS = frozenset({"tactic"})
#: Attribute names of builders reachable through a module (``dag.tactic``).
_BUILDER_ATTRS = frozenset(
    set(_SCOPE_BUILDERS) | set(_TACTIC_DECORATORS) | {"scope", "verification"}
)


# ---------------------------------------------------------------------------
# Compile-time bookkeeping
# ---------------------------------------------------------------------------


@dataclass
class _Loop:
    """Loop bookkeeping used to patch ``break``/``continue`` jumps."""

    continue_target: int
    break_jumps: list[int] = field(default_factory=list)


@dataclass
class _Scope:
    """Mutable state while compiling one code object."""

    kind: str
    name: str
    qualname: str
    params: list[Param] = field(default_factory=list)
    locals: set[str] = field(default_factory=set)
    globals_declared: set[str] = field(default_factory=set)
    nonlocals_declared: set[str] = field(default_factory=set)
    instructions: list[Instruction] = field(default_factory=list)
    consts: list[Any] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    varnames: list[str] = field(default_factory=list)
    loops: list[_Loop] = field(default_factory=list)
    #: ``with``-bound name -> active verification scope label.
    scope_vars: dict[str, str] = field(default_factory=dict)

    def add_const(self, value: Any) -> int:
        """Intern ``value`` into the constant pool, returning its index."""
        for index, existing in enumerate(self.consts):
            if type(existing) is type(value) and existing == value:
                return index
        self.consts.append(value)
        return len(self.consts) - 1

    def add_name(self, name: str) -> int:
        """Intern ``name`` into the global/builtin name pool."""
        if name in self.names:
            return self.names.index(name)
        self.names.append(name)
        return len(self.names) - 1

    def add_varname(self, name: str) -> int:
        """Intern ``name`` into the fast-local name pool."""
        if name in self.varnames:
            return self.varnames.index(name)
        self.varnames.append(name)
        return len(self.varnames) - 1


# ---------------------------------------------------------------------------
# Compiler
# ---------------------------------------------------------------------------


class Compiler:
    """Lower Verity modules to :class:`~verity.opcodes.CodeObject` trees."""

    def __init__(self, *, path: str = "<string>") -> None:
        self._path = str(path)
        self._scopes: list[_Scope] = []
        self._line = 0
        self._tactics: dict[str, str] = {}
        self._used = False

    # ------------------------------------------------------------- plumbing

    @property
    def path(self) -> str:
        """Source path used for messages and ``CodeObject.filename``."""
        return self._path

    @property
    def _scope(self) -> _Scope:
        if not self._scopes:
            raise VerityRuntimeError("compiler has no active scope", phase="compile")
        return self._scopes[-1]

    def _push_scope(
        self,
        kind: str,
        name: str,
        qualname: str,
        *,
        params: Sequence[Param] | None = None,
        locals_: Iterable[str] | None = None,
        globals_: Iterable[str] | None = None,
        nonlocals: Iterable[str] | None = None,
    ) -> _Scope:
        scope = _Scope(
            kind=kind,
            name=name,
            qualname=qualname,
            params=list(params or ()),
            locals=set(locals_ or ()),
            globals_declared=set(globals_ or ()),
            nonlocals_declared=set(nonlocals or ()),
        )
        self._scopes.append(scope)
        return scope

    def _pop_scope(self) -> _Scope:
        return self._scopes.pop()

    @property
    def _here(self) -> int:
        """Offset of the next instruction to be emitted."""
        return len(self._scope.instructions)

    def _emit(self, op: Opcode, arg: Any = None, node: Any = None) -> int:
        """Append an instruction and return its offset."""
        line = self._line
        column = 0
        if node is not None:
            lineno = getattr(node, "lineno", None)
            if isinstance(lineno, int) and lineno > 0:
                line = lineno
                self._line = lineno
            offset = getattr(node, "col_offset", None)
            if isinstance(offset, int) and offset >= 0:
                column = offset + 1
        scope = self._scope
        scope.instructions.append(
            Instruction(op=Opcode(op), arg=arg, line=line, column=column)
        )
        return len(scope.instructions) - 1

    def _patch(self, index: int, target: int) -> None:
        """Point the jump at ``index`` to absolute offset ``target``."""
        scope = self._scope
        instruction = scope.instructions[index]
        scope.instructions[index] = Instruction(
            op=instruction.op,
            arg=target,
            line=instruction.line,
            column=instruction.column,
        )

    def _const(self, value: Any) -> int:
        return self._scope.add_const(value)

    def _name(self, name: str) -> int:
        return self._scope.add_name(name)

    def _varname(self, name: str) -> int:
        return self._scope.add_varname(name)

    def _make_code(self, scope: _Scope) -> CodeObject:
        """Freeze ``scope`` into an immutable code object."""
        return CodeObject(
            name=scope.name,
            kind=scope.kind,
            qualname=scope.qualname,
            filename=self._path,
            params=tuple(scope.params),
            instructions=tuple(scope.instructions),
            consts=tuple(scope.consts),
            names=tuple(scope.names),
            varnames=tuple(scope.varnames),
            linetable=tuple(item.line for item in scope.instructions),
            columntable=tuple(item.column for item in scope.instructions),
        )

    def _unsupported(self, node: Any, detail: str | None = None) -> VerityRuntimeError:
        """Build a friendly "not supported" compile error for ``node``."""
        label = detail or type(node).__name__
        line = getattr(node, "lineno", 0) or 0
        return VerityRuntimeError(
            f"{self._path}:{line}: cannot compile {label} "
            "(not supported by the Verity bytecode compiler)",
            phase="compile",
        )

    # -------------------------------------------------------------- entry API

    def compile(self, module: Any) -> CodeObject:
        """Compile a parsed module into a module-level code object."""
        if self._used:
            raise VerityRuntimeError(
                "this Compiler instance has already been used; create a new one",
                phase="compile",
            )
        self._used = True
        node = self._as_module(module)
        self._push_scope("module", "<module>", "<module>")
        self._body(node.body)
        self._line = 0
        self._emit(Opcode.LOAD_CONST, self._const(None))
        self._emit(Opcode.RETURN_VALUE)
        return self._make_code(self._pop_scope())

    def _as_module(self, module: Any) -> py_ast.Module:
        if isinstance(module, VerityModule):
            return module.node
        if isinstance(module, py_ast.Module):
            return module
        raise VerityRuntimeError(
            f"compile() expects a VerityModule or ast.Module, got {type(module).__name__!r}",
            phase="compile",
        )

    @staticmethod
    def _builder_name(node: Any) -> str | None:
        """Return the bare builder name for ``name``/``mod.name`` references."""
        if isinstance(node, py_ast.Name):
            return node.id if node.id in _BUILDER_ATTRS else None
        if isinstance(node, py_ast.Attribute):
            return node.attr if node.attr in _BUILDER_ATTRS else None
        return None

    # ------------------------------------------------------ name resolution

    def _is_fast(self, name: str) -> bool:
        scope = self._scope
        return (
            scope.kind == "function"
            and name in scope.locals
            and name not in scope.globals_declared
        )

    def _is_cell(self, name: str) -> bool:
        """True when ``name`` must be read from a closure cell."""
        scope = self._scope
        if scope.kind != "function" or name in scope.globals_declared:
            return False
        if name in scope.nonlocals_declared:
            return True
        if self._is_fast(name):
            return False
        for outer in reversed(self._scopes[:-1]):
            if outer.kind == "function" and name in outer.locals:
                return True
        return False

    def _load_name(self, node: py_ast.Name) -> None:
        if self._is_fast(node.id):
            self._emit(Opcode.LOAD_FAST, self._varname(node.id), node)
        elif self._is_cell(node.id):
            self._emit(Opcode.LOAD_DEREF, self._name(node.id), node)
        else:
            self._emit(Opcode.LOAD_NAME, self._name(node.id), node)

    def _store_name(self, name: str, node: Any) -> None:
        if self._is_fast(name):
            self._emit(Opcode.STORE_FAST, self._varname(name), node)
        elif self._scope.kind == "function" and name in self._scope.nonlocals_declared:
            self._emit(Opcode.STORE_DEREF, self._name(name), node)
        else:
            self._emit(Opcode.STORE_NAME, self._name(name), node)

    def _delete_name(self, name: str, node: Any) -> None:
        if self._is_fast(name):
            self._emit(Opcode.DELETE_FAST, self._varname(name), node)
        else:
            self._emit(Opcode.DELETE_NAME, self._name(name), node)

    # ---------------------------------------------------------- body helpers

    def _body(self, statements: Sequence[Any]) -> None:
        for statement in statements:
            self._statement(statement)

    def _statement(self, node: Any) -> None:
        handler = getattr(self, f"_stmt_{type(node).__name__}", None)
        if handler is None:
            raise self._unsupported(node)
        handler(node)

    def _expression(self, node: Any) -> None:
        handler = getattr(self, f"_expr_{type(node).__name__}", None)
        if handler is None:
            raise self._unsupported(node)
        handler(node)

    # --------------------------------------------------------- scope analysis

    def _analyze(self, body: Sequence[Any]) -> tuple[set[str], set[str], set[str]]:
        """Return ``(bound, declared_globals, declared_nonlocals)`` for ``body``.

        Nested function and class bodies are *not* walked: their bindings belong
        to their own scope, only the definition name escapes.
        """
        bound: set[str] = set()
        globals_: set[str] = set()
        nonlocals: set[str] = set()
        pending: list[Any] = list(body)
        while pending:
            node = pending.pop()
            if isinstance(node, py_ast.Global):
                globals_.update(node.names)
                continue
            if isinstance(node, py_ast.Nonlocal):
                nonlocals.update(node.names)
                continue
            if isinstance(node, (py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
                bound.add(node.name)
                continue
            if isinstance(node, py_ast.ClassDef):
                bound.add(node.name)
                continue
            if isinstance(node, py_ast.Assign):
                for target in node.targets:
                    self._target_names(target, bound)
            elif isinstance(node, py_ast.AnnAssign) or isinstance(node, py_ast.AugAssign) or isinstance(node, (py_ast.For, py_ast.AsyncFor)):
                self._target_names(node.target, bound)
            elif isinstance(node, py_ast.With):
                for item in node.items:
                    self._target_names(item.optional_vars, bound)
            elif isinstance(node, py_ast.Import):
                for alias in node.names:
                    bound.add(alias.asname or alias.name.split(".")[0])
            elif isinstance(node, py_ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        bound.add(alias.asname or alias.name)
            pending.extend(self._nested_statements(node))
        return bound, globals_, nonlocals

    @staticmethod
    def _nested_statements(node: Any) -> list[Any]:
        """Return every statement nested directly inside ``node``."""
        nested: list[Any] = []
        for attribute in ("body", "orelse", "finalbody"):
            value = getattr(node, attribute, None)
            if isinstance(value, list):
                nested.extend(value)
        for handler in getattr(node, "handlers", None) or ():
            nested.extend(getattr(handler, "body", ()))
        for case in getattr(node, "cases", None) or ():
            nested.extend(getattr(case, "body", ()))
        return nested

    @classmethod
    def _target_names(cls, target: Any, out: set[str]) -> None:
        """Collect every name bound by an assignment target."""
        if isinstance(target, py_ast.Name):
            out.add(target.id)
        elif isinstance(target, (py_ast.Tuple, py_ast.List)):
            for element in target.elts:
                cls._target_names(element, out)
        elif isinstance(target, py_ast.Starred):
            cls._target_names(target.value, out)

    def _params(self, arguments: py_ast.arguments) -> list[Param]:
        """Convert ``ast.arguments`` into a list of :class:`Param`."""
        positional = list(arguments.posonlyargs) + list(arguments.args)
        defaults = list(arguments.defaults)
        first_default = len(positional) - len(defaults)
        params: list[Param] = []
        for index, arg in enumerate(positional):
            kind = "positional_only" if index < len(arguments.posonlyargs) else "positional"
            params.append(Param(arg.arg, kind, index >= first_default))
        if arguments.vararg is not None:
            params.append(Param(arguments.vararg.arg, "var_positional"))
        kw_defaults = list(arguments.kw_defaults)
        for index, arg in enumerate(arguments.kwonlyargs):
            default = kw_defaults[index] if index < len(kw_defaults) else None
            params.append(Param(arg.arg, "keyword_only", default is not None))
        if arguments.kwarg is not None:
            params.append(Param(arguments.kwarg.arg, "var_keyword"))
        return params

    def _defaults(self, arguments: py_ast.arguments) -> tuple[list[Any], list[Any]]:
        """Split defaults into positional and keyword-only groups."""
        positional = [
            default for default in arguments.defaults if default is not None
        ]
        keyword_only = [
            default
            for default in arguments.kw_defaults
            if default is not None
        ]
        return positional, keyword_only

    def _qualify(self, name: str) -> str:
        """Return the dotted qualname for a definition called ``name``."""
        current = self._scope.qualname
        if current in ("", "<module>"):
            return name
        return f"{current}.{name}"

    @staticmethod
    def _definition_name(node: Any) -> str | None:
        """Return the bare name of a decorator reference."""
        if isinstance(node, py_ast.Call):
            node = node.func
        if isinstance(node, py_ast.Name):
            return node.id
        if isinstance(node, py_ast.Attribute):
            return node.attr
        return None

    def _tactic_label(self, node: Any) -> str | None:
        """Return the tactic label when ``node`` is decorated with ``@tactic``."""
        for decorator in node.decorator_list:
            if self._definition_name(decorator) not in _TACTIC_DECORATORS:
                continue
            label = node.name
            if isinstance(decorator, py_ast.Call):
                candidates = list(decorator.args[:1])
                candidates.extend(
                    keyword.value
                    for keyword in decorator.keywords
                    if keyword.arg in ("name", "label")
                )
                for candidate in candidates:
                    if isinstance(candidate, py_ast.Constant) and isinstance(
                        candidate.value, str
                    ):
                        label = candidate.value
            return label
        return None

    # ------------------------------------------------------------ definitions

    def _stmt_FunctionDef(self, node: py_ast.FunctionDef) -> None:
        label = self._tactic_label(node)
        if label is not None:
            self._tactics[node.name] = label
        for decorator in node.decorator_list:
            self._expression(decorator)
        positional, keyword_only = self._defaults(node.args)
        for default in positional:
            self._expression(default)
        for default in keyword_only:
            self._expression(default)
        code = self._compile_function_code(node)
        self._emit(Opcode.LOAD_CONST, self._const(code), node)
        self._emit(
            Opcode.MAKE_FUNCTION,
            {"defaults": len(positional), "kw_defaults": len(keyword_only)},
            node,
        )
        self._apply_decorators(node.decorator_list, node)
        self._store_name(node.name, node)

    def _stmt_AsyncFunctionDef(self, node: Any) -> None:
        raise self._unsupported(node, "async def")

    def _compile_function_code(self, node: Any) -> CodeObject:
        params = self._params(node.args)
        qualname = self._qualify(node.name)
        bound, globals_, nonlocals = self._analyze(node.body)
        local_names = ((bound | {param.name for param in params}) - globals_) - nonlocals
        self._push_scope(
            "function",
            node.name,
            qualname,
            params=params,
            locals_=local_names,
            globals_=globals_,
            nonlocals=nonlocals,
        )
        self._body(node.body)
        self._line = 0
        self._emit(Opcode.LOAD_CONST, self._const(None))
        self._emit(Opcode.RETURN_VALUE)
        return self._make_code(self._pop_scope())

    def _stmt_ClassDef(self, node: py_ast.ClassDef) -> None:
        if node.keywords:
            raise self._unsupported(node, "class keyword arguments")
        for decorator in node.decorator_list:
            self._expression(decorator)
        for base in node.bases:
            if isinstance(base, py_ast.Starred):
                raise self._unsupported(node, "starred class bases")
            self._expression(base)
        qualname = self._qualify(node.name)
        code = self._compile_class_code(node)
        self._emit(Opcode.LOAD_CONST, self._const(code), node)
        self._emit(
            Opcode.BUILD_CLASS,
            {"name": node.name, "qualname": qualname, "bases": len(node.bases)},
            node,
        )
        self._apply_decorators(node.decorator_list, node)
        self._store_name(node.name, node)

    def _compile_class_code(self, node: py_ast.ClassDef) -> CodeObject:
        qualname = self._qualify(node.name)
        self._push_scope("class", node.name, qualname)
        self._body(node.body)
        self._line = 0
        self._emit(Opcode.LOAD_CONST, self._const(None))
        self._emit(Opcode.RETURN_VALUE)
        return self._make_code(self._pop_scope())

    def _apply_decorators(self, decorators: Sequence[Any], node: Any) -> None:
        """Apply the decorators already on the stack to the object on top.

        Decorator expressions are evaluated *before* the decorated object, so
        the stack already holds ``decorator, ..., obj``: the innermost
        decorator sits directly below ``obj`` and ``CALL_FUNCTION 1`` pops the
        object as the argument.
        """
        for _ in reversed(list(decorators)):
            self._emit(Opcode.CALL_FUNCTION, {"pos": 1, "kw": 0}, node)






    # ----------------------------------------------------- simple statements

    def _stmt_Return(self, node: py_ast.Return) -> None:
        if node.value is None:
            self._emit(Opcode.LOAD_CONST, self._const(None), node)
        else:
            self._expression(node.value)
        self._emit(Opcode.RETURN_VALUE, None, node)

    def _stmt_Expr(self, node: py_ast.Expr) -> None:
        value = node.value
        if isinstance(value, py_ast.Constant) and isinstance(value.value, str):
            return  # docstring: nothing to execute
        self._expression(value)
        self._emit(Opcode.POP_TOP, None, node)

    def _stmt_Pass(self, node: py_ast.Pass) -> None:
        self._emit(Opcode.NOP, None, node)

    def _stmt_Global(self, node: py_ast.Global) -> None:
        self._emit(Opcode.NOP, None, node)

    def _stmt_Nonlocal(self, node: py_ast.Nonlocal) -> None:
        self._emit(Opcode.NOP, None, node)

    def _stmt_Break(self, node: py_ast.Break) -> None:
        if not self._scope.loops:
            raise VerityRuntimeError(
                f"{self._path}:{node.lineno}: 'break' outside loop", phase="compile"
            )
        loop = self._scope.loops[-1]
        loop.break_jumps.append(self._emit(Opcode.JUMP, None, node))

    def _stmt_Continue(self, node: py_ast.Continue) -> None:
        if not self._scope.loops:
            raise VerityRuntimeError(
                f"{self._path}:{node.lineno}: 'continue' outside loop", phase="compile"
            )
        self._emit(Opcode.JUMP, self._scope.loops[-1].continue_target, node)

    def _stmt_Delete(self, node: py_ast.Delete) -> None:
        for target in node.targets:
            if isinstance(target, py_ast.Name):
                self._delete_name(target.id, target)
            elif isinstance(target, py_ast.Attribute):
                self._expression(target.value)
                self._emit(Opcode.DELETE_ATTR, self._name(target.attr), target)
            elif isinstance(target, py_ast.Subscript):
                self._expression(target.value)
                self._expression(target.slice)
                self._emit(Opcode.DELETE_SUBSCR, None, target)
            else:
                raise self._unsupported(target, "delete target")

    def _stmt_Assign(self, node: py_ast.Assign) -> None:
        self._expression(node.value)
        targets = list(node.targets)
        for index, target in enumerate(targets):
            if index < len(targets) - 1:
                self._emit(Opcode.DUP_TOP, None, node)
            self._assign(target)

    def _stmt_AnnAssign(self, node: py_ast.AnnAssign) -> None:
        if node.value is None:
            return  # bare annotation: no runtime effect
        self._expression(node.value)
        self._assign(node.target)

    def _stmt_AugAssign(self, node: py_ast.AugAssign) -> None:
        op = _BINARY_OPS.get(type(node.op))
        if op is None:
            raise self._unsupported(node, "augmented assignment operator")
        target = node.target
        if isinstance(target, py_ast.Name):
            self._load_name(target)
            self._expression(node.value)
            self._emit(op, None, node)
            self._store_name(target.id, node)
        elif isinstance(target, py_ast.Attribute):
            self._expression(target.value)
            self._emit(Opcode.DUP_TOP, None, node)
            self._emit(Opcode.LOAD_ATTR, self._name(target.attr), node)
            self._expression(node.value)
            self._emit(op, None, node)
            self._emit(Opcode.ROT_TWO, None, node)
            self._emit(Opcode.STORE_ATTR, self._name(target.attr), node)
        elif isinstance(target, py_ast.Subscript):
            self._expression(target.value)
            self._expression(target.slice)
            self._emit(Opcode.DUP_TOP_TWO, None, node)
            self._emit(Opcode.LOAD_SUBSCR, None, node)
            self._expression(node.value)
            self._emit(op, None, node)
            self._emit(Opcode.ROT_THREE, None, node)
            self._emit(Opcode.STORE_SUBSCR, None, node)
        else:
            raise self._unsupported(target, "augmented assignment target")

    def _assign(self, target: Any) -> None:
        """Store the value on top of the stack into ``target``."""
        if isinstance(target, py_ast.Name):
            self._store_name(target.id, target)
        elif isinstance(target, py_ast.Attribute):
            self._expression(target.value)
            self._emit(Opcode.STORE_ATTR, self._name(target.attr), target)
        elif isinstance(target, py_ast.Subscript):
            self._expression(target.value)
            self._expression(target.slice)
            self._emit(Opcode.STORE_SUBSCR, None, target)
        elif isinstance(target, py_ast.Starred):
            self._assign(target.value)
        elif isinstance(target, (py_ast.Tuple, py_ast.List)):
            elements = list(target.elts)
            starred = [
                index
                for index, element in enumerate(elements)
                if isinstance(element, py_ast.Starred)
            ]
            if len(starred) > 1:
                raise self._unsupported(target, "multiple starred targets")
            if starred:
                position = starred[0]
                self._emit(
                    Opcode.UNPACK_EX,
                    {"before": position, "after": len(elements) - position - 1},
                    target,
                )
            else:
                self._emit(Opcode.UNPACK_SEQUENCE, len(elements), target)
            for element in elements:
                inner = element.value if isinstance(element, py_ast.Starred) else element
                self._assign(inner)
        else:
            raise self._unsupported(target, "assignment target")

    # ------------------------------------------------------------ control flow

    def _stmt_If(self, node: py_ast.If) -> None:
        self._expression(node.test)
        else_jump = self._emit(Opcode.JUMP_IF_FALSE, None, node)
        self._body(node.body)
        if node.orelse:
            end_jump = self._emit(Opcode.JUMP, None, node)
            self._patch(else_jump, self._here)
            self._body(node.orelse)
            self._patch(end_jump, self._here)
        else:
            self._patch(else_jump, self._here)

    def _stmt_While(self, node: py_ast.While) -> None:
        start = self._here
        self._expression(node.test)
        exit_jump = self._emit(Opcode.JUMP_IF_FALSE, None, node)
        loop = _Loop(continue_target=start)
        self._scope.loops.append(loop)
        try:
            self._body(node.body)
        finally:
            self._scope.loops.pop()
        self._emit(Opcode.JUMP, start, node)
        self._patch(exit_jump, self._here)
        if node.orelse:
            self._body(node.orelse)
        for jump in loop.break_jumps:
            self._patch(jump, self._here)

    def _stmt_For(self, node: py_ast.For) -> None:
        self._expression(node.iter)
        self._emit(Opcode.GET_ITER, None, node)
        start = self._here
        exit_jump = self._emit(Opcode.FOR_ITER, None, node)
        self._assign(node.target)
        loop = _Loop(continue_target=start)
        self._scope.loops.append(loop)
        try:
            self._body(node.body)
        finally:
            self._scope.loops.pop()
        self._emit(Opcode.JUMP, start, node)
        self._patch(exit_jump, self._here)
        if node.orelse:
            self._body(node.orelse)
        for jump in loop.break_jumps:
            self._patch(jump, self._here)


    # --------------------------------------------------------- other statements

    def _stmt_Raise(self, node: py_ast.Raise) -> None:
        if node.exc is not None:
            self._expression(node.exc)
            if node.cause is not None:
                self._expression(node.cause)
            self._emit(
                Opcode.RAISE,
                {"exc": True, "cause": node.cause is not None},
                node,
            )
        else:
            self._emit(Opcode.RAISE, {"exc": False, "cause": False}, node)

    def _stmt_Assert(self, node: py_ast.Assert) -> None:
        self._expression(node.test)
        has_message = node.msg is not None
        if has_message:
            self._expression(node.msg)
        self._emit(Opcode.ASSERT, {"message": has_message}, node)

    def _stmt_Import(self, node: py_ast.Import) -> None:
        for alias in node.names:
            self._emit(
                Opcode.IMPORT_NAME,
                {"name": alias.name, "fromlist": [], "level": 0},
                node,
            )
            self._store_name(alias.asname or alias.name.split(".")[0], node)

    def _stmt_ImportFrom(self, node: py_ast.ImportFrom) -> None:
        if any(alias.name == "*" for alias in node.names):
            raise self._unsupported(node, "star import")
        imported = [alias.name for alias in node.names]
        self._emit(
            Opcode.IMPORT_NAME,
            {"name": node.module or "", "fromlist": imported, "level": node.level or 0},
            node,
        )
        aliases = list(node.names)
        for index, alias in enumerate(aliases):
            if index < len(aliases) - 1:
                self._emit(Opcode.DUP_TOP, None, node)
            self._emit(Opcode.IMPORT_FROM, self._name(alias.name), node)
            self._store_name(alias.asname or alias.name, node)

    def _stmt_With(self, node: py_ast.With) -> None:
        labels: list[str] = []
        restore: list[tuple[str, str | None]] = []
        try:
            for item in node.items:
                label = self._enter_scope(item.context_expr)
                labels.append(label)
                if item.optional_vars is None:
                    self._emit(Opcode.POP_TOP, None, item.context_expr)
                    continue
                self._assign(item.optional_vars)
                if isinstance(item.optional_vars, py_ast.Name):
                    name = item.optional_vars.id
                    restore.append((name, self._scope.scope_vars.get(name)))
                    self._scope.scope_vars[name] = label
            self._body(node.body)
        finally:
            for name, previous in restore:
                if previous is None:
                    self._scope.scope_vars.pop(name, None)
                else:
                    self._scope.scope_vars[name] = previous
        for label in reversed(labels):
            self._emit(Opcode.EXIT_SCOPE, label, node)

    def _enter_scope(self, context: Any) -> str:
        """Lower a ``with verification_scope(...)`` context expression."""
        if not isinstance(context, py_ast.Call):
            raise self._unsupported(context, "`with` statement (only verification_scope)")
        builder = self._builder_name(context.func)
        if builder not in _SCOPE_BUILDERS:
            raise self._unsupported(context, "`with` statement (only verification_scope)")
        label = "scope"
        invariants: Any | None = None
        strict: bool | None = None
        for keyword in context.keywords:
            if keyword.arg == "name":
                value = keyword.value
                if not (isinstance(value, py_ast.Constant) and isinstance(value.value, str)):
                    raise self._unsupported(context, "non-literal verification scope name")
                label = value.value
            elif keyword.arg == "strict":
                value = keyword.value
                if not (isinstance(value, py_ast.Constant) and value.value in (True, False, None)):
                    raise self._unsupported(context, "non-literal verification strictness")
                strict = value.value
            elif keyword.arg == "invariants":
                invariants = keyword.value
            else:
                raise self._unsupported(context, f"verification scope option {keyword.arg!r}")
        if context.args:
            if len(context.args) > 1 or invariants is not None:
                raise self._unsupported(context, "verification scope arguments")
            invariants = context.args[0]
        argument: dict[str, Any] = {"name": label, "strict": strict}
        if invariants is None:
            argument["invariants"] = False
        else:
            self._expression(invariants)
            argument["invariants"] = True
        self._emit(Opcode.ENTER_SCOPE, argument, context)
        return label

    # ------------------------------------------------------------- expressions

    def _expr_Constant(self, node: py_ast.Constant) -> None:
        self._emit(Opcode.LOAD_CONST, self._const(node.value), node)

    def _expr_Name(self, node: py_ast.Name) -> None:
        if node.id == "Nothing" and not self._is_fast(node.id) and not self._is_cell(node.id):
            self._emit(Opcode.MAKE_OPTION, False, node)
            return
        self._load_name(node)

    def _expr_Attribute(self, node: py_ast.Attribute) -> None:
        self._expression(node.value)
        self._emit(Opcode.LOAD_ATTR, self._name(node.attr), node)

    def _expr_Subscript(self, node: py_ast.Subscript) -> None:
        self._expression(node.value)
        self._expression(node.slice)
        self._emit(Opcode.LOAD_SUBSCR, None, node)

    def _push_or_none(self, node: Any, owner: Any) -> None:
        if node is None:
            self._emit(Opcode.LOAD_CONST, self._const(None), owner)
        else:
            self._expression(node)

    def _expr_Slice(self, node: py_ast.Slice) -> None:
        if node.step is not None:
            self._push_or_none(node.lower, node)
            self._push_or_none(node.upper, node)
            self._expression(node.step)
            self._emit(Opcode.BUILD_SLICE, 3, node)
        else:
            self._push_or_none(node.lower, node)
            self._push_or_none(node.upper, node)
            self._emit(Opcode.BUILD_SLICE, 2, node)

    def _expr_BinOp(self, node: py_ast.BinOp) -> None:
        op = _BINARY_OPS.get(type(node.op))
        if op is None:
            name = _OPERATOR_NAMES.get(type(node.op), type(node.op).__name__)
            raise self._unsupported(node, f"operator {name!r}")
        self._expression(node.left)
        self._expression(node.right)
        self._emit(op, None, node)

    def _expr_UnaryOp(self, node: py_ast.UnaryOp) -> None:
        op = _UNARY_OPS.get(type(node.op))
        if op is None:
            raise self._unsupported(node, f"unary operator {type(node.op).__name__!r}")
        self._expression(node.operand)
        self._emit(op, None, node)

    def _expr_BoolOp(self, node: py_ast.BoolOp) -> None:
        """Lower ``and``/``or`` without duplicating the operands.

        ``JUMP_IF_FALSE_OR_POP`` / ``JUMP_IF_TRUE_OR_POP`` already pop the value
        they fall through on and keep the one they jump with, so the operands
        must be evaluated exactly once: a ``DUP_TOP`` here would leak one value
        per operand onto the stack.
        """
        is_and = isinstance(node.op, py_ast.And)
        jumps: list[int] = []
        values = list(node.values)
        for value in values[:-1]:
            self._expression(value)
            if is_and:
                jumps.append(self._emit(Opcode.JUMP_IF_FALSE_OR_POP, None, node))
            else:
                jumps.append(self._emit(Opcode.JUMP_IF_TRUE_OR_POP, None, node))
        self._expression(values[-1])
        for jump in jumps:
            self._patch(jump, self._here)

    def _expr_Compare(self, node: py_ast.Compare) -> None:
        operators = list(node.ops)
        comparators = list(node.comparators)
        names = []
        for operator in operators:
            name = _COMPARE_OPS.get(type(operator))
            if name is None:
                raise self._unsupported(node, f"comparison {type(operator).__name__!r}")
            names.append(name)
        self._expression(node.left)
        self._expression(comparators[0])
        if len(operators) == 1:
            self._emit(Opcode.COMPARE_OP, names[0], node)
            return
        last = len(operators) - 1
        false_jumps: list[int] = []
        for index, name in enumerate(names):
            if index > 0:
                self._expression(comparators[index])
            if index < last:
                self._emit(Opcode.DUP_TOP, None, node)
                self._emit(Opcode.ROT_THREE, None, node)
                self._emit(Opcode.COMPARE_OP, name, node)
                false_jumps.append(
                    self._emit(Opcode.JUMP_IF_FALSE_OR_POP, None, node)
                )
            else:
                self._emit(Opcode.COMPARE_OP, name, node)
        end_jump = self._emit(Opcode.JUMP, None, node)
        for jump in false_jumps:
            self._patch(jump, self._here)
        self._emit(Opcode.ROT_TWO, None, node)
        self._emit(Opcode.POP_TOP, None, node)
        self._patch(end_jump, self._here)

    def _expr_IfExp(self, node: py_ast.IfExp) -> None:
        self._expression(node.test)
        else_jump = self._emit(Opcode.JUMP_IF_FALSE, None, node)
        self._expression(node.body)
        end_jump = self._emit(Opcode.JUMP, None, node)
        self._patch(else_jump, self._here)
        self._expression(node.orelse)
        self._patch(end_jump, self._here)

    def _expr_NamedExpr(self, node: py_ast.NamedExpr) -> None:
        if not isinstance(node.target, py_ast.Name):
            raise self._unsupported(node, "walrus target")
        self._expression(node.value)
        self._emit(Opcode.DUP_TOP, None, node)
        self._store_name(node.target.id, node)

    def _expr_List(self, node: py_ast.List) -> None:
        elements = list(node.elts)
        if any(isinstance(element, py_ast.Starred) for element in elements):
            self._emit(Opcode.BUILD_LIST, 0, node)
            for element in elements:
                if isinstance(element, py_ast.Starred):
                    self._expression(element.value)
                    self._emit(Opcode.LIST_EXTEND, 1, element)
                else:
                    self._expression(element)
                    self._emit(Opcode.LIST_APPEND, 1, element)
            return
        for element in elements:
            self._expression(element)
        self._emit(Opcode.BUILD_LIST, len(elements), node)

    def _expr_Tuple(self, node: py_ast.Tuple) -> None:
        elements = list(node.elts)
        if any(isinstance(element, py_ast.Starred) for element in elements):
            self._emit(Opcode.BUILD_TUPLE, 0, node)
            for element in elements:
                if isinstance(element, py_ast.Starred):
                    self._expression(element.value)
                    self._emit(Opcode.TUPLE_EXTEND, 1, element)
                else:
                    self._expression(element)
                    self._emit(Opcode.TUPLE_APPEND, 1, element)
            return
        for element in elements:
            self._expression(element)
        self._emit(Opcode.BUILD_TUPLE, len(elements), node)

    def _expr_Set(self, node: py_ast.Set) -> None:
        for element in node.elts:
            if isinstance(element, py_ast.Starred):
                raise self._unsupported(node, "starred set literal")
            self._expression(element)
        self._emit(Opcode.BUILD_SET, len(node.elts), node)

    def _expr_Dict(self, node: py_ast.Dict) -> None:
        keys = list(node.keys)
        values = list(node.values)
        if all(key is not None for key in keys):
            for key, value in zip(keys, values):
                self._expression(key)
                self._expression(value)
            self._emit(Opcode.BUILD_MAP, len(keys), node)
            return
        self._emit(Opcode.BUILD_MAP, 0, node)
        for key, value in zip(keys, values):
            if key is None:
                self._expression(value)
                self._emit(Opcode.MAP_UPDATE, 1, node)
            else:
                self._expression(key)
                self._expression(value)
                self._emit(Opcode.MAP_SET, 1, node)

    def _expr_Starred(self, node: py_ast.Starred) -> None:
        raise self._unsupported(node, "starred expression")

    def _expr_Lambda(self, node: py_ast.Lambda) -> None:
        raise self._unsupported(node, "lambda")

    def _expr_FormattedValue(self, node: py_ast.FormattedValue) -> None:
        raise self._unsupported(node, "formatted value outside an f-string")

    def _expr_JoinedStr(self, node: py_ast.JoinedStr) -> None:
        parts = 0
        for value in node.values:
            if isinstance(value, py_ast.Constant):
                self._emit(Opcode.LOAD_CONST, self._const(value.value), value)
                parts += 1
            elif isinstance(value, py_ast.FormattedValue):
                self._expression(value.value)
                conversion = value.conversion if value.conversion is not None else -1
                if value.format_spec is None:
                    self._emit(
                        Opcode.FORMAT_VALUE,
                        {"conversion": conversion, "format_spec": False},
                        value,
                    )
                else:
                    self._expression(value.format_spec)
                    self._emit(
                        Opcode.FORMAT_VALUE,
                        {"conversion": conversion, "format_spec": True},
                        value,
                    )
                parts += 1
            else:
                raise self._unsupported(value, "f-string component")
        self._emit(Opcode.BUILD_STRING, parts, node)

    # ------------------------------------------------------------------ calls

    def _expr_Call(self, node: py_ast.Call) -> None:
        if self._lower_special_call(node):
            return
        self._expression(node.func)
        kind, argument = self._call_arguments(node)
        if kind == "simple":
            self._emit(Opcode.CALL_FUNCTION, argument, node)
        else:
            self._emit(Opcode.CALL_FUNCTION_EX, argument, node)

    def _single_argument(self, node: py_ast.Call, name: str) -> Any:
        """Return the sole positional argument of a special-form call."""
        first = node.args[0] if node.args else None
        if len(node.args) != 1 or node.keywords or isinstance(first, py_ast.Starred):
            raise self._unsupported(node, f"{name}(...) constructor")
        return first

    def _lower_special_call(self, node: py_ast.Call) -> bool:
        """Lower verification/ADT constructs; ``True`` when handled."""
        target = node.func
        if isinstance(target, py_ast.Attribute) and isinstance(target.value, py_ast.Name):
            label = self._scope.scope_vars.get(target.value.id)
            method = target.attr
            if label is not None and method in _SCOPE_METHODS:
                argument = self._single_argument(node, method)
                self._expression(argument)
                self._emit(
                    Opcode.CHECK_INVARIANT,
                    {
                        "name": label,
                        "raise": _SCOPE_METHODS[method],
                        "invariant": None,
                    },
                    node,
                )
                return True
        if not isinstance(target, py_ast.Name):
            return False
        if target.id == "Some":
            self._expression(self._single_argument(node, "Some"))
            self._emit(Opcode.MAKE_OPTION, True, node)
            return True
        if target.id == "Nothing":
            if node.args or node.keywords:
                raise self._unsupported(node, "Nothing(...) constructor")
            self._emit(Opcode.MAKE_OPTION, False, node)
            return True
        if target.id in ("Ok", "Err"):
            self._expression(self._single_argument(node, target.id))
            self._emit(Opcode.MAKE_RESULT, target.id == "Ok", node)
            return True
        label = self._tactics.get(target.id)
        if label is not None:
            self._expression(target)
            kind, argument = self._call_arguments(node)
            payload = dict(argument)
            payload["tactic"] = label
            if kind != "simple":
                payload["ex"] = True
            self._emit(Opcode.EMIT_TACTIC, payload, node)
            return True
        return False

    def _call_arguments(self, node: py_ast.Call) -> tuple[str, dict[str, Any]]:
        """Compile call arguments, choosing the simple or extended convention."""
        positional = list(node.args)
        keywords = list(node.keywords)
        starred = any(isinstance(arg, py_ast.Starred) for arg in positional)
        unpacked = any(keyword.arg is None for keyword in keywords)
        if not starred and not unpacked:
            for argument in positional:
                self._expression(argument)
            for keyword in keywords:
                self._emit(Opcode.LOAD_CONST, self._const(keyword.arg), keyword)
                self._expression(keyword.value)
            return "simple", {"pos": len(positional), "kw": len(keywords)}
        if starred:
            self._emit(Opcode.BUILD_TUPLE, 0, node)
            for argument in positional:
                if isinstance(argument, py_ast.Starred):
                    self._expression(argument.value)
                    self._emit(Opcode.TUPLE_EXTEND, 1, argument)
                else:
                    self._expression(argument)
                    self._emit(Opcode.TUPLE_APPEND, 1, argument)
        else:
            for argument in positional:
                self._expression(argument)
            self._emit(Opcode.BUILD_TUPLE, len(positional), node)
        if keywords:
            self._emit(Opcode.BUILD_MAP, 0, node)
            for keyword in keywords:
                if keyword.arg is None:
                    self._expression(keyword.value)
                    self._emit(Opcode.MAP_UPDATE, 1, keyword)
                else:
                    self._emit(Opcode.LOAD_CONST, self._const(keyword.arg), keyword)
                    self._expression(keyword.value)
                    self._emit(Opcode.MAP_SET, 1, keyword)
            return "extended", {"pos": True, "kw": True, "ex": True}
        return "extended", {"pos": True, "kw": False, "ex": True}


# ---------------------------------------------------------------------------
# Convenience entry points
# ---------------------------------------------------------------------------


def compile_module(module: Any, *, path: str | None = None) -> CodeObject:
    """Compile a :class:`verity.ast.VerityModule` (or :class:`ast.Module`)."""
    if path is None:
        path = getattr(module, "path", "<string>")
    return Compiler(path=path).compile(module)


def compile_source(source: str, *, path: str = "<string>") -> CodeObject:
    """Parse ``source`` and compile it into a code object.

    Raises:
        VerityRuntimeError: On syntax errors or unsupported constructs.
    """
    try:
        module = VerityModule.parse(source, path=path)
    except VerityTypeError as exc:
        raise VerityRuntimeError(
            f"{path}: {exc.message}",
            phase="compile",
        ) from exc
    return Compiler(path=path).compile(module)


def compile_file(path: Any) -> CodeObject:
    """Read ``path`` and compile it into a code object."""
    location = Path(path)
    try:
        source = location.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise VerityRuntimeError(
            f"cannot read {location}: {exc.strerror or exc}", phase="compile"
        ) from exc
    return compile_source(source, path=str(location))


def compile_result(result: Any, *, path: str | None = None) -> CodeObject:
    """Compile the source stored on a :class:`verity.checker.CheckResult`."""
    source = getattr(result, "source", None)
    if not isinstance(source, str):
        raise VerityRuntimeError(
            "compile_result() expects a result with a 'source' attribute",
            phase="compile",
        )
    return compile_source(source, path=path or getattr(result, "path", "<string>"))


def bytecode_path(source: Any) -> Path:
    """Return the conventional ``.vbc`` location for a ``.vty`` source file."""
    return Path(source).with_suffix(BYTECODE_SUFFIX)


def save_code(code: CodeObject, path: Any) -> Path:
    """Serialise ``code`` to ``path`` (creating parent directories)."""
    location = Path(path)
    try:
        if location.parent and not location.parent.exists():
            location.parent.mkdir(parents=True, exist_ok=True)
        location.write_bytes(serialize(code))
    except OSError as exc:
        raise VerityRuntimeError(
            f"cannot write {location}: {exc.strerror or exc}", phase="compile"
        ) from exc
    return location


def load_code(path: Any) -> CodeObject:
    """Load a ``.vbc`` file, validating its magic header and version."""
    location = Path(path)
    try:
        data = location.read_bytes()
    except OSError as exc:
        raise VerityRuntimeError(
            f"cannot read {location}: {exc.strerror or exc}", phase="compile"
        ) from exc
    return deserialize(data)


def parse_code(data: bytes) -> CodeObject:
    """Parse in-memory bytecode produced by :func:`save_code`."""
    return deserialize(data)


def dump_code(code: CodeObject) -> bytes:
    """Serialise ``code`` to bytes without touching the filesystem."""
    return serialize(code)





