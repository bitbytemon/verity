"""Native algebraic data types and verification scopes for Verity programs.

Phase 1.5 makes a small set of names ambient in every Verity module, so a verified
program never has to import them first:

``Option[T]`` / ``Some`` / ``Nothing``
    A value that is either present or absent.  ``Nothing`` is a singleton
    ``Option`` value, so it can be assigned to any ``Option[T]`` annotation.
``Result[T, E]`` / ``Ok`` / ``Err``
    A value that is either a success (``T``) or a failure (``E``).
``verification_scope``
    A ``with`` block that activates invariants for its body: every tactic
    executed inside the block is checked against them, and the block records the
    violations it observes.
``tactic`` / ``invariant`` / ``State`` / ``Violation``
    Re-exported from :mod:`verity.dag` so decorators work natively.

Example::

    with verification_scope(invariants=[bounded], name="loop") as scope:
        goal = step(State(0))
        scope.check(goal)

:func:`runtime_namespace` is the mapping of ambient names the runner injects
into the module globals before executing a verified program.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar, cast

from .dag import (
    RegisteredInvariant,
    State,
    check_invariants,
    coerce_invariant,
    enter_scope,
    exit_scope,
    invariant,
    set_strict,
    tactic,
)
from .errors import VerityRuntimeError, VerityTacticError, VerityVerificationError, Violation

__all__ = [
    "Err",
    "Nothing",
    "Ok",
    "Option",
    "Result",
    "Some",
    "VerificationScope",
    "runtime_namespace",
    "verification_scope",
]

T = TypeVar("T")
U = TypeVar("U")
E = TypeVar("E")
F = TypeVar("F")


# ---------------------------------------------------------------------------
# Option
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Option(Generic[T]):
    """A value that is either present (``Some``) or absent (``Nothing``).

    Attributes:
        present: ``True`` for ``Some(value)``, ``False`` for ``Nothing``.
        value: The wrapped payload (``None`` for ``Nothing``).
    """

    present: bool
    value: T | None = None

    @property
    def is_some(self) -> bool:
        """``True`` when the option carries a value."""
        return self.present

    @property
    def is_none(self) -> bool:
        """``True`` for ``Nothing``."""
        return not self.present

    def unwrap(self) -> T:
        """Return the payload.

        Raises:
            VerityRuntimeError: If the option is ``Nothing``.
        """
        if not self.present:
            raise VerityRuntimeError("cannot unwrap Nothing")
        return cast(T, self.value)

    def unwrap_or(self, default: U) -> Any:
        """Return the payload, or ``default`` when empty."""
        return self.value if self.present else default

    def map(self, fn: Callable[[T], U]) -> Option[U]:
        """Apply ``fn`` to the payload, leaving ``Nothing`` untouched."""
        if not self.present:
            return Nothing
        return Some(fn(cast(T, self.value)))

    def __bool__(self) -> bool:
        return self.present

    def __repr__(self) -> str:
        return f"Some({self.value!r})" if self.present else "Nothing"


def Some(value: T) -> Option[T]:
    """Build ``Some(value)``, i.e. a present :class:`Option`."""
    return Option(True, value)


#: The empty :class:`Option`; it inhabits every ``Option[T]``.
Nothing: Option[Any] = Option(False)


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Result(Generic[T, E]):
    """A value that is either a success (``Ok``) or a failure (``Err``).

    Attributes:
        ok: ``True`` for ``Ok(value)``, ``False`` for ``Err(error)``.
        value: The success payload (``None`` for an error).
        error: The failure payload (``None`` for a success).
    """

    ok: bool
    value: Any = None
    error: Any = None

    @property
    def is_ok(self) -> bool:
        """``True`` when the result is a success."""
        return self.ok

    @property
    def is_err(self) -> bool:
        """``True`` when the result is a failure."""
        return not self.ok

    def unwrap(self) -> T:
        """Return the success payload.

        Raises:
            VerityRuntimeError: If the result is an ``Err``.
        """
        if not self.ok:
            raise VerityRuntimeError(f"cannot unwrap Err({self.error!r})")
        return cast(T, self.value)

    def unwrap_error(self) -> E:
        """Return the failure payload.

        Raises:
            VerityRuntimeError: If the result is an ``Ok``.
        """
        if self.ok:
            raise VerityRuntimeError(f"cannot unwrap_error Ok({self.value!r})")
        return cast(E, self.error)

    def unwrap_or(self, default: U) -> Any:
        """Return the success payload, or ``default`` for an ``Err``."""
        return self.value if self.ok else default

    def map(self, fn: Callable[[T], U]) -> Result[U, E]:
        """Apply ``fn`` to a success payload, propagating ``Err``."""
        if not self.ok:
            return cast("Result[U, E]", self)
        return Ok(fn(cast(T, self.value)))

    def map_error(self, fn: Callable[[E], F]) -> Result[T, F]:
        """Apply ``fn`` to a failure payload, propagating ``Ok``."""
        if self.ok:
            return cast("Result[T, F]", self)
        return Err(fn(cast(E, self.error)))

    def __bool__(self) -> bool:
        return self.ok

    def __repr__(self) -> str:
        label = "Ok" if self.ok else "Err"
        payload = self.value if self.ok else self.error
        return f"{label}({payload!r})"


def Ok(value: T) -> Result[T, E]:
    """Build ``Ok(value)``, i.e. a successful :class:`Result`."""
    return Result(True, value, None)


def Err(error: E) -> Result[T, E]:
    """Build ``Err(error)``, i.e. a failed :class:`Result`."""
    return Result(False, None, error)


# ---------------------------------------------------------------------------
# Verification scopes
# ---------------------------------------------------------------------------


def _as_invariants(invariants: Any) -> tuple[Any, ...]:
    """Normalise the ``invariants`` argument of :func:`verification_scope`."""
    if invariants is None:
        return ()
    if isinstance(invariants, RegisteredInvariant):
        return (invariants,)
    if isinstance(invariants, (str, bytes)):
        raise VerityTacticError(
            "verification_scope(invariants=...) expects callables, got a string"
        )
    if callable(invariants):
        return (invariants,)
    try:
        return tuple(invariants)
    except TypeError as exc:
        raise VerityTacticError(
            "verification_scope(invariants=...) expects an iterable of callables"
        ) from exc


class VerificationScope:
    """The runtime object behind ``with verification_scope(...) as scope``.

    While the block runs, the scope's invariants belong to
    :func:`verity.dag.active_invariants`, so every tactic inside the block is
    checked against them.  The scope also records the violations it observes in
    :attr:`violations` and exposes them through :attr:`ok`.

    Args:
        invariants: A callable, a ``RegisteredInvariant``, or an iterable of
            either.  Functions decorated with ``@invariant`` keep their
            registered name; plain callables are wrapped under a
            scope-qualified name.
        strict: When given, strict invariant filtering is switched to this value
            for the duration of the block (and restored afterwards).
        name: Label of the scope; defaults to ``"scope"``.
    """

    def __init__(
        self,
        invariants: Any = (),
        *,
        strict: bool | None = None,
        name: str | None = None,
    ) -> None:
        self._name = str(name) if name else "scope"
        self._strict = None if strict is None else bool(strict)
        self._previous_strict: bool | None = None
        self._raw = _as_invariants(invariants)
        for item in self._raw:  # fail early, before the block is entered
            coerce_invariant(item)
        self._invariants: tuple[RegisteredInvariant, ...] = ()
        self._violations: tuple[Violation, ...] = ()
        self._active = False

    # ----------------------------------------------------------------- reading

    @property
    def name(self) -> str:
        """Label of this scope."""
        return self._name

    @property
    def active(self) -> bool:
        """``True`` while the ``with`` block is running."""
        return self._active

    @property
    def strict(self) -> bool | None:
        """Strict-mode override requested for this scope, if any."""
        return self._strict

    @property
    def invariants(self) -> tuple[RegisteredInvariant, ...]:
        """The normalised invariants activated by this scope."""
        return self._invariants

    @property
    def violations(self) -> tuple[Violation, ...]:
        """Every violation recorded by :meth:`check` or :meth:`require`."""
        return self._violations

    @property
    def ok(self) -> bool:
        """``True`` when no violation has been recorded."""
        return not self._violations

    # ---------------------------------------------------------------- entering

    def __enter__(self) -> VerificationScope:
        if self._active:
            raise VerityTacticError(f"verification scope {self._name!r} is already active")
        if self._strict is not None:
            self._previous_strict = set_strict(self._strict)
        self._invariants = enter_scope(self._name, self._raw)
        self._active = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> bool:
        exit_scope(self._name)
        if self._previous_strict is not None:
            set_strict(self._previous_strict)
            self._previous_strict = None
        self._active = False
        return False

    # --------------------------------------------------------------- verifying

    def _evaluate(self, state: State) -> tuple[Violation, ...]:
        violations = check_invariants(state, invariants=self._invariants)
        if violations:
            self._violations = self._violations + violations
            state._invalidate(violations)
        return violations

    def check(self, state: State) -> State:
        """Record ``state`` against this scope's invariants and return it.

        Violations are appended to :attr:`violations` and condemn the state, but
        nothing is raised.
        """
        self._evaluate(state)
        return state

    def require(self, state: State) -> State:
        """Like :meth:`check`, but raise when the state violates the scope.

        Raises:
            VerityVerificationError: If any invariant of this scope fails.
        """
        violations = self._evaluate(state)
        if violations:
            raise VerityVerificationError(
                f"verification scope {self._name!r} rejected state {state.id}",
                state_id=state.id,
                violations=violations,
            )
        return state

    def __repr__(self) -> str:
        status = "active" if self._active else "closed"
        return (
            f"VerificationScope({self._name!r}, {status}, "
            f"{len(self._invariants)} invariant(s))"
        )


def verification_scope(
    invariants: Any = (),
    *,
    strict: bool | None = None,
    name: str | None = None,
) -> VerificationScope:
    """Activate ``invariants`` for the duration of a ``with`` block.

    Works as a plain function so it reads naturally in Verity source::

        with verification_scope(invariants=[bounded], name="loop") as scope:
            goal = step(State(0))

    Args:
        invariants: A callable, a ``RegisteredInvariant``, or an iterable of
            either.
        strict: Optional strict-mode override for the block.
        name: Label used in diagnostics and :attr:`VerificationScope.name`.
    """
    return VerificationScope(invariants, strict=strict, name=name)


# ---------------------------------------------------------------------------
# Runtime namespace
# ---------------------------------------------------------------------------


def runtime_namespace() -> dict[str, Any]:
    """Ambient names the runner injects before executing a verified module."""
    return {
        "Option": Option,
        "Result": Result,
        "Some": Some,
        "Nothing": Nothing,
        "Ok": Ok,
        "Err": Err,
        "VerificationScope": VerificationScope,
        "verification_scope": verification_scope,
        "State": State,
        "Violation": Violation,
        "tactic": tactic,
        "invariant": invariant,
    }
