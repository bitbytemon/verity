# Modules and imports

A Verity source module is a `.vty` file. The seed runner checks and executes a
single source module or a compiled `.vbc` file. The repository does not
currently define a Verity package manager, lockfile format, or independent
module manifest.

## Contents

- [Import syntax](#import-syntax)
- [What the checker knows](#what-the-checker-knows)
- [Runtime and native targets](#runtime-and-native-targets)
- [Module documentation](#module-documentation)

## Import syntax

Python-style import statements are parsed and accepted by the checker:

```verity
import math
from pathlib import Path

value: Any = math.sqrt(9.0)
```

The names and member APIs supplied by an import are not validated against
external module definitions; annotate values as `Any` when the external type
is not known to the Verity checker.

## What the checker knows

Imports introduce names into the current scope, but imported identifiers are
typed as `Any`. They do not appear in the module's exported Verity interface.
Consequently, a clean check does not prove that an external name exists or
that a call matches the external library's real signature.

The checker does not provide cross-file Verity module type checking or
package-level dependency resolution. Keep interfaces explicit and test
programs that depend on external imports.

## Runtime and native targets

The seed VM executes through the Python runtime, so the actual availability of
an imported module depends on that environment. The native C backend supports
a narrower surface and may reject imports or imported values it cannot lower.
Check the result of `verity compile --target c`; do not assume that a program
which runs on the VM is also natively compilable.

## Module documentation

`verity doc` renders module and top-level function/class docstrings and
signatures as Markdown. It does not generate a package reference site. See
[Tooling](tooling.md#formatting-and-source-documentation) and
[Standard library](standard-library.md).
