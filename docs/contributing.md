# Contributing

Contributions to Verity's implementation, tests, editor support, and
documentation are welcome. Keep changes focused and preserve the behavior of
the existing seed toolchain.

## Contents

- [Development setup](#development-setup)
- [Tests](#tests)
- [Changing the language surface](#changing-the-language-surface)
- [Documentation and style](#documentation-and-style)
- [Submitting a change](#submitting-a-change)

## Development setup

Use Python 3.11 or newer. From the repository root:

```console
python -m venv .venv
python -m pip install -e ".[dev]"
```

Activate the environment for your shell before running the CLI or tests.

## Tests

Run the test suite:

```console
python -m pytest
```

The suite covers the checker, compiler, VM, verification kernel, CLI,
language server, native backend, repository assets, and VS Code extension.
Native tests require a supported C compiler; editor integration tests require
Node.js. Without those host tools, their respective tests may skip.

The self-hosted driver has a second check that does not use Python at all:

```console
tools/selfhost.ps1 test       # Windows PowerShell
tools/selfhost.sh test        # POSIX
```

It builds `build/verity` from `stage0/driver.c`, verifies that the binary emits
the checked-in unit byte for byte, and runs the native programs in
`tests/selfhost`. Run it after changing `src/driver/driver.vty` or the runtime
header, and commit the regenerated unit with the change; `python -m pytest`
makes the same fixpoint comparison, so a stale unit fails the suite as well.

For a focused change, run the directly related test module first, then the
full suite before submitting.

## Changing the language surface

Language features cross several boundaries: parser/AST, checker, compiler,
VM, native lowering, runtime, CLI, language server, editor grammar, and tests.
Update all directly affected layers, and add focused tests for the behavior
being introduced. Do not claim that syntax is supported merely because the
parser accepts it.

Keep the native backend's supported subset explicit. Unsupported lowering
must produce an actionable error rather than silently generate incorrect C.

[`ROADMAP.md`](../ROADMAP.md) lists the rungs that remain before the seed can go,
in the order the frontend demands them, so pick the next piece of compiler work
there and move its checkbox when the tests that close it pass.

`src/driver/driver.vty` is itself compiled by the driver, so a change there also
requires re-emitting `stage0/driver.c`; `tools/selfhost.*` and the repository
tests both fail until the checked-in unit matches the source again. See
[Bootstrap and self-hosting](bootstrap.md) for the regeneration command.

## Documentation and style

Use the existing project style and established names. Code examples should
type-check and run on the documented target; note target-specific limits.
Cross-link related guides and avoid promises about compatibility or tooling
that the repository does not implement.

The `.gitignore` is for generated output and local state. Do not add patterns
that hide source files, tests, examples, lockfiles, or build configuration.

## Submitting a change

Describe the behavior changed, include test results, and mention any known
backend or platform limits. Review `git status` before submitting so generated
files and local artifacts are not included unintentionally.
