"""Verity Verification Engine: the execution DAG, tactics and invariants.

This module is a direct port of the Monty execution kernel into Verity.  Every
computation step is a :class:`State` node that remembers its parents; a
``@tactic`` grows the graph, and every registered ``@invariant`` is re-checked on
each new node.  Verification replays the trail from the root instead of trusting
stored flags, which makes the audit trail tamper-evident.

Verity adds one artefact on top of the Monty mechanics: :class:`TraceLog`, an
immutable, JSON-friendly snapshot of a trail with a structural SHA-256
:attr:`~TraceLog.digest`.  The digest ignores process-local node ids, so the same
derivation always produces the same proof fingerprint.  :class:`TraceRecorder`
captures every state created inside a ``with`` block so the runner can emit that
proof trace for a full execution.

Example::

    from verity.dag import State, tactic, invariant, verify_path, TraceLog

    @invariant(name="non_negative")
    def non_negative(state: State) -> bool:
        return state.data >= 0

    @tactic(name="add")
    def add(state: State, amount: int = 1) -> int:
        return state.data + amount

    goal = add(add(State(0), 2), 2)
    verify_path(goal)          # True: the whole trail re-checks
    TraceLog.of(goal).digest   # stable structural fingerprint
"""

from __future__ import annotations

import functools
import hashlib
import heapq
import itertools
import json
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .errors import (
    VeritySearchExhausted,
    VerityTacticError,
    VerityVerificationError,
    Violation,
)

__all__ = [
    "PARENT_INVALID",
    "Kernel",
    "SearchEngine",
    "SearchStats",
    "State",
    "TraceEntry",
    "TraceLog",
    "TraceRecorder",
    "VerificationReport",
    "active_invariants",
    "active_scope_names",
    "assert_path",
    "audit_path",
    "check_invariants",
    "clear_invariants",
    "clear_scopes",
    "coerce_invariant",
    "enter_scope",
    "exit_scope",
    "format_path",
    "freeze",
    "invariant",
    "invariant_name",
    "is_invariant",
    "is_strict",
    "is_tactic",
    "jsonable",
    "register_invariant",
    "registered_invariants",
    "scoped_invariants",
    "set_strict",
    "tactic",
    "tactic_name",
    "unregister_invariant",
    "verify_path",
]

#: Pseudo-invariant recorded when a tactic is applied to an already invalid state.
PARENT_INVALID = "parent_invalid"

TACTIC_MARK = "__verity_tactic__"
INVARIANT_MARK = "__verity_invariant__"

_NODE_IDS = itertools.count()

InvariantFn = Callable[["State"], Any]
TacticFn = Callable[..., "State | None"]
Strategy = str



def freeze(value: Any) -> Any:
    """Return a hashable, order-stable, deep snapshot of ``value``.

    The result is used as the structural identity of a state (``State.key``) so
    the search engine can deduplicate states without relying on object identity.
    Containers are normalised (``list``/``tuple`` both become tuples,
    ``set``/``frozenset`` both become frozensets, mappings become sorted tuples of
    key/value pairs), which makes ``freeze`` insensitive to insertion order.
    """
    if isinstance(value, State):
        return value.key
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    if isinstance(value, Mapping):
        pairs = ((freeze(key), freeze(item)) for key, item in value.items())
        return tuple(sorted(pairs, key=repr))
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze(item) for item in value)
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return ("__verity_object__", type(value).__qualname__, repr(value))


def jsonable(value: Any) -> Any:
    """Best-effort conversion of a payload into something ``json.dumps`` accepts."""
    if isinstance(value, State):
        return value.to_dict(nested=False)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        return [jsonable(item) for item in sorted(value, key=repr)]
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return value.hex()
    return repr(value)


