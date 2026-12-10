"""Errors and diagnostics shared by the whole Verity bootstrap kernel.

The hierarchy mirrors the two failure phases Verity enforces *before* a result can
be trusted::

    VerityError
    ├── VerityTypeError          static type checking rejected the source
    ├── VerityRuntimeError       executing an otherwise well-typed module failed
    ├── VerityVerificationError  an @invariant rejected a transition or a trail
    ├── VerityTacticError        the DAG framework was used incorrectly
    └── VeritySearchExhausted    no verified path exists inside the budget

Every error derives from :class:`VerityError`, so the runner can guard an entire
compile-and-verify pipeline with one ``except`` clause.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

__all__ = [
    "Diagnostic",
    "VerityError",
    "VerityRuntimeError",
    "VeritySearchExhausted",
    "VerityTacticError",
    "VerityTypeError",
    "VerityVerificationError",
    "Violation",
]


@dataclass(frozen=True)
class Diagnostic:
    """A single static-analysis finding produced by the type checker.

    Attributes:
        code: Stable machine-readable code (``"VRT100"``, ``"VRT120"``, ...).
        message: Human readable explanation.
        filename: Source file the finding belongs to.
        line: One-based line number (``0`` when unknown).
        column: One-based column number (``0`` when unknown).
        severity: ``"error"`` for hard compile errors, ``"warning"`` otherwise.
    """

    code: str
    message: str
    filename: str = "<string>"
    line: int = 0
    column: int = 0
    severity: str = "error"

    def __str__(self) -> str:
        location = f"{self.filename}:{self.line}" if self.line else self.filename
        if self.column:
            location = f"{location}:{self.column}"
        return f"{location}: {self.severity} {self.code}: {self.message}"

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this diagnostic."""
        return {
            "code": self.code,
            "message": self.message,
            "filename": self.filename,
            "line": self.line,
            "column": self.column,
            "severity": self.severity,
        }


def _format_diagnostics(diagnostics: Sequence[Diagnostic]) -> str:
    return "\n".join(f"  {diagnostic}" for diagnostic in diagnostics)


class VerityError(Exception):
    """Base class for every error raised by Verity."""


class VerityTypeError(VerityError):
    """Static type error raised when the source violates Verity's typing rules.

    Attributes:
        diagnostics: Every finding that contributed to the failure.
        code: Code of the first diagnostic (or an explicit code).
        filename / line / column: Location of the first diagnostic, if any.
        source: Optional offending source snippet.
    """

    default_code = "VRT100"

    def __init__(
        self,
        message: str | None = None,
        *,
        diagnostics: Sequence[Diagnostic] = (),
        code: str | None = None,
        filename: str | None = None,
        line: int | None = None,
        column: int | None = None,
        source: str | None = None,
    ) -> None:
        findings: tuple[Diagnostic, ...] = tuple(diagnostics)
        if message is None:
            if findings:
                message = f"static type check failed with {len(findings)} error(s):\n" + (
                    _format_diagnostics(findings)
                )
            else:
                message = "static type check failed"
        self.message = message
        self.diagnostics = findings
        first = findings[0] if findings else None
        self.code = code or (first.code if first else self.default_code)
        self.filename = filename or (first.filename if first else None)
        self.line = line if line is not None else (first.line if first else None)
        self.column = column if column is not None else (first.column if first else None)
        self.source = source
        super().__init__(message)

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True)
class Violation:
    """A single failed invariant check.

    Attributes:
        invariant: Name of the invariant that failed.
        message: Human readable reason (e.g. ``"evaluated to False"``).
    """

    invariant: str
    message: str = ""

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this violation."""
        return {"invariant": self.invariant, "message": self.message}

    def __str__(self) -> str:
        return f"{self.invariant}: {self.message}" if self.message else self.invariant


class VerityVerificationError(VerityError):
    """Raised when an invariant rejects a state transition or a replayed path."""

    def __init__(
        self,
        message: str,
        *,
        state_id: str | None = None,
        violations: Sequence[Violation] = (),
    ) -> None:
        super().__init__(message)
        self.message = message
        self.state_id = state_id
        self.violations: tuple[Violation, ...] = tuple(violations)

    def __str__(self) -> str:
        return self.message


class VerityTacticError(VerityError):
    """Raised when the DAG framework is used incorrectly."""


class VerityRuntimeError(VerityError):
    """Raised when executing a statically valid module fails at runtime.

    Attributes:
        phase: Which execution stage failed (``"compile"`` or ``"runtime"``).
    """

    def __init__(self, message: str, *, phase: str = "runtime") -> None:
        super().__init__(message)
        self.message = message
        self.phase = phase

    def __str__(self) -> str:
        return self.message


class VeritySearchExhausted(VerityError):
    """Raised when a search cannot produce a verified path.

    Attributes:
        explored: Number of states that were expanded before giving up.
        visited: Number of distinct states that were seen.
    """

    def __init__(self, message: str, *, explored: int = 0, visited: int = 0) -> None:
        super().__init__(message)
        self.message = message
        self.explored = explored
        self.visited = visited

    def __str__(self) -> str:
        return self.message
