"""The native primitive surface: the host calls generated C code may make.

A *primitive* is a function the native backend lowers straight onto one helper
in ``verity_runtime.h``: growable text buffers, sequences of strings, string-keyed
tables, the text helpers, whole-file IO and the standard streams.  The set is
what the self-hosted frontend is written against, so it is kept small, flat and
fully typed: every primitive takes positional ``str`` / ``int`` arguments and
returns one declared type.

The table lives here -- outside both :mod:`verity.checker` and
:mod:`verity.native.codegen_c` -- because both need it and ``verity.native`` already
imports the checker, so any other home would be an import cycle.  One entry
carries enough to check a call, to lower it, and to prove that the runtime
really declares the helper it names.
"""

from __future__ import annotations

from dataclasses import dataclass

from .ast import BOOL, INT, NONE, STR, VerityType

__all__ = ["NATIVE_PRIMITIVES", "Primitive"]


@dataclass(frozen=True)
class Primitive:
    """One native primitive: its Verity signature and its C implementation."""

    #: Name visible to Verity programs, e.g. ``buffer_append``.
    name: str
    #: Parameter types in declaration order; each is ``str`` or ``int``.
    parameters: tuple[VerityType, ...]
    #: Declared result type.  A ``None`` primitive is called as a statement.
    returns: VerityType
    #: The ``static inline`` helper in ``verity_runtime.h`` behind it.
    function: str

    @property
    def arity(self) -> int:
        """Number of positional parameters the primitive takes."""
        return len(self.parameters)

    def signature(self) -> str:
        """``name(str, int) -> str``: the call shape, for messages and docs."""
        parameters = ", ".join(str(parameter) for parameter in self.parameters)
        return f"{self.name}({parameters}) -> {self.returns}"


#: Every native primitive, keyed by its Verity-visible name.
NATIVE_PRIMITIVES: dict[str, Primitive] = {
    primitive.name: primitive
    for primitive in (
        # -- growable text buffers: build a string piece by piece ----------
        Primitive("buffer_new", (), INT, "verity_buf_new"),
        Primitive("buffer_append", (INT, STR), NONE, "verity_buf_append"),
        Primitive("buffer_append_char", (INT, INT), NONE, "verity_buf_append_char"),
        Primitive("buffer_append_line", (INT, STR), NONE, "verity_buf_append_line"),
        Primitive("buffer_clear", (INT,), NONE, "verity_buf_clear"),
        Primitive("buffer_len", (INT,), INT, "verity_buf_len"),
        Primitive("buffer_text", (INT,), STR, "verity_buf_text"),
        # -- sequences of strings: tokens, lines, diagnostics ---------------
        Primitive("sequence_new", (), INT, "verity_seq_new"),
        Primitive("sequence_push", (INT, STR), NONE, "verity_seq_push"),
        Primitive("sequence_len", (INT,), INT, "verity_seq_len"),
        Primitive("sequence_get", (INT, INT), STR, "verity_seq_get"),
        Primitive("sequence_set", (INT, INT, STR), NONE, "verity_seq_set"),
        Primitive("sequence_clear", (INT,), NONE, "verity_seq_clear"),
        Primitive("sequence_join", (INT, STR), STR, "verity_seq_join"),
        # -- string-keyed tables: `dict[str, str]` --------------------------
        Primitive("table_new", (), INT, "verity_table_new"),
        Primitive("table_set", (INT, STR, STR), NONE, "verity_table_set"),
        Primitive("table_get", (INT, STR), STR, "verity_table_get"),
        Primitive("table_has", (INT, STR), BOOL, "verity_table_has"),
        Primitive("table_delete", (INT, STR), BOOL, "verity_table_delete"),
        Primitive("table_len", (INT,), INT, "verity_table_len"),
        Primitive("table_key_at", (INT, INT), STR, "verity_table_key_at"),
        Primitive("table_value_at", (INT, INT), STR, "verity_table_value_at"),
        Primitive("table_clear", (INT,), NONE, "verity_table_clear"),
        # -- text helpers ---------------------------------------------------
        Primitive("text_slice", (STR, INT, INT), STR, "verity_str_slice"),
        Primitive("text_rfind", (STR, STR), INT, "verity_str_rfind"),
        Primitive("text_count", (STR, STR), INT, "verity_str_count"),
        Primitive("text_replace", (STR, STR, STR), STR, "verity_str_replace"),
        Primitive("text_upper", (STR,), STR, "verity_str_upper"),
        Primitive("text_lower", (STR,), STR, "verity_str_lower"),
        Primitive("text_lstrip", (STR,), STR, "verity_str_lstrip"),
        Primitive("text_rstrip", (STR,), STR, "verity_str_rstrip"),
        Primitive("text_startswith", (STR, STR), BOOL, "verity_str_starts_with"),
        Primitive("text_endswith", (STR, STR), BOOL, "verity_str_ends_with"),
        Primitive("text_is_space", (STR,), BOOL, "verity_str_is_space"),
        Primitive("text_is_digit", (STR,), BOOL, "verity_str_is_digit"),
        Primitive("text_is_alpha", (STR,), BOOL, "verity_str_is_alpha"),
        Primitive("text_is_alnum", (STR,), BOOL, "verity_str_is_alnum"),
        Primitive("text_split", (STR, STR), INT, "verity_str_split"),
        Primitive("text_lines", (STR,), INT, "verity_str_lines"),
        # -- whole-file IO --------------------------------------------------
        Primitive("file_open", (STR, STR), INT, "verity_file_open"),
        Primitive("file_read", (INT,), STR, "verity_file_read"),
        Primitive("file_read_line", (INT,), STR, "verity_file_read_line"),
        Primitive("file_eof", (INT,), BOOL, "verity_file_eof"),
        Primitive("file_write", (INT, STR), BOOL, "verity_file_write"),
        Primitive("file_flush", (INT,), BOOL, "verity_file_flush"),
        Primitive("file_close", (INT,), BOOL, "verity_file_close"),
        Primitive("append_text", (STR, STR), BOOL, "verity_append_text"),
        Primitive("file_size", (STR,), INT, "verity_file_size"),
        Primitive("remove_file", (STR,), BOOL, "verity_remove_file"),
        Primitive("make_directory", (STR,), BOOL, "verity_make_directory"),
        # -- the standard streams -------------------------------------------
        Primitive("read_stdin_line", (), STR, "verity_stdin_line"),
        Primitive("read_stdin", (INT,), STR, "verity_stdin_read"),
        Primitive("write_stdout", (STR,), NONE, "verity_write_stdout"),
        Primitive("binary_stdio", (), NONE, "verity_binary_stdio"),
    )
}
