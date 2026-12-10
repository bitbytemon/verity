"""Verity type model, signature metadata and AST wrappers.

This module is the static half of the kernel: it turns native :mod:`ast`
annotation nodes into :class:`VerityType` values, and exposes small immutable
wrappers (:class:`VerityModule`, :class:`FunctionSignature`, ...) so the checker and
the runner share one description of the program under analysis.

Only ``int``, ``str``, ``bool``, ``float``, ``list`` and ``dict`` are *primitive*
in Verity; ``list[T]`` / ``dict[K, V]`` are supported explicitly, unions are
supported through ``X | Y`` (or :func:`union_of`), and any other name is kept as
an opaque nominal type so user classes still type-check by name.

Phase 1.5 adds the two algebraic data types Verity verifies natively:
``Option[T]`` (built with ``Some(value)`` or the ``Nothing`` value) and
``Result[T, E]`` (built with ``Ok(value)`` / ``Err(error)``).  Their type
arguments are checked like any other generic parameter, and
:attr:`VerityType.is_adt` lets the checker reason about the variants.
"""

from __future__ import annotations

import ast as py_ast
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from .errors import VerityTypeError

__all__ = [
    "ANY",
    "BOOL",
    "CONTAINER_PRIMITIVES",
    "DICT",
    "FLOAT",
    "INT",
    "LIST",
    "NONE",
    "NOTHING",
    "NOTHING_NAME",
    "OPTION",
    "PRIMITIVES",
    "RESULT",
    "SCALAR_PRIMITIVES",
    "STR",
    "ClassSignature",
    "FunctionSignature",
    "ModuleInterface",
    "Parameter",
    "VerityModule",
    "VerityType",
    "class_mro",
    "literal_type",
    "option_of",
    "parse_annotation",
    "result_of",
    "union_of",
]

#: Names that Verity verifies statically before execution.
PRIMITIVES: tuple[str, ...] = ("int", "str", "bool", "float", "list", "dict")
SCALAR_PRIMITIVES = frozenset({"int", "str", "bool", "float"})
CONTAINER_PRIMITIVES = frozenset({"list", "dict"})

#: Names of the algebraic data types and their unit variant.
OPTION = "Option"
RESULT = "Result"
NOTHING_NAME = "Nothing"

#: How many type arguments each ADT requires.
_ADT_ARITY = {OPTION: 1, RESULT: 2}


#: Diagnostic code produced while parsing annotations (kept in sync with checker).
INVALID_ANNOTATION = "VRT140"

_ALIASES = {
    "List": "list",
    "Dict": "dict",
    "Tuple": "tuple",
    "Set": "set",
    "FrozenSet": "frozenset",
    "Sequence": "list",
    "MutableSequence": "list",
    "Mapping": "dict",
    "MutableMapping": "dict",
    "NoneType": "None",
    "Text": "str",
    "String": "str",
    "Integer": "int",
    "Boolean": "bool",
    "Float": "float",
    "Number": "float",
}


def _normalise_name(name: str) -> str:
    """Return the Verity spelling of an annotation name (``typing.List`` -> list)."""
    last = name.rsplit(".", 1)[-1]
    return _ALIASES.get(last, last)


def _is_variadic_tuple(elements: Sequence[py_ast.AST]) -> bool:
    """Return ``True`` for the ``tuple[T, ...]`` spelling of a homogeneous tuple.

    A display is always typed as a sequence of one element type, so a ``tuple``
    annotation only ever constrains its elements: ``tuple[T, ...]`` stores ``T``
    as its single argument (:func:`_is_variadic_tuple` names the spelling, it
    does not change the stored type).
    """
    if len(elements) != 2:
        return False
    marker = elements[1]
    return isinstance(marker, py_ast.Constant) and marker.value is Ellipsis


