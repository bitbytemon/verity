<p align="center">
  <img src="design/verity-banner.svg" alt="Verity — a statically typed, verified language and compiler toolchain" width="100%">
</p>

# Verity

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

**A statically typed, verified language and compiler toolchain.**

Verity is a Python-like language subset built around explicit types and
checkable computation. Its seed implementation checks annotated `.vty` source,
compiles it to bytecode for a stack-based virtual machine, and can lower
supported programs to standalone C99. A verification kernel models derivations
as state graphs and checks tactics against invariants.

The repository includes both the Python seed and the Verity source for the
frontend and native driver. The driver is already self-hosting through
`stage0/driver.c`, the C unit it emits for its own source: a host C compiler
builds it without Python. The seed still provides the complete CLI, the VM, and
the tooling that lowers the frontend, so the bootstrap is not finished.

## Features

- **Static checking:** explicit parameter, return, variable, and field types;
  structured diagnostics for incompatible operations and unsupported syntax.
- **Useful type constructs:** unions, generic containers, nominal user classes,
  inheritance, and the `Option[T]` / `Result[T, E]` algebraic data types.
- **Verification kernel:** `State` values form a derivation DAG; `@tactic` and
  `@invariant` support checked steps and scoped verification.
- **Two execution targets:** a bytecode compiler and VM, plus an optional C99
  backend for the supported native subset.
- **Developer tools:** `check`, `compile`, `run`, `trace`, `fmt`, `doc`, `lsp`,
  and `driver` commands; a stdio language server; and a VS Code extension.
- **Python-like, intentionally limited syntax:** unsupported constructs are
  reported rather than silently treated as verified.

## Quick start

### Requirements

- Python 3.11 or newer, for the seed CLI and its tests.
- A C99-compatible host compiler (`cc`, `gcc`, `clang`, `tcc`, `zig`, or Visual
  Studio's `cl`) to build the driver from `stage0/driver.c`, or to build and run
  native C output.
- Node.js and VS Code only for packaging or developing the editor extension.

### Install from a checkout

```console
python -m venv .venv
# Activate the virtual environment for your shell, then:
python -m pip install -e ".[dev]"
verity --version
```

### Hello, World!

Save this as `hello.vty`:

```verity
def greet(name: str) -> str:
    return f"Hello, {name}!"


print(greet("world"))
```

Check and run it:

```console
verity check hello.vty
verity run hello.vty
```

The VM target is the default and does not require a C compiler.

## Bootstrap

`src/` is the compiler written in Verity, and `stage0/driver.c` is the C unit the
driver emits for its own source. Building the compiler therefore needs nothing
but a C compiler:

```console
tools/selfhost.ps1 test     # Windows PowerShell 5.1 or later
tools/selfhost.sh test      # POSIX sh
```

Each script builds `build/verity` from the checked-in unit, confirms that the
binary emits the same unit again, and runs the native programs in
`tests/selfhost`. A stale unit fails the build rather than producing a driver
that does not match its source. [Bootstrap and self-hosting](docs/bootstrap.md)
covers the fixpoint, the host requirements, and what the seed still does.

## A small verification example

Tactics take a `State` and produce a derived state. Invariants are activated
within a `verification_scope`; each tactic executed in the scope is checked
against its active invariants.

```verity
@invariant
def non_negative(state: State) -> bool:
    return state.data >= 0


@tactic
def increment(state: State) -> int:
    return state.data + 1


with verification_scope(invariants=[non_negative], name="counting"):
    start: State = State(0)
    next_state: State = increment(start)
    print(next_state.data)
```

Run the example with `verity check example.vty`, then `verity run example.vty`.
More examples and the boundaries of the verified subset are in the
[documentation](docs/index.md).

## Documentation

Start at the [documentation home](docs/index.md), or jump to:

- [Getting started](docs/getting-started.md)
- [Language reference](docs/language-reference.md)
- [Syntax and supported constructs](docs/syntax.md)
- [Type system](docs/types.md)
- [Functions](docs/functions.md) and [control flow](docs/control-flow.md)
- [Modules and imports](docs/modules.md)
- [Verification model](docs/verification.md)
- [Standard library surface](docs/standard-library.md)
- [Compiler, CLI, and editor tooling](docs/tooling.md)
- [Bootstrap and self-hosting](docs/bootstrap.md)
- [Examples](docs/examples.md)
- [FAQ](docs/faq.md)
- [Contributing](docs/contributing.md)

## Development status

The package and CLI currently identify as version `0.1.0`. Verity is under
active development: the checker, bytecode VM, native backend, verification
kernel, and editor tooling are implemented. The driver already builds and runs
without the seed through `stage0/driver.c`; the frontend modules still need
imports across a module graph, an `Any` that can number a record,
`dict[Any, int]`, a `set[str]`, and the verification kernel as Verity source, so
the seed remains the toolchain that compiles them. The native backend supports a
smaller subset than the seed VM; it reports constructs it cannot lower.

[`ROADMAP.md`](ROADMAP.md) tracks those rungs as a checklist, with the count
left for each one and the test that closes it.

There is no published package-manager ecosystem or compatibility promise
documented yet. Use the seed toolchain and the repository's tests as the
reference for current behavior.

## Contributing

Contributions are welcome. Read the [contribution guide](docs/contributing.md)
before opening a change; it covers the test suite, language-surface changes,
and documentation expectations.

## License

Verity is distributed under the [MIT License](LICENSE).
