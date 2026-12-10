"""Verity static type checker.

The checker enforces a deliberately small, fully annotated subset of Verity.  The
surface borrows Python's spelling; the rules below are the language's own:

* every function parameter and return type must be annotated, and every
  module-level variable must carry an annotation;
* assignments, arguments, return values, conditions, operators, container
  indexing and class attributes are all checked against the declared types;
* ``bool`` is *not* an ``int``, ``float`` accepts ``int``, and unions are
  checked member-wise (see :class:`verity.ast.VerityType`);
* ``Option[T]`` / ``Result[T, E]`` are built in: ``Some`` / ``Nothing`` /
  ``Ok`` / ``Err`` are checked against the declared annotation, and their
  members (``unwrap``, ``unwrap_or``, ``map``, ``is_some`` …) are typed;
* native ``@tactic`` / ``@invariant`` decorators and ``with
  verification_scope(...)`` blocks are understood, including the annotations
  they imply when the decorator is applied;
* constructs the checker cannot reason about (``try``, ``async``,
  comprehensions, ``match``, non-scope ``with`` blocks) are rejected with
  :data:`UNSUPPORTED` rather than silently accepted.

Every finding is a :class:`verity.errors.Diagnostic` with a stable code, so the
runner can print or JSON-encode the result without losing information.
"""

from __future__ import annotations

import ast as py_ast
import builtins
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .ast import (
    ANY,
    BOOL,
    DICT,
    FLOAT,
    INT,
    LIST,
    NONE,
    NOTHING,
    OPTION,
    RESULT,
    STR,
    ClassSignature,
    FunctionSignature,
    ModuleInterface,
    Parameter,
    VerityModule,
    VerityType,
    class_mro,
    literal_type,
    option_of,
    result_of,
    union_of,
)
from .errors import Diagnostic, VerityRuntimeError, VerityTypeError
from .primitives import NATIVE_PRIMITIVES, Primitive

__all__ = [
    "ARGUMENT_MISMATCH",
    "ARITY_MISMATCH",
    "ASSIGNMENT_MISMATCH",
    "CONDITION_NOT_BOOL",
    "DECORATOR_MISMATCH",
    "DUPLICATE_DEFINITION",
    "ITEM_MISMATCH",
    "MISSING_ANNOTATION",
    "MISSING_RETURN",
    "OPERATOR_MISMATCH",
    "OPTION_ATTRIBUTES",
    "OPTION_METHODS",
    "REDEFINITION_MISMATCH",
    "RESULT_ATTRIBUTES",
    "RESULT_METHODS",
    "RETURN_MISMATCH",
    "SYNTAX_ERROR",
    "UNDEFINED_NAME",
    "UNKNOWN_ATTRIBUTE",
    "UNSUPPORTED",
    "CheckResult",
    "TypeChecker",
    "check_file",
    "check_source",
]

#: The source could not be parsed.
SYNTAX_ERROR = "VRT001"
#: A required annotation is missing (``error``, or ``warning`` when lenient).
MISSING_ANNOTATION = "VRT110"
#: A name was used that is not declared in any visible scope.
UNDEFINED_NAME = "VRT130"
#: An annotation uses syntax Verity cannot verify.
INVALID_ANNOTATION = "VRT140"
#: The same function or class was declared twice at module level.
DUPLICATE_DEFINITION = "VRT150"
#: A declared value does not match its annotation.
ASSIGNMENT_MISMATCH = "VRT200"
#: A variable was rebound to a type incompatible with its inferred type.
REDEFINITION_MISMATCH = "VRT210"
#: An operator was applied to incompatible operand types.
OPERATOR_MISMATCH = "VRT220"
#: An argument does not match the declared parameter type.
ARGUMENT_MISMATCH = "VRT230"
#: A call passes the wrong number of arguments (or an unknown keyword).
ARITY_MISMATCH = "VRT231"
#: A returned value does not match the declared return type.
RETURN_MISMATCH = "VRT240"
#: A function with a non-``None`` return type can fall through without returning.
MISSING_RETURN = "VRT241"
#: A condition is not statically known to be ``bool``.
CONDITION_NOT_BOOL = "VRT250"
#: The construct is outside the verifiable subset.
UNSUPPORTED = "VRT260"
#: An indexed value does not match the container's key/element type.
ITEM_MISMATCH = "VRT270"
#: An attribute or method does not exist on a known class.
UNKNOWN_ATTRIBUTE = "VRT280"
#: A native decorator (``@tactic`` / ``@invariant``) is used on an unusable signature.
DECORATOR_MISMATCH = "VRT290"

#: Native decorators the checker understands.
TACTIC_DECORATOR = "tactic"
INVARIANT_DECORATOR = "invariant"

#: Native constructor functions for the Phase 1.5 algebraic data types.
_ADT_CONSTRUCTORS = frozenset({"Some", "Ok", "Err"})

#: The native ``with`` helper, and the type of a ``State`` value.
VERIFICATION_SCOPE = "verification_scope"
STATE = "State"
VIOLATION = "Violation"

#: Return type the checker assumes for ``@invariant`` predicates.
_INVARIANT_RETURNS = union_of([BOOL, VerityType(VIOLATION), NONE])

#: Return type a ``@tactic`` body may declare (payload or ``State``): anything.
_TACTIC_BODY_RETURNS = ANY

#: Names Phase 1.5 makes ambient in every verifiable module.
NATIVE_TYPES: dict[str, VerityType] = {
    OPTION: ANY,
    RESULT: ANY,
    "Some": ANY,
    "Ok": ANY,
    "Err": ANY,
    "Nothing": NOTHING,
    VERIFICATION_SCOPE: ANY,
    STATE: ANY,
    VIOLATION: ANY,
    TACTIC_DECORATOR: ANY,
    INVARIANT_DECORATOR: ANY,
}

#: Builtins the checker knows how to verify.
_BUILTIN_CALLS = frozenset(
    {
        "abs",
        "all",
        "any",
        "argc",
        "argument",
        "bool",
        "chr",
        "dict",
        "enumerate",
        "env_var",
        "exit_with",
        "file_exists",
        "float",
        "int",
        "isinstance",
        "len",
        "list",
        "max",
        "min",
        "open",
        "ord",
        "print",
        "print_error",
        "range",
        "read_text",
        "repr",
        "reversed",
        "round",
        "run_command",
        "set",
        "sorted",
        "str",
        "sum",
        "text_find",
        "text_ord",
        "text_strip",
        "tuple",
        "write_text",
        "zip",
    }
    # The native primitive surface (`verity.primitives`): buffers, sequences,
    # tables, text helpers, file IO and the standard streams.
    | frozenset(NATIVE_PRIMITIVES)
)

#: Scalar names the checker treats as built-in primitives.
_SCALARS = ("int", "float", "str", "bool")

#: Container names the checker treats as built-in primitives.
_CONTAINERS = ("list", "dict", "set", "tuple")

#: Names that are always valid inside an annotation.
_ANNOTATION_NAMES = frozenset(
    {
        "Any",
        "None",
        "Option",
        "Result",
        "State",
        "Violation",
        "bool",
        "dict",
        "float",
        "int",
        "list",
        "set",
        "str",
        "tuple",
        "union",
    }
)

#: Methods of ``Option[T]``: name -> (min args, max args).
OPTION_METHODS = {"unwrap": (0, 0), "unwrap_or": (1, 1), "map": (1, 1)}

#: Methods of ``Result[T, E]``: name -> (min args, max args).
RESULT_METHODS = {
    "unwrap": (0, 0),
    "unwrap_error": (0, 0),
    "unwrap_or": (1, 1),
    "map": (1, 1),
    "map_error": (1, 1),
}

#: Properties of ``Option[T]`` that are read without a call.  ``value`` carries
#: the payload; the flags are ``bool``.
OPTION_ATTRIBUTES = ("present", "is_some", "is_none", "value")

#: Properties of ``Result[T, E]``.  ``value``/``error`` carry the payload,
#: ``ok`` and the flags are ``bool``.
RESULT_ATTRIBUTES = ("ok", "is_ok", "is_err", "value", "error")



