# Type system

Verity checks explicit annotations and reports incompatible assignments,
arguments, returns, operators, and known members before running a program.
There is no untyped checker mode.

## Contents

- [Type annotations](#type-annotations)
- [Built-in types](#built-in-types)
- [Unions and compatibility](#unions-and-compatibility)
- [Option and Result](#option-and-result)
- [User-defined classes](#user-defined-classes)
- [Limits](#limits)

## Type annotations

Parameters and return values of functions, module variables, and class fields
need annotations. `self` and `cls` can omit their annotation in a method; the
checker associates them with the enclosing class.

```verity
PI_APPROX: float = 3.14


def area(radius: float) -> float:
    return PI_APPROX * radius * radius
```

A function annotated with a non-`None` return type must return a compatible
value on every checked path. Parameters with defaults remain typed by their
annotations.

## Built-in types

| Type | Meaning |
| --- | --- |
| `int` | Integer value; the C runtime uses signed 64-bit integers. |
| `float` | Floating-point value; the C runtime uses IEEE-754 binary64. |
| `bool` | Boolean value; distinct from `int` for static compatibility. |
| `str` | Text value. |
| `None` | Unit / no-value type. |
| `Any` | Escape hatch for values whose type is not statically known. |
| `list[T]` | Mutable sequence with element type `T`. |
| `dict[K, V]` | Mapping with key type `K` and value type `V`. |
| `set[T]` | Set-like value. |
| `tuple[T, ...]` | Homogeneous tuple annotation. |
| `C` | Nominal type of a user-defined class `C`. |

`list` requires one type argument and `dict` requires two. Tuples use the
homogeneous `tuple[T, ...]` annotation; the checker does not express a
different type for each tuple position.

## Unions and compatibility

Use the `|` operator to express a union:

```verity
maybe_count: int | None = None
```

`float` accepts `int` through numeric widening. `bool` and `int` are not
interchangeable. Parameterized containers are checked against their element,
key, or value types; bare containers are less constrained. User-defined types
are nominal, and a subclass can be used where its declared base type is
expected.

The checker uses `Any` for imported names and some APIs whose signatures it
does not model. `Any` should not be read as proof that an external operation
is safe.

## Option and Result

`Option[T]` represents a present value or absence. `Some(value)` constructs a
present value; `Nothing` is the absent value and is written without
parentheses:

```verity
def first_positive(values: list[int]) -> Option[int]:
    for value in values:
        if value > 0:
            return Some(value)
    return Nothing


answer: int = first_positive([0, 7]).unwrap_or(0)
```

`Result[T, E]` represents success or failure:

```verity
def parse_count(text: str) -> Result[int, str]:
    if text == "":
        return Err("empty input")
    return Ok(int(text))
```

Both types are ambient; no import is needed. Their payload types are checked
against the annotation. `Option` provides `unwrap`, `unwrap_or`, and `map`;
`Result` additionally provides `unwrap_error` and `map_error`. Unwrapping the
wrong variant raises a runtime error. See the [standard library
guide](standard-library.md) for the available members.

## User-defined classes

Classes declare fields with annotations and methods with ordinary function
signatures. The checker supports module-local inheritance and inherited
members. Constructors are calls to the class name; field initialization is
usually performed in `__init__`.

## Limits

The checker is conservative and incomplete by design. It does not provide
general type variables, user-defined generic classes, exhaustive pattern
matching, or static signatures for arbitrary imported Python objects.
`lambda` expressions and comprehensions are outside the verified subset.
Consult [Syntax](syntax.md) for unsupported constructs.
