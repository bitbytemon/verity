"""The self-hosted Verity frontend: loader and host-side bridge.

Everything in this package except this file is *written in Verity itself* and
executed by :class:`verity.vm.VerityVM`:

``ast.vty``
    Tokens, the indentation-aware lexer and the recursive-descent parser that
    turns source text into a Verity AST (``Module``/``FunctionDef``/...).
``checker.vty``
    The bootstrap type checker: scopes, annotations, ``@invariant`` contracts
    over the reports it produces.
``compiler.vty``
    Lowers the AST to :class:`verity.opcodes.CodeObject` bytecode, exposed as a
    ``@tactic`` that reports an outcome instead of raising.
``frontend.vty``
    The pipeline: ``source -> tokens -> module -> report -> code``, exposed as
    ``Result`` values and driven by tactics inside a verification scope.

This module is the only Python involved.  The sources it loads are the Verity tree
in ``src/frontend`` (see :mod:`verity._paths`), not files inside the package.  It
compiles each ``.vty`` file with the Phase 2 compiler, runs it in a fresh
``VerityVM``, publishes the resulting
namespace as ``verity.bootstrap.<name>`` so that the modules can import each
other, and hands the frontend's callables back to the host::

    from verity.bootstrap import load

    frontend = load()
    code = frontend.compile_source("x: int = 1\\n")

The frontend is a genuine second implementation: :func:`diff_code` in this
module compares its bytecode with the Phase 2 compiler's, field by field.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from verity._paths import source_file
from verity.compiler import compile_source as compile_python_source
from verity.errors import VerityRuntimeError
from verity.opcodes import CodeObject
from verity.vm import VerityVM

__all__ = [
    "PACKAGE",
    "SOURCES",
    "Bootstrap",
    "BootstrapError",
    "compile_source",
    "diff_code",
    "load",
    "module_source",
    "source_path",
]

#: Import name of the package the ``.vty`` modules are published under.
PACKAGE = "verity.bootstrap"

#: Bootstrap modules, in import order.
SOURCES: tuple[str, ...] = ("ast", "checker", "compiler", "frontend")

#: Extension of the self-hosted sources.
SUFFIX = ".vty"


class BootstrapError(VerityRuntimeError):
    """Raised when the self-hosted frontend cannot compile a source file."""

    def __init__(self, message: str) -> None:
        super().__init__(message, phase="bootstrap")


def source_path(name: str) -> Path:
    """Return the ``.vty`` file that implements bootstrap module ``name``.

    The frontend lives in ``src/frontend`` next to the driver, so the path is
    resolved from the repository (:mod:`verity._paths`) and not from this file.
    """
    return source_file("frontend", f"{name}{SUFFIX}")




@dataclass
class Bootstrap:
    """A loaded self-hosted frontend.

    Attributes:
        modules: Published modules, keyed by bare bootstrap name.
        namespaces: Module namespaces produced by the VMs, keyed by name.
        vms: The machine that executed each module, in import order.
    """

    modules: dict[str, ModuleType] = field(default_factory=dict)
    namespaces: dict[str, dict[str, Any]] = field(default_factory=dict)
    vms: list[VerityVM] = field(default_factory=list)

    # ------------------------------------------------------------- inspection

    @property
    def frontend(self) -> ModuleType:
        """The pipeline module (``verity.bootstrap.frontend``)."""
        return self.modules["frontend"]

    @property
    def tactics(self) -> list[Any]:
        """Every tactic invocation recorded by the pipeline machine."""
        if not self.vms:
            return []
        return list(self.vms[-1].tactics)

    @property
    def checks(self) -> list[Any]:
        """Every invariant check recorded by the pipeline machine."""
        if not self.vms:
            return []
        return list(self.vms[-1].checks)

    def stage_vm(self, name: str) -> VerityVM:
        """Return the machine that executed bootstrap module ``name``."""
        return self.vms[SOURCES.index(name)]

    # ------------------------------------------------------------------- API

    def parse(self, source: str, *, path: str = "<string>") -> Any:
        """Parse ``source``; return ``Ok(Module)`` or ``Err(message)``."""
        return self.frontend.parse_source(source, path)

    def check(self, source: str, *, path: str = "<string>") -> Any:
        """Type-check ``source``; return ``Ok(CheckReport)`` or ``Err(message)``."""
        return self.frontend.check_source(source, path)

    def compile_result(self, source: str, *, path: str = "<string>") -> Any:
        """Run the whole pipeline; return ``Ok(CodeObject)`` or ``Err(message)``."""
        return self.frontend.compile_source(source, path)

    def compile_source(self, source: str, *, path: str = "<string>") -> CodeObject:
        """Compile ``source`` with the self-hosted frontend.

        Raises:
            BootstrapError: If the pipeline reports an ``Err`` at any stage.
        """
        result = self.compile_result(source, path=path)
        if result.is_err:
            raise BootstrapError(f"{path}: {result.error}")
        code = result.value
        if not isinstance(code, CodeObject):
            raise BootstrapError(
                f"{path}: the frontend returned {type(code).__name__!r}, "
                "not a CodeObject"
            )
        return code

    def run(self, source: str, *, path: str = "<string>") -> dict[str, Any]:
        """Compile ``source`` with the frontend and execute it in a fresh VM."""
        from verity.vm import execute_code

        return execute_code(
            self.compile_source(source, path=path),
            namespace={"__name__": "__main__"},
            path=path,
        )


def _module_code(path: str, source: str) -> CodeObject:
    """Compile one ``.vty`` file with the Phase 2 compiler."""
    return compile_python_source(source, path=path)


def load(*, install: bool = True) -> Bootstrap:
    """Compile and execute the self-hosted frontend.

    Args:
        install: Publish the modules as ``verity.bootstrap.<name>`` in
            :data:`sys.modules` so the ``.vty`` files can import each other.

    Returns:
        The loaded :class:`Bootstrap`, ready to compile source text.

    Raises:
        BootstrapError: If a module fails to compile or execute.

    Note:
        The modules register their ``@invariant`` predicates in
        :mod:`verity.dag`'s process-wide registry, exactly as any other Verity module
        would.  Call :func:`verity.dag.clear_invariants` once the frontend is no
        longer needed if the surrounding process should not see them.
    """
    bootstrap = Bootstrap()
    for name in SOURCES:
        full = f"{PACKAGE}.{name}"
        location = source_path(name)
        text = module_source(name)
        code = _module_code(str(location), text)
        machine = VerityVM(
            namespace={"__name__": full, "__file__": str(location)},
            path=str(location),
        )
        namespace = machine.run(code)
        module = ModuleType(full)
        module.__dict__.update(namespace)
        module.__dict__["__name__"] = full
        module.__dict__["__file__"] = str(location)
        if install:
            sys.modules[full] = module
        bootstrap.modules[name] = module
        bootstrap.namespaces[name] = namespace
        bootstrap.vms.append(machine)
    return bootstrap


# ---------------------------------------------------------------------------
# Equivalence checking against the Phase 2 frontend
# ---------------------------------------------------------------------------


def _describe(value: Any) -> str:
    """Render a constant or instruction argument for a diagnostic."""
    if isinstance(value, CodeObject):
        return f"<code {value.qualname or value.name}>"
    return repr(value)


def _diff_tuple(
    label: str,
    expected: Any,
    actual: Any,
    report: list[str],
) -> None:
    """Compare two sequences element-wise, reporting every difference."""
    left = list(expected)
    right = list(actual)
    if len(left) != len(right):
        report.append(f"{label}: length {len(left)} != {len(right)}")
    for index in range(min(len(left), len(right))):
        if left[index] != right[index]:
            report.append(
                f"{label}[{index}]: {_describe(left[index])} != "
                f"{_describe(right[index])}"
            )


def diff_code(
    expected: CodeObject,
    actual: CodeObject,
    *,
    label: str = "<module>",
) -> list[str]:
    """Return the structural differences between two code objects.

    The comparison is recursive through nested ``CodeObject`` constants, so an
    empty list means the two frontends agreed on the complete instruction
    stream: opcodes, arguments, line/column tables, pools and signatures.

    Args:
        expected: Bytecode produced by :mod:`verity.compiler`.
        actual: Bytecode produced by the self-hosted frontend.
        label: Name used to prefix diagnostics.

    Returns:
        A list of human-readable differences; empty when equivalent.
    """
    report: list[str] = []
    for attribute in ("name", "qualname", "kind", "filename"):
        if getattr(expected, attribute) != getattr(actual, attribute):
            report.append(
                f"{label}.{attribute}: {getattr(expected, attribute)!r} != "
                f"{getattr(actual, attribute)!r}"
            )
    _diff_tuple(f"{label}.params", expected.params, actual.params, report)
    _diff_tuple(f"{label}.varnames", expected.varnames, actual.varnames, report)
    _diff_tuple(f"{label}.names", expected.names, actual.names, report)
    _diff_tuple(f"{label}.linetable", expected.linetable, actual.linetable, report)
    _diff_tuple(
        f"{label}.columntable", expected.columntable, actual.columntable, report
    )

    left_consts = list(expected.consts)
    right_consts = list(actual.consts)
    if len(left_consts) != len(right_consts):
        report.append(
            f"{label}.consts: length {len(left_consts)} != {len(right_consts)}"
        )
    for index in range(min(len(left_consts), len(right_consts))):
        left = left_consts[index]
        right = right_consts[index]
        if isinstance(left, CodeObject) and isinstance(right, CodeObject):
            report.extend(diff_code(left, right, label=f"{label}.consts[{index}]"))
        elif left != right:
            report.append(
                f"{label}.consts[{index}]: {_describe(left)} != {_describe(right)}"
            )

    left_ops = list(expected.instructions)
    right_ops = list(actual.instructions)
    if len(left_ops) != len(right_ops):
        report.append(
            f"{label}.instructions: length {len(left_ops)} != {len(right_ops)}"
        )
    for index in range(min(len(left_ops), len(right_ops))):
        left_op = left_ops[index]
        right_op = right_ops[index]
        if left_op.op != right_op.op:
            report.append(
                f"{label}[{index}]: {left_op.op.value} != {right_op.op.value}"
            )
            continue
        if left_op.arg != right_op.arg:
            report.append(
                f"{label}[{index}] {left_op.op.value}: "
                f"{_describe(left_op.arg)} != {_describe(right_op.arg)}"
            )
        if left_op.line != right_op.line or left_op.column != right_op.column:
            report.append(
                f"{label}[{index}] {left_op.op.value}: location "
                f"{left_op.line}:{left_op.column} != "
                f"{right_op.line}:{right_op.column}"
            )
    return report



def compile_source(source: str, *, path: str = "<string>") -> CodeObject:
    """Compile ``source`` with a freshly loaded self-hosted frontend."""
    return load().compile_source(source, path=path)

def module_source(name: str) -> str:
    """Read the source of bootstrap module ``name``.

    Raises:
        BootstrapError: If the file is missing or unreadable.
    """
    location = source_path(name)
    try:
        return location.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise BootstrapError(
            f"cannot read self-hosted source {location}: {exc.strerror or exc}"
        ) from exc
