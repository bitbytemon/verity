"""Documentation extraction for Verity modules.

``verity doc`` renders the surface of a module -- its docstring, its top-level
functions and classes, their signatures and their docstrings -- as Markdown.
The extractor walks the parsed module (:class:`verity.ast.VerityModule` wraps the
standard :mod:`ast`) instead of the checker's interface, so it also documents
modules that do not type-check yet: documentation should be available while
the annotations are still being written.

Signatures are rebuilt from the tree rather than copied from the source line,
so a ``def`` split over several lines renders like a one-line one and
defaults keep the text they were written with (``= None``, ``= 3``,
``= LIMIT``)::

    from verity.doc import document_source, render_markdown

    module = document_source(source, path="math.vty")
    print(render_markdown(module))

Only the module body is documented.  Nested functions are deliberately left
out: in Verity a function that matters to a caller is a module-level one, and
methods belong to the class the walker finds them in.
"""

from __future__ import annotations

import ast as py_ast
from dataclasses import dataclass
from pathlib import Path

from .ast import VerityModule
from .errors import VerityRuntimeError

__all__ = [
    "ClassDoc",
    "FunctionDoc",
    "ModuleDoc",
    "document_file",
    "document_source",
    "render_markdown",
]


@dataclass(frozen=True)
class FunctionDoc:
    """One documented function or method.

    Attributes:
        name: Identifier as written in the source.
        signature: Rebuilt ``def`` line, annotations and defaults included.
        docstring: Cleaned docstring (``""`` when there is none).
        lineno: One-based line of the ``def`` (``0`` when unknown).
        decorators: Decorator expressions, in source order.
        is_method: ``True`` for methods found inside a class body.
    """

    name: str
    signature: str
    docstring: str = ""
    lineno: int = 0
    decorators: tuple[str, ...] = ()
    is_method: bool = False

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this function."""
        return {
            "name": self.name,
            "signature": self.signature,
            "docstring": self.docstring,
            "lineno": self.lineno,
            "decorators": list(self.decorators),
            "is_method": self.is_method,
        }


@dataclass(frozen=True)
class ClassDoc:
    """One documented class.

    Attributes:
        name: Identifier as written in the source.
        signature: Rebuilt ``class`` line, bases included.
        docstring: Cleaned docstring (``""`` when there is none).
        lineno: One-based line of the ``class`` (``0`` when unknown).
        decorators: Decorator expressions, in source order.
        fields: Annotated class fields, as ``name: type``.
        methods: Methods declared directly in the class body.
    """

    name: str
    signature: str
    docstring: str = ""
    lineno: int = 0
    decorators: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()
    methods: tuple[FunctionDoc, ...] = ()

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this class."""
        return {
            "name": self.name,
            "signature": self.signature,
            "docstring": self.docstring,
            "lineno": self.lineno,
            "decorators": list(self.decorators),
            "fields": list(self.fields),
            "methods": [method.as_dict() for method in self.methods],
        }


