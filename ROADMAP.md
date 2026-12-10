# Roadmap

This file is the order of work that ends the bootstrap, kept as a checklist so
the team can see what is next and what is already behind us. A box is checked
only when a command or a test says so, and that test is named beside it.

Three other files are part of the same story and should be read with this one:

- [`docs/bootstrap.md`](docs/bootstrap.md) is the narrative: how the fixpoint
  works, and why each rung that landed is shaped the way it is.
- [`tests/test_repository.py`](tests/test_repository.py) is the ladder in
  machine form: `NATIVE_PENDING` names the construct that blocks each core
  source and `BACKEND_PENDING` names what the seed's own backend refuses.
- [`stage0/README.md`](stage0/README.md) records the checked-in unit's
  provenance, size and SHA256.

## Contents

- [Two finish lines](#two-finish-lines)
- [Where the project stands](#where-the-project-stands)
- [Phase 0: the floor (complete)](#phase-0-the-floor-complete)
- [Phase 1: the driver lowers the whole frontend](#phase-1-the-driver-lowers-the-whole-frontend)
- [Phase 2: the library the imports name](#phase-2-the-library-the-imports-name)
- [Phase 3: the CLI and tooling are the driver](#phase-3-the-cli-and-tooling-are-the-driver)
- [Phase 4: delete the seed](#phase-4-delete-the-seed)
- [What stage zero is for](#what-stage-zero-is-for)
- [Working agreements](#working-agreements)
- [Open decisions](#open-decisions)

## Two finish lines

Two different finish lines get called "removing the bootstrap", and they are far
apart, so this roadmap keeps them separate.

**Finish line A -- the seed is not the toolchain.** `src/` compiles itself: the
driver lowers all five `.vty` files, so a checkout needs a C compiler and
nothing else to build, check, format, document, serve and run the compiler.
`seed/` then exists only as a reference implementation, not as a build step.

**Finish line B -- the seed is not in the repository.** The Python tree, its
21,140 lines and its 1,161 tests are gone. The toolchain, its library and its
tests are all Verity, and `pip install` no longer enters the story.

Deleting every non-Verity file, including the C unit, is *not* a finish line and
should not be planned as one: a compiler written in itself always starts from
one translation unit and a host C compiler. See
[What stage zero is for](#what-stage-zero-is-for).

## Where the project stands

| Thing | Now |
| --- | --- |
| `.vty` under `src/` | 15,779 lines: `driver.vty` 9,470, four frontend modules 6,309 |
| `src/runtime/verity_runtime.h` | 3,126 lines of C99 |
| `stage0/driver.c` | 425,920 bytes, 10,137 lines, SHA256 `fe0987ea...` |
| Core sources the driver lowers | 1 of 5 (`driver/driver.vty`) |
| Native test programs | 18 pairs in `tests/selfhost` |
| Seed | 25 Python modules, 21,140 lines |
| Python test suite | 1,162 tests in 16 modules |

What already runs without Python, and what holds it:

- `check`, `compile`, `build`, `run`, `fmt`, `doc` and `lsp`: everything the seed
  CLI offers except `trace` and `driver`, plus `build` and `version` of its own
  ([`tests/test_toolchain.py`](tests/test_toolchain.py),
  [`tests/test_driver.py`](tests/test_driver.py)).
- Classes, inheritance, parameter defaults, `Any`, `list[str]`, `list[Any]`,
  `tuple[str, ...]`, `dict[str, int]` (its `{...}` display included), and
  `in` / `not in` / `for` over each (`tests/selfhost`).
- The `str` methods -- `upper`, `lower`, `strip`, `lstrip`, `rstrip`,
  `startswith`, `endswith`, `isalpha`, `isalnum`, `isdigit`, `isspace`, `find`,
  `rfind`, `count`, `replace`, `split` -- and `join` over a `list[str]`, a
  `tuple[str, ...]` and a `list[Any]`, with the container methods a field
  answers (`append`, `pop`, `clear`), and an argument that names its parameter
  (`tests/selfhost/methods.vty`, `tests/test_driver.py`).
- `raise`, lowered to the runtime's trap because the language has no `try`
  (`tests/test_driver.py`).
- `isinstance()` over a scalar, an `Any` or a record kind: the annotation
  decides where the call stands, the tag decides the run, a base answers for its
  subclasses, and an instance behind an `Any` carries its class's number as its
  tag (`tests/selfhost/isinstance.vty`, `tests/selfhost/anyrecords.vty`).
- The primitive table, compared entry by entry with `verity.primitives`
  (`test_driver_primitive_table_matches_the_backend`).
- The fixpoint: the binary built from `stage0/driver.c` emits that unit again,
  byte for byte (`tools/selfhost.* verify`).

Sizes below are relative: **S** is one rung in one change, **M** is a rung that
needs a runtime addition and its own test file, **L** is a new subsystem.

## Phase 0: the floor (complete)

- [x] The driver lowers its own source, and the unit is a fixpoint of the binary
  it builds (`tools/selfhost.* verify`,
  `test_the_stage_zero_unit_is_what_the_driver_emits`).
- [x] The native test programs build and run from C alone
  (`tools/selfhost.* test`).
- [x] The driver and the seed agree on scalars, `Any`, containers, classes,
  inheritance, defaults and membership (`tests/test_driver.py`).
- [x] Every core source is classified, so a new blocker cannot appear silently
  (`test_the_core_sources_are_the_classified_ones`).
- [x] The editor grammar, the themes and the LSP tables track the parser
  (`test_repository.py`).

## Phase 1: the driver lowers the whole frontend

**Gate:** `NATIVE_PENDING == {}` in `tests/test_repository.py`, and
`build/verity check` prints `: ok` for each of the four frontend modules. Each
rung below is measured against the current sources: the counts in a table are
the sites that rung names, and every unchecked box is work still to do.

Finish line A is reached when this phase is done.

### 1.1 Refusals that stop a line rather than a file (all S) -- landed

| Gap | Sites | Lowered to |
| --- | --- | --- |
| method call on a `str`, `"; ".join(...)`, `.replace(...)`, `.isdigit()` | 13 | the helper with the receiver first (`tests/selfhost/methods.vty`) |
| method call on a field, `self.body.append(node)` | 16 | the helper over the handle the field holds (`tests/selfhost/methods.vty`) |
| keyword arguments, `Instruction(op=op, ...)` | 5 | the argument in its own position (`test_driver_lowers_the_methods_the_frontend_does`) |

- [x] Lower `receiver.field.method(args)`: the field already holds the handle
  the helper wants, so nothing has to be read into a name, changed and stored
  back ([`docs/bootstrap.md`](docs/bootstrap.md), `tests/selfhost/methods.vty`).
- [x] Lower keyword arguments at the call site, the way a default is filled: a
  keyword that names the parameter at its own position lowers to the argument it
  would have been, so nothing has to be buffered or reordered -- and one that
  names another position is refused with the name that position holds
  (`test_driver_lowers_the_methods_the_frontend_does`,
  `test_driver_refuses_a_method_it_cannot_lower`).
- [x] Lower a `str` method as its runtime primitive, the receiver first:
  `join`, `replace`, `isdigit` and `isalpha` are `sequence_join`,
  `text_replace`, `text_is_digit` and `text_is_alpha` already, and `join` over a
  `list[Any]` needs the item's own text, which `verity_anylist_join` keeps
  ([`docs/bootstrap.md`](docs/bootstrap.md), `test_driver_joins_a_list_of_any`).
- [x] Lower a non-empty `{...}` display as one variadic call,
  `verity_dict_str_int_of(count, ...)`, the way a tuple display is one call: the
  pairs are lowered where they stand, so the table takes them in source order
  ([`docs/bootstrap.md`](docs/bootstrap.md), `tests/selfhost/dicts.vty`).
- [x] Lower `raise` to `verity_trap(...)`, which the runtime already keeps and
  the driver already emits for a missing attribute. The language has no `try`,
  so nothing catches these three sites; a trap is the faithful lowering
  ([`docs/bootstrap.md`](docs/bootstrap.md), `tests/test_driver.py`).

### 1.2 `isinstance()` and an `Any` that can hold a record (L)

The frontend calls `isinstance()` 28 times: 23 name a scalar (`isinstance(x,
int)`) and five name a class (`Result` three times, `CodeObject` twice). Every
one of them is lowered now. A resolved kind decides the call where it stands, a
class name compares two class kinds the prescan assigned with a base answering
for its subclasses, and a value behind an `Any` compares the tag it carries:
`verity_any_is` per scalar, `verity_any_is_int` for `bool`'s inheritance from
`int`, and `verity_any_is_record` for a class -- one term per class that
inherits from the type named, because the prescan's number for a class is what
the tag holds.

What is still unlowered is the read that comes after the test: the frontend keeps
AST nodes behind `Any` and then writes `node.elts`, `node.keys`, `element.kind`
(`compiler.vty` declares `def expr_Set(self, node: Any)`). A tag that numbers a
class is the half of that the runtime can do -- the record's handle is in the
value -- and the dispatch on the tag is the other half.

- [x] Lower `isinstance(value, int)` and the other scalars as a comparison with
  the value's kind: the annotation when the driver resolved it, the tag when the
  value is an `Any`, and a class kind when the type names one
  ([`docs/bootstrap.md`](docs/bootstrap.md), `tests/selfhost/isinstance.vty`).
- [x] Let the tag number a class as well as a scalar, using the class index the
  prescan already assigns; then `isinstance(value, Klass)` through an `Any` is
  the same comparison, and the tag has to carry what the class's handle needs
  ([`docs/bootstrap.md`](docs/bootstrap.md), `tests/selfhost/anyrecords.vty`).
- [ ] Lower an attribute read and a method call through an `Any` as a dispatch
  on the tag, trapping when the tag is not a record.
- [ ] Let a container of records work: `list[Any]` holding instances needs the
  record's `_equal` and `_text` for `in` and the print, as the seed's
  `list["Point"]` does.

### 1.3 The keyed containers (M, M)

- [ ] `dict[Any, int]` -- four intern pools in `compiler.vty`, keyed by a
  literal that is `int`, `str`, `float` or `bool`; needs the tag's equality
  rather than string keys.
- [x] `dict[str, Any]` -- the item kind `Any` is a fixed-size value, so the
  table works; what changes is the accessor block, which was written for one
  instantiation (`docs/bootstrap.md`, `tests/selfhost/dicts_any.vty`).
- [x] Emit that block from `dict_family` rather than as spelled-out strings, so
  a second instantiation is one function instead of twenty call sites
  (`tests/test_driver.py`).

### 1.4 `set[str]` (M)

`checker.vty` keeps name sets (`names.add(...)`, `names.copy()`,
`body_names: Any = names.copy()`), so a native set is needed: six `set[` in
annotations, twelve `.add()` and six `.copy()` calls.

- [ ] A `set[str]` handle over the table primitives, with `add`, `copy`, `in`,
  `len`, removal and the `for`/print paths the driver already gives a list.

### 1.5 Imports: one file becomes a module graph (L)

Thirteen import lines, four external targets (`verity.errors`, `verity.adt`,
`verity.dag`, `verity.opcodes`) and three siblings
(`verity.bootstrap.ast`, `.checker`, `.compiler`). The driver reads one file
today.

- [ ] Read and check a module graph instead of one file: resolve `from x import
  y` to a `.vty` sibling or a `src/` module, and record the dependency order.
- [ ] Give each module a namespace in the emitted unit, so two modules can spell
  a name the same way (`Result`, `State`, `Token`).
- [ ] Emit one unit per module, or one unit with per-module symbol prefixes, and
  keep the fixpoint: `driver.vty` imports nothing, so its unit must stay
  byte-identical.
- [ ] Make `verity.bootstrap.ast` resolve to `src/frontend/ast.vty`, so the
  dotted Python path is the Verity path with a `.vty` suffix.

### 1.6 The verification kernel, in Verity (L)

`checker.vty`, `compiler.vty` and `frontend.vty` are written *inside* the
verification model: 41 mentions of `State`, seven decorators (`@tactic` 4,
`@invariant` 3) and two `with verification_scope(...)` blocks. The driver has no
`State` at all -- it arrives from `verity.dag`, which has no Verity source -- so
this rung and Phase 2 are one piece of work seen from two ends.

- [ ] Lower `with verification_scope(invariants=[...], name="...") as scope:`.
- [ ] Lower a decorator that names a kernel function (`@tactic`, `@invariant`),
  including the effect the seed gives it: registering the function in a
  process-wide registry when the module loads.
- [ ] Make the checker's own diagnostics about a tactic match: `VRT290` comes
  from the checker, so a tactic in a `.vty` file must be checkable by the
  driver, not only by the seed.
- [ ] Add a `tests/selfhost` case per construct, and a `test_driver.py` parity
  test where the seed also lowers the source.

## Phase 2: the library the imports name

The frontend imports four Python modules that have no Verity counterpart in
`src/`, and `checker.vty` lists what they must provide: `AMBIENT` is the 14
names the runtime injects before a module executes, and `TYPE_NAMES` is the
annotation names that are types even when nothing binds them. Twelve of the
ambient names and four of the type names are these modules' exports:

| New source | Replaces | Seed lines |
| --- | --- | --- |
| `src/errors.vty` | `seed/verity/errors.py` | 155 |
| `src/adt.vty` | `seed/verity/adt.py` | 322 |
| `src/dag.vty` | `seed/verity/dag.py` | 1,277 |
| `src/opcodes.vty` | `seed/verity/opcodes.py` | 664 |

- [ ] `src/errors.vty`: `VerityRuntimeError`, with the `phase=` keyword and the
  message shape the three `raise` sites use.
- [ ] `src/adt.vty`: `Option[T]`, `Result[T, E]`, `Some`, `Nothing`, `Ok`, `Err`,
  `VerificationScope` and `verification_scope` -- eight of the ambient names.
- [ ] `src/dag.vty`: `State`, `Violation`, `tactic`, `invariant`, the invariant
  registry and the scope stack -- the other four, and the kernel proper.
- [ ] `src/opcodes.vty`: `CodeObject`, `Instruction`, `Opcode` and `Param` --
  the four type names, plus the opcode table. The frontend only *builds* these
  values; running them is Phase 3.
- [ ] Point `src/frontend/*.vty` at these modules and delete the `verity.*`
  imports.
- [ ] Keep the parity oracle while it is still useful: `seed/verity/native`
  (5,915 lines) is the second backend `tests/test_driver.py` compares against.
  It goes in Phase 4, when the comparison is native against native.

## Phase 3: the CLI and tooling are the driver

- [x] `check`, `compile`, `build`, `run`, `fmt`, `doc`, `lsp` are lowered in
  Verity and tested from the built binary (`tests/test_toolchain.py`).
- [ ] Decide `trace`: it is the seed VM's tracing output, and the driver has no
  VM. Either it lands natively or it leaves the CLI and
  [`docs/verification.md`](docs/verification.md), which documents it.
- [ ] Decide `run`: the driver's interpreter covers top-level statements and
  refuses handles, so it is smaller than `verity run`. Either grow it to the
  seed VM's semantics or state the native subset as the target's definition
  (the README currently promises the VM).
- [ ] `verity driver` (stage builds) without Python. `build` already writes a
  unit and links it, so this is a wrapper: build stage one from `stage0/`,
  stage two from stage one, and compare the units.
- [ ] Move the completion and hover tables out of the seed: today
  `test_the_language_server_documents_every_frontend_name` pins a copy of
  `BUILTINS`/`PRIMITIVES` in the seed's server, which the native server would
  have to own instead.

## Phase 4: delete the seed

Finish line B. This is mechanical but large: 25 modules, 21,140 lines, and 737
tests that exercise the seed's checker, compiler, VM, kernel, CLI and server.

- [ ] The `verity` entry point is the native binary (`build/verity` or a
  packaged copy), not `verity.runner:main`.
- [ ] `pyproject.toml` stops packaging `seed/`; the toolchain is built by `cc`
  from `stage0/driver.c`.
- [ ] Invert the layout guards: `test_no_python_lives_in_the_core_tree` and
  `test_python_lives_only_in_the_seed_and_the_tests` become "no Python at all",
  and `NATIVE_PENDING`/`BACKEND_PENDING` are deleted rather than emptied.
- [ ] Every Python test either has a native home (`tests/selfhost`, the
  `tools/selfhost.*` runner) or tests a Python implementation that no longer
  exists, in which case it goes.
- [ ] The seed-only files go, including `native/codegen_c.py`, `native/model.py`,
  `native/toolchain.py`, `checker.py`, `compiler.py`, `ast.py`, `opcodes.py`,
  `vm.py`, `primitives.py`, `errors.py`, `dag.py`, `adt.py`, `lsp/`, `runner.py`,
  `fmt.py`, `doc.py`, `toolchain.py`, `bootstrap/` and `_paths.py`.
- [ ] The docs drop the seed: [`docs/bootstrap.md`](docs/bootstrap.md) becomes
  "how the compiler builds itself", the README stops describing a Python
  toolchain, and `docs/getting-started.md` starts from a C compiler.

## What stage zero is for

A compiler written in itself still has to be built by something, so "remove the
bootstrap" can only ever delete the *Python* half. Three ways to hold the C half:

1. **Keep regenerating the unit (today).** `stage0/driver.c` is checked in, every
   change to `src/` re-emits it, and `tools/selfhost.*` fails the build when the
   two disagree. One generated file in the repository, and no binary anyone has
   to trust.
2. **Ship a binary per host.** The unit stops being a build input and becomes a
   release artifact. That trades a reviewable generated file for a trusted
   executable per platform, and makes reproducibility a separate project.
3. **Keep the unit and let it grow (the recommendation).** Today the unit is the
   driver's own C. Once the four frontend modules lower, the same C-only build
   emits their units too, so `stage0/` holds what the whole compiler becomes and
   the fixpoint says "the whole toolchain rebuilds itself", not "the driver
   does".

Options 1 and 3 are the same mechanism at two scales, which is why the phase
order above never asks for the unit to be deleted. The unit is what keeps the
build honest; the seed is what we are removing.

## Working agreements

1. **One rung per change**, in the order above. A rung that lands with its tests
   is worth more than three half-lowered constructs.
2. **Re-emit, then commit.** After any change under `src/`:

   ```console
   tools/selfhost.ps1 verify
   build/verity compile src/driver/driver.vty -o stage0/driver.c
   ```

   and update the Bytes, Lines and SHA256 rows in
   [`stage0/README.md`](stage0/README.md) in the same change.
3. **A closed blocker moves.** When a construct lands, the entry moves from
   `NATIVE_PENDING` to `NATIVE_CLEAN` in `tests/test_repository.py`, the
   `BACKEND_PENDING` entry changes or goes, and
   [`docs/bootstrap.md`](docs/bootstrap.md) gains a `### Native ...` section
   with the same shape as the ones there: what it costs, what it refuses, and
   which test pins it.
4. **Parity before praise.** A rung is done when either the seed lowers the same
   source and the two units are *run* against each other, or, where the seed
   refuses (as with `list[Any]` and inheritance), the output is pinned and the
   seed's refusal stays in `BACKEND_PENDING`.
5. **Serialize the Python suite.** Two `pytest` runs share `.pytest-tmp` and
   collide; run one at a time.
6. **Check with three commands:** `python -m pytest`, `tools/selfhost.ps1
   verify`, `tools/selfhost.ps1 test` (or the `.sh` pair).

## Open decisions

- **Does the language keep a bytecode VM?** The seed has one and `trace` exposes
  it. If the answer is "the native target is the language", `run` and `trace`
  need a definition, not an implementation: compile to C and run the binary.
- **How is `dict[Any, int]` keyed?** Either the tag is encoded into the string
  key the table already takes (`"i:1"`, `"s:a"`), which is small but makes a
  float key round-trip through its text, or the runtime grows a table keyed by
  `verity_any` with the tag's own equality, which is honest and costs a table
  variant.
- **Where does the kernel live?** `src/dag.vty` compiled into every unit keeps
  the language self-describing; builtins in `verity_runtime.h` would make
  `State` and `verification_scope` cheaper but put the verification model in C.
- **How is a `set` represented?** A dict with unit items reuses the table the
  dict block already writes; its own storage is more code for the same
  operations.
- **What is a module called?** The imports spell Python paths
  (`verity.dag`). Verity-native names (`dag`) are shorter and make the
  `.vty` mapping obvious, but the seed's module names are also the ambient ones
  the checker documents.
- **Do exceptions ever arrive?** `raise` lowers to a trap because the parser
  rejects `try`/`except`. If the language grows exceptions, the `raise` rung is
  the place that changes.