@dataclass(frozen=True)
class CheckResult:
    """Outcome of checking one module.

    Attributes:
        path: Source path (or ``"<string>"``).
        diagnostics: Every finding, in source order.
        interface: The statically verified module surface.
        source: The checked source text.
    """

    path: str = "<string>"
    diagnostics: tuple[Diagnostic, ...] = ()
    interface: ModuleInterface = field(default_factory=ModuleInterface)
    source: str = ""

    # ------------------------------------------------------------- predicates

    @property
    def errors(self) -> tuple[Diagnostic, ...]:
        """Diagnostics that block execution."""
        return tuple(item for item in self.diagnostics if item.severity == "error")

    @property
    def warnings(self) -> tuple[Diagnostic, ...]:
        """Non-fatal diagnostics."""
        return tuple(item for item in self.diagnostics if item.severity != "error")

    @property
    def codes(self) -> tuple[str, ...]:
        """Codes of every diagnostic, in order."""
        return tuple(item.code for item in self.diagnostics)

    @property
    def ok(self) -> bool:
        """``True`` when no diagnostic of severity ``error`` was produced."""
        return not self.errors

    def has(self, code: str) -> bool:
        """``True`` when a diagnostic with ``code`` was produced."""
        return any(item.code == code for item in self.diagnostics)

    def raise_if_errors(self) -> None:
        """Raise :class:`VerityTypeError` carrying every diagnostic, if any."""
        if self.ok:
            return
        raise VerityTypeError(
            diagnostics=self.errors,
            filename=self.path,
        )

    # ---------------------------------------------------------------- output

    def format(self) -> str:
        """Render every diagnostic on its own line (``""`` when clean)."""
        return "\n".join(str(item) for item in self.diagnostics)

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this result."""
        return {
            "path": self.path,
            "ok": self.ok,
            "diagnostics": [item.as_dict() for item in self.diagnostics],
            "interface": self.interface.as_dict(),
        }

    def __bool__(self) -> bool:
        return self.ok


class TypeChecker:
    """Flow-sensitive checker for the verifiable Verity subset.

    A checker instance is reusable: :meth:`check_source` and
    :meth:`check_module` reset all state before each run.

    Verity has no untyped mode.  A definition without annotations is a
    :data:`MISSING_ANNOTATION` error, never a warning, and there is no option
    that relaxes the rules for partially annotated code: the type system is not
    something a caller can switch off.
    """

    def __init__(self) -> None:
        self._reset("<string>")

    # ------------------------------------------------------------- lifecycle

    def _reset(self, path: str) -> None:
        self._path = path
        self._diagnostics: list[Diagnostic] = []
        self._functions: dict[str, FunctionSignature] = {}
        self._classes: dict[str, ClassSignature] = {}
        self._variables: dict[str, Parameter] = {}
        # Phase 1.5 names are ambient: they never need an import.
        self._globals: dict[str, VerityType] = dict(NATIVE_TYPES)
        self._returns: list[VerityType] = []
        self._class_stack: list[str] = []
        self._pending: list[tuple[py_ast.FunctionDef, str | None]] = []
        self._reported: set = set()
        self._registered: set = set()
        self._tactics: set = set()
        self._annotation_sites: list[tuple[VerityType, py_ast.AST]] = []

    def check_source(self, source: str, *, path: str = "<string>") -> CheckResult:
        """Parse and check ``source``, reporting syntax errors as diagnostics."""
        try:
            module = VerityModule.parse(source, path=path)
        except VerityTypeError as exc:
            diagnostic = Diagnostic(
                SYNTAX_ERROR,
                exc.message,
                filename=exc.filename or path,
                line=exc.line or 0,
                column=exc.column or 0,
            )
            return CheckResult(
                path=path,
                diagnostics=(diagnostic,),
                interface=ModuleInterface(path=path),
                source=source,
            )
        return self.check_module(module)

    def check_module(self, module: VerityModule) -> CheckResult:
        """Check an already parsed :class:`verity.ast.VerityModule`."""
        self._reset(module.path)
        self._collect(module.node)
        self._validate_annotations()

        for node, class_name in self._pending:
            self._check_function(node, class_name=class_name)

        scope = dict(self._globals)
        self._block(module.node.body, scope, module_level=True)
        self._validate_annotations()

        interface = ModuleInterface(
            path=self._path,
            functions=tuple(self._functions.values()),
            classes=tuple(self._classes.values()),
            variables=tuple(self._variables.values()),
        )
        return CheckResult(
            path=self._path,
            diagnostics=tuple(self._diagnostics),
            interface=interface,
            source=module.source,
        )

    # ------------------------------------------------------------ diagnostics

    def _report(
        self,
        code: str,
        message: str,
        node: py_ast.AST | None = None,
        *,
        severity: str = "error",
    ) -> None:
        line = getattr(node, "lineno", 0) or 0
        column = getattr(node, "col_offset", 0) or 0
        column = column + 1 if column else 0
        # The same node is often visited twice (collection then checking);
        # identical findings must surface exactly once.
        for existing in self._diagnostics:
            if (
                existing.code == code
                and existing.message == message
                and existing.line == line
                and existing.column == column
                and existing.severity == severity
            ):
                return
        self._diagnostics.append(
            Diagnostic(
                code,
                message,
                filename=self._path,
                line=line,
                column=column,
                severity=severity,
            )
        )

    def _error(self, code: str, message: str, node: py_ast.AST | None = None) -> None:
        self._report(code, message, node)

    def _missing(self, message: str, node: py_ast.AST | None = None) -> None:
        """A missing annotation is always an error: Verity has no untyped mode."""
        self._error(MISSING_ANNOTATION, message, node)

    def _unsupported(self, node: py_ast.AST, message: str) -> None:
        """Report an unverifiable construct once per node."""
        if id(node) in self._reported:
            return
        self._reported.add(id(node))
        self._error(UNSUPPORTED, message, node)



    # --------------------------------------------------------------- collect

    def _collect(self, module: py_ast.Module) -> None:
        for statement in module.body:
            self._collect_statement(statement)

    def _collect_statement(self, statement: py_ast.stmt) -> None:
        if isinstance(statement, py_ast.FunctionDef):
            self._register_function(statement)
        elif isinstance(statement, py_ast.AsyncFunctionDef):
            self._unsupported(
                statement, "async functions are outside the verifiable subset"
            )
        elif isinstance(statement, py_ast.ClassDef):
            self._register_class(statement)
        elif isinstance(statement, py_ast.AnnAssign):
            self._register_variable(statement)
        elif isinstance(statement, py_ast.Assign):
            for target in statement.targets:
                self._missing_target_names(target)
        elif isinstance(statement, (py_ast.Import, py_ast.ImportFrom)):
            self._register_imports(statement)
        elif isinstance(statement, py_ast.If):
            for nested in list(statement.body) + list(statement.orelse):
                self._collect_statement(nested)
        elif isinstance(statement, py_ast.With):
            # A module-level scope block runs in the module scope, so its body
            # obeys the same declaration rules as the module itself.
            for nested in statement.body:
                self._collect_statement(nested)

    def _register_function(self, node: py_ast.FunctionDef) -> None:
        signature = self._signature(node, is_method=False)
        if node.name in self._functions:
            self._error(
                DUPLICATE_DEFINITION,
                f"function {node.name!r} is already defined",
                node,
            )
            return
        if TACTIC_DECORATOR in self._decorator_names(node):
            # The wrapper always hands back a ``State`` (or ``None`` on a dead
            # end), so call sites are typed with ``State`` regardless of what
            # the body itself returns.
            self._tactics.add(node.name)
        self._functions[node.name] = signature
        self._globals[node.name] = ANY
        self._pending.append((node, None))
        self._registered.add(id(node))

    def _register_class(self, node: py_ast.ClassDef) -> None:
        if node.name in self._classes:
            self._error(
                DUPLICATE_DEFINITION,
                f"class {node.name!r} is already defined",
                node,
            )
            return

        bases = self._class_bases(node)
        fields: list[Parameter] = []
        methods: list[FunctionSignature] = []
        for statement in node.body:
            if isinstance(statement, py_ast.AnnAssign) and isinstance(
                statement.target, py_ast.Name
            ):
                declared = self._annotation(statement.annotation, statement.target.id)
                fields.append(Parameter(statement.target.id, declared))
            elif isinstance(statement, py_ast.Assign):
                for target in statement.targets:
                    self._missing_target_names(target, kind="class field")
            elif isinstance(statement, py_ast.FunctionDef):
                methods.append(self._signature(statement, is_method=True))
                self._pending.append((statement, node.name))
                self._registered.add(id(statement))
            elif isinstance(statement, py_ast.AsyncFunctionDef):
                self._unsupported(
                    statement, "async methods are outside the verifiable subset"
                )
            elif isinstance(statement, py_ast.Pass) or isinstance(statement, py_ast.Expr) and isinstance(
                statement.value, py_ast.Constant
            ):
                continue
            else:
                self._unsupported(statement, "unsupported statement in a class body")

        self._classes[node.name] = ClassSignature(
            name=node.name,
            bases=tuple(bases),
            fields=tuple(fields),
            methods=tuple(methods),
            lineno=node.lineno,
        )
        self._globals[node.name] = ANY

    def _class_bases(self, node: py_ast.ClassDef) -> list[str]:
        """Resolve the declared bases of ``node`` to classes of this module.

        A base is a class of this module, declared before the inheriting class:
        the VM resolves ``class Child(Base)`` by loading ``Base`` when the
        ``class`` statement runs, so anything else would be a name it cannot
        bind, or a value that is not a class to inherit from.
        """
        bases: list[str] = []
        for base in node.bases:
            if not isinstance(base, py_ast.Name):
                self._unsupported(
                    base, "a class base must be a plain class name"
                )
                continue
            if base.id in self._classes:
                if base.id in bases:
                    self._error(
                        DUPLICATE_DEFINITION,
                        f"class {node.name!r} already inherits {base.id!r}",
                        base,
                    )
                else:
                    bases.append(base.id)
                continue
            if base.id in self._globals or base.id in _ANNOTATION_NAMES:
                self._unsupported(
                    base,
                    f"class {node.name!r} cannot inherit {base.id!r}: a base "
                    "must be a class of this module, declared above it",
                )
                continue
            self._error(UNDEFINED_NAME, f"undefined base class {base.id!r}", base)
        return bases

    def _register_variable(self, node: py_ast.AnnAssign) -> None:
        if not isinstance(node.target, py_ast.Name):
            return
        declared = self._annotation(node.annotation, node.target.id)
        self._variables[node.target.id] = Parameter(node.target.id, declared)
        self._globals[node.target.id] = declared or ANY

    def _missing_target_names(
        self, target: py_ast.AST, *, kind: str = "variable"
    ) -> None:
        if isinstance(target, py_ast.Name):
            if target.id not in self._variables:
                self._missing(
                    f"{kind} {target.id!r} needs an explicit type annotation",
                    target,
                )
            self._globals.setdefault(target.id, ANY)
        elif isinstance(target, (py_ast.Tuple, py_ast.List)):
            for element in target.elts:
                self._missing_target_names(element, kind=kind)
        elif isinstance(target, py_ast.Starred):
            self._missing_target_names(target.value, kind=kind)

    def _register_imports(self, node: py_ast.AST) -> None:
        if isinstance(node, py_ast.Import):
            for alias in node.names:
                self._globals[alias.asname or alias.name.split(".")[0]] = ANY
        else:
            for alias in node.names:
                if alias.name != "*":
                    self._globals[alias.asname or alias.name] = ANY


    # ------------------------------------------------------------ signatures

    def _annotation(
        self, node: py_ast.AST | None, label: str = "annotation"
    ) -> VerityType | None:
        """Parse an annotation node, reporting unusable syntax."""
        if node is None:
            return None
        try:
            parsed = VerityType.from_ast(node)
        except VerityTypeError as exc:
            self._error(INVALID_ANNOTATION, exc.message, node)
            return ANY
        self._annotation_sites.append((parsed, node))
        return parsed

    def _validate_annotations(self) -> None:
        """Report annotation names that do not resolve to a known type."""
        sites, self._annotation_sites = self._annotation_sites, []
        for type_, node in sites:
            self._check_annotation_names(type_, node)

    def _check_annotation_names(self, type_: VerityType, node: py_ast.AST) -> None:
        if type_.is_union:
            for member in type_.args:
                self._check_annotation_names(member, node)
            return
        if type_.name not in _ANNOTATION_NAMES and type_.name not in self._classes:
            self._error(
                UNDEFINED_NAME,
                f"undefined type {type_.name!r} in annotation",
                node,
            )
            return
        for member in type_.args:
            self._check_annotation_names(member, node)

    def _default_text(self, node: py_ast.AST | None) -> str | None:
        if node is None:
            return None
        try:
            text = py_ast.unparse(node).strip()
        except Exception:  # pragma: no cover - unparse is best effort
            return "..."
        return text or "..."

    def _signature(
        self, node: py_ast.FunctionDef, *, is_method: bool
    ) -> FunctionSignature:
        """Build the signature for ``node``, reporting missing annotations."""
        params: list[Parameter] = []
        args = node.args
        positional = list(args.posonlyargs) + list(args.args)
        defaults: list[py_ast.expr | None] = [None] * (
            len(positional) - len(args.defaults)
        ) + list(args.defaults)
        decorators = self._decorator_names(node)
        # A static method has no receiver, so its first parameter is an ordinary
        # one: ``Money.cents_of(5)`` passes ``5`` to ``cents`` rather than to an
        # implicit ``self``.
        bound = is_method and "staticmethod" not in decorators

        for index, (argument, default) in enumerate(zip(positional, defaults)):
            kind = "positional_only" if index < len(args.posonlyargs) else "positional"
            if bound and index == 0 and argument.arg in ("self", "cls"):
                params.append(Parameter(argument.arg, None, None, kind))
                continue
            declared = self._annotation(argument.annotation, argument.arg)
            if argument.annotation is None:
                self._missing(
                    f"parameter {argument.arg!r} of {node.name!r} needs a type "
                    "annotation (or Any)",
                    argument,
                )
            params.append(
                Parameter(argument.arg, declared, self._default_text(default), kind)
            )

        for argument, default in zip(args.kwonlyargs, args.kw_defaults):
            declared = self._annotation(argument.annotation, argument.arg)
            if argument.annotation is None:
                self._missing(
                    f"parameter {argument.arg!r} of {node.name!r} needs a type "
                    "annotation (or Any)",
                    argument,
                )
            params.append(
                Parameter(
                    argument.arg, declared, self._default_text(default), "keyword_only"
                )
            )

        for argument, kind in (
            (args.vararg, "var_positional"),
            (args.kwarg, "var_keyword"),
        ):
            if argument is None:
                continue
            declared = self._annotation(argument.annotation, argument.arg)
            if argument.annotation is None:
                self._missing(
                    f"parameter {argument.arg!r} of {node.name!r} needs a type "
                    "annotation (or Any)",
                    argument,
                )
            params.append(Parameter(argument.arg, declared, None, kind))

        returns = self._annotation(node.returns, node.name)
        if is_method:
            decorators = []
        native = self._native_decorator(decorators)
        if node.returns is None:
            if native == TACTIC_DECORATOR:
                # A tactic may return the payload it grows the next state from
                # (or an explicit ``State``): the decorator supplies the type.
                returns = _TACTIC_BODY_RETURNS
            elif native == INVARIANT_DECORATOR:
                returns = _INVARIANT_RETURNS
            else:
                self._missing(
                    f"function {node.name!r} needs a return type annotation (or Any)",
                    node,
                )
        if native is not None:
            self._check_native_decorator(node, native, returns, params)

        return FunctionSignature(
            name=node.name,
            params=tuple(params),
            returns=returns,
            lineno=node.lineno,
            is_method=bound,
        )

    def _decorator_names(self, node: py_ast.AST) -> list[str]:
        """Return the bare names of the decorators applied to ``node``."""
        names: list[str] = []
        for decorator in getattr(node, "decorator_list", ()) or ():
            target = decorator.func if isinstance(decorator, py_ast.Call) else decorator
            if isinstance(target, py_ast.Name):
                names.append(target.id)
            elif isinstance(target, py_ast.Attribute):
                names.append(target.attr)
        return names

    def _native_decorator(self, decorators: Sequence[str]) -> str | None:
        """Return the native decorator among ``decorators``, if any."""
        for name in decorators:
            if name in (TACTIC_DECORATOR, INVARIANT_DECORATOR):
                return name
        return None

    def _check_native_decorator(
        self,
        node: py_ast.FunctionDef,
        native: str,
        returns: VerityType,
        params: Sequence[Parameter],
    ) -> None:
        """Validate the signature a native decorator is applied to."""
        declared = sum(
            1
            for param in params
            if param.kind in ("positional", "positional_only")
        )
        if native == TACTIC_DECORATOR:
            if declared < 1:
                self._error(
                    DECORATOR_MISMATCH,
                    f"@tactic function {node.name!r} needs the State it grows from",
                    node,
                )
            return
        if declared != 1:
            self._error(
                DECORATOR_MISMATCH,
                f"@invariant predicate {node.name!r} takes exactly one State "
                f"parameter, got {declared}",
                node,
            )
        if not _INVARIANT_RETURNS.accepts(returns):
            self._error(
                DECORATOR_MISMATCH,
                f"@invariant predicate {node.name!r} must return bool, Violation "
                f"or None, got {returns}",
                node,
            )

    # -------------------------------------------------------------- functions

    def _check_function(
        self,
        node: py_ast.FunctionDef,
        *,
        class_name: str | None = None,
        signature: FunctionSignature | None = None,
    ) -> None:
        if signature is None:
            if class_name is not None:
                owner = self._classes.get(class_name)
                signature = owner.method(node.name) if owner is not None else None
            else:
                signature = self._functions.get(node.name)
        if signature is None:
            signature = FunctionSignature(name=node.name, lineno=node.lineno)

        scope = dict(self._globals)
        for parameter in signature.params:
            if (
                class_name is not None
                and parameter.name in ("self", "cls")
                and parameter.type is None
            ):
                scope[parameter.name] = VerityType(class_name)
            else:
                scope[parameter.name] = parameter.type or ANY

        expected = signature.returns if signature.returns is not None else ANY
        self._returns.append(expected)
        # ``super()`` resolves against the class whose body declares the method
        # being checked, exactly like the VM's frame-level lookup.
        owner = class_name if class_name is not None and signature.is_method else None
        if owner is not None:
            self._class_stack.append(owner)
        try:
            self._block(node.body, scope)
        finally:
            if owner is not None:
                self._class_stack.pop()
            self._returns.pop()

        if (
            signature.returns is not None
            and not expected.is_any
            and not expected.is_none
            and not self._terminates(node.body)
        ):
            self._error(
                MISSING_RETURN,
                f"function {node.name!r} can finish without returning a "
                f"{expected} value",
                node,
            )

    def _terminates(self, body: Sequence[py_ast.stmt]) -> bool:
        """``True`` when ``body`` can never fall through."""
        if not body:
            return False
        last = body[-1]
        if isinstance(last, (py_ast.Return, py_ast.Raise)):
            return True
        if isinstance(last, py_ast.If) and last.orelse:
            return self._terminates(last.body) and self._terminates(last.orelse)
        if (
            isinstance(last, py_ast.While)
            and isinstance(last.test, py_ast.Constant)
            and last.test.value is True
        ):
            # ``while True:`` runs forever unless a ``break`` inside it reaches
            # the loop, so the body cannot fall through on its own.
            return not self._breaks(last)
        return False

    def _breaks(self, node: py_ast.AST) -> bool:
        """``True`` when ``node`` holds a ``break`` that leaves its own loop."""
        pending: list[py_ast.AST] = [node]
        while pending:
            current = pending.pop()
            for child in py_ast.iter_child_nodes(current):
                if isinstance(child, py_ast.Break):
                    return True
                if isinstance(child, (py_ast.While, py_ast.For)):
                    # A nested loop owns its own ``break`` statements.
                    continue
                pending.append(child)
        return False

    # ------------------------------------------------------------- statements

    def _block(
        self,
        body: Sequence[py_ast.stmt],
        scope: dict[str, VerityType],
        *,
        module_level: bool = False,
    ) -> None:
        for statement in body:
            self._statement(statement, scope, module_level=module_level)


    def _statement(
        self,
        node: py_ast.stmt,
        scope: dict[str, VerityType],
        *,
        module_level: bool = False,
    ) -> None:
        if isinstance(node, py_ast.FunctionDef):
            signature = self._signature(node, is_method=False)
            scope[node.name] = ANY
            if id(node) not in self._registered:
                self._check_function(node, signature=signature)
        elif isinstance(node, py_ast.AsyncFunctionDef):
            self._unsupported(
                node, "async functions are outside the verifiable subset"
            )
        elif isinstance(node, py_ast.ClassDef):
            if not module_level:
                self._unsupported(
                    node, "nested classes are outside the verifiable subset"
                )
        elif isinstance(node, py_ast.AnnAssign):
            self._ann_assign(node, scope, module_level=module_level)
        elif isinstance(node, py_ast.Assign):
            self._assign(node, scope)
        elif isinstance(node, py_ast.AugAssign):
            self._aug_assign(node, scope)
        elif isinstance(node, py_ast.Return):
            self._return(node, scope)
        elif isinstance(node, py_ast.If):
            self._if(node, scope, module_level=module_level)
        elif isinstance(node, py_ast.While):
            self._while(node, scope)
        elif isinstance(node, py_ast.For):
            self._for(node, scope)
        elif isinstance(node, py_ast.Expr):
            self._infer(node.value, scope)
        elif isinstance(node, py_ast.Raise):
            if node.exc is not None:
                self._infer(node.exc, scope)
            if node.cause is not None:
                self._infer(node.cause, scope)
        elif isinstance(node, py_ast.Assert):
            self._condition(node.test, scope, "assert")
            if node.msg is not None:
                self._infer(node.msg, scope)
        elif isinstance(node, py_ast.Delete):
            for target in node.targets:
                if isinstance(target, py_ast.Name):
                    if target.id not in scope:
                        self._error(
                            UNDEFINED_NAME,
                            f"cannot delete undefined name {target.id!r}",
                            target,
                        )
                else:
                    self._infer(target, scope)
        elif isinstance(node, (py_ast.Import, py_ast.ImportFrom)):
            for name in self._imported_names(node):
                scope[name] = ANY
        elif isinstance(node, (py_ast.Pass, py_ast.Break, py_ast.Continue)) or isinstance(node, (py_ast.Global, py_ast.Nonlocal)):
            return
        elif isinstance(node, py_ast.With):
            self._with_block(node, scope, module_level=module_level)
        elif isinstance(node, py_ast.AsyncWith):
            self._unsupported(
                node, "`async with` blocks are outside the verifiable subset"
            )
        elif isinstance(node, (py_ast.Try, py_ast.TryStar)):
            self._unsupported(
                node, "`try` blocks are outside the verifiable subset"
            )
        elif isinstance(node, py_ast.AsyncFor):
            self._unsupported(
                node, "`async for` loops are outside the verifiable subset"
            )
        elif isinstance(node, py_ast.Match):
            self._unsupported(
                node, "`match` statements are outside the verifiable subset"
            )
        else:
            self._unsupported(
                node, f"{type(node).__name__} statements are not supported"
            )

    # ------------------------------------------------------------ assignment

    def _ann_assign(
        self,
        node: py_ast.AnnAssign,
        scope: dict[str, VerityType],
        *,
        module_level: bool = False,
    ) -> None:
        declared = self._annotation(node.annotation, "annotation")
        actual = self._infer(node.value, scope) if node.value is not None else None
        target = node.target

        if isinstance(target, py_ast.Name):
            if (
                declared is not None
                and actual is not None
                and not self._is_assignable(declared, actual)
            ):
                self._error(
                    ASSIGNMENT_MISMATCH,
                    f"{target.id!r} is declared as {declared} but assigned {actual}",
                    target,
                )
            scope[target.id] = declared or actual or ANY
            if module_level:
                self._variables.setdefault(target.id, Parameter(target.id, declared))
        elif isinstance(target, py_ast.Attribute):
            owner = self._infer(target.value, scope)
            field = self._field_type(owner, target.attr, target)
            expected = declared if declared is not None else field
            if (
                expected is not None
                and actual is not None
                and not self._is_assignable(expected, actual)
            ):
                self._error(
                    ASSIGNMENT_MISMATCH,
                    f"{target.attr!r} is declared as {expected} but assigned {actual}",
                    target,
                )
        else:
            self._bind_target(target, actual or ANY, scope)

    def _assign(self, node: py_ast.Assign, scope: dict[str, VerityType]) -> None:
        actual = self._infer(node.value, scope)
        for target in node.targets:
            self._bind_target(target, actual, scope)

    def _bind_target(
        self, target: py_ast.AST, actual: VerityType, scope: dict[str, VerityType]
    ) -> None:
        """Bind ``target`` to ``actual``, reporting incompatible rebindings."""
        if isinstance(target, py_ast.Name):
            name = target.id
            if name in self._functions or name in self._classes:
                self._error(
                    REDEFINITION_MISMATCH,
                    f"cannot rebind function or class {name!r} as a value",
                    target,
                )
                return
            existing = scope.get(name)
            if existing is None or existing.is_any:
                scope[name] = actual
                return
            if actual.is_any:
                return
            if not self._is_assignable(existing, actual):
                self._error(
                    REDEFINITION_MISMATCH,
                    f"{name!r} is already {existing}; cannot assign {actual}",
                    target,
                )
        elif isinstance(target, py_ast.Attribute):
            owner = self._infer(target.value, scope)
            field = self._field_type(owner, target.attr, target)
            if (
                field is not None
                and not actual.is_any
                and not self._is_assignable(field, actual)
            ):
                self._error(
                    ASSIGNMENT_MISMATCH,
                    f"{target.attr!r} is declared as {field} but assigned {actual}",
                    target,
                )
        elif isinstance(target, py_ast.Subscript):
            expected = self._subscript_slot(
                self._infer(target.value, scope), target, scope
            )
            if (
                expected is not None
                and not actual.is_any
                and not expected.accepts(actual)
            ):
                self._error(
                    ASSIGNMENT_MISMATCH,
                    f"item expects {expected} but assigned {actual}",
                    target,
                )
        elif isinstance(target, (py_ast.Tuple, py_ast.List)):
            element = self._unpack_element(actual)
            for item in target.elts:
                self._bind_target(item, element, scope)
        elif isinstance(target, py_ast.Starred):
            self._bind_target(target.value, LIST, scope)

    def _unpack_element(self, value_type: VerityType) -> VerityType:
        if value_type.is_any:
            return ANY
        if value_type.is_union:
            members = [self._unpack_element(member) for member in value_type.args]
            return union_of(members) if members else ANY
        if value_type.name in ("list", "tuple", "set") and value_type.args:
            return value_type.args[0]
        return ANY

    def _aug_assign(self, node: py_ast.AugAssign, scope: dict[str, VerityType]) -> None:
        target_type = self._infer(node.target, scope)
        value_type = self._infer(node.value, scope)
        result = self._apply_binary(node.op, target_type, value_type, node)
        if not target_type.is_any and not target_type.accepts(result):
            self._error(
                REDEFINITION_MISMATCH,
                f"augmented assignment would change {target_type} into {result}",
                node,
            )

    def _return(self, node: py_ast.Return, scope: dict[str, VerityType]) -> None:
        expected = self._returns[-1] if self._returns else ANY
        actual = NONE if node.value is None else self._infer(node.value, scope)
        if not self._is_assignable(expected, actual):
            self._error(
                RETURN_MISMATCH,
                f"function declares {expected} but returns {actual}",
                node,
            )

    # ----------------------------------------------------------- control flow

    def _condition(
        self, node: py_ast.expr, scope: dict[str, VerityType], kind: str
    ) -> None:
        actual = self._infer(node, scope)
        # ``Option`` / ``Result`` implement ``__bool__``, so ``if opt:`` is the
        # idiomatic presence test and needs no comparison.
        if actual.is_adt:
            return
        if not actual.is_any and not BOOL.accepts(actual):
            self._error(
                CONDITION_NOT_BOOL,
                f"{kind} condition must be bool, got {actual}",
                node,
            )

    def _if(
        self,
        node: py_ast.If,
        scope: dict[str, VerityType],
        *,
        module_level: bool = False,
    ) -> None:
        self._condition(node.test, scope, "if")
        base = dict(scope)
        then_scope = dict(base)
        self._block(node.body, then_scope)
        else_scope = dict(base)
        self._block(node.orelse, else_scope)
        merged = self._merge(base, then_scope, else_scope)
        scope.clear()
        scope.update(merged)

    def _while(self, node: py_ast.While, scope: dict[str, VerityType]) -> None:
        self._condition(node.test, scope, "while")
        base = dict(scope)
        body_scope = dict(base)
        self._block(node.body, body_scope)
        self._block(node.orelse, body_scope)
        merged = self._merge_optional(base, body_scope)
        scope.clear()
        scope.update(merged)

    def _for(self, node: py_ast.For, scope: dict[str, VerityType]) -> None:
        iterable = self._infer(node.iter, scope)
        element = self._iterable_element(iterable, node.iter)
        base = dict(scope)
        body_scope = dict(base)
        self._bind_target(node.target, element, body_scope)
        self._block(node.body, body_scope)
        self._block(node.orelse, body_scope)
        merged = self._merge_optional(base, body_scope)
        scope.clear()
        scope.update(merged)

    # --------------------------------------------------------------- scoping

    def _with_block(
        self,
        node: py_ast.With,
        scope: dict[str, VerityType],
        *,
        module_level: bool = False,
    ) -> None:
        """Check a ``with verification_scope(...)`` block.

        Only the native scope helper is verifiable: any other context manager
        has effects the checker cannot model.
        """
        for item in node.items:
            self._scope_item(item, scope)
        self._block(node.body, scope, module_level=module_level)

    def _scope_item(
        self, item: py_ast.withitem, scope: dict[str, VerityType]
    ) -> None:
        """Validate one ``with`` item and bind its optional target."""
        context = item.context_expr
        if not (
            isinstance(context, py_ast.Call)
            and self._named(context.func, VERIFICATION_SCOPE)
        ):
            self._unsupported(
                context, "only `with verification_scope(...)` blocks are verifiable"
            )
            self._infer(context, scope)
            if item.optional_vars is not None:
                if isinstance(item.optional_vars, py_ast.Name):
                    # Python still binds the target, so avoid cascading errors.
                    scope[item.optional_vars.id] = ANY
                else:
                    self._infer(item.optional_vars, scope)
            return

        self._check_scope_call(context, scope)
        if item.optional_vars is None:
            return
        if not isinstance(item.optional_vars, py_ast.Name):
            self._unsupported(
                item.optional_vars, "verification_scope() binds a single name"
            )
            self._infer(item.optional_vars, scope)
            return
        scope[item.optional_vars.id] = ANY

    def _check_scope_call(
        self, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> None:
        """Validate the arguments of a ``verification_scope(...)`` call."""
        allowed = ("invariants", "strict", "name")
        for keyword in call.keywords:
            if keyword.arg is not None and keyword.arg not in allowed:
                self._error(
                    ARITY_MISMATCH,
                    f"verification_scope() got an unexpected keyword argument "
                    f"{keyword.arg!r}",
                    keyword.value,
                )
        if len(call.args) > 1:
            self._error(
                ARITY_MISMATCH,
                f"verification_scope() takes at most 1 positional argument but "
                f"{len(call.args)} were given",
                call,
            )
        self._infer_arguments(call, scope)

    def _named(self, node: py_ast.AST, name: str) -> bool:
        """``True`` when ``node`` spells out ``name`` (``f`` or ``mod.f``)."""
        if isinstance(node, py_ast.Name):
            return node.id == name
        if isinstance(node, py_ast.Attribute):
            return node.attr == name
        return False

    def _merge(
        self,
        base: dict[str, VerityType],
        left: dict[str, VerityType],
        right: dict[str, VerityType],
    ) -> dict[str, VerityType]:
        """Merge two branch scopes into their least upper bound."""
        merged = dict(base)
        for name in set(left) | set(right):
            left_type = left.get(name)
            right_type = right.get(name)
            if left_type is None and right_type is None:
                merged.pop(name, None)
            elif left_type is None:
                merged[name] = right_type
            elif right_type is None:
                merged[name] = left_type
            else:
                merged[name] = union_of([left_type, right_type])
        return merged

    def _merge_optional(
        self, base: dict[str, VerityType], body: dict[str, VerityType]
    ) -> dict[str, VerityType]:
        """Merge a possibly-not-executed ``body`` scope into ``base``."""
        merged = dict(body)
        for name, type_ in base.items():
            if name in body:
                merged[name] = union_of([type_, body[name]])
            else:
                merged[name] = type_
        return merged

    # ------------------------------------------------------------ expressions

    def _infer(self, node: py_ast.AST, scope: dict[str, VerityType]) -> VerityType:
        """Infer the type of ``node``, reporting any problems found."""
        if isinstance(node, py_ast.Constant):
            return literal_type(node.value)

        if isinstance(node, py_ast.Name):
            return self._name_type(node, scope)

        if isinstance(node, (py_ast.List, py_ast.Tuple)):
            return self._sequence_type(node.elts, scope, "list")
        if isinstance(node, py_ast.Set):
            return self._sequence_type(node.elts, scope, "set")
        if isinstance(node, py_ast.Dict):
            return self._dict_type(node, scope)

        if isinstance(node, py_ast.BinOp):
            left = self._infer(node.left, scope)
            right = self._infer(node.right, scope)
            return self._apply_binary(node.op, left, right, node)

        if isinstance(node, py_ast.UnaryOp):
            return self._apply_unary(node, scope)

        if isinstance(node, py_ast.BoolOp):
            for value in node.values:
                self._condition(value, scope, "boolean operator")
            return BOOL

        if isinstance(node, py_ast.Compare):
            self._infer(node.left, scope)
            for comparator in node.comparators:
                self._infer(comparator, scope)
            return BOOL

        if isinstance(node, py_ast.Call):
            return self._call(node, scope)

        if isinstance(node, py_ast.Attribute):
            return self._attribute(
                self._infer(node.value, scope), node.attr, node, scope
            )

        if isinstance(node, py_ast.Subscript):
            return self._subscript(node, scope)

        if isinstance(node, py_ast.IfExp):
            self._condition(node.test, scope, "conditional expression")
            return union_of(
                [self._infer(node.body, scope), self._infer(node.orelse, scope)]
            )

        if isinstance(node, py_ast.JoinedStr):
            for value in node.values:
                self._infer(value, scope)
            return STR

        if isinstance(node, py_ast.FormattedValue):
            self._infer(node.value, scope)
            if node.format_spec is not None:
                self._infer(node.format_spec, scope)
            return STR

        if isinstance(node, py_ast.Starred):
            return self._infer(node.value, scope)

        if isinstance(
            node,
            (py_ast.ListComp, py_ast.SetComp, py_ast.DictComp, py_ast.GeneratorExp),
        ):
            self._unsupported(
                node, "comprehensions are outside the verifiable subset"
            )
            return ANY

        if isinstance(node, py_ast.Lambda):
            self._unsupported(
                node, "lambda expressions are outside the verifiable subset"
            )
            return ANY

        if isinstance(node, (py_ast.Await, py_ast.Yield, py_ast.YieldFrom)):
            self._unsupported(
                node, f"{type(node).__name__} expressions are not supported"
            )
            return ANY

        if isinstance(node, py_ast.NamedExpr):
            self._unsupported(
                node, "assignment expressions are outside the verifiable subset"
            )
            return ANY

        if isinstance(node, py_ast.Slice):
            for part in (node.lower, node.upper, node.step):
                if part is not None:
                    self._infer(part, scope)
            return ANY

        self._unsupported(
            node, f"{type(node).__name__} expressions are not supported"
        )
        return ANY

    def _name_type(self, node: py_ast.Name, scope: dict[str, VerityType]) -> VerityType:
        if node.id in scope:
            return scope[node.id]
        if hasattr(builtins, node.id):
            return ANY
        self._error(UNDEFINED_NAME, f"undefined name {node.id!r}", node)
        return ANY

    def _sequence_type(
        self, elements: Iterable[py_ast.AST], scope: dict[str, VerityType], kind: str
    ) -> VerityType:
        types = [self._infer(element, scope) for element in elements]
        if not types:
            return VerityType(kind)
        return VerityType(kind, (union_of(types),))

    def _dict_type(self, node: py_ast.Dict, scope: dict[str, VerityType]) -> VerityType:
        key_types: list[VerityType] = []
        value_types: list[VerityType] = []
        for key, value in zip(node.keys, node.values):
            if key is not None:
                key_types.append(self._infer(key, scope))
            value_types.append(self._infer(value, scope))
        if not key_types and not value_types:
            return DICT
        key_type = union_of(key_types) if key_types else ANY
        value_type = union_of(value_types) if value_types else ANY
        return VerityType("dict", (key_type, value_type))


    def _apply_unary(self, node: py_ast.UnaryOp, scope: dict[str, VerityType]) -> VerityType:
        operand = self._infer(node.operand, scope)
        if isinstance(node.op, py_ast.Not):
            return BOOL
        if operand.is_any:
            return ANY
        if isinstance(node.op, (py_ast.USub, py_ast.UAdd)):
            if operand.name in ("int", "float"):
                return operand
            self._error(
                OPERATOR_MISMATCH,
                f"cannot apply unary {type(node.op).__name__} to {operand}",
                node,
            )
            return ANY
        if isinstance(node.op, py_ast.Invert):
            if operand.name == "int":
                return INT
            self._error(OPERATOR_MISMATCH, f"cannot apply ~ to {operand}", node)
            return ANY
        self._error(
            OPERATOR_MISMATCH,
            f"unsupported unary operator {type(node.op).__name__}",
            node,
        )
        return ANY

    def _apply_binary(
        self,
        op: py_ast.operator,
        left: VerityType,
        right: VerityType,
        node: py_ast.AST,
    ) -> VerityType:
        if left.is_any or right.is_any:
            return ANY

        numeric = ("int", "float")
        if isinstance(op, py_ast.Add):
            if left.name == right.name == "str":
                return STR
            if left.name == right.name == "list":
                members: list[VerityType] = []
                if left.args:
                    members.append(left.args[0])
                if right.args:
                    members.append(right.args[0])
                if not members:
                    return LIST
                return VerityType("list", (union_of(members),))
            if left.name in numeric and right.name in numeric:
                if "float" in (left.name, right.name):
                    return FLOAT
                return INT
            return self._operator_error(op, left, right, node)

        if isinstance(op, (py_ast.Sub, py_ast.Mult, py_ast.Div, py_ast.FloorDiv)):
            if isinstance(op, py_ast.Mult):
                if left.name == "str" and right.name == "int":
                    return STR
                if right.name == "str" and left.name == "int":
                    return STR
                if left.name == "list" and right.name == "int":
                    return left
            if left.name in numeric and right.name in numeric:
                if isinstance(op, py_ast.Div) or "float" in (left.name, right.name):
                    return FLOAT
                return INT
            return self._operator_error(op, left, right, node)

        if isinstance(op, py_ast.Mod):
            if left.name == "str":
                return STR
            if left.name in numeric and right.name in numeric:
                if "float" in (left.name, right.name):
                    return FLOAT
                return INT
            return self._operator_error(op, left, right, node)

        if isinstance(op, py_ast.Pow):
            if left.name in numeric and right.name in numeric:
                return FLOAT if "float" in (left.name, right.name) else INT
            return self._operator_error(op, left, right, node)

        if isinstance(op, (py_ast.BitOr, py_ast.BitAnd, py_ast.BitXor)):
            if left.name == right.name == "int":
                return INT
            if isinstance(op, py_ast.BitOr) and left.name in ("set", "dict"):
                return left
            return self._operator_error(op, left, right, node)

        if isinstance(op, (py_ast.LShift, py_ast.RShift)):
            if left.name == "int" and right.name == "int":
                return INT
            return self._operator_error(op, left, right, node)

        return self._operator_error(op, left, right, node)

    def _operator_error(
        self, op: py_ast.operator, left: VerityType, right: VerityType, node: py_ast.AST
    ) -> VerityType:
        symbol = {
            "Add": "+",
            "Sub": "-",
            "Mult": "*",
            "Div": "/",
            "FloorDiv": "//",
            "Mod": "%",
            "Pow": "**",
            "BitOr": "|",
            "BitAnd": "&",
            "BitXor": "^",
            "LShift": "<<",
            "RShift": ">>",
            "MatMult": "@",
        }.get(type(op).__name__, type(op).__name__)
        self._error(
            OPERATOR_MISMATCH,
            f"cannot apply {symbol} to {left} and {right}",
            node,
        )
        return ANY



    # ---------------------------------------------------------------- calls

    def _call(self, node: py_ast.Call, scope: dict[str, VerityType]) -> VerityType:
        func = node.func

        if isinstance(func, py_ast.Name):
            name = func.id
            if name == "super":
                return self._bare_super(node, scope)
            if name in _BUILTIN_CALLS:
                return self._builtin_call(name, node, scope)
            signature = self._functions.get(name)
            if signature is not None:
                result = self._signature_call(signature, node, scope, label=name)
                # A ``@tactic`` wrapper always grows a ``State`` from its parent.
                return VerityType(STATE) if name in self._tactics else result
            owner = self._classes.get(name)
            if owner is not None:
                return self._construct(owner, node, scope)
            if name in _ADT_CONSTRUCTORS or name == "Nothing":
                return self._adt_constructor(name, node, scope)
            if name in scope:
                self._infer(func, scope)
                self._infer_arguments(node, scope)
                return ANY
            self._error(UNDEFINED_NAME, f"undefined function {name!r}", func)
            self._infer_arguments(node, scope)
            return ANY

        if isinstance(func, py_ast.Attribute):
            if self._is_super_receiver(func.value):
                return self._super_call(func, node, scope)
            target = func.value
            if isinstance(target, py_ast.Name) and target.id in self._classes:
                return self._class_member_call(target.id, func.attr, node, scope)
            owner_type = self._infer(func.value, scope)
            return self._method_call(owner_type, func.attr, node, scope)

        self._infer(func, scope)
        self._infer_arguments(node, scope)
        return ANY

    @staticmethod
    def _is_super_receiver(node: py_ast.AST) -> bool:
        """``True`` for the ``super()`` of ``super().method(...)``."""
        return (
            isinstance(node, py_ast.Call)
            and isinstance(node.func, py_ast.Name)
            and node.func.id == "super"
            and not node.args
            and not node.keywords
        )

    def _bare_super(self, node: py_ast.Call, scope: dict[str, VerityType]) -> VerityType:
        """Report a ``super()`` that is not the receiver of a method call."""
        self._infer_arguments(node, scope)
        if node.args or node.keywords:
            self._unsupported(
                node,
                "only the zero-argument super() is verifiable; call the base "
                "method through the class, Base.method(self, ...)",
            )
        else:
            self._unsupported(
                node,
                "super() is verifiable only as the receiver of a call, "
                "super().method(...)",
            )
        return ANY

    def _super_call(
        self, func: py_ast.Attribute, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        """Check ``super().method(...)`` against the bases of the current class."""
        name = func.attr
        current = self._class_stack[-1] if self._class_stack else None
        if current is None:
            self._infer_arguments(call, scope)
            self._unsupported(call, "super() is verifiable only inside a method")
            return ANY
        # ``super()`` starts *after* the class that called it, exactly like
        # ``VeritySuper.lookup`` walks the MRO of the receiver.
        for base in self._mro(current)[1:]:
            method = base.method(name)
            if method is not None:
                return self._signature_call(
                    method,
                    call,
                    scope,
                    label=f"{current}.{name}",
                    skip_first=method.is_method,
                )
        self._error(
            UNKNOWN_ATTRIBUTE,
            f"no base of {current} declares a method {name!r}",
            call.func,
        )
        self._infer_arguments(call, scope)
        return ANY

    def _class_member_call(
        self, class_name: str, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        """Check ``Class.method(self, ...)``: a call that names its own receiver."""
        method = self._find_method(class_name, name)
        if method is None:
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{class_name} has no method {name!r}",
                call.func,
            )
            self._infer_arguments(call, scope)
            return ANY
        return self._signature_call(
            method, call, scope, label=f"{class_name}.{name}", skip_first=False
        )

    def _infer_arguments(
        self, node: py_ast.Call, scope: dict[str, VerityType]
    ) -> list[VerityType]:
        types = [self._infer(argument, scope) for argument in node.args]
        for keyword in node.keywords:
            types.append(self._infer(keyword.value, scope))
        return types

    def _signature_call(
        self,
        signature: FunctionSignature,
        call: py_ast.Call,
        scope: dict[str, VerityType],
        *,
        label: str,
        skip_first: bool = False,
    ) -> VerityType:
        """Check a call against ``signature`` and return its result type."""
        params = list(signature.params)
        if skip_first and params:
            params = params[1:]

        positional = [
            param
            for param in params
            if param.kind in ("positional", "positional_only")
        ]
        var_positional = next(
            (param for param in params if param.kind == "var_positional"), None
        )
        var_keyword = next(
            (param for param in params if param.kind == "var_keyword"), None
        )

        arguments = list(call.args)
        if any(isinstance(argument, py_ast.Starred) for argument in arguments):
            self._infer_arguments(call, scope)
            return signature.returns if signature.returns is not None else ANY

        if len(arguments) > len(positional):
            if var_positional is None:
                self._error(
                    ARITY_MISMATCH,
                    f"{label}() takes {len(positional)} positional argument(s) "
                    f"but {len(arguments)} were given",
                    call,
                )
            for extra in arguments[len(positional) :]:
                self._infer(extra, scope)
            arguments = arguments[: len(positional)]

        bound: list[tuple[Parameter, py_ast.expr]] = list(
            zip(positional[: len(arguments)], arguments)
        )
        seen = {param.name for param, _ in bound}

        for keyword in call.keywords:
            if keyword.arg is None:
                self._infer(keyword.value, scope)
                continue
            param = next(
                (item for item in params if item.name == keyword.arg), None
            )
            if param is None:
                if var_keyword is None:
                    self._error(
                        ARITY_MISMATCH,
                        f"{label}() got an unexpected keyword argument "
                        f"{keyword.arg!r}",
                        keyword.value,
                    )
                else:
                    self._infer(keyword.value, scope)
                continue
            if param.kind == "positional_only":
                self._error(
                    ARITY_MISMATCH,
                    f"{label}() does not accept {param.name!r} as a keyword",
                    keyword.value,
                )
                continue
            if param.name in seen:
                self._error(
                    ARITY_MISMATCH,
                    f"{label}() got multiple values for argument {param.name!r}",
                    keyword.value,
                )
                continue
            seen.add(param.name)
            bound.append((param, keyword.value))

        for param in params:
            if param.kind in ("var_positional", "var_keyword"):
                continue
            if param.required and param.name not in seen:
                self._error(
                    ARITY_MISMATCH,
                    f"{label}() is missing required argument {param.name!r}",
                    call,
                )

        for param, argument in bound:
            actual = self._infer(argument, scope)
            if param.type is not None and not self._is_assignable(param.type, actual):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() argument {param.name!r} expects {param.type}, "
                    f"got {actual}",
                    argument,
                )

        return signature.returns if signature.returns is not None else ANY

    def _construct(
        self, owner: ClassSignature, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        # A class that declares no ``__init__`` runs the one it inherits.
        initialiser = self._find_method(owner.name, "__init__")
        if initialiser is None:
            if call.args or call.keywords:
                self._error(
                    ARITY_MISMATCH,
                    f"{owner.name}() takes no arguments",
                    call,
                )
                self._infer_arguments(call, scope)
        else:
            self._signature_call(
                initialiser,
                call,
                scope,
                label=owner.name,
                skip_first=initialiser.is_method,
            )
        return VerityType(owner.name)


    def _expect_positional(
        self,
        call: py_ast.Call,
        scope: dict[str, VerityType],
        label: str,
        minimum: int,
        maximum: int | None,
    ) -> list[VerityType]:
        types = [self._infer(argument, scope) for argument in call.args]
        for keyword in call.keywords:
            self._infer(keyword.value, scope)
        count = len(call.args)
        if count < minimum:
            self._error(
                ARITY_MISMATCH,
                f"{label}() expects at least {minimum} argument(s), got {count}",
                call,
            )
        elif maximum is not None and count > maximum:
            self._error(
                ARITY_MISMATCH,
                f"{label}() expects at most {maximum} argument(s), got {count}",
                call,
            )
        return types

    def _sized(self, type_: VerityType) -> bool:
        if type_.is_any:
            return True
        if type_.is_union:
            return all(self._sized(member) for member in type_.args)
        return type_.name in ("str", "list", "dict", "set", "tuple")

    def _convertible(self, name: str, type_: VerityType) -> bool:
        if type_.is_any or name in ("str", "bool"):
            return True
        if type_.is_union:
            return all(self._convertible(name, member) for member in type_.args)
        return type_.name in ("int", "float", "str", "bool")

    def _builtin_call(
        self, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        if name == "print":
            self._infer_arguments(call, scope)
            return NONE

        if name == "len":
            types = self._expect_positional(call, scope, "len", 1, 1)
            if len(types) == 1 and not self._sized(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"len() expects a sized value, got {types[0]}",
                    call.args[0],
                )
            return INT

        if name == "int":
            # `int(text, base)` reads digits in a radix, which is the one
            # conversion that takes a second argument; every other spelling of
            # int() shares the scalar branch below.
            types = self._expect_positional(call, scope, "int", 0, 2)
            if len(call.args) == 2:
                if not types[0].is_any and not STR.accepts(types[0]):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"int() with a base expects a str to parse, got {types[0]}",
                        call.args[0],
                    )
                if not types[1].is_any and not INT.accepts(types[1]):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"int() base must be an int, got {types[1]}",
                        call.args[1],
                    )
                return INT
            if types and not self._convertible("int", types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"int() cannot convert {types[0]}",
                    call.args[0],
                )
            return INT

        if name in _SCALARS:
            types = self._expect_positional(call, scope, name, 0, 1)
            if types and not self._convertible(name, types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{name}() cannot convert {types[0]}",
                    call.args[0],
                )
            return VerityType(name)


        if name == "abs":
            types = self._expect_positional(call, scope, "abs", 1, 1)
            if types:
                if types[0].is_any:
                    return ANY
                if types[0].name in ("int", "float"):
                    return types[0]
                self._error(
                    ARGUMENT_MISMATCH,
                    f"abs() expects a number, got {types[0]}",
                    call.args[0],
                )
            return ANY

        if name == "range":
            types = self._expect_positional(call, scope, "range", 1, 3)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not INT.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"range() expects int arguments, got {type_}",
                        argument,
                    )
            return VerityType("list", (INT,))

        if name in ("sorted", "reversed"):
            types = self._expect_positional(call, scope, name, 1, 1)
            if types:
                if types[0].is_any:
                    return ANY
                if types[0].name in ("list", "tuple", "set"):
                    if types[0].args:
                        return VerityType("list", (types[0].args[0],))
                    return LIST
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{name}() expects a sequence, got {types[0]}",
                    call.args[0],
                )
            return ANY

        if name == "sum":
            types = self._expect_positional(call, scope, "sum", 1, 2)
            if types and not types[0].is_any:
                if not (
                    types[0].name in ("list", "tuple")
                    and (not types[0].args or INT.accepts(types[0].args[0]))
                ):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"sum() expects a sequence of int, got {types[0]}",
                        call.args[0],
                    )
            return INT

        if name in ("min", "max"):
            types = self._expect_positional(call, scope, name, 1, None)
            if len(types) == 1 and types[0].name in ("list", "tuple"):
                if types[0].args:
                    return types[0].args[0]
                return ANY
            if len(types) > 1:
                return union_of(types)
            return ANY

        if name in _CONTAINERS:
            types = self._expect_positional(call, scope, name, 0, 1)
            if types:
                given = types[0]
                if given.is_any:
                    return VerityType(name)
                if given.name == name:
                    return given
                if name == "list" and given.name in ("tuple", "set", "str"):
                    if given.args:
                        return VerityType("list", (given.args[0],))
                    return LIST
                if name == "set" and given.name in ("list", "tuple"):
                    if given.args:
                        return VerityType("set", (given.args[0],))
                    return VerityType("set")
            return VerityType(name)

        if name == "enumerate":
            types = self._expect_positional(call, scope, "enumerate", 1, 2)
            element = ANY
            if types and types[0].name in ("list", "tuple") and types[0].args:
                element = types[0].args[0]
            return VerityType("list", (VerityType("tuple", (INT, element)),))

        if name == "isinstance":
            self._expect_positional(call, scope, "isinstance", 2, 2)
            return BOOL

        if name in ("all", "any"):
            self._expect_positional(call, scope, name, 1, 1)
            return BOOL

        if name in ("ord", "round"):
            self._expect_positional(call, scope, name, 1, 2)
            return INT

        if name in ("chr", "repr"):
            self._expect_positional(call, scope, name, 1, 1)
            return STR

        return self._host_builtin(name, call, scope)

    def _primitive_call(
        self,
        primitive: Primitive,
        call: py_ast.Call,
        scope: dict[str, VerityType],
        name: str,
    ) -> VerityType:
        """Check a call to one native primitive from :mod:`verity.primitives`."""
        types = self._expect_positional(
            call, scope, name, primitive.arity, primitive.arity
        )
        # A surplus argument has no declared parameter to compare against, and
        # the arity diagnostic above already covers it, so zip -- which stops at
        # the shortest sequence -- only ever pairs declared positions.
        for position, (argument, type_, expected) in enumerate(
            zip(call.args, types, primitive.parameters)
        ):
            if not expected.accepts(type_):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{name}() argument {position + 1} expects {expected}, "
                    f"got {type_}",
                    argument,
                )
        return primitive.returns

    def _host_builtin(
        self, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        """Check one host-service builtin (see ``verity.native.codegen_c``)."""
        primitive = NATIVE_PRIMITIVES.get(name)
        if primitive is not None:
            return self._primitive_call(primitive, call, scope, name)

        if name == "argc":
            self._expect_positional(call, scope, name, 0, 0)
            return INT

        if name == "argument":
            types = self._expect_positional(call, scope, name, 1, 1)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not INT.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"argument() expects an int index, got {type_}",
                        argument,
                    )
            return STR

        if name in ("read_text", "file_exists"):
            types = self._expect_positional(call, scope, name, 1, 1)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not STR.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"{name}() expects a str path, got {type_}",
                        argument,
                    )
            return STR if name == "read_text" else BOOL

        if name == "write_text":
            types = self._expect_positional(call, scope, name, 2, 2)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not STR.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"write_text() expects str arguments, got {type_}",
                        argument,
                    )
            return BOOL

        if name == "run_command":
            types = self._expect_positional(call, scope, name, 1, 1)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not STR.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"run_command() expects a str command, got {type_}",
                        argument,
                    )
            return INT

        if name == "print_error":
            self._expect_positional(call, scope, name, 1, 1)
            return NONE

        if name == "text_find":
            types = self._expect_positional(call, scope, name, 3, 3)
            for position, (argument, type_) in enumerate(zip(call.args, types)):
                expected = INT if position == 2 else STR
                if not type_.is_any and not expected.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"text_find() expects (str, str, int), got {type_}",
                        argument,
                    )
            return INT

        if name == "text_strip":
            types = self._expect_positional(call, scope, name, 1, 1)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not STR.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"text_strip() expects a str, got {type_}",
                        argument,
                    )
            return STR

        if name == "text_ord":
            self._expect_positional(call, scope, name, 1, 1)
            return INT

        if name == "env_var":
            self._expect_positional(call, scope, name, 1, 1)
            return STR

        if name == "exit_with":
            self._expect_positional(call, scope, name, 1, 1)
            return NONE

        self._infer_arguments(call, scope)
        return ANY


    # --------------------------------------------------------------- members

    def _is_assignable(self, expected: VerityType, actual: VerityType) -> bool:
        """``True`` when a value of type ``actual`` satisfies ``expected``.

        Besides the structural check, a subclass instance is a base instance:
        the VM resolves every attribute through the MRO, so a ``Child`` stands in
        wherever a parameter, a field or a return declares the ``Base``.
        """
        if expected.accepts(actual):
            return True
        return any(cls.name == expected.name for cls in self._mro(actual.name))

    def _mro(self, name: str) -> tuple[ClassSignature, ...]:
        """``name`` and the bases it inherits, in the VM's resolution order."""
        return class_mro(name, self._classes.values())

    def _find_field(self, class_name: str, name: str) -> Parameter | None:
        """Return field ``name`` of ``class_name`` or of a base it inherits."""
        for signature in self._mro(class_name):
            field = signature.field(name)
            if field is not None:
                return field
        return None

    def _find_method(self, class_name: str, name: str) -> FunctionSignature | None:
        """Return method ``name`` of ``class_name`` or of a base it inherits."""
        for signature in self._mro(class_name):
            method = signature.method(name)
            if method is not None:
                return method
        return None

    def _method_call(
        self,
        owner: VerityType,
        name: str,
        call: py_ast.Call,
        scope: dict[str, VerityType],
    ) -> VerityType:
        if owner.is_any:
            self._infer_arguments(call, scope)
            return ANY

        if owner.is_union:
            results = [
                self._method_call(member, name, call, scope)
                for member in owner.args
            ]
            return union_of(results)

        if owner.is_adt:
            return self._adt_method_call(owner, name, call, scope)

        owner_class = self._classes.get(owner.name)
        if owner_class is not None:
            method = self._find_method(owner.name, name)
            if method is None:
                if self._find_field(owner.name, name) is not None:
                    self._error(
                        UNKNOWN_ATTRIBUTE,
                        f"{name!r} is a field of {owner.name}, not a method",
                        call.func,
                    )
                else:
                    self._error(
                        UNKNOWN_ATTRIBUTE,
                        f"{owner.name} has no method {name!r}",
                        call.func,
                    )
                self._infer_arguments(call, scope)
                return ANY
            return self._signature_call(
                method,
                call,
                scope,
                label=f"{owner.name}.{name}",
                skip_first=method.is_method,
            )

        if owner.name in ("list", "dict", "str", "set", "tuple"):
            return self._container_method(owner, name, call, scope)

        if owner.name in ("int", "float", "bool"):
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{owner} has no method {name!r}",
                call.func,
            )
            self._infer_arguments(call, scope)
            return ANY

        self._infer_arguments(call, scope)
        return ANY

    def _attribute(
        self,
        owner: VerityType,
        name: str,
        node: py_ast.Attribute,
        scope: dict[str, VerityType],
    ) -> VerityType:
        if owner.is_any:
            return ANY

        if owner.is_union:
            return union_of(
                [self._attribute(member, name, node, scope) for member in owner.args]
            )

        if owner.is_adt:
            return self._adt_attribute(owner, name, node)

        owner_class = self._classes.get(owner.name)
        if owner_class is not None:
            field = self._find_field(owner.name, name)
            if field is not None:
                return field.type or ANY
            if self._find_method(owner.name, name) is not None:
                return ANY
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{owner.name} has no attribute {name!r}",
                node,
            )
            return ANY

        if owner.name in _SCALARS + _CONTAINERS:
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{owner} has no attribute {name!r}",
                node,
            )
        return ANY

    # ----------------------------------------------------------------- ADTs

    def _adt_owner(self, owner: VerityType) -> VerityType:
        """Normalise a bare/unit ADT so its members can be resolved."""
        if owner.is_nothing:
            return VerityType(OPTION, (ANY,))
        if not owner.args:
            if owner.is_option:
                return VerityType(OPTION, (ANY,))
            if owner.is_result:
                return VerityType(RESULT, (ANY, ANY))
        return owner

    def _adt_method_call(
        self,
        owner: VerityType,
        name: str,
        call: py_ast.Call,
        scope: dict[str, VerityType],
    ) -> VerityType:
        """Check a method call on ``Option[T]`` / ``Result[T, E]``."""
        adt = self._adt_owner(owner)
        payload = adt.payload_type or ANY
        table = OPTION_METHODS if adt.is_option else RESULT_METHODS
        span = table.get(name)
        if span is None:
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{adt} has no method {name!r}",
                call.func,
            )
            self._infer_arguments(call, scope)
            return ANY

        types = self._expect_positional(call, scope, f"{adt}.{name}", span[0], span[1])

        if adt.is_option:
            if name == "unwrap":
                return payload
            if name == "unwrap_or":
                return union_of([payload] + types[:1])
            # ``map(fn)`` needs callable types, which Verity does not model yet.
            return VerityType(OPTION, (ANY,))

        ok_type = adt.ok_type or ANY
        error_type = adt.error_type or ANY
        if name == "unwrap":
            return ok_type
        if name == "unwrap_error":
            return error_type
        if name == "unwrap_or":
            return union_of([ok_type] + types[:1])
        if name == "map":
            return VerityType(RESULT, (ANY, error_type))
        return VerityType(RESULT, (ok_type, ANY))

    def _adt_attribute(
        self, owner: VerityType, name: str, node: py_ast.AST
    ) -> VerityType:
        """Type of an ``Option`` / ``Result`` property access."""
        adt = self._adt_owner(owner)
        payload = adt.payload_type or ANY
        if adt.is_option:
            if name in OPTION_ATTRIBUTES:
                return payload if name == "value" else BOOL
        else:
            if name in RESULT_ATTRIBUTES:
                if name == "value":
                    return adt.ok_type or ANY
                if name == "error":
                    return adt.error_type or ANY
                return BOOL
        self._error(
            UNKNOWN_ATTRIBUTE,
            f"{adt} has no attribute {name!r}",
            node,
        )
        return ANY

    def _adt_constructor(
        self, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        """Type a ``Some`` / ``Nothing`` / ``Ok`` / ``Err`` construction."""
        types = self._infer_arguments(call, scope)
        if name == "Nothing":
            self._error(
                ARITY_MISMATCH,
                "Nothing is a value, not a constructor: write `Nothing` "
                "without parentheses",
                call,
            )
            return NOTHING

        count = len(call.args)
        if count != 1 or call.keywords:
            self._error(
                ARITY_MISMATCH,
                f"{name}() takes exactly 1 argument but {count} were given",
                call,
            )
        payload = types[0] if types else ANY
        if name == "Some":
            return option_of(payload)
        if name == "Ok":
            return result_of(payload, ANY)
        return result_of(ANY, payload)

    def _field_type(
        self, owner: VerityType, name: str, node: py_ast.AST
    ) -> VerityType | None:
        """Type of a field being assigned, reporting unknown attributes."""
        if owner.is_any:
            return None

        if owner.is_adt:
            self._error(
                ASSIGNMENT_MISMATCH,
                f"{owner} is immutable: algebraic data types cannot be mutated",
                node,
            )
            return None

        if owner.is_union:
            found = [
                self._field_type(member, name, node)
                for member in owner.args
                if member.name in self._classes
            ]
            found = [item for item in found if item is not None]
            return union_of(found) if found else None

        owner_class = self._classes.get(owner.name)
        if owner_class is None:
            return None

        field = self._find_field(owner.name, name)
        if field is not None:
            return field.type or ANY

        if self._find_method(owner.name, name) is not None:
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{name!r} is a method of {owner.name}, not a field",
                node,
            )
        else:
            self._error(
                UNKNOWN_ATTRIBUTE,
                f"{owner.name} has no attribute {name!r}",
                node,
            )
        return None


    # ------------------------------------------------------ builtin methods

    def _container_method(
        self,
        owner: VerityType,
        name: str,
        call: py_ast.Call,
        scope: dict[str, VerityType],
    ) -> VerityType:
        if owner.name == "str":
            return self._str_method(owner, name, call, scope)
        if owner.name == "list":
            return self._list_method(owner, name, call, scope)
        if owner.name == "tuple":
            return self._tuple_method(owner, name, call, scope)
        if owner.name == "dict":
            return self._dict_method(owner, name, call, scope)
        return self._set_method(owner, name, call, scope)

    def _str_method(
        self, owner: VerityType, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        label = f"str.{name}"

        if name in (
            "upper",
            "lower",
            "strip",
            "lstrip",
            "rstrip",
            "title",
            "capitalize",
            "casefold",
        ):
            self._expect_positional(call, scope, label, 0, 0)
            return STR

        if name == "splitlines":
            self._expect_positional(call, scope, label, 0, 0)
            return VerityType("list", (STR,))

        if name in ("split", "rsplit"):
            types = self._expect_positional(call, scope, label, 0, 1)
            if types and not types[0].is_any and not STR.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects str, got {types[0]}",
                    call.args[0],
                )
            return VerityType("list", (STR,))

        if name in ("isalpha", "isalnum", "isdigit", "isspace"):
            self._expect_positional(call, scope, label, 0, 0)
            return BOOL

        if name in ("startswith", "endswith"):
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not types[0].is_any and not STR.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects str, got {types[0]}",
                    call.args[0],
                )
            return BOOL

        if name in ("find", "rfind", "index", "rindex", "count"):
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not types[0].is_any and not STR.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects str, got {types[0]}",
                    call.args[0],
                )
            return INT

        if name == "join":
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not types[0].is_any:
                if not VerityType("list", (STR,)).accepts(types[0]):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"{label}() expects list[str], got {types[0]}",
                        call.args[0],
                    )
            return STR

        if name == "replace":
            types = self._expect_positional(call, scope, label, 2, 2)
            for argument, type_ in zip(call.args, types):
                if not type_.is_any and not STR.accepts(type_):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"{label}() expects str, got {type_}",
                        argument,
                    )
            return STR

        if name in ("format", "format_map"):
            self._infer_arguments(call, scope)
            return STR

        if name == "encode":
            self._expect_positional(call, scope, label, 0, 1)
            return ANY

        self._error(
            UNKNOWN_ATTRIBUTE, f"str has no method {name!r}", call.func
        )
        self._infer_arguments(call, scope)
        return ANY


    def _list_method(
        self, owner: VerityType, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        label = f"list.{name}"
        element = owner.element_type or ANY

        if name == "append":
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not element.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects {element}, got {types[0]}",
                    call.args[0],
                )
            return NONE

        if name == "extend":
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not types[0].is_any:
                if not VerityType("list", (element,)).accepts(types[0]):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"{label}() expects list[{element}], got {types[0]}",
                        call.args[0],
                    )
            return NONE

        if name == "pop":
            types = self._expect_positional(call, scope, label, 0, 1)
            if types and not types[0].is_any and not INT.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects int index, got {types[0]}",
                    call.args[0],
                )
            return element

        if name in ("index", "count"):
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not element.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects {element}, got {types[0]}",
                    call.args[0],
                )
            return INT

        if name == "insert":
            types = self._expect_positional(call, scope, label, 2, 2)
            if len(types) == 2:
                if not types[0].is_any and not INT.accepts(types[0]):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"{label}() expects int index, got {types[0]}",
                        call.args[0],
                    )
                if not element.accepts(types[1]):
                    self._error(
                        ARGUMENT_MISMATCH,
                        f"{label}() expects {element}, got {types[1]}",
                        call.args[1],
                    )
            return NONE

        if name == "remove":
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not element.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects {element}, got {types[0]}",
                    call.args[0],
                )
            return NONE

        if name in ("sort", "reverse", "clear"):
            self._expect_positional(call, scope, label, 0, 0)
            return NONE

        if name == "copy":
            self._expect_positional(call, scope, label, 0, 0)
            return owner

        self._error(
            UNKNOWN_ATTRIBUTE, f"list has no method {name!r}", call.func
        )
        self._infer_arguments(call, scope)
        return ANY

    def _tuple_method(
        self, owner: VerityType, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        """Check one method call on ``tuple[T, ...]``.

        A tuple has exactly the two read-only methods Python gives it,
        ``count`` and ``index``; every other list method mutates the sequence,
        so it is refused here rather than at the native lowering.  The item
        type is the union of the stored element types, which is the one element
        for the homogeneous spelling and every element for ``tuple[str, int]``.
        """
        label = f"tuple.{name}"
        element = self._item_type(owner)

        if name in ("index", "count"):
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not element.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects {element}, got {types[0]}",
                    call.args[0],
                )
            return INT

        self._error(
            UNKNOWN_ATTRIBUTE,
            f"{owner} has no method {name!r}; a tuple is immutable and only "
            "count() and index() read it",
            call.func,
        )
        self._infer_arguments(call, scope)
        return ANY


    def _dict_method(
        self, owner: VerityType, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        label = f"dict.{name}"
        key_type = owner.key_type or ANY
        value_type = owner.value_type or ANY

        if name in ("get", "pop"):
            types = self._expect_positional(call, scope, label, 1, 2)
            if types and not key_type.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects key {key_type}, got {types[0]}",
                    call.args[0],
                )
            if len(types) > 1:
                return union_of([value_type, types[1]])
            return value_type

        if name in ("keys", "values"):
            self._expect_positional(call, scope, label, 0, 0)
            if name == "keys":
                return VerityType("list", (key_type,))
            return VerityType("list", (value_type,))

        if name == "items":
            self._expect_positional(call, scope, label, 0, 0)
            return VerityType("list", (VerityType("tuple", (key_type, value_type)),))

        if name == "setdefault":
            types = self._expect_positional(call, scope, label, 1, 2)
            if types and not key_type.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects key {key_type}, got {types[0]}",
                    call.args[0],
                )
            if len(types) > 1 and not value_type.accepts(types[1]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects value {value_type}, got {types[1]}",
                    call.args[1],
                )
            return value_type

        if name == "update":
            self._infer_arguments(call, scope)
            return NONE

        if name == "copy":
            self._expect_positional(call, scope, label, 0, 0)
            return owner

        if name == "clear":
            self._expect_positional(call, scope, label, 0, 0)
            return NONE

        self._error(
            UNKNOWN_ATTRIBUTE, f"dict has no method {name!r}", call.func
        )
        self._infer_arguments(call, scope)
        return ANY

    def _set_method(
        self, owner: VerityType, name: str, call: py_ast.Call, scope: dict[str, VerityType]
    ) -> VerityType:
        label = f"set.{name}"
        element = owner.element_type or ANY

        if name in ("add", "discard", "remove"):
            types = self._expect_positional(call, scope, label, 1, 1)
            if types and not element.accepts(types[0]):
                self._error(
                    ARGUMENT_MISMATCH,
                    f"{label}() expects {element}, got {types[0]}",
                    call.args[0],
                )
            return NONE

        if name in ("union", "intersection", "difference", "symmetric_difference"):
            self._infer_arguments(call, scope)
            return owner

        if name in ("issubset", "issuperset", "isdisjoint"):
            self._infer_arguments(call, scope)
            return BOOL

        if name in ("clear", "update"):
            self._infer_arguments(call, scope)
            return NONE

        if name == "copy":
            self._expect_positional(call, scope, label, 0, 0)
            return owner

        self._error(
            UNKNOWN_ATTRIBUTE, f"set has no method {name!r}", call.func
        )
        self._infer_arguments(call, scope)
        return ANY


    # ------------------------------------------------------------ containers

    def _item_type(self, type_: VerityType) -> VerityType:
        """Element type stored in a ``list``, ``set`` or ``tuple``."""
        if type_.name in ("list", "set", "tuple") and type_.args:
            return union_of(list(type_.args))
        return ANY

    def _subscript(self, node: py_ast.Subscript, scope: dict[str, VerityType]) -> VerityType:
        container = self._infer(node.value, scope)
        index = node.slice

        if isinstance(index, py_ast.Slice):
            for part in (index.lower, index.upper, index.step):
                if part is not None:
                    self._infer(part, scope)
            if container.is_any:
                return ANY
            if container.is_union:
                return union_of(
                    [self._slice_type(member, node) for member in container.args]
                )
            return self._slice_type(container, node)

        key = self._infer(index, scope)
        return self._subscript_value(container, key, node)

    def _slice_type(self, container: VerityType, node: py_ast.AST) -> VerityType:
        if container.name in ("list", "tuple", "str"):
            return container
        self._error(ITEM_MISMATCH, f"{container} cannot be sliced", node)
        return ANY

    def _subscript_value(
        self, container: VerityType, key: VerityType, node: py_ast.AST
    ) -> VerityType:
        if container.is_any:
            return ANY

        if container.is_union:
            return union_of(
                [self._subscript_value(member, key, node) for member in container.args]
            )

        if container.name in ("list", "tuple"):
            if not key.is_any and not INT.accepts(key):
                self._error(
                    ITEM_MISMATCH,
                    f"{container.name} index must be int, got {key}",
                    node,
                )
                return ANY
            return self._item_type(container)

        if container.name == "set":
            self._error(ITEM_MISMATCH, "set values cannot be indexed", node)
            return ANY

        if container.name == "str":
            if not key.is_any and not INT.accepts(key):
                self._error(ITEM_MISMATCH, f"str index must be int, got {key}", node)
            return STR

        if container.name == "dict":
            declared = container.key_type
            if declared is not None and not key.is_any and not declared.accepts(key):
                self._error(
                    ITEM_MISMATCH, f"dict key must be {declared}, got {key}", node
                )
            return container.value_type or ANY

        if container.name in self._classes:
            return ANY

        self._error(ITEM_MISMATCH, f"{container} is not subscriptable", node)
        return ANY


    def _subscript_slot(
        self, container: VerityType, node: py_ast.Subscript, scope: dict[str, VerityType]
    ) -> VerityType | None:
        """Type a subscript assignment must produce, or ``None`` when unknown."""
        index = node.slice
        if isinstance(index, py_ast.Slice):
            for part in (index.lower, index.upper, index.step):
                if part is not None:
                    self._infer(part, scope)
            return None

        key = self._infer(index, scope)

        if container.is_any or container.is_union or container.name in self._classes:
            return None

        if container.name == "list":
            if not key.is_any and not INT.accepts(key):
                self._error(
                    ITEM_MISMATCH, f"list index must be int, got {key}", node
                )
            return self._item_type(container)

        if container.name == "tuple":
            self._error(ITEM_MISMATCH, "tuple does not support item assignment", node)
            return None

        if container.name == "dict":
            declared = container.key_type
            if declared is not None and not key.is_any and not declared.accepts(key):
                self._error(
                    ITEM_MISMATCH, f"dict key must be {declared}, got {key}", node
                )
            return container.value_type

        if container.name == "str":
            self._error(ITEM_MISMATCH, "str does not support item assignment", node)
            return None

        self._error(ITEM_MISMATCH, f"{container} is not subscriptable", node)
        return None

    def _iterable_element(self, iterable: VerityType, node: py_ast.AST) -> VerityType:
        """Element type produced by iterating ``iterable``."""
        if iterable.is_any:
            return ANY

        if iterable.is_union:
            return union_of(
                [self._iterable_element(member, node) for member in iterable.args]
            )

        if iterable.name in ("list", "set", "tuple"):
            return self._item_type(iterable)

        if iterable.name == "str":
            return STR

        if iterable.name == "dict":
            return iterable.key_type or ANY

        if iterable.name in self._classes:
            return ANY

        self._error(ITEM_MISMATCH, f"{iterable} is not iterable", node)
        return ANY

    def _imported_names(self, node: py_ast.AST) -> list[str]:
        """Names bound by an ``import`` statement."""
        names: list[str] = []
        if isinstance(node, py_ast.Import):
            for alias in node.names:
                names.append(alias.asname or alias.name.split(".")[0])
            return names
        for alias in getattr(node, "names", ()):  # ``ImportFrom``
            if alias.name == "*":
                continue
            names.append(alias.asname or alias.name)
        return names


def check_source(source: str, *, path: str = "<string>") -> CheckResult:
    """Check ``source`` and return its :class:`CheckResult`."""
    return TypeChecker().check_source(source, path=path)


def check_file(path: str | Path) -> CheckResult:
    """Check the Verity source file at ``path``."""
    location = Path(path)
    try:
        source = location.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise VerityRuntimeError(
            f"cannot read {location}: {exc.strerror or exc}",
            phase="compile",
        ) from exc
    return TypeChecker().check_source(source, path=str(location))

