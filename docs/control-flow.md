# Control flow

Verity supports a compact set of Python-like control-flow statements. The
checker verifies conditions and tracks compatible types across supported
branches.

## Contents

- [Conditions](#conditions)
- [Loops](#loops)
- [Returns and assertions](#returns-and-assertions)
- [Verification scopes](#verification-scopes)
- [Unsupported forms](#unsupported-forms)

## Conditions

`if`, `elif`, and `else` select branches. Conditions must have type `bool`:

```verity
def sign(value: int) -> str:
    if value > 0:
        return "positive"
    elif value < 0:
        return "negative"
    else:
        return "zero"
```

`and`, `or`, and `not` express boolean operations. Conditional expressions
(`yes if condition else no`) are also checked.

## Loops

The subset includes `while` and `for`, along with `break` and `continue`.
`for` binds the loop target using the iterable's element type where known.
`range` is available for integer iteration:

```verity
total: int = 0
for value in range(1, 5):
    total += value
```

The example leaves `total` as `10`. Comprehensions and asynchronous loops are
not supported.

## Returns and assertions

`return` is checked against the function's declared result type. Use `None`
for functions with no result value. `assert condition, message` checks that
the condition is boolean; the native backend lowers assertions to runtime
checks.

`raise` is accepted by the checker and VM. `try` / `except` is not part of the
checked subset, so nothing inside a program can catch what a `raise` throws: the
native backend lowers it to the runtime trap (the check an `assert` fails
through), which prints the message with the source position and exits 70.

## Verification scopes

`with verification_scope(...)` activates invariants for the block. The
context can accept `invariants`, `strict`, and `name` arguments and may bind a
scope object using `as`:

```verity
@invariant
def non_negative(state: State) -> bool:
    return state.data >= 0


@tactic
def increment(state: State) -> int:
    return state.data + 1


with verification_scope(invariants=[non_negative], name="updates") as scope:
    updated: State = increment(State(2))
    scope.require(updated)
```

This special construct is not equivalent to general Python context-manager
support. See [Verification model](verification.md).

## Unsupported forms

The checker rejects `try`, `match`, `async with`, `async for`, and general
`with` contexts. It also rejects comprehensions, generators, lambdas, and
assignment expressions. See [Syntax](syntax.md) for the full current list.
