# Standard library surface

Verity currently provides built-in names through its seed runtime rather than
a separate Verity standard-library package. This guide describes the checked
surface; the exact callable signatures are maintained in the checker and
runtime implementation.

## Contents

- [Common builtins](#common-builtins)
- [Containers and strings](#containers-and-strings)
- [Option and Result](#option-and-result)
- [Native primitives](#native-primitives)
- [External Python modules](#external-python-modules)

## Common builtins

The checker has typed handling for common operations including:

| Area | Names |
| --- | --- |
| Output | `print`, `print_error` |
| Conversion | `bool`, `float`, `int`, `str`, `list`, `dict`, `set`, `tuple` |
| Numeric and sequence helpers | `abs`, `all`, `any`, `enumerate`, `len`, `max`, `min`, `range`, `reversed`, `round`, `sorted`, `sum`, `zip` |
| Text and character helpers | `chr`, `ord`, `repr`, `text_find`, `text_ord`, `text_strip` |
| Process and environment | `argc`, `argument`, `env_var`, `exit_with`, `run_command` |
| File helpers | `file_exists`, `read_text`, `write_text`, `open` |

The checker models only the argument and result behavior it knows. Other
Python builtins may still be visible to the seed runtime but are not
necessarily checked with a precise Verity signature.

## Containers and strings

The checked method surface includes common list operations such as
`append`, `extend`, `pop`, and `index`; dictionary operations such as `get`,
`keys`, and `values`; tuple read-only operations such as `count` and `index`;
and string operations including `upper`, `lower`, `split`, `replace`,
`startswith`, `endswith`, `find`, `isdigit`, `isalpha`, `isalnum`, and
`isspace`.

Available operations and exact accepted arguments depend on the receiver type.
The checker reports unknown members and incompatible method arguments.

## Option and Result

`Option[T]` and `Result[T, E]` are ambient data types. `Option` exposes
`is_some`, `is_none`, `present`, and `value`, plus `unwrap`, `unwrap_or`, and
`map`. `Result` exposes `is_ok`, `is_err`, `ok`, `value`, and `error`, plus
`unwrap`, `unwrap_error`, `unwrap_or`, `map`, and `map_error`.

The `map` methods require one callable argument, but Verity does not yet model
general callback signatures precisely. A failed unwrap raises a Verity
runtime error.

## Native primitives

The C99 backend exposes a typed primitive surface for:

- Growable text buffers (`buffer_new`, `buffer_append`, `buffer_text`, etc.).
- Sequences and string-keyed tables (`sequence_*`, `table_*`).
- Text operations (`text_slice`, `text_split`, `text_upper`, and related
  helpers).
- File streams and whole-file operations (`file_open`, `file_read`,
  `append_text`, `file_size`, `remove_file`, and related functions).
- Standard streams (`read_stdin`, `write_stdout`, `binary_stdio`).

These names are implemented by the C runtime header. Some are specifically
native-backend facilities; verify with the target you intend to use. The
[tooling guide](tooling.md#native-c-backend) describes compiler requirements.

## External Python modules

Python imports run through the seed environment, but imported identifiers are
typed as `Any`. Verity does not ship independent typed declarations for
Python's standard library. See [Modules and imports](modules.md).