@dataclass(frozen=True)
class ModuleDoc:
    """The documented surface of one module.

    Attributes:
        path: Source path (or ``"<string>"``).
        docstring: Cleaned module docstring (``""`` when there is none).
        functions: Top-level functions, in source order.
        classes: Top-level classes, in source order.
    """

    path: str = "<string>"
    docstring: str = ""
    functions: tuple[FunctionDoc, ...] = ()
    classes: tuple[ClassDoc, ...] = ()

    @property
    def empty(self) -> bool:
        """``True`` when nothing at all would be rendered below the title."""
        return not (self.docstring or self.functions or self.classes)

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this module."""
        return {
            "path": self.path,
            "docstring": self.docstring,
            "functions": [function.as_dict() for function in self.functions],
            "classes": [cls.as_dict() for cls in self.classes],
        }


def _format_arg(arg: py_ast.arg) -> str:
    """``name`` or ``name: annotation``, exactly as the source spells it."""
    if arg.annotation is None:
        return arg.arg
    return f"{arg.arg}: {py_ast.unparse(arg.annotation)}"


def _format_arguments(args: py_ast.arguments) -> str:
    """Rebuild the parameter list of a function, defaults included."""
    parts: list[str] = []
    positional = [*args.posonlyargs, *args.args]
    first_default = len(positional) - len(args.defaults)
    for index, arg in enumerate(positional):
        text = _format_arg(arg)
        if index >= first_default:
            default = py_ast.unparse(args.defaults[index - first_default])
            text += f" = {default}"
        parts.append(text)
        if args.posonlyargs and index == len(args.posonlyargs) - 1:
            parts.append("/")
    if args.vararg is not None:
        parts.append("*" + _format_arg(args.vararg))
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        text = _format_arg(arg)
        if default is not None:
            text += f" = {py_ast.unparse(default)}"
        parts.append(text)
    if args.kwarg is not None:
        parts.append("**" + _format_arg(args.kwarg))
    return ", ".join(parts)


def _decorators(node: py_ast.AST) -> tuple[str, ...]:
    """Decorator expressions of ``node``, without the leading ``@``."""
    return tuple(py_ast.unparse(item) for item in node.decorator_list)


def _function_doc(
    node: py_ast.FunctionDef | py_ast.AsyncFunctionDef,
    *,
    is_method: bool = False,
) -> FunctionDoc:
    """Build the :class:`FunctionDoc` of one ``def`` node."""
    returns = (
        f" -> {py_ast.unparse(node.returns)}" if node.returns is not None else ""
    )
    signature = f"def {node.name}({_format_arguments(node.args)}){returns}:"
    return FunctionDoc(
        name=node.name,
        signature=signature,
        docstring=py_ast.get_docstring(node, clean=True) or "",
        lineno=node.lineno,
        decorators=_decorators(node),
        is_method=is_method,
    )


def _class_doc(node: py_ast.ClassDef) -> ClassDoc:
    """Build the :class:`ClassDoc` of one ``class`` node."""
    bases: list[str] = [py_ast.unparse(base) for base in node.bases]
    bases.extend(py_ast.unparse(keyword.value) for keyword in node.keywords)
    suffix = f"({', '.join(bases)})" if bases else ""
    fields = tuple(
        f"{py_ast.unparse(statement.target)}: "
        f"{py_ast.unparse(statement.annotation)}"
        for statement in node.body
        if isinstance(statement, py_ast.AnnAssign)
        and isinstance(statement.target, py_ast.Name)
    )
    methods = tuple(
        _function_doc(statement, is_method=True)
        for statement in node.body
        if isinstance(statement, (py_ast.FunctionDef, py_ast.AsyncFunctionDef))
    )
    return ClassDoc(
        name=node.name,
        signature=f"class {node.name}{suffix}:",
        docstring=py_ast.get_docstring(node, clean=True) or "",
        lineno=node.lineno,
        decorators=_decorators(node),
        fields=fields,
        methods=methods,
    )


def document_source(source: str, *, path: str = "<string>") -> ModuleDoc:
    """Extract the documented surface of ``source``.

    Raises:
        VerityTypeError: When the source does not parse (code ``VRT001``).
    """
    module = VerityModule.parse(source, path=path)
    body = module.body
    return ModuleDoc(
        path=path,
        docstring=py_ast.get_docstring(module.node, clean=True) or "",
        functions=tuple(
            _function_doc(node)
            for node in body
            if isinstance(node, (py_ast.FunctionDef, py_ast.AsyncFunctionDef))
        ),
        classes=tuple(
            _class_doc(node) for node in body if isinstance(node, py_ast.ClassDef)
        ),
    )


def document_file(path: str | Path) -> ModuleDoc:
    """Extract the documented surface of the module at ``path``.

    Raises:
        VerityRuntimeError: The file cannot be read.
        VerityTypeError: The file does not parse (code ``VRT001``).
    """
    location = Path(path)
    try:
        source = location.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise VerityRuntimeError(
            f"cannot read {location}: {exc.strerror or exc}", phase="compile"
        ) from exc
    return document_source(source, path=str(location))


def _render_function(function: FunctionDoc, *, level: int) -> list[str]:
    """Render one function as a level-``level`` Markdown section."""
    lines = ["#" * level + f" {function.name}", "", "```verity"]
    lines.extend(f"@{decorator}" for decorator in function.decorators)
    lines.append(function.signature)
    lines.append("```")
    if function.docstring:
        lines.extend(["", function.docstring])
    return lines


def _render_class(cls: ClassDoc) -> list[str]:
    """Render one class, its fields, its docstring and its methods."""
    lines = ["### " + cls.name, "", "```verity"]
    lines.extend(f"@{decorator}" for decorator in cls.decorators)
    lines.append(cls.signature)
    lines.extend(f"    {field}" for field in cls.fields)
    lines.append("```")
    if cls.docstring:
        lines.extend(["", cls.docstring])
    for method in cls.methods:
        lines.append("")
        lines.extend(_render_function(method, level=4))
    return lines


def render_markdown(module: ModuleDoc) -> str:
    """Render ``module`` as Markdown documentation."""
    lines = [f"# {module.path}"]
    if module.docstring:
        lines.extend(["", module.docstring])
    if module.functions:
        lines.extend(["", "## Functions", ""])
        for index, function in enumerate(module.functions):
            if index:
                lines.append("")
            lines.extend(_render_function(function, level=3))
    if module.classes:
        lines.extend(["", "## Classes", ""])
        for index, cls in enumerate(module.classes):
            if index:
                lines.append("")
            lines.extend(_render_class(cls))
    return "\n".join(lines).rstrip() + "\n"