class State:
    """A single node of the execution DAG.

    Args:
        data: The payload of this state (treated as immutable).
        prev: Parent state(s); pass a single ``State`` or an iterable of them.
        op: Name of the tactic that produced this state (``"init"`` for a root).
        is_valid: Initial validity flag.
        violations: Violations recorded when the node was created.

    The wrapper is immutable in style: ``data``, ``prev`` and ``op`` cannot be
    rebound, while :attr:`is_valid` stays writable so the verification kernel can
    condemn a node without breaking the graph.
    """

    __slots__ = (
        "_data",
        "_depth",
        "_id",
        "_is_valid",
        "_key",
        "_op",
        "_prev",
        "_violations",
    )

    def __init__(
        self,
        data: Any,
        *,
        prev: Any = (),
        op: str = "init",
        is_valid: bool = True,
        violations: Iterable[Violation] = (),
    ) -> None:
        if isinstance(prev, State):
            prev = (prev,)
        parents: tuple[State, ...] = tuple(prev)
        for parent in parents:
            if not isinstance(parent, State):
                raise VerityTacticError(
                    "State parents must be State instances, got "
                    f"{type(parent).__name__!r}"
                )

        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "_prev", parents)
        object.__setattr__(self, "_op", str(op))
        object.__setattr__(self, "_is_valid", bool(is_valid))
        object.__setattr__(self, "_violations", tuple(violations))
        object.__setattr__(
            self, "_depth", 0 if not parents else 1 + max(p.depth for p in parents)
        )
        object.__setattr__(self, "_key", freeze(data))
        object.__setattr__(self, "_id", f"S{next(_NODE_IDS)}")
        _record_state(self)

    # ----------------------------------------------------------------- reading

    @property
    def data(self) -> Any:
        """The payload of this state."""
        return self._data

    @property
    def prev(self) -> tuple[State, ...]:
        """Parent nodes of this state (empty for a root)."""
        return self._prev

    @property
    def op(self) -> str:
        """Name of the tactic that produced this state."""
        return self._op

    @property
    def is_valid(self) -> bool:
        """``False`` once an invariant has condemned this state."""
        return self._is_valid

    @property
    def violations(self) -> tuple[Violation, ...]:
        """Violations recorded by the kernel when this state was created."""
        return self._violations

    @property
    def depth(self) -> int:
        """Distance to the farthest root, i.e. transitions from the initial state."""
        return self._depth

    @property
    def key(self) -> Any:
        """Structural (hashable) identity of :attr:`data`."""
        return self._key

    @property
    def id(self) -> str:
        """Short, process-unique identifier such as ``"S12"``."""
        return self._id

    @property
    def node_id(self) -> str:
        """Alias of :attr:`id`."""
        return self._id


    # ---------------------------------------------------------------- mutation

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "is_valid":
            object.__setattr__(self, "_is_valid", bool(value))
            return
        raise AttributeError(
            f"{type(self).__name__} is immutable: cannot rebind {name!r}; "
            "derive a child state with a @tactic instead"
        )

    def _invalidate(self, violations: Iterable[Violation] = ()) -> None:
        """Internal: condemn this node (called by the verification kernel).

        Already recorded violations are skipped, so judging the same state twice
        (a tactic that returns another tactic's state, or a state that was
        condemned before being handed back to the engine) is idempotent and the
        audit trail never reports the same failure twice.
        """
        extra = tuple(
            violation for violation in violations if violation not in self._violations
        )
        if extra:
            object.__setattr__(self, "_violations", self._violations + extra)
        object.__setattr__(self, "_is_valid", False)

    # ------------------------------------------------------------------- graph

    def trace(self) -> list[State]:
        """Return this node and all its ancestors, ordered root(s) first.

        The walk is iterative (so long searches never hit the recursion limit)
        and each node appears exactly once, hence a fan-in DAG yields a valid
        topological order.
        """
        ordered: list[State] = []
        seen: set = set()
        stack: list[tuple[State, bool]] = [(self, False)]
        while stack:
            node, expanded = stack.pop()
            if expanded:
                ordered.append(node)
                continue
            identity = id(node)
            if identity in seen:
                continue
            seen.add(identity)
            stack.append((node, True))
            for parent in reversed(node._prev):
                if id(parent) not in seen:
                    stack.append((parent, False))
        return ordered

    def ancestors(self) -> list[State]:
        """Every state leading to this one, root first (``trace()[:-1]``)."""
        return self.trace()[:-1]

    def trace_ops(self) -> list[str]:
        """Names of the tactics applied along :meth:`trace`."""
        return [state._op for state in self.trace()]

    def trace_log(self) -> TraceLog:
        """Return this node's immutable proof trace."""
        return TraceLog.of(self)

    # ----------------------------------------------------------- serialisation

    def to_dict(self, *, nested: bool = True) -> dict:
        """Serialise the execution graph into JSON-friendly dicts.

        Args:
            nested: ``True`` (default) returns the ancestor tree, with shared
                nodes collapsed into ``{"ref": "<id>"}`` leaves.  ``False``
                returns a flat audit trail of the whole path.
        """
        if nested:
            return self._tree({})

        trail = self.trace()
        return {
            "root": trail[0].id,
            "target": self.id,
            "depth": self.depth,
            "ops": [state.op for state in trail],
            "nodes": [
                {
                    "step": step,
                    "id": state.id,
                    "op": state.op,
                    "depth": state.depth,
                    "data": jsonable(state.data),
                    "is_valid": state.is_valid,
                    "violations": [
                        violation.as_dict() for violation in state.violations
                    ],
                    "parents": [parent.id for parent in state.prev],
                }
                for step, state in enumerate(trail)
            ],
        }

    def to_json(self, *, nested: bool = True, indent: int | None = 2) -> str:
        """Convenience wrapper around :meth:`to_dict` plus ``json.dumps``."""
        return json.dumps(self.to_dict(nested=nested), indent=indent, default=str)

    def _tree(self, emitted: dict) -> dict:
        if self._id in emitted:
            return {"ref": self._id}
        emitted[self._id] = True
        return {
            "id": self._id,
            "op": self._op,
            "depth": self._depth,
            "data": jsonable(self._data),
            "is_valid": self._is_valid,
            "violations": [violation.as_dict() for violation in self._violations],
            "parents": [parent._tree(emitted) for parent in self._prev],
        }

    # ------------------------------------------------------------ dunder glue

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, State):
            return NotImplemented
        return self._key == other._key

    def __hash__(self) -> int:
        return hash(self._key)

    def __repr__(self) -> str:
        status = "" if self._is_valid else ", invalid"
        return (
            f"State({self._id}, op={self._op!r}, data={self._data!r}, "
            f"depth={self._depth}{status})"
        )



# ---------------------------------------------------------------------------
# Trace recording
# ---------------------------------------------------------------------------

#: Every state created while a :class:`TraceRecorder` is active.
_ACTIVE_RECORDERS: list[TraceRecorder] = []


def _record_state(state: State) -> None:
    """Internal: notify the innermost active recorder about a new node."""
    if _ACTIVE_RECORDERS:
        _ACTIVE_RECORDERS[-1]._capture(state)


