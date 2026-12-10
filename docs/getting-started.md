# Getting started

This guide installs Verity's seed toolchain and runs a first program.

## Requirements

- Python 3.11 or newer.
- A terminal and a checkout of this repository.
- A C99-compatible compiler only when using the native C backend.

The default bytecode compiler and VM do not require a separate compiler.

## Install the seed

From the repository root, create and activate a virtual environment, then
install the project in editable mode with its test dependency:

```console
python -m venv .venv
python -m pip install -e ".[dev]"
verity --version
```

Activation differs by shell. On Windows PowerShell, for example:

```powershell
.\.venv\Scripts\Activate.ps1
```

The editable install exposes the `verity` command. You can also use
`python -m verity` from the environment.

## Write and run a program

Create `hello.vty`:

```verity
def greet(name: str) -> str:
    return f"Hello, {name}!"


print(greet("world"))
```

Check the source, then execute it on the bytecode VM:

```console
verity check hello.vty
verity run hello.vty
```

Expected output:

```text
Hello, world!
```

Verity source files use the `.vty` extension. Functions require annotated
parameters and a return type. Module variables and class fields also require
annotations. See [Types](types.md) and [Functions](functions.md).

## The usual workflow

```console
verity check hello.vty
verity fmt --check hello.vty
verity compile hello.vty
verity run hello.vty
verity trace hello.vty
```

`compile` writes a `.vbc` bytecode file next to the source by default. `run`
checks source before executing it. `fmt --check` reports whether the
whitespace-only formatter would change the file; it does not rewrite it.

To try native C output, install a supported C compiler and run:

```console
verity compile --target c --build hello.vty
verity run --target c hello.vty
```

The native backend supports a smaller subset than the seed VM. Unsupported
constructs produce an explicit diagnostic; a native build also needs the
matching host compiler. Details are in [Tooling](tooling.md).

## Get help

Each CLI command has built-in help, for example `verity run --help`. The
[documentation home](index.md) links to the language reference, examples, and
tooling guides.
