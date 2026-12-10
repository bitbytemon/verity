# Frequently asked questions

## Is Verity compatible with Python?

Verity uses Python-like syntax, but it is a smaller language subset with its
own static checking rules. A Python parser accepting a construct does not
mean Verity verifies or supports it. See [Syntax](syntax.md).

## Do I need a C compiler?

No for the default bytecode VM. A C99-compatible compiler is required for
`verity compile --target c --build`, `verity run --target c`, and native
driver bootstrap.

## Does a successful check guarantee the program will run?

No. The checker covers supported syntax and type rules. Runtime failures,
external module behavior, and unsupported backend lowerings remain possible.
The native backend can accept fewer constructs than the VM.

## What does `verity trace` prove?

It emits and audits a structural trace of module-level statements using the
verification kernel. It is not a proof of all runtime behavior, termination,
or imported code correctness.

## Can I import Python packages?

The seed runtime executes through Python, and import syntax is accepted.
Imported names are typed as `Any`, so the checker does not validate their
signatures. Availability depends on the Python environment, and native
compilation may reject imported operations. See [Modules and imports](modules.md).

## Is there a Verity package manager?

No Verity-specific package manager or lockfile format is defined in this
repository. Install the seed implementation with Python's package installer.

## Why are comprehensions or `try` statements rejected?

The checker deliberately defines a smaller verified subset and reports
constructs it does not handle. The parser's grammar is not the supported
language specification. See [Syntax](syntax.md).

## How do I run the tests?

Install the development extra and run `python -m pytest` from the repository
root. Native and editor tests rely on host tools when available; see
[Contributing](contributing.md).
