# Language reference

Verity is a statically checked subset with Python-like syntax. The current
implementation parses `.vty` source, checks it, and either executes bytecode
on the seed VM or lowers supported programs to C99. Python syntax outside the
verified subset is not thereby supported: the checker reports constructs it
cannot verify.

## Contents

- [Source and declarations](#source-and-declarations)
- [Functions and classes](#functions-and-classes)
- [Expressions and control flow](#expressions-and-control-flow)
- [Types and values](#types-and-values)
- [Verification facilities](#verification-facilities)
- [Subset boundaries](#subset-boundaries)

## Source and declarations

A source module is a UTF-8 `.vty` file. Indentation delimits blocks, and the
syntax follows familiar Python forms. Module-level variables use annotations:

```verity
LIMIT: int = 10
message: str = "ready"
```

The checker gathers module declarations before checking function bodies, so
functions and classes declared in the module can be referenced by other
definitions in the same module. Duplicate definitions in one scope are
diagnosed.

## Functions and classes

Function parameters and return types need annotations:

```verity
def clamp(value: int, low: int = 0, high: int = 100) -> int:
    if value < low:
        return low
    if value > high:
        return high
    return value
```

Classes declare typed fields and methods. Instance methods use `self`; the
receiver's class type is inferred. Inheritance and `super().method(...)` are
supported by the checker for module-local classes.

See [Functions](functions.md) for signatures, and [Types](types.md) for the
annotation rules.

## Expressions and control flow

The checked subset includes literals, calls, arithmetic and comparison
operators, boolean expressions, conditional expressions, indexing and
slicing, list/tuple/set/dictionary displays, and formatted strings.
Statements include assignment, annotated assignment, `if`, `while`, `for`,
`return`, `assert`, `raise`, `break`, and `continue`.

Conditions must be boolean. The checker verifies assignments, arguments,
returns, operators, and known attributes against declared or inferred types.
See [Syntax](syntax.md) for the supported grammar summary and
[Control flow](control-flow.md) for control constructs.

## Types and values

The primitive value types are `int`, `float`, `bool`, and `str`, with `None`
for the unit value. The checked type vocabulary also includes `Any`, `list[T]`,
`dict[K, V]`, `set[T]`, homogeneous `tuple[T, ...]`, unions such as
`int | None`, and user-defined nominal classes.

Verity also provides `Option[T]` (`Some(value)` or `Nothing`) and
`Result[T, E]` (`Ok(value)` or `Err(error)`) as ambient types and values. Read
the [type-system guide](types.md) for compatibility rules and methods.

## Verification facilities

The verification kernel represents a state as a node in a derivation DAG.
`@tactic` marks a state-transforming function, while `@invariant` marks a
predicate checked against states. `verification_scope(...)` activates selected
invariants for a block, and `verity trace` emits a structural trace for the
module's top-level statements.

The scope is a verification construct, not a general resource-management
context manager. See [Verification model](verification.md).

## Subset boundaries

The checker intentionally rejects constructs such as asynchronous functions,
`try`, `match`, comprehensions, lambdas, generators, and assignment
expressions. General `with` statements are not supported; use
`with verification_scope(...)` for the supported verification scope.

The seed VM and native C backend do not have identical coverage. The native
backend reports unsupported lowerings instead of claiming a successful native
build. See [Syntax](syntax.md), [FAQ](faq.md), and [Tooling](tooling.md).
