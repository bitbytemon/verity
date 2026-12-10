# Functions

Functions are declared with `def`, explicit parameter annotations, and a
return annotation. The checker validates calls against known signatures.

## Contents

- [Definitions and calls](#definitions-and-calls)
- [Defaults and methods](#defaults-and-methods)
- [Tactics and invariants](#tactics-and-invariants)
- [Current limits](#current-limits)

## Definitions and calls

```verity
def multiply(left: int, right: int) -> int:
    return left * right


product: int = multiply(6, 7)
```

Arguments can be positional or named. Missing required arguments, excess
arguments, and incompatible values are reported. Functions with non-`None`
return types need a return on each statically recognized path.

The checker supports ordinary parameter defaults:

```verity
def label(name: str, prefix: str = "Hello") -> str:
    return f"{prefix}, {name}"
```

The checker can resolve a function defined in the same module before its body
is visited. This permits forward references among module-level definitions.

## Defaults and methods

Instance methods have an implicit receiver. `self` may omit its annotation;
the checker binds it to the declaring class. `@staticmethod` methods have no
implicit receiver. `@classmethod` methods bind their first `cls` parameter on
both class and instance calls. Inherited methods and `super().method(...)` are
checked against the available class signatures.

```verity
class Counter:
    value: int

    def __init__(self, start: int) -> None:
        self.value = start

    def advance(self, amount: int = 1) -> int:
        self.value += amount
        return self.value
```

## Tactics and invariants

`@tactic` wraps a function so a call derives a new `State` from the state
argument. The body may return a payload; the wrapper constructs the resulting
state. `@invariant` registers a predicate for verification.

```verity
@invariant(name="non_negative")
def non_negative(state: State) -> bool:
    return state.data >= 0


@tactic(name="increment")
def increment(state: State) -> int:
    return state.data + 1
```

These are built-in decorators, not a general annotation or plugin system. For
scope activation and auditing, see [Verification model](verification.md).

## Current limits

The checker does not model arbitrary callable types, so using a function as a
typed value or passing a callback may lose static guarantees. Lambda syntax is
outside the checked subset. `async def`, `await`, and generators are not
supported. See [Syntax](syntax.md).
