# Syntax and supported constructs

Verity source uses a Python-like grammar and four-space indentation is the
formatter's standard. The seed parser recognizes a wider grammar than the
static checker accepts; only the checked subset described here is a supported
Verity program.

## Contents

- [Lexical structure](#lexical-structure)
- [Declarations and blocks](#declarations-and-blocks)
- [Expressions](#expressions)
- [Checked statements](#checked-statements)
- [Not in the verified subset](#not-in-the-verified-subset)

## Lexical structure

Identifiers, comments, numeric and string literals follow Python-like source
spelling. Single- and double-quoted strings, multiline strings, numeric
prefixes, and formatted strings are parsed by the seed. Newlines and
indentation delimit compound statements. The formatter normalizes line
endings and leading indentation, removes trailing whitespace, and preserves
multiline string content and `# fmt: off` regions.

## Declarations and blocks

Module variables and class fields have annotated declarations:

```verity
count: int = 0


class Counter:
    value: int

    def __init__(self, value: int) -> None:
        self.value = value
```

Function parameters and return types are annotated. Blocks use a colon and an
indented body. Decorators are supported for `@staticmethod`, `@classmethod`,
`@tactic`, and `@invariant` in their corresponding contexts.

## Expressions

The checked expression forms include:

- Constants, names, list/tuple/set/dictionary displays, and formatted strings.
- Calls with positional and keyword arguments.
- Attribute access, indexing, and slicing.
- Arithmetic, bitwise, comparison, and boolean operators.
- Conditional expressions (`value_if_true if condition else value_if_false`).

The checker constrains the types of known values and rejects incompatible
operations. It does not statically model arbitrary callable values or APIs
imported from Python modules.

## Checked statements

The checker supports assignments (including augmented assignment), function
and class definitions, imports, `if`/`elif`/`else`, `while`, `for`, `return`,
`assert`, `raise`, `pass`, `break`, `continue`, and `global` / `nonlocal`
declarations. `with verification_scope(...)` is the supported `with` form.

## Not in the verified subset

The checker reports unsupported diagnostics for asynchronous functions and
blocks, `try` statements, `match`, comprehensions, lambda expressions,
generators, `await` / `yield`, and assignment expressions (`:=`). General
resource-management `with` blocks such as `with open(...)` are also outside
the subset.

This list describes the current checker, not every grammatical construct the
parser can read. The [type guide](types.md) and [FAQ](faq.md) explain the
checker boundary and native backend limitations.