@dataclass(frozen=True)
class VerityType:
    """An immutable Verity type expression.

    Attributes:
        name: ``int``, ``str``, ``bool``, ``float``, ``list``, ``dict``, ``None``,
            ``Any``, ``union`` or the name of a nominal (user) type.
        args: Generic arguments, e.g. ``list[int]`` stores ``(VerityType("int"),)``.
    """

    name: str
    args: tuple[VerityType, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise VerityTypeError(f"invalid Verity type name: {self.name!r}")
        if not isinstance(self.args, tuple):
            object.__setattr__(self, "args", tuple(self.args))

    # ------------------------------------------------------------- predicates

    @property
    def is_any(self) -> bool:
        """``True`` for the unconstrained ``Any`` type."""
        return self.name == "Any"

    @property
    def is_none(self) -> bool:
        """``True`` for the ``None`` type."""
        return self.name == "None"

    @property
    def is_union(self) -> bool:
        """``True`` for a union such as ``int | str``."""
        return self.name == "union"

    @property
    def is_primitive(self) -> bool:
        """``True`` when the type is (or is built only from) Verity primitives."""
        if self.name in PRIMITIVES:
            return True
        if self.is_union:
            return all(arg.is_primitive for arg in self.args)
        return False

    @property
    def is_scalar(self) -> bool:
        """``True`` for ``int``, ``str``, ``bool`` and ``float``."""
        return self.name in SCALAR_PRIMITIVES

    @property
    def is_container(self) -> bool:
        """``True`` for ``list`` and ``dict`` (bare or parameterised)."""
        return self.name in CONTAINER_PRIMITIVES

    @property
    def element_type(self) -> VerityType | None:
        """Element type of a parameterised ``list``, else ``None``."""
        return self.args[0] if self.name == "list" and len(self.args) == 1 else None

    @property
    def key_type(self) -> VerityType | None:
        """Key type of a parameterised ``dict``, else ``None``."""
        return self.args[0] if self.name == "dict" and len(self.args) == 2 else None

    @property
    def value_type(self) -> VerityType | None:
        """Value type of a parameterised ``dict``, else ``None``."""
        return self.args[1] if self.name == "dict" and len(self.args) == 2 else None

    # ---------------------------------------------------------- algebraic types

    @property
    def is_option(self) -> bool:
        """``True`` for ``Option[T]`` (bare or parameterised)."""
        return self.name == OPTION

    @property
    def is_result(self) -> bool:
        """``True`` for ``Result[T, E]`` (bare or parameterised)."""
        return self.name == RESULT

    @property
    def is_adt(self) -> bool:
        """``True`` for ``Option[T]`` or ``Result[T, E]``."""
        return self.name in (OPTION, RESULT)

    @property
    def is_nothing(self) -> bool:
        """``True`` for the unit variant ``Nothing``."""
        return self.name == NOTHING_NAME

    @property
    def payload_type(self) -> VerityType | None:
        """Wrapped type of ``Option[T]``, else ``None``."""
        return self.args[0] if self.is_option and len(self.args) == 1 else None

    @property
    def ok_type(self) -> VerityType | None:
        """Success type of ``Result[T, E]``, else ``None``."""
        return self.args[0] if self.is_result and len(self.args) == 2 else None

    @property
    def error_type(self) -> VerityType | None:
        """Error type of ``Result[T, E]``, else ``None``."""
        return self.args[1] if self.is_result and len(self.args) == 2 else None

    # ----------------------------------------------------------- compatibility

    def accepts(self, other: VerityType) -> bool:
        """Return ``True`` when a value of ``other`` may be used as ``self``.

        Rules:
            * ``Any`` is compatible in both directions (escape hatch).
            * Unions accept a member type, and every member must accept a union.
            * ``float`` accepts ``int`` (standard numeric widening).
            * ``bool`` and ``int`` stay distinct (Verity is stricter than Python).
            * Bare ``list`` / ``dict`` are compatible with any parameterisation;
              parameterised containers check their arguments covariantly.
        """
        if self.is_any or other.is_any:
            return True
        if self == other:
            return True
        # ``Nothing`` inhabits every ``Option[T]``; nothing else inhabits it.
        if other.is_nothing:
            return self.is_option
        if self.is_nothing:
            return False
        if self.is_union:
            return any(arg.accepts(other) for arg in self.args)
        if other.is_union:
            return all(self.accepts(arg) for arg in other.args)
        if self.name != other.name:
            if self.name == "float" and other.name == "int":
                return True
            # A homogeneous ``tuple[T, ...]`` is a sequence of ``T``: a display
            # is typed ``list[T]``, so the annotation accepts it when every
            # stored element is a ``T``.
            if (
                self.name == "tuple"
                and len(self.args) == 1
                and other.name in ("list", "tuple")
            ):
                return all(self.args[0].accepts(arg) for arg in other.args)
            return False
        if not self.args or not other.args:
            return True
        if len(self.args) != len(other.args):
            return False
        return all(mine.accepts(theirs) for mine, theirs in zip(self.args, other.args))

    # ---------------------------------------------------------------- parsing

    @classmethod
    def from_ast(cls, node: py_ast.AST) -> VerityType:
        """Build a :class:`VerityType` from a native annotation node.

        Raises:
            VerityTypeError: If the annotation uses syntax Verity cannot verify.
        """
        if isinstance(node, py_ast.Name):
            return cls(_normalise_name(node.id))

        if isinstance(node, py_ast.Attribute):
            return cls(_normalise_name(py_ast.unparse(node)))

        if isinstance(node, py_ast.Constant):
            if node.value is None:
                return NONE
            if isinstance(node.value, str):
                return parse_annotation(node.value)
            raise VerityTypeError(
                f"unsupported type annotation: {node.value!r}",
                code=INVALID_ANNOTATION,
            )

        if isinstance(node, py_ast.Subscript):
            base = cls.from_ast(node.value)
            if base.is_union or base.is_any or base.is_none:
                raise VerityTypeError(
                    f"{base} cannot be parameterised",
                    code=INVALID_ANNOTATION,
                )
            if isinstance(node.slice, py_ast.Tuple):
                elements: Sequence[py_ast.AST] = node.slice.elts
            else:
                elements = (node.slice,)
            if base.name == "tuple" and _is_variadic_tuple(elements):
                args = (cls.from_ast(elements[0]),)
            else:
                args = tuple(cls.from_ast(element) for element in elements)
            if base.name in SCALAR_PRIMITIVES or base.name in ("None", "Any"):
                raise VerityTypeError(
                    f"{base} is not generic",
                    code=INVALID_ANNOTATION,
                )
            if base.name == "list" and len(args) != 1:
                raise VerityTypeError(
                    "list requires exactly one type argument, e.g. list[int]",
                    code=INVALID_ANNOTATION,
                )
            if base.name == "dict" and len(args) != 2:
                raise VerityTypeError(
                    "dict requires exactly two type arguments, e.g. dict[str, int]",
                    code=INVALID_ANNOTATION,
                )
            if base.name in _ADT_ARITY and len(args) != _ADT_ARITY[base.name]:
                required = _ADT_ARITY[base.name]
                if required == 1:
                    example = f"{base.name}[int]"
                    count = "one type argument"
                else:
                    example = f"{base.name}[int, str]"
                    count = "two type arguments"
                raise VerityTypeError(
                    f"{base.name} requires exactly {count}, e.g. {example}",
                    code=INVALID_ANNOTATION,
                )
            return cls(base.name, args)

        if isinstance(node, py_ast.BinOp) and isinstance(node.op, py_ast.BitOr):
            return union_of((cls.from_ast(node.left), cls.from_ast(node.right)))

        raise VerityTypeError(
            f"unsupported type annotation: {py_ast.unparse(node)}",
            code=INVALID_ANNOTATION,
        )

    @classmethod
    def parse(cls, text: str) -> VerityType:
        """Parse an annotation from text (``"list[int]"``, ``"int | None"``)."""
        return parse_annotation(text)

    def __str__(self) -> str:
        if self.is_union:
            return " | ".join(str(arg) for arg in self.args)
        if not self.args:
            return self.name
        if self.name == "tuple" and len(self.args) == 1:
            return f"tuple[{self.args[0]}, ...]"
        return f"{self.name}[{', '.join(str(arg) for arg in self.args)}]"

    def __repr__(self) -> str:
        return f"VerityType({str(self)!r})"




def parse_annotation(text: str) -> VerityType:
    """Parse a Verity type annotation from text.

    Raises:
        VerityTypeError: If the text is not a valid annotation expression.
    """
    try:
        node = py_ast.parse(text, mode="eval").body
    except SyntaxError as exc:
        raise VerityTypeError(
            f"invalid type annotation {text!r}: {exc.msg}",
            code=INVALID_ANNOTATION,
        ) from exc
    return VerityType.from_ast(node)


def union_of(types: Iterable[VerityType]) -> VerityType:
    """Build the smallest union that covers ``types`` (``Any`` wins)."""
    members = []
    for member in types:
        if member.is_any:
            return ANY
        if member.is_union:
            members.extend(member.args)
        else:
            members.append(member)

    unique = {str(member): member for member in members}
    if not unique:
        return ANY
    if len(unique) == 1:
        return next(iter(unique.values()))
    # ``None`` always sorts last so ``int | None`` keeps its conventional shape.
    ordered = sorted(unique.values(), key=lambda item: (item.is_none, str(item)))
    return VerityType("union", tuple(ordered))


def literal_type(value: Any) -> VerityType:
    """Return the Verity type of a Python literal value."""
    if value is None:
        return NONE
    if isinstance(value, bool):
        return BOOL
    if isinstance(value, int):
        return INT
    if isinstance(value, float):
        return FLOAT
    if isinstance(value, str):
        return STR
    if isinstance(value, list):
        return LIST
    if isinstance(value, dict):
        return DICT
    return ANY


ANY = VerityType("Any")
NONE = VerityType("None")
INT = VerityType("int")
STR = VerityType("str")
BOOL = VerityType("bool")
FLOAT = VerityType("float")
LIST = VerityType("list")
DICT = VerityType("dict")
#: Type of the unit variant ``Nothing``: it inhabits every ``Option[T]``.
NOTHING = VerityType(NOTHING_NAME)


def option_of(payload: VerityType) -> VerityType:
    """Return ``Option[payload]``."""
    return VerityType(OPTION, (payload,))


def result_of(ok: VerityType, error: VerityType) -> VerityType:
    """Return ``Result[ok, error]``."""
    return VerityType(RESULT, (ok, error))


@dataclass(frozen=True)
class Parameter:
    """A typed parameter (or variable) declaration in a Verity module.

    Attributes:
        name: Identifier as written in the source.
        type: Declared type, or ``None`` when the annotation is missing.
        default: Source text of the default value, if any.
        kind: ``positional``, ``positional_only``, ``keyword_only``,
            ``var_positional`` or ``var_keyword``.
    """

    name: str
    type: VerityType | None = None
    default: str | None = None
    kind: str = "positional"

    @property
    def annotated(self) -> bool:
        """``True`` when the declaration carries an explicit type."""
        return self.type is not None

    @property
    def required(self) -> bool:
        """``True`` when a call must provide this parameter."""
        return self.default is None and self.kind in (
            "positional",
            "positional_only",
            "keyword_only",
        )

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this parameter."""
        return {
            "name": self.name,
            "type": str(self.type) if self.type is not None else None,
            "default": self.default,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class FunctionSignature:
    """The enforced static contract of a function or method."""

    name: str
    params: tuple[Parameter, ...] = ()
    returns: VerityType | None = None
    lineno: int = 0
    is_method: bool = False

    @property
    def missing_annotations(self) -> tuple[str, ...]:
        """Names of every parameter (plus ``"return"``) lacking an annotation."""
        missing = [param.name for param in self.params if param.type is None]
        if self.returns is None:
            missing.append("return")
        return tuple(missing)

    @property
    def is_fully_annotated(self) -> bool:
        """``True`` when every parameter and the return type are declared."""
        return not self.missing_annotations

    @property
    def positional(self) -> tuple[Parameter, ...]:
        """Positional parameters in declaration order."""
        return tuple(
            param
            for param in self.params
            if param.kind in ("positional", "positional_only")
        )

    @property
    def has_var_positional(self) -> bool:
        """``True`` when the function accepts ``*args``."""
        return any(param.kind == "var_positional" for param in self.params)

    @property
    def has_var_keyword(self) -> bool:
        """``True`` when the function accepts ``**kwargs``."""
        return any(param.kind == "var_keyword" for param in self.params)

    def parameter(self, name: str) -> Parameter | None:
        """Return the parameter called ``name``, if declared."""
        for param in self.params:
            if param.name == name:
                return param
        return None

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this signature."""
        return {
            "name": self.name,
            "params": [param.as_dict() for param in self.params],
            "returns": str(self.returns) if self.returns is not None else None,
            "lineno": self.lineno,
            "is_method": self.is_method,
            "missing_annotations": list(self.missing_annotations),
        }


@dataclass(frozen=True)
class ClassSignature:
    """A class declaration with its bases, annotated fields and methods.

    Attributes:
        name: Bare class name.
        bases: Names of the classes this one inherits, in declaration order.
        fields: Annotated fields declared in this class body.
        methods: Methods declared in this class body.
        lineno: Line of the ``class`` statement.
    """

    name: str
    bases: tuple[str, ...] = ()
    fields: tuple[Parameter, ...] = ()
    methods: tuple[FunctionSignature, ...] = ()
    lineno: int = 0

    def method(self, name: str) -> FunctionSignature | None:
        """Return the method called ``name``, if declared."""
        for signature in self.methods:
            if signature.name == name:
                return signature
        return None

    def field(self, name: str) -> Parameter | None:
        """Return the annotated field called ``name``, if declared."""
        for field in self.fields:
            if field.name == name:
                return field
        return None

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this class."""
        return {
            "name": self.name,
            "bases": list(self.bases),
            "lineno": self.lineno,
            "fields": [field.as_dict() for field in self.fields],
            "methods": [method.as_dict() for method in self.methods],
        }


def class_mro(
    name: str, classes: Iterable[ClassSignature]
) -> tuple[ClassSignature, ...]:
    """Return ``name`` and the classes it inherits, in resolution order.

    Each base contributes its own bases before the next base is visited, which
    is the order :attr:`verity.vm.VerityClass.mro` uses at run time.  A base the module
    never declared contributes nothing, and an already-seen class is skipped, so
    neither a diamond nor a cycle can make the walk loop.
    """
    by_name = {signature.name: signature for signature in classes}
    order: list[ClassSignature] = []
    pending = [name]
    while pending:
        found = by_name.get(pending.pop(0))
        if found is None or found in order:
            continue
        order.append(found)
        pending[0:0] = list(found.bases)
    return tuple(order)


@dataclass(frozen=True)
class ModuleInterface:
    """The statically verified surface of one Verity module."""

    path: str = "<string>"
    functions: tuple[FunctionSignature, ...] = ()
    classes: tuple[ClassSignature, ...] = ()
    variables: tuple[Parameter, ...] = ()

    def function(self, name: str) -> FunctionSignature | None:
        """Return the module-level function called ``name``, if declared."""
        for signature in self.functions:
            if signature.name == name:
                return signature
        return None

    def class_(self, name: str) -> ClassSignature | None:
        """Return the class called ``name``, if declared."""
        for signature in self.classes:
            if signature.name == name:
                return signature
        return None

    def mro(self, name: str) -> tuple[ClassSignature, ...]:
        """Return the class called ``name`` and the bases it inherits."""
        return class_mro(name, self.classes)

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this interface."""
        return {
            "path": self.path,
            "functions": [function.as_dict() for function in self.functions],
            "classes": [cls.as_dict() for cls in self.classes],
            "variables": [variable.as_dict() for variable in self.variables],
        }


@dataclass(frozen=True)
class VerityModule:
    """Wrapper around a parsed :class:`ast.Module` plus its source text."""

    source: str
    node: py_ast.Module
    path: str = "<string>"

    @classmethod
    def parse(cls, source: str, *, path: str = "<string>") -> VerityModule:
        """Parse ``source`` into a :class:`VerityModule`.

        Raises:
            VerityTypeError: On Python syntax errors (code ``VRT001``).
        """
        try:
            node = py_ast.parse(source, filename=path)
        except SyntaxError as exc:
            raise VerityTypeError(
                f"syntax error: {exc.msg}",
                code="VRT001",
                filename=path,
                line=exc.lineno,
                column=exc.offset,
                source=source,
            ) from exc
        return cls(source=source, node=node, path=path)

    @property
    def body(self) -> list:
        """Top-level statements of the parsed module."""
        return list(self.node.body)

