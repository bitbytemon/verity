# Verification model

Verity's kernel represents a computation as a directed acyclic graph (DAG) of
states. Tactics derive states; invariants judge states; scopes control which
invariants are active. This is a runtime verification model, not a theorem
prover or a proof of arbitrary program correctness.

## Contents

- [States and derivations](#states-and-derivations)
- [Tactics](#tactics)
- [Invariants](#invariants)
- [Scopes and audits](#scopes-and-audits)
- [Trace command](#trace-command)
- [What verification does not claim](#what-verification-does-not-claim)

## States and derivations

`State(data)` wraps a payload. A derived state retains its parent state, the
operation name, and any violations found while it was created. States form a
DAG when a step depends on one or more previous states. The kernel can replay
and audit a path rather than trusting a stored validity flag.

## Tactics

`@tactic` marks a transition function whose first argument is a `State`. A
tactic call creates a child state containing the function's result. The
checker verifies the annotated function body and treats calls to a tactic as
producing a `State`.

## Invariants

`@invariant` marks a predicate over a state. Invariants are registered by the
kernel and checked when a tactic derives a new state under an active
verification context. A failing predicate records a violation and marks the
state invalid.

## Scopes and audits

Use `verification_scope` to activate invariants for a lexical block:

```verity
@invariant
def non_negative(state: State) -> bool:
    return state.data >= 0


@tactic
def decrement(state: State) -> int:
    return state.data - 1


with verification_scope(invariants=[non_negative], name="bounded"):
    initial: State = State(1)
    valid: State = decrement(initial)
    invalid: State = decrement(valid)
```

Scopes can be nested and restore their verification settings on exit. A scope
object can inspect `ok` and `violations`, call `check(state)` to obtain a
report, or call `require(state)` to raise when verification fails.

The `strict` option controls strict invariant filtering for the duration of a
scope. Use the scope as the explicit boundary for checked tactic execution.

## Trace command

`verity trace FILE.vty` checks a module and emits a structural trace for its
top-level statements, then audits that trace with a structural invariant.
`--json` produces machine-readable trace and report data. This trace is not a
record of every VM instruction or a proof that all runtime behaviors are
correct.

## What verification does not claim

Static checking ensures that the supported syntax satisfies the checker's
current rules. Runtime invariants check recorded states against registered
predicates. Neither mechanism proves termination, memory safety of arbitrary
native code, correctness of imported Python libraries, or the absence of all
runtime errors. The C backend can trap on invariant violations; see
[Tooling](tooling.md#native-c-backend).
