# Verity documentation

Verity is a statically typed, Python-like language subset with a verification
kernel, bytecode virtual machine, and optional C99 native backend. The seed
implementation is written in Python; the Verity-written driver builds itself
from a checked-in C unit, and the frontend is the remaining bootstrap work.

## Start here

- [Getting started](getting-started.md) — install the seed, write a first
  `.vty` program, and run it.
- [Language reference](language-reference.md) — an overview of the language
  model and the current verified subset.
- [Syntax](syntax.md) — source layout, declarations, expressions, and supported
  versus unsupported constructs.
- [Types](types.md) — annotations, built-in types, unions, and algebraic data
  types.

## Language guides

- [Functions](functions.md) — signatures, defaults, methods, and decorators.
- [Control flow](control-flow.md) — conditions, loops, exceptions, and
  verification scopes.
- [Modules and imports](modules.md) — source files, import behavior, and
  current type-checking limits.
- [Verification model](verification.md) — states, tactics, invariants, scopes,
  and trace output.

## Reference and contribution

- [Standard library surface](standard-library.md) — supported builtins,
  container methods, runtime primitives, and their limitations.
- [Tooling](tooling.md) — CLI, bytecode and native targets, language server,
  VS Code extension, and development commands.
- [Bootstrap and self-hosting](bootstrap.md) — how the compiler builds itself
  from `stage0/driver.c` with only a C compiler, and what the seed still owns.
- [Roadmap](../ROADMAP.md) — the checklist that ends the bootstrap: what is
  left, in the order the frontend demands it.
- [Examples](examples.md) — small programs covering the principal features.
- [FAQ](faq.md) — answers about compatibility, checking, and compilation.
- [Contributing](contributing.md) — setup, tests, and expectations for language
  changes.

For repository overview and the quickest first run, see the root
[README](../README.md).