def _data_digest(data: Any) -> str:
    """Stable SHA-256 of a state payload (process ids never leak in)."""
    encoded = json.dumps(
        jsonable(data), sort_keys=True, separators=(",", ":"), default=repr
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class TraceEntry:
    """One immutable step of a proof trace.

    Attributes:
        step: Zero-based position of the state in the trail.
        op: Tactic applied to produce the state (``"init"`` for a root).
        depth: Distance from the root state.
        digest: SHA-256 of the payload.
        is_valid: Validity flag at capture time.
        violations: Names of the invariants broken by this step.
    """

    step: int
    op: str
    depth: int
    digest: str
    is_valid: bool
    violations: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this entry."""
        return {
            "step": self.step,
            "op": self.op,
            "depth": self.depth,
            "digest": self.digest,
            "is_valid": self.is_valid,
            "violations": list(self.violations),
        }

    @property
    def short_digest(self) -> str:
        """First 12 hex characters of :attr:`digest` (handy in tables)."""
        return self.digest[:12]


@dataclass(frozen=True)
class TraceLog:
    """An immutable, JSON-friendly snapshot of a full execution trail.

    The :attr:`digest` is a structural fingerprint: it hashes the ordered op
    names, depths and payload digests, never the process-local ``"S<n>"`` ids.
    Re-running the same derivation therefore yields the same proof fingerprint,
    while any tampering with the trail changes it.
    """

    goal_digest: str
    entries: tuple[TraceEntry, ...] = ()
    path: str = "<string>"

    @classmethod
    def of(cls, goal: State, *, path: str = "<string>") -> TraceLog:
        """Capture the trail leading to ``goal`` as a :class:`TraceLog`."""
        entries = tuple(
            TraceEntry(
                step=step,
                op=state.op,
                depth=state.depth,
                digest=_data_digest(state.data),
                is_valid=state.is_valid,
                violations=tuple(
                    violation.invariant for violation in state.violations
                ),
            )
            for step, state in enumerate(goal.trace())
        )
        return cls(goal_digest=_data_digest(goal.data), entries=entries, path=path)

    @property
    def digest(self) -> str:
        """Structural SHA-256 fingerprint of the whole trail."""
        material = json.dumps(
            [entry.as_dict() for entry in self.entries],
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    @property
    def short_digest(self) -> str:
        """First 12 hex characters of :attr:`digest`."""
        return self.digest[:12]

    @property
    def ops(self) -> tuple[str, ...]:
        """Tactic names in trail order."""
        return tuple(entry.op for entry in self.entries)

    @property
    def goal_op(self) -> str | None:
        """Name of the tactic that produced the goal state."""
        return self.entries[-1].op if self.entries else None

    @property
    def depth(self) -> int:
        """Depth of the goal state."""
        return self.entries[-1].depth if self.entries else 0

    @property
    def is_valid(self) -> bool:
        """``True`` when every captured step is valid."""
        return all(entry.is_valid for entry in self.entries)

    def broken_invariants(self) -> tuple[str, ...]:
        """Names of the invariants violated anywhere along the trail."""
        names: list[str] = []
        for entry in self.entries:
            for name in entry.violations:
                if name not in names:
                    names.append(name)
        return tuple(names)

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this trace."""
        return {
            "path": self.path,
            "goal_digest": self.goal_digest,
            "digest": self.digest,
            "depth": self.depth,
            "is_valid": self.is_valid,
            "ops": list(self.ops),
            "broken_invariants": list(self.broken_invariants()),
            "entries": [entry.as_dict() for entry in self.entries],
        }

    def to_json(self, indent: int | None = 2) -> str:
        """Serialise the trace to JSON."""
        return json.dumps(self.as_dict(), indent=indent, default=str)

    def verify(self) -> bool:
        """``True`` when every step of the captured trail was valid."""
        return self.is_valid

    def __len__(self) -> int:
        return len(self.entries)


class TraceRecorder:
    """Capture every :class:`State` created inside a ``with`` block.

    Example::

        with TraceRecorder(path="example.vty") as recorder:
            goal = add(add(State(1), 2), 3)
        print(recorder.log().ops)         # ('init', 'add', 'add')
        print(recorder.log().digest)      # structural fingerprint

    Recorders nest: the innermost one receives the states.  If the block raises,
    the recorder is still detached and keeps whatever it captured, so failure
    traces can be reported as well.
    """

    def __init__(self, path: str = "<string>") -> None:
        self._path = path
        self._states: list[State] = []
        self._active = False

    # ------------------------------------------------------------- context

    def __enter__(self) -> TraceRecorder:
        _ACTIVE_RECORDERS.append(self)
        self._active = True
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False

    def stop(self) -> None:
        """Detach the recorder (idempotent)."""
        if self._active:
            for index in range(len(_ACTIVE_RECORDERS) - 1, -1, -1):
                if _ACTIVE_RECORDERS[index] is self:
                    del _ACTIVE_RECORDERS[index]
                    break
            self._active = False

    # -------------------------------------------------------------- capture

    def _capture(self, state: State) -> None:
        """Internal: called by :class:`State` for every new node."""
        self._states.append(state)

    @property
    def active(self) -> bool:
        """``True`` while the recorder is attached."""
        return self._active

    @property
    def path(self) -> str:
        """Source path reported in the produced :class:`TraceLog`."""
        return self._path

    @property
    def states(self) -> tuple[State, ...]:
        """States captured so far, in creation order."""
        return tuple(self._states)

    def ops(self) -> tuple[str, ...]:
        """Tactic names of the captured states, in creation order."""
        return tuple(state.op for state in self._states)

    def reset(self) -> None:
        """Forget every captured state while staying attached."""
        self._states.clear()

    def goal(self) -> State | None:
        """Most recently captured state (the natural trace target)."""
        return self._states[-1] if self._states else None

    def log(self, goal: State | None = None, *, path: str | None = None) -> TraceLog:
        """Build a :class:`TraceLog` for ``goal`` (default: last state).

        Raises:
            VerityVerificationError: If nothing was captured and no goal is given.
        """
        target = goal if goal is not None else self.goal()
        if target is None:
            raise VerityVerificationError(
                "TraceRecorder captured no states; run the kernel inside the "
                "with-block or pass an explicit goal",
            )
        return TraceLog.of(target, path=path or self._path)

    def __len__(self) -> int:
        return len(self._states)

    def __repr__(self) -> str:
        return (
            f"TraceRecorder(path={self._path!r}, states={len(self._states)}, "
            f"active={self._active})"
        )


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegisteredInvariant:
    """A callable predicate that every new state must satisfy."""

    name: str
    fn: InvariantFn
    reason: str | None = None
    strict: bool = False

    def evaluate(self, state: State) -> Violation | None:
        """Run the predicate, returning a violation when it does not hold."""
        try:
            outcome = self.fn(state)
        except Exception as exc:  # pragma: no cover - defensive guard
            return Violation(
                self.name,
                self.reason or f"invariant raised {type(exc).__name__}: {exc}",
            )

        if isinstance(outcome, Violation):
            return outcome
        if outcome is None or outcome is True:
            return None
        if outcome is False:
            return Violation(self.name, self.reason or "predicate returned False")
        if isinstance(outcome, str):
            return Violation(self.name, outcome or self.reason or "invariant failed")
        if isinstance(outcome, tuple) and len(outcome) == 2:
            ok, reason = outcome
            if ok:
                return None
            return Violation(self.name, str(reason) if reason else (self.reason or "invariant failed"))
        return None


_INVARIANTS: dict[str, RegisteredInvariant] = {}
_STRICT = False


def invariant(
    fn: InvariantFn | None = None,
    *,
    name: str | None = None,
    reason: str | None = None,
    strict: bool = False,
) -> Any:
    """Register a predicate that every state created by a tactic must satisfy.

    Works both bare (``@invariant``) and configured
    (``@invariant(name="bounded", reason="...")``).  The decorated function is
    returned unchanged, so it stays directly callable.
    """
    if fn is None:
        def decorator(inner: InvariantFn) -> InvariantFn:
            return register_invariant(inner, name=name, reason=reason, strict=strict)

        return decorator

    if not callable(fn):
        raise VerityTacticError(f"@invariant expects a callable, got {type(fn).__name__!r}")
    return register_invariant(fn, name=name, reason=reason, strict=strict)


def register_invariant(
    fn: InvariantFn,
    *,
    name: str | None = None,
    reason: str | None = None,
    strict: bool = False,
) -> InvariantFn:
    """Register ``fn`` under ``name`` (defaults to ``fn.__name__``)."""
    if not callable(fn):
        raise VerityTacticError(f"invariant expects a callable, got {type(fn).__name__!r}")
    registered = RegisteredInvariant(
        name=name or getattr(fn, "__name__", "invariant"),
        fn=fn,
        reason=reason,
        strict=strict,
    )
    setattr(fn, INVARIANT_MARK, registered)
    _INVARIANTS[registered.name] = registered
    return fn


def unregister_invariant(name: str) -> None:
    """Remove the invariant called ``name`` (no-op when absent)."""
    _INVARIANTS.pop(name, None)


def clear_invariants() -> None:
    """Remove every registered invariant (used by tests)."""
    _INVARIANTS.clear()


def clear_scopes() -> None:
    """Deactivate every open verification scope (used by tests)."""
    _SCOPES.clear()


def registered_invariants() -> tuple[RegisteredInvariant, ...]:
    """Every registered invariant, in registration order."""
    return tuple(_INVARIANTS.values())


def active_invariants() -> tuple[RegisteredInvariant, ...]:
    """Invariants relevant to the current strictness setting.

    In strict mode only invariants explicitly marked ``strict=True`` run; in the
    default mode every registered invariant runs.  Invariants activated by an
    open ``verification_scope`` always run, even in strict mode, because the
    block asked for them explicitly.  Duplicates (same name) appear once.
    """
    if not _STRICT:
        base = registered_invariants()
    else:
        base = tuple(item for item in _INVARIANTS.values() if item.strict)

    active: list[RegisteredInvariant] = []
    seen = set()
    for item in base + scoped_invariants():
        if item.name in seen:
            continue
        seen.add(item.name)
        active.append(item)
    return tuple(active)


def is_invariant(obj: Any) -> bool:
    """``True`` when ``obj`` was registered with :func:`invariant`."""
    return isinstance(getattr(obj, INVARIANT_MARK, None), RegisteredInvariant)


def invariant_name(obj: Any) -> str | None:
    """Registered name of an invariant callable, if any."""
    registered = getattr(obj, INVARIANT_MARK, None)
    return registered.name if isinstance(registered, RegisteredInvariant) else None


def set_strict(enabled: bool = True) -> bool:
    """Enable or disable strict invariant filtering; returns the old setting."""
    global _STRICT
    previous = _STRICT
    _STRICT = bool(enabled)
    return previous


def is_strict() -> bool:
    """``True`` when only invariants marked ``strict=True`` run."""
    return _STRICT


def check_invariants(
    state: State,
    *,
    invariants: Iterable[RegisteredInvariant] | None = None,
) -> tuple[Violation, ...]:
    """Evaluate invariants against ``state`` and collect violations."""
    candidates = tuple(invariants) if invariants is not None else active_invariants()
    violations: list[Violation] = []
    for item in candidates:
        violation = item.evaluate(state)
        if violation is not None:
            violations.append(violation)
    return tuple(violations)


def _enforce_invariants(
    state: State,
    *,
    invariants: Iterable[RegisteredInvariant] | None = None,
) -> State:
    """Judge ``state`` and condemn it when an invariant fails; return it.

    Every state transition of the engine funnels through here, whether the new
    node was wrapped by :func:`tactic` or built by hand inside a tactic and
    returned verbatim.  Routing both paths through one function is what makes
    the verification guarantee hold by construction: there is no second way
    for a state to enter the DAG without being evaluated against the invariants
    that are active at the moment of the transition.
    """
    violations = check_invariants(state, invariants=invariants)
    if violations:
        state._invalidate(violations)
    return state


# ---------------------------------------------------------------------------
# Verification scopes
# ---------------------------------------------------------------------------

#: Active ``with verification_scope(...)`` blocks, innermost last.
_SCOPES: list[tuple[str, tuple[RegisteredInvariant, ...]]] = []


def coerce_invariant(obj: Any, *, name: str | None = None) -> RegisteredInvariant:
    """Normalise ``obj`` into a :class:`RegisteredInvariant`.

    Accepts an already built ``RegisteredInvariant``, a function decorated with
    :func:`invariant`, or any plain callable (wrapped on the fly, *without*
    touching the global registry).

    Raises:
        VerityTacticError: If ``obj`` is not callable.
    """
    if isinstance(obj, RegisteredInvariant):
        if name is None or name == obj.name:
            return obj
        return replace(obj, name=name)

    registered = getattr(obj, INVARIANT_MARK, None)
    if isinstance(registered, RegisteredInvariant):
        if name is None or name == registered.name:
            return registered
        return replace(registered, name=name)

    if not callable(obj):
        raise VerityTacticError(
            f"invariant expects a callable, got {type(obj).__name__!r}"
        )
    return RegisteredInvariant(name=name or getattr(obj, "__name__", "invariant"), fn=obj)


def enter_scope(
    name: str, invariants: Iterable[Any] = ()
) -> tuple[RegisteredInvariant, ...]:
    """Activate ``invariants`` for the enclosing ``verification_scope`` block.

    Registered invariants keep their name (so they are not evaluated twice);
    plain callables are wrapped under a scope-qualified name.

    Returns:
        The normalised invariants, in declaration order.
    """
    label = str(name) if name else "scope"
    entries: list[RegisteredInvariant] = []
    for index, item in enumerate(invariants):
        if isinstance(item, RegisteredInvariant) or is_invariant(item):
            entries.append(coerce_invariant(item))
        else:
            base = getattr(item, "__name__", "invariant")
            entries.append(coerce_invariant(item, name=f"{label}:{index}:{base}"))
    _SCOPES.append((label, tuple(entries)))
    return tuple(entries)


def exit_scope(name: str) -> None:
    """Deactivate the innermost scope called ``name``.

    Raises:
        VerityTacticError: If no such scope is active (unbalanced ``with`` block).
    """
    for index in range(len(_SCOPES) - 1, -1, -1):
        if _SCOPES[index][0] == name:
            del _SCOPES[index]
            return
    raise VerityTacticError(f"verification scope {name!r} is not active")


def active_scope_names() -> tuple[str, ...]:
    """Names of the active verification scopes, innermost last."""
    return tuple(label for label, _ in _SCOPES)


def scoped_invariants() -> tuple[RegisteredInvariant, ...]:
    """Every invariant activated by the currently open scopes."""
    return tuple(item for _, items in _SCOPES for item in items)



# ---------------------------------------------------------------------------
# Tactics
# ---------------------------------------------------------------------------


def _collect_parents(
    args: Sequence[Any], kwargs: Mapping[str, Any]
) -> tuple[State, ...]:
    """Return every state passed as an argument, preserving order and identity."""
    parents: list[State] = []
    for candidate in (*args, *kwargs.values()):
        if isinstance(candidate, State) and all(
            candidate is not seen for seen in parents
        ):
            parents.append(candidate)
    return tuple(parents)


def tactic(fn: TacticFn | None = None, *, name: str | None = None) -> Any:
    """Turn a function into a DAG-growing tactic.

    The decorated function receives the parent :class:`State` objects it is given
    and returns either the new payload or an explicit :class:`State`:

    * a plain return value ``v`` becomes ``State(v, prev=<state args>, op=name)``;
    * ``None`` means "dead end" and is propagated unchanged;
    * a returned :class:`State` is used verbatim, so tactics can branch by
      building several children themselves; it is still judged by the active
      invariants before it is returned.

    Invariants run automatically for every state produced here, whichever of the
    three forms the tactic uses -- an explicit ``State`` cannot bypass them.
    """
    if fn is None:
        def decorator(inner: TacticFn) -> TacticFn:
            return tactic(inner, name=name)

        return decorator

    if not callable(fn):
        raise VerityTacticError(
            f"@tactic expects a callable, got {type(fn).__name__!r}"
        )

    label = name or getattr(fn, "__name__", "tactic")

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> State | None:
        parents = _collect_parents(args, kwargs)
        result = fn(*args, **kwargs)
        if result is None:
            return None
        if isinstance(result, State):
            if result.op == "init" and parents:
                result = State(result.data, prev=parents, op=label)
            return _enforce_invariants(result)

        child = State(result, prev=parents, op=label)
        return _enforce_invariants(child)

    setattr(wrapper, TACTIC_MARK, True)
    wrapper.__tactic_name__ = label
    wrapper.__tactic_fn__ = fn
    return wrapper


def is_tactic(obj: Any) -> bool:
    """``True`` when ``obj`` was decorated with :func:`tactic`."""
    return bool(getattr(obj, TACTIC_MARK, False))


def tactic_name(obj: Any) -> str | None:
    """Declared name of a tactic callable, if any."""
    return getattr(obj, "__tactic_name__", None) if is_tactic(obj) else None




# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerificationReport:
    """The result of re-checking an entire trail.

    Attributes:
        states: Number of nodes visited along the trail.
        failures: Violations found, in trail order.
        replayed: ``True`` when the invariants were re-evaluated from scratch.
        path: Source path reported by the caller.
    """

    states: int
    failures: tuple[Violation, ...] = ()
    replayed: bool = True
    path: str = "<string>"

    @property
    def ok(self) -> bool:
        """``True`` when the trail is fully verified."""
        return not self.failures

    @property
    def violations(self) -> tuple[Violation, ...]:
        """Alias of :attr:`failures`."""
        return self.failures

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this report."""
        return {
            "path": self.path,
            "ok": self.ok,
            "states": self.states,
            "replayed": self.replayed,
            "failures": [failure.as_dict() for failure in self.failures],
        }

    def summary(self) -> str:
        """One-line human readable summary."""
        if self.ok:
            return f"verified {self.states} state(s) along {self.path}"
        names = ", ".join(sorted({failure.invariant for failure in self.failures}))
        return f"failed after {self.states} state(s): {names}"


def audit_path(
    state: State,
    *,
    path: str = "<string>",
    invariants: Iterable[RegisteredInvariant] | None = None,
) -> VerificationReport:
    """Replay the trail to ``state`` and report every violation found.

    Verification never trusts the flags stored on the nodes: each state is
    re-evaluated against the currently active invariants, so a graph built
    before an invariant was registered (or after one was removed) is judged by
    today's contract.
    """
    trail = state.trace()
    failures: list[Violation] = []
    for node in trail:
        for violation in check_invariants(node, invariants=invariants):
            failures.append(violation)
        for violation in node.violations:
            if violation not in failures:
                failures.append(violation)
        if not node.is_valid and not node.violations:
            failures.append(
                Violation(
                    PARENT_INVALID,
                    f"state {node.id} was condemned by the kernel",
                )
            )
    return VerificationReport(
        states=len(trail), failures=tuple(failures), replayed=True, path=path
    )


def verify_path(
    state: State,
    *,
    path: str = "<string>",
    invariants: Iterable[RegisteredInvariant] | None = None,
) -> bool:
    """``True`` when every state along the trail satisfies the invariants."""
    return audit_path(state, path=path, invariants=invariants).ok


def assert_path(
    state: State,
    *,
    path: str = "<string>",
    invariants: Iterable[RegisteredInvariant] | None = None,
) -> VerificationReport:
    """Return the audit report, raising :class:`VerityVerificationError` on failure."""
    report = audit_path(state, path=path, invariants=invariants)
    if not report.ok:
        details = "; ".join(str(failure) for failure in report.failures)
        raise VerityVerificationError(
            f"path to {state.id} is not verified ({details})",
            state_id=state.id,
            violations=report.failures,
        )
    return report


def format_path(state: State, *, indent: str = "  ") -> str:
    """Render a trail as an aligned, human readable listing."""
    trail = state.trace()
    lines = [f"path to {state.id} ({len(trail)} state(s))"]
    for step, node in enumerate(trail):
        status = "ok" if node.is_valid else "invalid"
        lines.append(
            f"{indent}{step:>2}. {node.id:<5} {node.op:<16} "
            f"depth={node.depth:<3} {status}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Kernel
# ---------------------------------------------------------------------------


class Kernel:
    """The verification kernel: judge states and keep a history of them.

    A kernel can be used in two ways:

    * :meth:`evaluate` / :meth:`apply` condemn a freshly built state as soon as
      it appears (``raise_on_violation=True`` turns that into an exception);
    * :meth:`verify` / :meth:`audit` / :meth:`assert_valid` replay a trail from
      the root, which is the tamper-evident mode used by the runner.

    Args:
        path: Source path reported in audits.
        invariants: Explicit invariant set; defaults to the active registry.
        raise_on_violation: Raise :class:`VerityVerificationError` immediately when
            :meth:`evaluate` finds a broken invariant.
    """

    def __init__(
        self,
        *,
        path: str = "<string>",
        invariants: Iterable[RegisteredInvariant] | None = None,
        raise_on_violation: bool = False,
    ) -> None:
        self._path = path
        self._invariants: tuple[RegisteredInvariant, ...] | None = (
            tuple(invariants) if invariants is not None else None
        )
        self._raise = bool(raise_on_violation)
        self._history: list[State] = []

    # ------------------------------------------------------------- properties

    @property
    def path(self) -> str:
        """Source path reported in audits."""
        return self._path

    @property
    def history(self) -> tuple[State, ...]:
        """States evaluated so far, in evaluation order."""
        return tuple(self._history)

    @property
    def invariants(self) -> tuple[RegisteredInvariant, ...]:
        """The invariant set this kernel enforces."""
        if self._invariants is not None:
            return self._invariants
        return active_invariants()

    def reset(self) -> None:
        """Forget the evaluation history."""
        self._history.clear()

    # -------------------------------------------------------------- judging

    def check(self, state: State) -> tuple[Violation, ...]:
        """Evaluate the invariants against ``state`` without recording it."""
        return check_invariants(state, invariants=self.invariants)

    def evaluate(self, state: State) -> State:
        """Judge ``state``, condemn it when needed and record it in history."""
        violations = self.check(state)
        if violations:
            state._invalidate(violations)
            if self._raise:
                raise VerityVerificationError(
                    f"state {state.id} violates {violations[0].invariant}",
                    state_id=state.id,
                    violations=violations,
                )
        self._history.append(state)
        return state

    def apply(self, fn: TacticFn, *args: Any, **kwargs: Any) -> State | None:
        """Call ``fn`` and evaluate the resulting state (if any)."""
        result = fn(*args, **kwargs)
        if result is None:
            return None
        return self.evaluate(result)

    # -------------------------------------------------------------- replay

    def audit(
        self,
        goal: State,
        *,
        path: str | None = None,
    ) -> VerificationReport:
        """Re-check the whole trail leading to ``goal``."""
        report = audit_path(
            goal,
            path=path or self._path,
            invariants=self.invariants,
        )
        self._history.append(goal)
        return report

    def verify(self, goal: State, *, path: str | None = None) -> bool:
        """``True`` when every state along the trail to ``goal`` is valid."""
        return self.audit(goal, path=path).ok

    def assert_valid(
        self,
        goal: State,
        *,
        path: str | None = None,
    ) -> VerificationReport:
        """Return the report, raising :class:`VerityVerificationError` on failure."""
        report = self.audit(goal, path=path)
        if not report.ok:
            details = "; ".join(str(failure) for failure in report.failures)
            raise VerityVerificationError(
                f"path to {goal.id} is not verified ({details})",
                state_id=goal.id,
                violations=report.failures,
            )
        return report

    def trace_log(
        self,
        goal: State,
        *,
        path: str | None = None,
    ) -> TraceLog:
        """Build the immutable proof trace for ``goal``."""
        return TraceLog.of(goal, path=path or self._path)

    # ----------------------------------------------------------------- dunder

    def __len__(self) -> int:
        return len(self._history)

    def __repr__(self) -> str:
        return (
            f"Kernel(path={self._path!r}, invariants={len(self.invariants)}, "
            f"history={len(self._history)})"
        )


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SearchStats:
    """Bookkeeping produced by a :class:`SearchEngine` run.

    Attributes:
        explored: States popped from the frontier and expanded.
        visited: Distinct states seen (including pruned ones).
        pruned: Children rejected because an invariant condemned them.
        depth: Depth of the returned goal state (``0`` when not found).
        strategy: Strategy that was used.
        elapsed: Wall-clock duration in seconds.
    """

    explored: int = 0
    visited: int = 0
    pruned: int = 0
    depth: int = 0
    strategy: str = "bfs"
    elapsed: float = 0.0

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of these statistics."""
        return {
            "explored": self.explored,
            "visited": self.visited,
            "pruned": self.pruned,
            "depth": self.depth,
            "strategy": self.strategy,
            "elapsed": round(self.elapsed, 6),
        }

    def summary(self) -> str:
        """One-line human readable summary."""
        return (
            f"{self.strategy}: explored={self.explored} visited={self.visited} "
            f"pruned={self.pruned} depth={self.depth}"
        )


class SearchEngine:
    """Breadth-first, depth-first or greedy search over a tactic set.

    Args:
        tactics: One-argument tactic callables taking a :class:`State` and
            returning a child state (or ``None`` for a dead end).
        max_depth: Default depth limit (number of transitions).
        max_nodes: Default expansion budget.
        strategy: Default strategy: ``"bfs"``, ``"dfs"`` or ``"greedy"``.
        heuristic: Optional ``State -> float`` ordering hint for ``"greedy"``.
        kernel: Optional kernel used to judge each generated child.

    Example::

        def bump(state):
            return state.data + 1

        engine = SearchEngine([bump], max_depth=5)
        goal = engine.search(0, lambda state: state.data == 3)
        engine.stats.depth      # 3
    """

    STRATEGIES = ("bfs", "dfs", "greedy")

    def __init__(
        self,
        tactics: Iterable[TacticFn] = (),
        *,
        max_depth: int = 32,
        max_nodes: int = 5000,
        strategy: Strategy = "bfs",
        heuristic: Callable[[State], float] | None = None,
        kernel: Kernel | None = None,
    ) -> None:
        self._tactics: tuple[TacticFn, ...] = tuple(tactics)
        self._max_depth = int(max_depth)
        self._max_nodes = int(max_nodes)
        self._strategy = self._validate(strategy)
        self._heuristic = heuristic
        self._kernel = kernel
        self._stats = SearchStats(strategy=self._strategy)

    # ------------------------------------------------------------- properties

    @staticmethod
    def _validate(strategy: Strategy) -> Strategy:
        normalised = str(strategy).lower()
        if normalised not in SearchEngine.STRATEGIES:
            raise VerityTacticError(
                f"unknown strategy {strategy!r}; choose from "
                f"{', '.join(SearchEngine.STRATEGIES)}"
            )
        return normalised

    @property
    def tactics(self) -> tuple[TacticFn, ...]:
        """The tactic set explored by this engine."""
        return self._tactics

    @property
    def stats(self) -> SearchStats:
        """Statistics of the most recent run."""
        return self._stats

    def add(self, *tactics: TacticFn) -> SearchEngine:
        """Append tactics and return ``self`` (chainable)."""
        self._tactics = self._tactics + tuple(tactics)
        return self

    # ----------------------------------------------------------------- expand

    def _expand(self, state: State) -> list[State]:
        """Apply every tactic to ``state`` and collect the children.

        A tactic may return either a ready-made :class:`State` or a raw payload;
        raw payloads are wrapped into a child of ``state`` named after the
        callable.  Both forms are judged by the invariant registry before they
        are handed to the search loop, so a tactic cannot smuggle an unchecked
        state into the frontier by building it itself.
        """
        children: list[State] = []
        for fn in self._tactics:
            if not callable(fn):
                raise VerityTacticError(
                    f"tactics must be callables, got {type(fn).__name__!r}"
                )
            result = fn(state)
            if result is None:
                continue
            if isinstance(result, State):
                children.append(_enforce_invariants(result))
                continue
            child = State(
                result,
                prev=state,
                op=tactic_name(fn) or getattr(fn, "__name__", "tactic"),
            )
            children.append(_enforce_invariants(child))
        return children

    @staticmethod
    def _goal_predicate(goal: Any) -> Callable[[State], bool]:
        """Normalise a goal into a predicate over states."""
        if callable(goal):
            return lambda state: bool(goal(state))
        target = freeze(goal)
        return lambda state: state.key == target


    # ----------------------------------------------------------------- search

    def search(
        self,
        initial: Any,
        goal: Any,
        *,
        strategy: Strategy | None = None,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> State:
        """Return the first verified state matching ``goal``.

        Args:
            initial: Root payload or an existing :class:`State`.
            goal: Predicate over states, or a payload matched structurally.
            strategy: Overrides the engine default (``"bfs"``/``"dfs"``/
                ``"greedy"``).
            max_depth: Overrides the engine depth limit.
            max_nodes: Overrides the engine expansion budget.

        Raises:
            VeritySearchExhausted: When the budget is exhausted without a match.
        """
        chosen = self._validate(strategy or self._strategy)
        depth_limit = self._max_depth if max_depth is None else int(max_depth)
        budget = self._max_nodes if max_nodes is None else int(max_nodes)
        predicate = self._goal_predicate(goal)
        started = time.perf_counter()

        start = initial if isinstance(initial, State) else State(initial)
        explored = 0
        pruned = 0
        visited = {start.key}
        counter = itertools.count()

        def finish(found: State) -> State:
            self._stats = SearchStats(
                explored=explored,
                visited=len(visited),
                pruned=pruned,
                depth=found.depth,
                strategy=chosen,
                elapsed=time.perf_counter() - started,
            )
            return found

        if predicate(start):
            return finish(start)

        frontier: list[tuple[float, int, State]] = [(0.0, next(counter), start)]

        while frontier:
            if explored >= budget:
                break
            if chosen == "dfs":
                _, _, node = frontier.pop()
            elif chosen == "greedy":
                _, _, node = heapq.heappop(frontier)
            else:
                _, _, node = frontier.pop(0)

            explored += 1
            if node.depth >= depth_limit:
                continue

            for child in self._expand(node):
                if not child.is_valid:
                    pruned += 1
                    continue
                if self._kernel is not None:
                    self._kernel.evaluate(child)
                    if not child.is_valid:
                        pruned += 1
                        continue
                if child.key in visited:
                    continue
                visited.add(child.key)
                if predicate(child):
                    return finish(child)
                priority = (
                    float(self._heuristic(child)) if self._heuristic else 0.0
                )
                frontier.append((priority, next(counter), child))

        self._stats = SearchStats(
            explored=explored,
            visited=len(visited),
            pruned=pruned,
            depth=0,
            strategy=chosen,
            elapsed=time.perf_counter() - started,
        )
        raise VeritySearchExhausted(
            f"no verified path found within {budget} expansion(s) "
            f"and depth {depth_limit}",
            explored=explored,
            visited=len(visited),
        )

    solve = search

    def explore(
        self,
        initial: Any,
        *,
        max_depth: int | None = None,
        max_nodes: int | None = None,
    ) -> list[State]:
        """Expand the reachable graph and return every valid state found."""
        depth_limit = self._max_depth if max_depth is None else int(max_depth)
        budget = self._max_nodes if max_nodes is None else int(max_nodes)

        start = initial if isinstance(initial, State) else State(initial)
        seen = {start.key: start}
        order: list[State] = [start]
        queue: deque = deque([start])
        expanded = 0

        while queue and expanded < budget:
            node = queue.popleft()
            expanded += 1
            if node.depth >= depth_limit:
                continue
            for child in self._expand(node):
                if not child.is_valid or child.key in seen:
                    continue
                seen[child.key] = child
                order.append(child)
                queue.append(child)
        return order

    def __len__(self) -> int:
        return len(self._tactics)

    def __repr__(self) -> str:
        return (
            f"SearchEngine(tactics={len(self._tactics)}, "
            f"strategy={self._strategy!r}, max_depth={self._max_depth})"
        )

