# Examples

These examples use the syntax checked by the current seed implementation.
Save a snippet as a `.vty` file and run `verity check FILE.vty` before
executing it.

## Contents

- [Hello, World!](#hello-world)
- [Typed function and class](#typed-function-and-class)
- [Optional values](#optional-values)
- [Result values](#result-values)
- [Invariant-checked step](#invariant-checked-step)

## Hello, World!

```verity
def greet(name: str) -> str:
    return f"Hello, {name}!"


print(greet("world"))
```

## Typed function and class

```verity
class Counter:
    value: int

    def __init__(self, start: int) -> None:
        self.value = start

    def advance(self, amount: int = 1) -> int:
        self.value += amount
        return self.value


counter: Counter = Counter(40)
print(counter.advance(2))
```

## Optional values

```verity
def first_positive(values: list[int]) -> Option[int]:
    for value in values:
        if value > 0:
            return Some(value)
    return Nothing


found: Option[int] = first_positive([-2, 0, 9])
print(found.unwrap_or(0))
```

`Some`, `Nothing`, and `Option` are available without imports.

## Result values

```verity
def parse_count(text: str) -> Result[int, str]:
    if text == "":
        return Err("expected digits")
    return Ok(int(text))


outcome: Result[int, str] = parse_count("12")
if outcome.is_ok:
    print(outcome.unwrap())
else:
    print(outcome.unwrap_error())
```

## Invariant-checked step

```verity
@invariant
def non_negative(state: State) -> bool:
    return state.data >= 0


@tactic
def increment(state: State) -> int:
    return state.data + 1


with verification_scope(invariants=[non_negative], name="counter"):
    initial: State = State(0)
    next_state: State = increment(initial)
    print(next_state.data)
```

This example shows the runtime verification surface; it is not a formal proof
that a program is correct for all inputs. See [Verification model](verification.md).
