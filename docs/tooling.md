# Tooling

The `verity` command provides checking, compilation, execution, formatting,
documentation extraction, language-server startup, verification traces, and
the native driver bootstrap.

## Contents

- [Command reference](#command-reference)
- [Bytecode target](#bytecode-target)
- [Native C backend](#native-c-backend)
- [Bootstrap without the seed](#bootstrap-without-the-seed)
- [Language server and VS Code](#language-server-and-vs-code)
- [Formatting and source documentation](#formatting-and-source-documentation)
- [Development commands](#development-commands)

## Command reference

| Command | Purpose |
| --- | --- |
| `verity check [PATH ...]` | Check `.vty` files; directories are scanned recursively. |
| `verity compile PATH` | Check and write `.vbc` bytecode. |
| `verity run PATH` | Check and run source on the VM, or run a `.vbc` file. |
| `verity trace PATH` | Check and audit a structural trace of the module. |
| `verity fmt [PATH ...]` | Format Verity source whitespace. |
| `verity doc [PATH ...]` | Render source docstrings and signatures as Markdown. |
| `verity lsp` | Serve the language server over standard input/output. |
| `verity driver` | Build the native driver bootstrap stage. |

Use `verity COMMAND --help` for options. Most reporting commands support
`--json`. CLI exit statuses are `0` for success, `1` for diagnostics or runtime
failure, and `2` for usage errors.

## Bytecode target

The bytecode backend is the default. Compile a module and inspect the
instruction listing:

```console
verity compile hello.vty
verity compile --disassemble hello.vty
verity run hello.vty
verity run hello.vbc
```

By default, the `.vbc` output is beside the source. `-o PATH` selects another
output. Bytecode files are generated artifacts and are excluded by the
repository's `.gitignore`.

## Native C backend

The native backend lowers a checked program to a C translation unit that
includes the repository's runtime header. Write C output or compile it:

```console
verity compile --target c hello.vty
verity compile --target c --build hello.vty
verity run --target c hello.vty
```

The host needs a C99 compiler. Discovery checks common drivers (`cc`, `gcc`,
`clang`, `tcc`, `zig`, and Visual Studio `cl`); set `VERITY_CC` or use `--cc`
to select one explicitly. On Windows, Visual Studio's developer environment
may be located through `vswhere` or `VERITY_VSDEVCMD`.

`verity run --target c` builds in a temporary directory unless `--emit-c PATH`
is provided. The native backend supports a smaller subset than the VM. It
reports constructs it cannot lower; a successful static check alone does not
guarantee native compilation.

The native runtime uses C99 and the standard C library. Its process-lifetime
arena and handle-backed containers are implementation details, not a
cross-backend memory-management API.

## Bootstrap without the seed

`verity driver` builds the self-hosted driver through the seed. The driver also
builds without it, from the C unit checked in at `stage0/driver.c`:

```console
tools/selfhost.ps1 build      # Windows PowerShell
tools/selfhost.sh build       # POSIX
```

`build` compiles the unit into `build/verity` and then asks that binary to lower
`src/driver/driver.vty` again; the two files have to be identical, so a unit
that fell behind the source fails the build instead of shipping. `test` also
compiles and runs the programs in `tests/selfhost`, comparing their output with
the `.expected` file beside each one, and `clean` removes the build directory.

Both scripts accept `--cc` (or `VERITY_CC`), `--out`, and `--no-verify`. The
PowerShell script reaches Visual Studio's `cl` through its developer
environment, and the `sh` script passes `-lm` on POSIX hosts, where the maths
library is not part of the default link.

Python is still required for everything else: the CLI, the VM, the language
server, and the frontend. [Bootstrap and self-hosting](bootstrap.md) describes
the fixpoint and the work that remains.

## Language server and VS Code

Start the language server with:

```console
verity lsp
```

The server uses the Language Server Protocol over stdio. The repository's VS
Code extension is in `editors/vscode/`; it provides syntax highlighting,
diagnostics, hover, completion, navigation, references, formatting, themes,
and file icons. Install the CLI into the same environment that VS Code uses.
If `verity` is not on `PATH`, configure `verity.lsp.executable` and
`verity.lsp.args` in the extension settings.

To package the extension, use Node.js and the extension's package script from
its directory:

```console
cd editors/vscode
npm run package
```

The generated `.vsix` is a local package artifact and is ignored by git.
Additional installation and theme details are in
[editors/vscode/README.md](../editors/vscode/README.md).

## Formatting and source documentation

`verity fmt FILE.vty` writes normalized whitespace. `--check` reports files
that would change without writing; `--diff` prints a unified diff. The
formatter deliberately does not reprint syntax or change program meaning.

`verity doc FILE.vty` renders the module docstring, top-level functions,
classes, fields, and methods as Markdown. `--json` emits structured output;
`-o FILE.md` writes to a destination when exactly one target is supplied.

## Development commands

Install the development extra and run the test suite:

```console
python -m pip install -e ".[dev]"
python -m pytest
```

Native backend tests need a discoverable C compiler; editor integration tests
need Node.js. See [Contributing](contributing.md) for the repository workflow.
