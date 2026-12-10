# Bootstrap and self-hosting

Verity is written in Verity. `src/` holds the compiler sources — the driver and
the frontend modules — as `.vty` files, plus the C99 runtime header they build
against. Something has to turn that source into a working binary before Verity
can compile itself, and that "something" is the bootstrap.

## Contents

- [The three trees](#the-three-trees)
- [Building with only a C compiler](#building-with-only-a-c-compiler)
- [The fixpoint](#the-fixpoint)
- [Native test programs](#native-test-programs)
- [Host notes](#host-notes)
- [What is left before the seed can go](#what-is-left-before-the-seed-can-go)

## The three trees

| Tree | Holds | Role |
| --- | --- | --- |
| `src/` | `.vty` sources and `runtime/verity_runtime.h` | the compiler itself |
| `stage0/` | `driver.c` | the driver's own C unit, checked in |
| `seed/` | the Python reference implementation | the current `verity` CLI |

The Python seed is a complete checker, bytecode VM, native backend, verification
kernel, language server, and CLI. It is also the toolchain that lowers
`src/driver/driver.vty` to C today, which means a checkout currently needs
Python before it can build the driver.

`stage0/driver.c` removes that need. It is the unit the driver emits for its own
source, and a binary compiled from it emits the same unit again — so the build
starts from C and stays inside the language:

```console
cc -std=c11 -O2 -I src/runtime stage0/driver.c -o build/verity -lm
```

That is the whole bootstrap. Python is not involved, and no seed output is
trusted for the build: `stage0/driver.c` is the only input. Its provenance,
size, and SHA256 are in [`stage0/README.md`](../stage0/README.md).

## Building with only a C compiler

Two scripts wrap the command above. They pick a host compiler, build the driver,
confirm the unit is current, and can run the native test programs:

```console
tools/selfhost.ps1 build      # Windows PowerShell 5.1 or later
tools/selfhost.sh build       # POSIX sh
```

| Task | Effect |
| --- | --- |
| `build` | compile `stage0/driver.c` into `build/verity`, then verify the unit |
| `verify` | build, then check that the checked-in unit is current |
| `test` | build, verify, then run the programs in `tests/selfhost` |
| `clean` | delete the build directory |

Both accept `--cc` (or `VERITY_CC`) to name a compiler and `--out` to move the
build directory. Discovery follows the native backend: `cc`, `gcc`, `clang`,
`tcc`, `zig`, and on Windows Visual Studio's `cl` through `vswhere`.


## The fixpoint

A driver compiled from `stage0/driver.c` must lower `src/driver/driver.vty` to
exactly `stage0/driver.c`. That is the property `verify` checks, and it is what
makes the checked-in unit trustworthy: the file is not a snapshot someone
promised to keep current, it is the output of the binary it builds.

The comparison is byte-for-byte, which is why the unit records the path it was
given in its first line. Build the driver from the repository root with

```console
build/verity compile src/driver/driver.vty -o stage0/driver.c
```

and the banner names `src/driver/driver.vty`; pass an absolute path and the same
source produces a different unit. A stale file is a hard failure in both scripts,
because a driver that does not match its own source is a driver whose provenance
is unknown. After changing a file under `src/`, re-emit the unit and commit it
with the change.

## Native test programs

`tests/selfhost` holds small Verity programs beside the exact standard output
they print. Each case is checked, lowered, compiled by the host C compiler, run,
and compared as text:

```console
tools/selfhost.sh test
```

| Program | Covers |
| --- | --- |
| `arithmetic.vty` | recursion, integer division and modulo, float arithmetic |
| `control.vty` | branches, nested loops, `break`, `continue`, boolean operators |
| `containers.vty` | buffers, sequences, and tables through the runtime primitives |
| `lists.vty` | a `list[str]`: the empty literal, `append`, `clear`, a subscript, `len()`, truth |
| `anylists.vty` | a `list[Any]`: one value of each scalar kind, appended, indexed, measured, truth |
| `anyrecords.vty` | an `Any` holding an instance: boxed, rebound, tested with `isinstance()`, read back as the class |
| `tuples.vty` | a `tuple[str, ...]`: a display, `index`, `count`, `len`, `in`, and two `for` loops over one |
| `dicts.vty` | a `dict[str, int]`: the empty literal and the `{...}` display, a subscript on both sides, `len`, `in`, the print, a `for` over the keys, and a dict field |
| `dicts_any.vty` | a `dict[str, Any]`: one tagged value per key, a read, `len`, `in`, `not in`, the print, a `for` over the keys, and a mixed display |
| `loops.vty` | a `for` over each container kind -- `list[str]`, `list[Any]`, `tuple[str, ...]` -- and `in` over all three |
| `text.vty` | indexing, slicing, case conversion, search, split, strip |
| `sorting.vty` | an in-place sort over a sequence handle, including the empty case |
| `dynamic.vty` | `Any` bindings, conversions, truthiness, equality, and passing it through a def |

Text rather than exit status is the point: a driver that miscompiles a loop or
an off-by-one slice still exits zero. Creating a case means writing the `.vty`
file and its `.expected` file; the runner finds every pair in the directory.
Line endings are normalized before comparing, so a CRLF `.expected` file or a C
`stdout` in text mode does not fail a correct driver.

## Host notes

- **POSIX hosts** need `-lm` when linking, and the command above already passes
  it: the runtime header's float helpers call `fmod` and `floor`, which glibc and
  its peers keep out of the default link. MSVC links the CRT itself, and
  `zig cc` resolves libm on its own.
- **Windows** has no `cc` on `PATH`. The PowerShell script reaches `cl` through
  the Visual Studio developer environment and also passes
  `_CRT_SECURE_NO_WARNINGS`, which the runtime header otherwise trips on.
- **Windows PowerShell 5.1** is the floor the script targets, so it avoids
  newer operators and only ever passes two arguments to `Join-Path`.
- **Reproducibility** depends on the driver, not the compiler: a conforming C
  compiler builds a driver that emits the same unit, so the fixpoint survives a
  change of host toolchain. The unit compiled with `cl` and with `gcc` produces
  the same SHA256.

## What is left before the seed can go

The rungs below are held as a checklist in
[`ROADMAP.md`](../ROADMAP.md), with the remaining work counted per rung; this
section is the explanation behind them.

The seed is still the only toolchain that handles the frontend. The driver
lowers `src/driver/driver.vty` today -- and, since the class, container, dict,
default, method, keyword and `isinstance()` work below landed, every class the
frontend is built from (inheritance included), every `list[str]`, `list[Any]`,
`tuple[str, ...]` and `dict[str, int]` it holds, every `for` loop over one, every
`def` that defaults a parameter, every method a `str` or a container answers,
every call that names its arguments, every `raise`, which becomes the runtime's
trap, and every `isinstance()` of a scalar or a record, which becomes a
comparison with the kind the value carries -- the tag when the value is an
`Any` (a class's own number when it holds an instance), the annotation when it is
not.
What the four modules still need is the rung above that, and
`tests/test_repository.py` pins each blocker so the gap cannot be closed
silently:

| Source | Blocker |
| --- | --- |
| `frontend/ast.vty` | `from verity.errors import VerityRuntimeError` -- more than one file |
| `frontend/checker.vty` | `state: State`, a class that arrives from `verity.dag` |
| `frontend/compiler.vty` | `dict[Any, int]` has no native representation |
| `frontend/frontend.vty` | `State`, imported from `verity.dag`, never becomes a native value |

The import line is the *first* diagnostic in each of the first two files, but it
is not the whole of what they need: with the import lines removed, `ast.vty`
stops on `dict[str, list[Any]]` -- a dictionary whose items are lists -- and
`checker.vty` on the `State` annotation that gives the import its meaning. The
`{...}` display of `PRECEDENCE` and the `"; ".join(self.errors)` call, which used
to be what `ast.vty` stopped on, are lowered now. Each of those is a rung of its
own below.

`Any` itself is no longer one of them, and neither is a list of it: the runtime
carries `Any` as a tagged value (`verity_any` in `verity_runtime.h`), the driver
lowers a binding, a conversion, an equality test, a parameter and a return type
of that kind, and a `list[Any]` is the item-size-typed list storage
(`verity__list_*`) that header already keeps, behind `verity_anylist_*`. The tag
numbers a scalar *and* a class now: the prescan already gives every class of the
module an index, so a record behind an `Any` is that number added to
`VRT_ANY_RECORD` and the record's handle beside it, which is the whole of what a
class value is in native code. What is left is the read: `node.elts` through an
`Any` is a dispatch on the tag, and a `list[Any]` that holds records needs the
record's `_equal` and `_text` before `in` and the print can be answered without
trapping. `isinstance()` compares the tag for every tag there is
([below](#native-isinstance)); a record behind an `Any` is one of them now.

### Native classes

A class lowers to native code now: a class is a kind of its own, and a value of
that kind is a C expression over the handle struct the class becomes. The three
steps it took, in order, are worth keeping because each one is a property the
next rung leans on.

1. **Widen the kind encoding.** `SYMBOLS` stores a fixed-width kind field
   (`KIND_WIDTH`, written by `kind_field` and read by `value_kind`,
   `value_scope` and `func_params`), so a kind can be a class index as readily as
   one of the six scalars. A class is `KIND_CLASS_BASE + index`, numbered in
   declaration order, and `is_class_kind` is what tells the two apart.
2. **Record a class table in the prescan.** `CLASSES` maps a class name to its
   index and its fields, encoded as `<index>;<field>:<annotation>|...`. The
   annotations stay text because a field may name a class the module declares
   later in the file; `field_kind` settles the kind at the moment of use, which
   is always after the prescan has read every header. Methods are recorded in
   `SYMBOLS` under their spelled name (`Point.move`), and `c_function` turns that
   into the one C identifier `verity_fn_Point_move`.
3. **Emit the record blocks, and lower the uses.** `records_section` writes every
   handle struct first, then each class's field struct, allocator, `_unset`,
   `_truth`, per-field trapping `_get_`/`_set_` accessors, `_equal` over handle
   identity, `_text` rendering `<Point object>`, and a `_construct` helper.
   `Point(x)`, `self`, `obj.field`, `obj.method(...)` and chains of them then
   lower to calls into that block.

The seed's `RecordRegistry` fixed the C, and the driver mirrors it: a handle
struct, a `verity__Point_data` struct holding an `unsigned char verity__set_x`
flag before every field, `verity_Point_new` over `verity__record_new`, a
`verity_Point_unset` whose handle 0 traps on first use, and accessors that trap
on an unset field. The one deliberate difference is the constructor: the seed
hoists the allocation into statements and assigns the fields afterwards, while a
call is an *expression* in the driver, so `Point(1, 2)` lowers to a `_construct`
helper that allocates, runs `__init__` and answers the handle in one step. That
is why `test_driver.py` compares the two backends by *running* both units rather
than by comparing their text.

### Native inheritance

`class Module(Node):` lowers too, by **composing** the base's fields into the
subclass rather than by looking anything up. Four pieces make that work, and the
shape of a record is what makes all four cheap:

1. **The struct is a prefix.** A subclass's field struct begins with every field
   the base declares, in the base's own order (`all_field_at`, which counts the
   inherited fields with `inherited_field_count`). `verity__Module_data`
   therefore starts with a byte-identical `verity__Node_data`, and one set of
   accessors serves both classes.
2. **The queries walk the chain.** `field_owner` answers which class in the chain
   declares a field, `class_has_field` and `field_annotation_of` are built on it,
   and `method_owner` does the same for methods, so `Module` inherits `where()`
   from `Node` without a line of duplicate code. `class_inherits` is the same walk
   as a yes/no, and it is what types a subclass where a base is expected.
3. **The guard follows the hierarchy.** A class something inherits from may be
   handed a subclass's record, so its accessors check
   `verity__record_prefix` -- "at least the bytes I read" -- while a class nothing
   inherits from keeps the exact `verity__record_bytes` check, which still catches
   a handle of an unrelated class. `class_is_base` decides which, at assembly
   time, from the class table.
4. **Each handover is one conversion.** `verity_Module_as_Node(value)` copies the
   handle, one helper per ancestor (`record_cast_blocks`). It is emitted where a
   subclass value is passed to a base parameter (`coerce_code`), where a base
   method is called on a subclass receiver (`read_method_call`), and where a
   subclass's `_construct` runs an inherited `__init__`.

The base `__init__` a subclass calls is spelled the Python way,
`Node.__init__(self, "Module", line)`; the driver lowers that as an ordinary call
whose first argument is written out (`read_class_method_statement`), so the
conversion happens as an argument coercion like any other. That statement is the
only place a class *name* is a value: `Node` on its own is refused with "`Node`
is a class, so it is not a value of its own". A base must be declared before its
subclass, which is Python's own rule and also what keeps the chain acyclic;
multiple bases, a base the module never declares, self-inheritance, and a field
that redeclares an inherited one are each a diagnostic.

One shape is still refused instead of half-lowered, because a class body the
driver cannot finish would break the fixpoint:

- a **class field default** (`x: int = 0`), because the initializer would have to
  be evaluated at allocation time; assigning the field in `__init__` says the
  same thing and works today.

`run` refuses a class outright: the interpreter keeps every value as text, and an
instance is not text.

`tests/selfhost/classes.vty` pins the whole of it -- fields, methods, a field
whose kind is another class, identity, the rendering --
`tests/selfhost/inheritance.vty` pins a three-level chain (composed fields, a
base method called through a base-typed parameter, `Node.__init__(self, ...)`,
conversions two classes up), and `tests/test_driver.py` pins the shape of the
emitted C, the trap on an unset field, and the parity with the seed backend.

### Native parameter defaults

A default (`def peek(self, offset: int = 0)`) is written once, where the `def`
is, but it is *evaluated* where the call is: a native function has no place to
keep one. So the driver records the literal in `DEFAULTS` (keyed
`<def>#<index>`) during the prescan, and `fill_defaults` appends it at every call
that leaves the argument out: `peek()` emits the same C as `peek(0)`, and the def
keeps the one signature all its calls share. That is where the work is small:
`offset()` is one constant expression in the caller's unit, not a wrapper, not a
second entry point.

This is the rung where the two backends agree: the seed's native backend inlines
defaults at the call site in exactly this way, and `test_driver.py` builds both
programs and compares their output. What the driver adds is the *typing* of the
fill: the literal is lowered at the parameter's kind, which is what makes
`names: Any = None` work -- it becomes `verity_any_of_unit()`, the tag the
frontend compares against `None`. `0` becomes `0`, or `verity_any_of_int(0)`, or
`((verity_float)(0))`, by the same coercion an argument goes through. Only a
literal is recorded -- `1 + 1` would have to be evaluated in the caller's scope
-- and a parameter without one is still the arity error every call had before
defaults existed. Keyword arguments, which the seed also lowers, are lowered here
too -- see [Native `str` methods, container methods on a field, and keyword
arguments](#native-str-methods-container-methods-on-a-field-and-keyword-arguments).

`tests/selfhost/defaults.vty` pins the lowered calls (a plain def, two defaults
on one def, `None` as an `Any`, a constructor, and a method whose receiver is
the first argument), and `tests/test_driver.py` pins the emitted arguments and
the two refusals: a default that is not a literal, and a call that leaves out a
parameter that has none.

### Native `list[str]`

A `list[str]` was the first container the driver lowered, and it earns its place
first because the frontend is built from lists of names. It costs the runtime
nothing new: a sequence handle is a `verity_int`, the header already keeps the
`verity__sequence` table behind `verity_seq_*`, and those are the same helpers
the `sequence_*` primitives answer. The kind is `KIND_SEQ`, numbered with the
scalars but treated like a handle -- it is below `KIND_CLASS_BASE`, so
`is_class_kind` still tells an instance from everything else.

Three details make it hold together:

1. **A C type of its own.** `c_type(KIND_SEQ)` is `verity_strlist`, a
   `typedef verity_int` in the header. The driver records a parameter list as
   text and reads the kinds back out with `kind_of_c_type`, so a `list[str]`
   parameter has to be spelled differently from an `int` one even though both
   are handles.
2. **A sequence, not a scalar.** The zero is `verity_seq_new()` -- an empty
   sequence, which is exactly `[]` -- and a module value starts at
   `(verity_int)-1`, the one handle the table never hands out, so reading it
   before the module body assigned it traps. Truth is
   `verity_seq_len(...) > 0`.
3. **Growth is a statement.** `names.append(item)` and `names.clear()` lower to
   `verity_seq_push` and `verity_seq_clear`, reads lower to `verity_seq_get` and
   `verity_seq_len`, and `names[i]` answers a `str`. A *literal* with items in it
   would need a statement per item while it is one expression, so only `[]` is
   accepted and the diagnostic says to append instead (`tuple[str, ...]`, below,
   does not have that problem: its display is one call); `print` of a list, a
   slice of one, and the other sequence methods are refused the same way rather
   than half-lowered.

`run` refuses a `list[str]` for the same reason it refuses an `Any`: the
interpreter keeps every value as text, and a handle is not text.
`tests/selfhost/lists.vty` pins the whole path -- a list built inside a def,
returned, indexed, measured, tested for truth, and cleared.

### Native `list[Any]`

`list[Any]` is the second container, and it is the one place the driver leads the
seed: `verity.native` refuses the annotation outright ("the native backend
supports int, float, bool, str, None, list[T], ..."), so there is no second
implementation to compare against. `test_driver.py` pins the output instead of
diffing two programs, and `test_repository.py` keeps the seed's own refusal in
`BACKEND_PENDING` so the gap stays visible from both sides.

It is the *item-size-typed* storage rather than the string sequence. The header
already keeps `verity__list_*` over a table that remembers the item size each
list was created with, and the `Any` section already says why that is enough: a
`verity_any` is a fixed-size value, so a list of one is a list like any other.
`verity_anylist` is the `typedef verity_int` that names it, and
`verity_anylist_new`/`_push`/`_get`/`_len`/`_clear` are the five helpers the
driver emits.

Two details are worth keeping:

1. **The container kinds share one path.** `is_container_kind`,
   `container_item_kind` and the `container_*_code` helpers are the only places
   `KIND_SEQ` and `KIND_ANYSEQ` differ, so the declaration, the `len()`, the
   `append()`, the subscript, the truth test and the zero ask them instead of
   each growing a branch.
2. **`[]` is typed by its context.** Python infers the item kind of an empty
   literal from where it is used, and so does the driver: `[]` arrives as
   `KIND_EMPTY`, a kind that never becomes a value, and `coerce_code` answers
   with the zero of whatever container the declaration, parameter, field or
   `return` asks for. `names: list[str] = []` and `items: list[Any] = []` both
   work, `items = []` is refused with the annotation to add, and `items: Any = []`
   is refused because a container has no tag to ride in.

An item is wrapped with `verity_any_of_int`/`_float`/`_str`/`_bool`/`_unit` and
read back with `verity_any_as_*`, so one list holds every scalar kind at once and
a read answers `Any` -- `print(items[0])` goes through `verity_print_any`.
`tests/selfhost/anylists.vty` pins the whole path, and `run` refuses it exactly
as it refuses a `list[str]`. An instance is the sixth thing a `list[Any]` holds:
`verity_any_of_record` boxes the handle with the class's number, and
`verity_any_as_record` hands it back. Two things a record still needs for the
container are its text and its equality -- the class emits `_text` and `_equal`,
so the runtime, which has neither, traps on `print()` of one
(`tests/selfhost/anyrecords.vty` pins everything else).

### Native `tuple[str, ...]`

A tuple is the read-only sibling of `list[str]`, and the frontend's own constant
tables are what it is for: `OPERATORS`, `KEYWORDS`, `ESCAPES`, `ESCAPED`,
`AUGMENTED`, `COMPARISONS` and `TERMINATORS` in `ast.vty` are all
`tuple[str, ...]`. It reuses the sequence table -- a tuple handle is the same
`verity_int` a `list[str]` is -- but it is spelled as a **struct** over that
handle rather than as the handle itself (`typedef struct verity_tuple {
verity_int handle; } verity_tuple`), because `verity_strlist` is a plain
`typedef verity_int` and the two would otherwise be the same C type. The seed's
backend makes the same move for the same reason, and only the read side of the
sequence helpers exists for it: `verity_tuple_new`, `_of`, `_len`, `_get`,
`_contains`, `_index` and `_count`. There is no `verity_tuple_set`, so a
lowering that wants to write one has nothing to name.

Three pieces make the kind work:

1. **The display is one expression.** `("a", "b")` is a *value* in a module body,
   so it cannot be lowered as a statement per item; the whole display becomes
   `verity_tuple_of(2, "a", "b")`, a variadic helper that pushes its items
   before answering the tuple. A one-item display keeps its trailing comma in
   the count, and `()` is refused rather than half-typed.
2. **`for` walks any container by index.** C has no iterator protocol, so
   `for name in names():` opens a block that copies the container **once** and
   then loops `verity_index<n>` from zero to `container_len`, assigning the bound
   name from `container_get` -- the same call `names()[i]` makes. The bound name
   is recorded before the block opens, so it is an ordinary local of the `def`
   (declared with the rest, at the top of the body) and still readable after the
   loop with its last value, as in Python. The two temporaries are named
   `verity_loop<n>`/`verity_index<n>` from `LOOP_SERIAL`, so nesting cannot
   collide and no module name can reach them.
3. **`in` is one runtime call.** `ch in ESCAPES` becomes
   `verity_tuple_contains(ESCAPES, ch)`, with the left operand coerced to the
   container's item kind first (`int in list[Any]` compares as `Any`). The right
   side has to *be* a container: `str in str` is Python's substring test and is
   refused with the primitive that answers it, and so is `in` inside `run`.

`index()` and `count()` are the two methods a tuple answers, and they are the
only method calls the driver allows on any container; `append()` and `clear()`
are refused on a tuple by name, since a native tuple has nowhere to put them.
`tests/selfhost/tuples.vty` pins the path (a two-item and a one-item display,
`len`, a subscript, `index`, `count`, `in`, a nested `for` and a `for` over a
def's answer), `tests/selfhost/loops.vty` walks every container kind with the
same loop, and `tests/test_driver.py` pins the emitted C and compares the
program's output with the seed's, which lowers the same source.

### Native `dict[str, int]`

A dictionary is the first keyed container, and one instantiation is lowered:
`dict[str, int]`. The runtime already keeps the storage -- `verity__dict_*` is a
table of entries with a `str` key and an item of the size the table was created
with -- so what the driver adds is a *typed* face over that handle, which is
what `dicts_section` writes: `verity_dict_str_int` is a struct over the handle,
the same move a tuple makes, with `_new`, `_len`, `_get`, `_set`, `_has`,
`_key_at`, `_text` and the variadic `_of` a display is built by. The name is
spelled once, by `dict_family`, so widening the instantiation later means
changing one function rather than twenty strings.
A read of a missing key traps (`dict key is not present`) instead of answering
the zero an int would have, which is Python's `KeyError`.

A dict is deliberately *not* a `container_kind`. A sequence holds one item type
and is walked by position, while a dict is keyed, so each of `len()`, `in`, the
subscript and `for` takes a path of its own:

1. **`{}` is typed by its context.** It arrives as `KIND_DICT_EMPTY`, the dict
   counterpart of `KIND_EMPTY`, and the declaration, parameter, field or
   `return` says which dict it is: `coerce_code` answers
   `verity_dict_str_int_new()`. A *display* -- `{"a": 1, "b": 2}` -- is a value
   of its own kind instead, and it is one expression like a tuple display, so
   the whole of it becomes the one variadic call
   `verity_dict_str_int_of(2, "a", ..., "b", ...)`: the pairs are lowered where
   they stand, in source order, each key coerced to `str` and each item to
   `int`, and the entries reach the table before the handle is answered. That
   gives Python's order for free and makes a repeated key behave as it does in
   Python, because the second store is the one the table keeps. A trailing
   comma is a comma, not another pair.
2. **A subscript both reads and writes.** `tally[key]` reads with `_get`, and a
   *statement* that starts with a subscript on a dict is a store:
   `read_subscript_statement` hands the handle to `read_dict_store`, which
   lowers `counts[key] = item` -- key coerced to `str`, item to `int` -- for a
   dict name and for `self.field[key]` alike, since the receiver's trapping
   `_get_<field>` accessor *is* the handle (`field_handle` spells it). The other
   assignment shapes are refused by name: a slice, a non-`str` key, a non-`int`
   item, and `+=`, which a native dict has no `__setitem__` to call twice.
3. **`in` is one call and `for` binds the key.** `key in counts` is `_has`, with
   the left operand coerced to `str`, and `key not in counts` is the same call
   behind a `!` -- `not in` is the comparison `read_comparison` negates, so a
   list, a tuple and a dict all answer it on the path their plain `in` takes.
   `for key in counts` copies the handle once and walks `_key_at` by index,
   re-checking the length every step (`verity__dict_step`), so a loop that
   stores into the dict it is walking traps with `dict changed size during
   iteration` instead of reading past the end -- the runtime's answer to
   Python's `RuntimeError`.
4. **The print is Python's.** `print(counts)` is one call to `_text`, which
   walks the table in insertion order and renders `{'a': 2, 'b': 1}` through
   `verity_str_repr`, so a key with a quote in it comes back the way Python
   spells it.

`dicts_section` is emitted right after the include and before the classes,
because a field may *be* a dict; the block is skipped entirely when a module
never names one, so a unit without a dict is byte-for-byte what it was before
this rung landed. `_of` is the display's one caller, and it is why the block is
worth being variadic rather than grown one instantiation at a time: `va_arg`
reads a `verity_int` for the item, so `read_dict_items` casts every item to one
before it is passed, and an `int` literal would otherwise be read back at the
wrong width. `run` refuses a dict the way it refuses a list, and the seed's own
backend lowers the same source, so this rung is parity: `tests/selfhost/dicts.vty`
(a global filled by a def, `len`, `in`, the print, a `for` over the keys, keys
computed in a loop, a dict returned from a def, a dict field, and displays at
module level, in a `return`, as an argument, with a computed key, with a
repeated key and with a trailing comma) is compared by running both units, and
`test_driver.py` pins the emitted C as well.


### Native `dict[str, Any]`

A second dict instantiation lands the way the first one did, because the item is
the only thing that changes: a `verity_any` is a fixed-size value, so the
runtime's item-size-typed table (`verity__dict_*`) carries it unchanged, and the
whole of the difference is which accessors a name resolves to.  Two moves make
that one rung instead of twenty call sites:

1. **`dict_family` names the instantiation, and every accessor is that name.**
   `dict_family(kind)` answers `verity_dict_str_int` or `verity_dict_str_any`,
   `dict_item_type(kind)` the C type of one item, and
   `dict_item_repr_code(kind, ...)` the `repr` an item's own kind spells.
   `dict_new_code`, `dict_measure_code`, `dict_get_code`, `dict_set_code`,
   `dict_has_code`, `dict_key_at_code`, `dict_text_code` and
   `dict_display_code` all take the kind and append a verb, so the C reads the
   way it did and a second instantiation costs one more row in a table rather
   than a rewritten block.
2. **`dict_family_block(kind)` writes a block; `dicts_section` writes the ones
   the module used.**  `note_dict(kind)` records which instantiations the module
   reached for (`DICT_INT_USED`, `DICT_ANY_USED`), so a module that names only
   `dict[str, int]` emits exactly the unit it emitted before this rung landed,
   and one that names both writes both blocks, one after the other.

The item kind is threaded through every site that names it: a subscript reads
`dict_item_kind(owner_kind)` (an `Any` for the second instantiation), a store
coerces its value to it, and `print` renders it through `_text`.  A display is
typed by its items the way Python types one: a display whose every item is an
`int` is `dict[str, int]`, and one with any other scalar item is `dict[str,
Any]`, which is the widening the runtime's two item kinds allow -- so `{"a":
"b"}` is a `dict[str, Any]`, and `counts: dict[str, int] = {"a": "b"}` is
refused.  A value inside an `Any` dict is printed with Python's `repr`, so a
`str` value keeps its quotes (`{'name': 'verity'}`) while every other tag is its
own text.

`run` refuses the annotation exactly as it refuses the first instantiation, and
`tests/selfhost/dicts_any.vty` pins the whole path -- a global filled by a def,
a read, `len`, `in`, `not in`, the print, a `for` over the keys, and a mixed
display.  The seed's native backend still refuses the annotation (`` of type
dict[str, Any] cannot be lowered ``), so `test_driver.py` pins the emitted C and
*runs* the unit rather than diffing two programs.  `dict[Any, int]` is the next
one, and it is a different piece of work: its keys are not text, so the runtime
table's own equality has to carry the tag.


### Native `raise`

`raise` is the one statement whose Verity meaning is already what the runtime
does for a failed invariant: a trap. The parser rejects `try`, so nothing inside
a unit can catch what a `raise` throws, and the faithful lowering is the call
the header keeps for `VRT_REQUIRE` -- `verity_trap(message, source, line)`,
which prints `verity: runtime invariant violated: <message> (<source>:<line>)`
on stderr and exits 70. `read_raise_statement` therefore checks the call and
drops all of it but the message:

1. **The class is checked, not carried.** `ERROR_CLASSES` is the six names
   `verity.errors` declares, written as one space-bounded string so the
   membership test is a single `text_find`. Any other name is refused by name,
   because lowering `raise ValueError(...)` to a trap would report a failure
   kind the language does not have, and a bare `raise` is refused outright:
   re-raising needs an exception, and a native unit never holds one.
2. **The message is the whole of what survives.** It is the first argument and
   it has to be a `str` already -- a literal, a name, a concatenation or a call
   -- because the trap prints it verbatim and `str()` of the exception is only
   its message. An `int` message is refused by name instead of coerced.
3. **`phase=` is accepted and dropped.** The frontend passes `phase="compile"`
   at each of its three sites; the label would only pick a phrasing the trap
   does not have. The value therefore has to be a string literal -- a computed
   one would not be evaluated by a lowering that drops it -- and every other
   keyword is refused by name.

The statement is emitted where the `raise` stands, with the module's own name
and the line number, so the trap blames the `raise` rather than the call that
reached the def. `run` refuses it, since `run` interprets the module body and
would have to unwind a Python-side call to reach the same place.

Parity here is the seed's *refusal*: `compile_source_to_c` answers `` `raise` (a
failed trap exits 70 instead) cannot be lowered to native code `` and
`test_the_seed_still_refuses_a_raise` pins it, so the driver leads the way it
leads on `list[Any]` and inheritance -- and the message the seed writes names
the lowering this rung chose. `tests/test_driver.py` pins the emitted C, runs
the unit with the `raise` unreached and then reached, and pins each refusal.
There is no `tests/selfhost` program for it, because a case there has to exit
zero and trapping is the whole point.


### Native `str` methods, container methods on a field, and keyword arguments

Three refusals that stopped a single line of a module rather than the whole file,
and that `ast.vty`, `checker.vty` and `compiler.vty` each hit early: a method
call on a `str`, a method call on a container a field holds, and an argument that
names its parameter. They land together because none of them is a new kind of
*value* -- each is a shape over values the driver already holds in its registers
-- and the runtime keeps every helper they need.

1. **A `str` method is its helper with the receiver first.**
   `text_method_helper` is one name table over the sixteen methods
   `ast.vty` and the compiler use -- `upper`, `lower`, `strip`, `lstrip`,
   `rstrip`, `startswith`, `endswith`, `isalpha`, `isalnum`, `isdigit`,
   `isspace`, `find`, `rfind`, `count`, `replace`, `split` -- and
   `text_method_kind` says what each answers: a `bool` for the six predicates,
   an `int` for the three that count a position or a match, a `list[str]` for
   `split`, and a new `str` for the rest. The receiver is the text the expression
   already computed, so a literal (`"12345".isdigit()`), a name, a field and a
   call all work, and calls chain (`"  Step 3  ".strip().upper()`) -- the method
   is read off the value in the registers, not off a name. `read_text_member`
   lowers it where it stands, because a `str` is immutable and every method
   answers a new value.
2. **`join` is the one that reverses the spelling.** Python writes the separator
   on the left and the container on the right; `verity_seq_join(handle,
   separator)` and `verity_anylist_join(handle, separator)` take the container
   first, so `lower_text_join` swaps the two sides. A `tuple[str, ...]` joins
   through the same helper as a `list[str]` -- its record *is* the sequence
   record a list holds a handle to -- and a `list[Any]` joins by each item's own
   text, which is what `"; ".join(self.errors)` needs. Anything else is refused
   by name.
3. **`split()` has to name its separator.** The runtime splits on the text it is
   given, so `split(" ")` is one call and the whitespace-run `split()` Python
   also spells is refused with the spelling to use instead. `find` is the other
   edge: Python's takes a start offset and the frontend's does not, so the driver
   passes `0` and the search begins at the beginning; `rfind` needs no such care.
   An argument that is not a `str` is refused by name rather than coerced, since
   the helper would only be given one anyway.
4. **A container method works on any expression.** `read_postfix` hands the
   value in the registers to `read_sequence_member`, so `self.body.append(node)`
   is `verity_seq_push(body, node)` -- the field already holds the handle the
   helper wants, and no field has to be read into a name first. `items.pop()`
   becomes `verity_seq_pop(items, -1)` and `self.body.pop(0)` becomes
   `verity_seq_pop(body, 0)`: the position is an `int` the driver coerces, `-1`
   when the call names none, and the item removed is the value the expression
   answers. A `tuple` stays immutable by name -- `index()` and `count()` only --
   and `append()`, `clear()` and `pop()` are refused on it with the methods it
   does answer.
5. **An argument may name its parameter, in its own position.** Whenever the call
   names a `def`, a method or a class the driver has read, `read_arguments`
   probes for an identifier followed by `=` (and not `==`) and
   `keyword_is_parameter` insists the name is the parameter *at that position*:
   `describe(name="total", count=3, sep=" = ")` is lowered, a construction fills
   the same way (`Step(opcode="LOAD", argument=3)`, where the parameters are the
   ones `__init__` names after `self`), `pair(right=1, left=2)` is refused with
   the name that position holds, and a positional argument after a keyword is the
   syntax error it is. The rule is what makes the lowering free -- a keyword
   never reorders the arguments the def's prototype wants, so nothing is
   buffered. A builtin keeps no parameter names, so `print(sep=", ")` is
   refused, and `phase=` on `raise` is the one keyword dropped rather than
   passed (see above).

Parity here is the seed lowering the same program: `compile_source_to_c` accepts
every one of these, and the two units print the same thing.
`tests/selfhost/methods.vty` pins the program through the driver's own unit (a
text method, a chained one, a `split()` whose list is joined back, a container
field appended to and popped from both ends, a tuple joined, a keyword call and a
construction that names its parameters), and
`test_driver_lowers_the_methods_the_frontend_does` builds both units and
compares what they print rather than pinning the text of either. Two places the
driver leads instead: the seed's backend refuses a `list[Any]` field, which is
exactly the `"; ".join(self.errors)` shape, and `test_driver_joins_a_list_of_any`
pins that program against its output; and `test_driver_refuses_a_method_it_cannot_lower`
holds the refusals -- `title()`, a bare `split()`, an arity, a non-`str`
argument, a keyword that names another position, a positional after a keyword,
and `join()` on something that is not a container.

### Native `isinstance()`

`isinstance(value, T)` is the one call whose second argument names a *type*, so it
is read before the argument list -- `int` there says which tag to compare with,
and nothing is evaluated for it. What the driver answers depends on what it
already knows about the value:

1. **A resolved kind decides the call.** `isinstance(number, int)` where `number`
   is an `int` is `1`, and `isinstance(label, int)` where `label` is a `str` is
   `0`, because both are facts about the annotation and not about a run. A record
   is decided the same way: the prescan numbers every class, so
   `isinstance(payload, Payload)` compares two kinds the driver assigned, and a
   base answers for the classes that inherit from it (`isinstance(square,
   Shape)`). `run` answers the scalar questions exactly like this, since it keeps
   every value as text.
2. **An `Any` compares the tag it carries.** That is the one answer that really
   does change at run time: `verity_any_is(v, VRT_ANY_BOOL)` and the three like
   it, one per scalar. A `bool` subclasses `int` in Python, so
   `isinstance(flag, int)` goes through `verity_any_is_int`, which accepts either
   tag, while `isinstance(1, bool)` stays false.
3. **A record behind an `Any` carries its class's number.** The prescan already
   assigns every class an index, so an instance is boxed as
   `verity_any_of_record(handle, index)`: the tag becomes `VRT_ANY_RECORD +
   index` and the `integer` beside it the handle. Reading one back is the same
   pair (`verity_any_as_record`, then `verity_Point_of_handle`), and
   `isinstance()` of one is the comparison a scalar's is
   (`verity_any_is_record(v, index)`). A base class answers for what inherits
   from it, but the runtime does not know the chain, so the driver spells it out
   -- `isinstance(v, Shape)` is one term per class that inherits from `Shape`.
   That is what makes `boxing: Any = square` and `isinstance(boxing, Shape)` work.
   A tag is one byte, so the prescan stops a module at 240 classes
   (`ANY_CLASS_LIMIT`) instead of letting two of them share a number.

`tests/selfhost/isinstance.vty` pins the program -- a five-kind `list[Any]` walked
by one `for`, a two-level class chain, `True` against `int` and against `bool`,
and a `not` -- and `tests/selfhost/anyrecords.vty` pins the record half: an
instance boxed into an `Any`, the same `Any` rebound to another class, a read
that hands the handle back as the class, and a `list[Any]` holding one.
`test_driver_compares_the_tag_for_isinstance` builds the driver's unit and pins
what it prints, down to the numbers each class got. Nothing is refused here that
the seed accepts, and the seed accepts none of it: `compile_source_to_c` refuses
the call outright ("a native class is a flat record with no run-time tag"), which
`test_the_seed_still_refuses_an_isinstance` holds, and `verity run` prints the
scalar lines of `isinstance.vty` while refusing the class queries, because `run`
keeps every value as text. The three places the driver does stop are in
`test_driver_refuses_an_isinstance_it_cannot_lower`: an undeclared type name, a
missing type argument, and `None` or `Any` as the type.

The one thing the tag does not buy yet is text: a record is `<Payload object>` in
Python, and that spelling belongs to the class the driver emitted, not to the
runtime, which holds a handle and a number and not a name. So `print()` of an
`Any` that holds an instance traps with "an Any value holds a record, which has no
text yet" (`test_driver_traps_on_the_text_of_a_record_behind_an_any`), and the
next rung -- the record's `_equal` and `_text` for a container of instances --
is what replaces that trap with the answer.

### The next rung: imports and keyed dictionaries

Two rungs are left, each of them its own, and the order below is the one the four
modules hit:

- **A name that arrives by import** (`from verity.errors import
  VerityRuntimeError`, `from verity.dag import State, invariant, tactic`). The
  driver reads one file today; a module graph is a different kind of work, and
  `State` is a *class* that has to be lowered in the unit before the annotation
  that names it means anything. With the import lines removed, `checker.vty`
  stops on the `State` at line 2412 and `frontend.vty` on the one at line 44, and
  neither has a lowering until the class the name stands for does.
- **A dict with another key or kind of item** (`dict[Any, int]` in
  `compiler.vty`, `dict[str, list[Any]]` in `ast.vty`).  The two fixed-size item
  kinds the runtime's table carries -- an `int` and an `Any` -- are both lowered
  now, display included, and the accessor block is emitted per instantiation, so
  what is left is an item that is a *container of its own* (which needs that
  container's copy, compare and text helpers) and a `dict[Any, int]`, whose keys
  are not text and so need the equality the tag defines rather than string keys.
  These are the first lines those two modules still stop on, import lines
  removed.

`@invariant`/`@tactic` and the read through an `Any` are on the same list. The
decorators are already refused as such; `isinstance()` is lowered over a scalar
and over a record, the second behind an `Any` as well, because the tag numbers a
class. What is left is the attribute read that follows the test (`node.elts`
through an `Any`), and then `list[Instruction]` needs a record item kind, which
the handle struct makes cheap -- a container of instances only needs
`verity_Point_equal` and `verity_Point_text`, exactly as the seed's
`list["Point"]` does.

Five places already show where the driver has to lead rather than match: the
truth value of an instance (the seed refuses `if point:` outright, while a record
answers `true` and traps only when the handle is dead), `list[Any]` itself (its
field, and the `"; ".join(errors)` that reads one), inheritance (the seed's
native backend refuses a base class outright, "a native class is a flat record
with no bases to inherit a method from", while here the struct is a prefix and
the base's methods work), `raise` (the seed refuses it with "a failed trap exits
70 instead", and here that is the lowering), and `isinstance()`, which the seed
refuses outright and the driver answers from the tag -- a class's number included.
Parameter defaults, `tuple[str, ...]`, `dict[str, int]` and `dict[str, Any]` --
with the `{...}` display, the `for` and the `in` that walk one -- the `str`
methods, the container methods a field answers and keyword arguments are the
rungs where the two backends agree line for line (save `dict[str, Any]`, which
the seed refuses), and the driver's tests hold both to that.

Until those are lowered, the seed keeps providing the CLI, the VM, the language
server, and the tests that compare the two implementations. Deleting it is a
separate change from checking in the unit: it needs a driver that builds and
tests the whole compiler, not just itself.

The native subset is also smaller than the VM's. A successful static check is
not a promise of native compilation; both report what they cannot lower.

