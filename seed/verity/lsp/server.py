"""A stdio JSON-RPC language server for Verity.

The server is intentionally small: everything it knows comes from the
frontend that already exists.

``textDocument/didOpen`` / ``didChange``
    The buffer is type checked with :func:`verity.checker.check_source` and the
    result is published as ``textDocument/publishDiagnostics``.  When the
    module checks cleanly its top-level statements are replayed through
    :func:`verity.runner.build_trace` and audited, so an ``@invariant`` failure
    is reported too (code ``VRT900``).
``textDocument/hover``
    Hovering a module-level function, class or variable shows the signature
    the checker inferred plus the docstring in the source; hovering a
    parameter, an annotated local, a ``for`` target, a class field or ``self``
    shows the type the annotation gives it; hovering a builtin, a primitive, a
    keyword or a language name shows a one-line reminder.
``textDocument/completion``
    The names the cursor can see: the parameters, annotated locals, ``for``
    targets and class fields of the enclosing scopes, the module's functions,
    classes and variables, the builtins, the native primitives and the
    keywords.  After a ``.`` the answer is the members of the declared type -- a
    class' fields and methods, or the methods and properties of ``Option[T]`` /
    ``Result[T, E]``, taken from the checker's own tables.
``textDocument/definition``
    The declaration a name at the cursor refers to, in the same buffer: a
    module-level ``def``/``class``, a module variable, a parameter, an annotated
    local, a ``for`` target, or a field or method reached through ``self``.
    Verity modules are closed -- nothing is imported from another file -- so a
    definition never leaves the document.
``textDocument/documentSymbol``
    The outline of the buffer, in source order: the module's functions and
    annotated variables, and its classes with their fields and methods nested
    underneath.  A symbol's detail line is the signature ``verity doc`` rebuilds,
    so the outline reads the tree the documentation reads, and it answers while
    the annotations are still being written.
``textDocument/references``
    Every place the name under the cursor is written -- a plain name or the
    attribute of a member access -- whose ``textDocument/definition`` lands on the
    same declaration, plus the declaration itself unless the client asked to
    leave it out.  The two answers are computed from one function, so a
    reference can never point at a name the server would not jump from.
``textDocument/formatting``
    Full-document replacement computed by :func:`verity.fmt.format_source` --
    the same function ``verity fmt`` runs, so the editor cannot disagree.

The transport is ``Content-Length`` framed JSON-RPC over stdin/stdout; see
:mod:`verity.lsp.protocol`.  Requests are answered in order, notifications are
queued on :attr:`LanguageServer.notifications` and flushed right after the
message that produced them::

    server = LanguageServer()
    server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )

``verity lsp`` is the thin wrapper that connects :class:`LanguageServer` to the
process' standard streams.
"""

from __future__ import annotations

import ast as py_ast
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from .. import __version__
from ..ast import (
    ClassSignature,
    FunctionSignature,
    ModuleInterface,
    Parameter,
    VerityType,
)
from ..checker import (
    OPTION_ATTRIBUTES,
    OPTION_METHODS,
    RESULT_ATTRIBUTES,
    RESULT_METHODS,
    CheckResult,
    check_source,
)
from ..dag import audit_path
from ..doc import ClassDoc, document_source
from ..errors import Diagnostic, VerityError
from ..fmt import format_source
from ..primitives import NATIVE_PRIMITIVES
from ..runner import build_trace, trace_invariant
from .protocol import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    JSONRPC_VERSION,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SERVER_NOT_INITIALIZED,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    TEXT_DOCUMENT_SYNC_FULL,
    ProtocolError,
    error_response,
    read_message,
    uri_to_path,
    write_message,
)

__all__ = [
    "BUILTINS",
    "COMPLETION_KINDS",
    "KEYWORDS",
    "PRIMITIVES",
    "SYMBOL_KINDS",
    "Binding",
    "LanguageServer",
    "ServerError",
    "TextDocument",
    "serve_stdio",
]

#: One-line hover text for every name the checker resolves without a
#: definition: the ``BUILTINS``, ``AMBIENT`` and ``TYPE_NAMES`` entries of
#: ``checker.vty`` plus the dunders the runtime injects.  ``tests/test_lsp.py``
#: holds the table to the frontend's, so hover cannot drift from the parser.
BUILTINS = {
    "int": "`int` -- 64-bit signed integer.",
    "float": "`float` -- IEEE-754 double precision number.",
    "bool": "`bool` -- `True` or `False`.",
    "str": "`str` -- immutable unicode text; `+` concatenates, `*` repeats.",
    "None": "`None` -- the only value of `None`.",
    "list": "`list[T]` -- growable sequence, indexed from zero.",
    "tuple": "`tuple[T, ...]` -- fixed sequence of one item type, indexed from zero.",
    "dict": "`dict[K, V]` -- mapping from keys to values.",
    "Any": "`Any` -- escapes the checker; use it only at an untyped boundary.",
    "Option": "`Option[T]` -- either `Some(value)` or `Nothing`.",
    "Result": "`Result[T, E]` -- either `Ok(value)` or `Err(error)`.",
    "Some": "`Some(value)` -- the present case of `Option[T]`.",
    "Nothing": "`Nothing` -- the absent case of `Option[T]`.",
    "Ok": "`Ok(value)` -- the success case of `Result[T, E]`.",
    "Err": "`Err(error)` -- the failure case of `Result[T, E]`.",
    "verification_scope": (
        "`with verification_scope() as scope:` -- records the invariants an "
        "expression must satisfy and re-checks them when the block closes."
    ),
    "VerificationScope": "The object `verification_scope()` yields.",
    "invariant": (
        "`@invariant(rule)` -- registers a predicate every state of the "
        "computation must satisfy."
    ),
    "tactic": "`@tactic` -- registers a function that grows the execution DAG.",
    "State": "`State(...)` -- one node of the verified execution DAG.",
    "Violation": "`Violation(invariant, message)` -- one failed invariant check.",
    "print": "`print(value, ...)` -- write the values and a newline to stdout.",
    "len": "`len(value)` -- number of items in a string, list, tuple or dict.",
    "range": "`range(stop)` / `range(start, stop)` -- the usual integer range.",
    "staticmethod": "`@staticmethod` -- declares a method without an implicit receiver.",
    "classmethod": "`@classmethod` -- declares a method with an implicit class receiver.",
    "print_error": "`print_error(value)` -- write the value to stderr.",
    # -- conversions and introspection ------------------------------------
    "abs": "`abs(value)` -- the absolute value of an `int` or `float`.",
    "chr": "`chr(code)` -- the one-character string for code point `code`.",
    "ord": "`ord(text)` -- the code point of a one-character string.",
    "repr": "`repr(value)` -- the source spelling of the value.",
    "round": "`round(value)` -- the nearest `int`; halves round to even.",
    "isinstance": "`isinstance(value, type)` -- whether the value inhabits the type.",
    "set": "`set[T]` -- growable collection of unique hashable items.",
    "object": "`object` -- the root every class inherits from.",
    "type": "`type` -- the type of a value; annotations name types directly.",
    "super": "`super()` -- the base-class view of `self` inside a method.",
    # -- iteration helpers ------------------------------------------------
    "all": "`all(iterable)` -- `True` when every item is truthy.",
    "any": "`any(iterable)` -- `True` when at least one item is truthy.",
    "enumerate": "`enumerate(iterable)` -- `(index, item)` pairs from zero up.",
    "max": "`max(a, b)` / `max(iterable)` -- the largest value.",
    "min": "`min(a, b)` / `min(iterable)` -- the smallest value.",
    "reversed": "`reversed(sequence)` -- the items in reverse order.",
    "sorted": "`sorted(sequence)` -- a new ascending `list` copy.",
    "sum": "`sum(sequence)` -- the total of the numbers in the sequence.",
    "zip": "`zip(first, second)` -- pairs, stopping at the shorter input.",
    # -- host services: arguments, files, processes, the environment ------
    "argc": "`argc()` -- number of arguments after the program name.",
    "argument": '`argument(index)` -- one command-line argument (`""` when absent).',
    "env_var": '`env_var(name)` -- the environment variable, or `""` when unset.',
    "exit_with": "`exit_with(status)` -- flush the streams and stop the program.",
    "run_command": (
        "`run_command(command)` -- run it through the host shell and return the "
        "exit status (`127` when the host cannot run it)."
    ),
    "open": "`open(path, mode)` -- a file handle, for reading or writing.",
    "read_text": "`read_text(path)` -- the whole file as `str`.",
    "write_text": "`write_text(path, text)` -- replace the file; `False` on failure.",
    "file_exists": "`file_exists(path)` -- whether the path names a readable file.",
    "text_find": (
        "`text_find(text, needle, start)` -- the index at or after `start`, or `-1`."
    ),
    "text_ord": "`text_ord(text)` -- the byte value of a one-character string.",
    "text_strip": (
        "`text_strip(text)` -- the text without leading or trailing whitespace."
    ),
    # -- language-level names ---------------------------------------------
    "Ellipsis": "`Ellipsis` (or `...`) -- the variable-length annotation element.",
    "Self": "`Self` -- the enclosing class, as a method's return annotation.",
    "CodeObject": "`CodeObject` -- a compiled unit: bytecode, constants, tables.",
    "Instruction": "`Instruction` -- one decoded bytecode instruction.",
    "Opcode": "`Opcode` -- the instruction set of the Verity VM.",
    "Param": "`Param` -- one parameter of a `def`, as the frontend records it.",
    "__name__": "`__name__` -- the name the module was loaded under.",
    "__file__": "`__file__` -- the path the module was loaded from.",
}

#: How each native primitive is described in a hover, keyed like
#: :data:`verity.primitives.NATIVE_PRIMITIVES`.  The call shape in the hover comes
#: from that table, so a primitive cannot be documented with an arity it does
#: not have.
_PRIMITIVE_HINTS = {
    "buffer_new": "a fresh, empty text buffer; the handle is an `int`.",
    "buffer_append": "append `text` to the buffer.",
    "buffer_append_char": "append the one byte `code` (`0 <= code <= 255`).",
    "buffer_append_line": "append `text` and a newline.",
    "buffer_clear": "drop everything the buffer holds.",
    "buffer_len": "how many bytes the buffer holds.",
    "buffer_text": "the buffer's contents as an immutable `str`.",
    "sequence_new": "a fresh, empty sequence of strings.",
    "sequence_push": "append one string.",
    "sequence_len": "how many items the sequence holds.",
    "sequence_get": "one item; a negative `index` counts from the end.",
    "sequence_set": "replace one item in place.",
    "sequence_clear": "drop every item and keep the storage.",
    "sequence_join": "the items joined with `separator`.",
    "table_new": "a fresh, empty table keyed by strings.",
    "table_set": "insert or overwrite one entry.",
    "table_get": 'the value bound to `key`, or `""` when it is absent.',
    "table_has": "whether `key` is bound.",
    "table_delete": "remove `key`; `True` when an entry was removed.",
    "table_len": "how many entries the table holds.",
    "table_key_at": "the key at `index`, in insertion order.",
    "table_value_at": "the value at `index`, in insertion order.",
    "table_clear": "drop every entry and keep the storage.",
    "text_slice": "the `[start, stop)` byte range.",
    "text_rfind": "the index of the last `needle`, or `-1` when absent.",
    "text_count": "how many times `needle` occurs, without overlapping.",
    "text_replace": "every `old` replaced by `new`.",
    "text_upper": "an ASCII upper-case copy.",
    "text_lower": "an ASCII lower-case copy.",
    "text_lstrip": "the copy without leading ASCII whitespace.",
    "text_rstrip": "the copy without trailing ASCII whitespace.",
    "text_startswith": "whether the text begins with `prefix`.",
    "text_endswith": "whether the text ends with `suffix`.",
    "text_is_space": "whether the text is non-empty and all ASCII whitespace.",
    "text_is_digit": "whether the text is non-empty and all ASCII digits.",
    "text_is_alpha": "whether the text is non-empty and all ASCII letters.",
    "text_is_alnum": "whether the text is non-empty and all letters or digits.",
    "text_split": "a new sequence of the fields, empty ones included.",
    "text_lines": r"a new sequence of the lines (`\n` and `\r\n` end a line).",
    "file_open": "a handle for `path`, or `-1` when it cannot be opened.",
    "file_read": "everything left in the file.",
    "file_read_line": 'one line without its terminator, `""` at end of file.',
    "file_eof": "whether the last read reached the end of the file.",
    "file_write": "write `text`; `False` when the write fails.",
    "file_flush": "push the buffered bytes to the host.",
    "file_close": "close the handle; `False` when it cannot close cleanly.",
    "append_text": "append to the file, creating it when it is absent.",
    "file_size": "the size in bytes, or `-1` when it cannot be measured.",
    "remove_file": "remove the file; `True` when it is gone.",
    "make_directory": "create the directory; `True` when it now exists.",
    "read_stdin_line": 'one line from stdin without its terminator, `""` at EOF.',
    "read_stdin": "up to `limit` bytes of stdin; `limit <= 0` reads all of it.",
    "write_stdout": "write the text exactly as given, adding no newline.",
    "binary_stdio": r"switch stdout to binary mode, so `\n` survives on Windows.",
}


def _primitive_hover() -> dict[str, str]:
    """One-line hover text for every native primitive in the frontend table."""
    return {
        name: (
            f"`{primitive.signature()}` -- "
            f"{_PRIMITIVE_HINTS.get(name, 'a native primitive.')} "
            "Native target only (`verity run --target c`)."
        )
        for name, primitive in NATIVE_PRIMITIVES.items()
    }


#: Hover text for the native primitives, keyed by the name a module calls.  The
#: VM has no implementation for these, which is why each note names the target.
PRIMITIVES = _primitive_hover()

#: One-line hover text for statements and operators.
KEYWORDS = {
    "def": "`def name(params) -> type:` -- declare a fully annotated function.",
    "class": "`class Name:` -- declare a class with annotated fields and methods.",
    "return": "`return value` -- leave the function with `value`.",
    "if": "`if condition:` -- run the block when the condition is `True`.",
    "elif": "`elif condition:` -- an additional branch of an `if`.",
    "else": "`else:` -- the branch taken when no condition matched.",
    "while": "`while condition:` -- repeat the block while it stays `True`.",
    "for": "`for item in iterable:` -- visit every item in order.",
    "in": "`x in value` -- membership test (or the loop keyword).",
    "not": "`not value` -- logical negation.",
    "and": "`a and b` -- `b` when `a` is truthy, otherwise `a`.",
    "or": "`a or b` -- `a` when it is truthy, otherwise `b`.",
    "is": "`a is b` -- identity comparison.",
    "import": "`import module` -- bind a module; Verity modules are closed.",
    "from": "`from module import name` -- bind one name from a module.",
    "as": "`... as name` -- bind the result of an `import` or `with`.",
    "pass": "`pass` -- do nothing (a placeholder body).",
    "break": "`break` -- leave the innermost loop.",
    "continue": "`continue` -- skip to the next iteration of the loop.",
    "with": "`with value as name:` -- run the block inside a context manager.",
    "try": "`try:` -- run a block, handling exceptions in `except`.",
    "except": "`except Kind as name:` -- handle a matching exception.",
    "finally": "`finally:` -- always run this block after `try`.",
    "raise": "`raise error` -- abandon the current computation.",
    "assert": "`assert condition` -- stop unless the condition holds.",
    "lambda": "`lambda params: expression` -- an anonymous one-expression function.",
    "global": "`global name` -- declare that assignments target module state.",
    "True": "`True` -- the true value of `bool`.",
    "False": "`False` -- the false value of `bool`.",
}

#: ``CompletionItemKind`` values, as the protocol numbers them.  Completion and
#: the extension both speak these numbers, so they live in one table.
COMPLETION_KINDS = {
    "class": 7,
    "constant": 21,
    "field": 5,
    "function": 3,
    "keyword": 14,
    "method": 2,
    "property": 10,
    "variable": 6,
}

#: ``SymbolKind`` values, as the protocol numbers them, keyed by the kind of
#: symbol the outline reports.  The protocol numbers these from one and VS Code
#: numbers them from zero, so the extension keeps its own map.
SYMBOL_KINDS = {
    "class": 5,
    "field": 8,
    "function": 12,
    "method": 6,
    "variable": 13,
}

#: How a :class:`Binding` is listed, keyed by the kind of binding it is.
_BINDING_KINDS = {
    "field": "field",
    "local": "variable",
    "loop": "variable",
    "parameter": "variable",
}

#: Builtins that name a type instead of a callable, so completion draws them
#: with the class icon.  A name missing here is still offered; it only gets the
#: function icon.
_TYPE_NAMES = frozenset(
    {
        "Any",
        "CodeObject",
        "Ellipsis",
        "Instruction",
        "None",
        "Opcode",
        "Option",
        "Param",
        "Result",
        "Self",
        "State",
        "VerificationScope",
        "Violation",
        "bool",
        "dict",
        "float",
        "int",
        "list",
        "object",
        "set",
        "str",
        "tuple",
        "type",
    }
)

#: The parameter name completion shows for the ADT methods that take one, so an
#: ``unwrap_or`` is offered as ``unwrap_or(default)``.
_ADT_PARAMETERS = {"map": "fn", "map_error": "fn", "unwrap_or": "default"}


@dataclass(frozen=True)
class Binding:
    """One name a scope binds, plus the declaration an editor points at.

    Attributes:
        name: The identifier itself.
        annotation: The annotation as it is written, when there is one.
        kind: ``parameter``, ``local``, ``loop`` or ``field``.
        owner: The function or class the binding lives in.
        line: Zero-based line of the declaration.
        character: Zero-based column of the name on that line.
    """

    name: str
    annotation: str | None
    kind: str
    owner: str
    line: int
    character: int

    def signature(self) -> str:
        """The binding as the source spells it (``total: int``)."""
        return f"{self.name}: {self.annotation}" if self.annotation else self.name

    def note(self) -> str:
        """One line about the binding, for the hover and the pick list."""
        label = {
            "field": "Field",
            "local": "Local",
            "loop": "Loop variable",
            "parameter": "Parameter",
        }[self.kind]
        return f"{label} of `{self.owner}`."


@dataclass
class TextDocument:
    """One open buffer.

    Attributes:
        uri: The document identifier the client uses.
        text: Current buffer contents (full sync).
        version: Client version counter, echoed in diagnostics.
        language_id: ``verity`` for Verity sources, as advertised by the extension.
    """

    uri: str
    text: str
    version: int = 0
    language_id: str = "verity"


class ServerError(Exception):
    """Raised by a handler to answer a request with a JSON-RPC error.

    Attributes:
        code: The JSON-RPC error code to send.
        message: Human readable explanation.
    """

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


#: Requests that may arrive before ``initialize`` (everything else is refused).
_PRE_INITIALIZE = frozenset({"initialize", "exit"})

#: Identifiers the hover resolves; ``\w`` would also match digits first.
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: A ``.`` at the very end of the text before the cursor, with the identifier it
#: is applied to -- what turns a completion into a member lookup.
_MEMBER_ACCESS = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*$")


class LanguageServer:
    """The Verity language server, independent of any transport.

    :meth:`handle` turns one decoded JSON-RPC message into at most one
    response (notifications get ``None``); :meth:`run` drives that over a
    pair of binary streams.  Tests call ``handle`` directly, the editor calls
    ``run`` from ``verity lsp``.

    Attributes:
        documents: Open buffers keyed by URI.
        notifications: Server-to-client notifications not yet flushed.
        initialized: ``True`` once ``initialize`` has been answered.
        shutdown_requested: ``True`` once the client asked for shutdown.
        exited: ``True`` once the client sent ``exit``.
        root: Workspace root the client advertised, when it sent one.
    """

    def __init__(self, *, root: str | Path | None = None) -> None:
        self.root = Path(root) if root is not None else None
        self.documents: dict[str, TextDocument] = {}
        self.notifications: list[dict] = []
        self._checked: dict[str, tuple[str, CheckResult]] = {}
        self.initialized = False
        self.shutdown_requested = False
        self.exited = False
        self._handlers: dict[str, Callable[[dict], Any]] = {
            "initialize": self._initialize,
            "initialized": self._initialized,
            "shutdown": self._shutdown,
            "exit": self._exit,
            "textDocument/didOpen": self._did_open,
            "textDocument/didChange": self._did_change,
            "textDocument/didClose": self._did_close,
            "textDocument/hover": self._hover,
            "textDocument/completion": self._completion,
            "textDocument/definition": self._definition,
            "textDocument/documentSymbol": self._document_symbol,
            "textDocument/references": self._references,
            "textDocument/formatting": self._formatting,
            "workspace/didChangeConfiguration": self._did_change_configuration,
            "$/cancelRequest": self._cancelled,
        }

    # -- JSON-RPC ---------------------------------------------------------

    def handle(self, message: dict) -> dict | None:
        """Answer one JSON-RPC ``message``; ``None`` for notifications."""
        if not isinstance(message, dict):
            return error_response(
                None, INVALID_REQUEST, "message is not a JSON object"
            )
        request_id = message.get("id")
        method = message.get("method")
        if method is None:
            return None  # a response to a request this server never sends
        if message.get("jsonrpc") != JSONRPC_VERSION:
            return error_response(
                request_id, INVALID_REQUEST, "expected JSON-RPC 2.0"
            )
        if not isinstance(method, str):
            return error_response(request_id, INVALID_REQUEST, "method is required")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return error_response(
                request_id, INVALID_PARAMS, "params must be an object"
            )
        handler = self._handlers.get(method)
        if handler is None:
            if request_id is None:
                return None
            return error_response(
                request_id, METHOD_NOT_FOUND, f"unknown method {method!r}"
            )
        if not self.initialized and method not in _PRE_INITIALIZE:
            if request_id is None:
                return None
            return error_response(
                request_id,
                SERVER_NOT_INITIALIZED,
                "send 'initialize' before any other request",
            )
        try:
            result = handler(params)
        except ServerError as exc:
            if request_id is None:
                return None
            return error_response(request_id, exc.code, exc.message)
        except VerityError as exc:
            if request_id is None:
                return None
            return error_response(request_id, INTERNAL_ERROR, str(exc))
        except Exception as exc:  # noqa: BLE001 - a bug must not kill the session
            if request_id is None:
                return None
            text = f"{type(exc).__name__}: {exc}"
            return error_response(request_id, INTERNAL_ERROR, text)
        if request_id is None:
            return None
        return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}

    def notify(self, method: str, params: dict) -> None:
        """Queue a server-to-client notification for the next flush."""
        self.notifications.append(
            {"jsonrpc": JSONRPC_VERSION, "method": method, "params": params}
        )

    def take_notifications(self) -> list[dict]:
        """Return (and forget) the queued notifications."""
        queued, self.notifications = self.notifications, []
        return queued

    def run(self, reader: BinaryIO, writer: BinaryIO) -> int:
        """Serve ``reader`` until ``exit`` or end of stream.

        Returns:
            ``0`` when the client shut the server down properly, ``1`` when
            the stream ended (or broke) first, as the specification asks.
        """
        while not self.exited:
            try:
                message = read_message(reader)
            except ProtocolError as exc:
                write_message(
                    writer, error_response(None, PARSE_ERROR, str(exc))
                )
                return 1
            if message is None:
                break
            response = self.handle(message)
            if response is not None:
                write_message(writer, response)
            for notification in self.take_notifications():
                write_message(writer, notification)
        return 0 if self.shutdown_requested else 1

    # -- Lifecycle --------------------------------------------------------

    def _initialize(self, params: dict) -> dict:
        root = _root_of(params)
        if root is not None:
            self.root = root
        # ``initializationOptions`` is accepted but cannot relax the checker:
        # Verity has no untyped mode, so there is nothing for a client to switch.
        self.initialized = True
        return {
            "capabilities": {
                "textDocumentSync": {
                    "openClose": True,
                    "change": TEXT_DOCUMENT_SYNC_FULL,
                    "save": False,
                },
                "hoverProvider": True,
                "completionProvider": {
                    "triggerCharacters": ["."],
                    "resolveProvider": False,
                },
                "definitionProvider": True,
                "documentSymbolProvider": True,
                "referencesProvider": True,
                "documentFormattingProvider": True,
            },
            "serverInfo": {"name": "verity", "version": __version__},
        }

    def _initialized(self, params: dict) -> None:
        """The client finished its handshake; nothing to do."""
        return

    def _shutdown(self, params: dict) -> None:
        self.shutdown_requested = True

    def _exit(self, params: dict) -> None:
        self.exited = True

    def _cancelled(self, params: dict) -> None:
        """``$/cancelRequest``: this server answers synchronously."""
        return

    # -- Documents --------------------------------------------------------

    def _did_open(self, params: dict) -> None:
        payload = params.get("textDocument")
        if not isinstance(payload, dict):
            raise ServerError(INVALID_PARAMS, "textDocument is required")
        uri = payload.get("uri")
        if not isinstance(uri, str):
            raise ServerError(INVALID_PARAMS, "textDocument.uri is required")
        text = payload.get("text")
        version = payload.get("version")
        self.documents[uri] = TextDocument(
            uri=uri,
            text=text if isinstance(text, str) else "",
            version=version if isinstance(version, int) else 0,
            language_id=str(payload.get("languageId") or "verity"),
        )
        self.publish_diagnostics(uri)

    def _did_change(self, params: dict) -> None:
        uri = _uri_of(params)
        changes = params.get("contentChanges")
        if not isinstance(changes, list) or not changes:
            return
        last = changes[-1]
        text = last.get("text") if isinstance(last, dict) else None
        if not isinstance(text, str):
            raise ServerError(INVALID_PARAMS, "contentChanges must carry text")
        document = self.documents.get(uri)
        if document is None:
            # A client can report an edit to a buffer it never opened: after a
            # server restart, or when it only syncs on change.  Adopting the
            # text keeps the buffer checked instead of silently dropping it.
            document = TextDocument(uri=uri, text=text)
            self.documents[uri] = document
        document.text = text
        payload = params.get("textDocument")
        version = payload.get("version") if isinstance(payload, dict) else None
        if isinstance(version, int):
            document.version = version
        self.publish_diagnostics(uri)

    def _did_close(self, params: dict) -> None:
        uri = _uri_of(params)
        self.documents.pop(uri, None)
        self._checked.pop(uri, None)
        self.notify(
            "textDocument/publishDiagnostics", {"uri": uri, "diagnostics": []}
        )

    def publish_diagnostics(self, uri: str) -> None:
        """Queue ``textDocument/publishDiagnostics`` for ``uri``."""
        document = self.documents.get(uri)
        if document is None:
            self.notify(
                "textDocument/publishDiagnostics",
                {"uri": uri, "diagnostics": []},
            )
            return
        self.notify(
            "textDocument/publishDiagnostics",
            {
                "uri": uri,
                "version": document.version,
                "diagnostics": self.diagnostics_for(document),
            },
        )

    def check(self, document: TextDocument) -> CheckResult:
        """Type check ``document`` exactly like ``verity check`` would.

        The verdict is remembered per buffer until its text changes, so the
        diagnostics, the hover, the completion and the definition of one edit
        share a single pass through the checker.  The cache is keyed on the text
        itself: a client that edits a buffer without bumping its version still
        gets a fresh verdict.
        """
        cached = self._checked.get(document.uri)
        if cached is not None and cached[0] == document.text:
            return cached[1]
        result = check_source(document.text, path=_path_label(document.uri))
        self._checked[document.uri] = (document.text, result)
        return result

    def diagnostics_for(self, document: TextDocument) -> list[dict]:
        """The LSP diagnostics for ``document`` (errors, warnings, proofs)."""
        result = self.check(document)
        diagnostics = [
            _diagnostic_json(item, document.text) for item in result.diagnostics
        ]
        if result.ok:
            diagnostics.extend(self._verification_diagnostics(result))
        return diagnostics

    def _verification_diagnostics(self, result: CheckResult) -> list[dict]:
        """Turn failed invariant checks into diagnostics (code ``VRT900``)."""
        try:
            goal, _log = build_trace(result)
            report = audit_path(
                goal, path=result.path, invariants=(trace_invariant(),)
            )
        except VerityError:
            return []
        empty = {"line": 0, "character": 0}
        return [
            {
                "range": {"start": dict(empty), "end": dict(empty)},
                "severity": SEVERITY_ERROR,
                "code": "VRT900",
                "source": "verity",
                "message": f"verification: {failure}",
            }
            for failure in report.failures
        ]

    def _require(self, uri: str) -> TextDocument:
        document = self.documents.get(uri)
        if document is None:
            raise ServerError(INVALID_PARAMS, f"document is not open: {uri}")
        return document

    # -- Features ---------------------------------------------------------

    def _hover(self, params: dict) -> dict | None:
        # A hover on a buffer the server has never seen has no text to inspect,
        # so there is nothing to answer; ``null`` says that, while an error
        # would only put a failure in the client's log.
        document = self.documents.get(_uri_of(params))
        if document is None:
            return None
        line, character = _cursor(params)
        lines = document.text.splitlines()
        if line < 0 or line >= len(lines):
            return None
        word, start, end = _word_at(lines[line], character)
        if word is None:
            return None
        value = self._hover_text(document, word, line)
        if value is None:
            return None
        return {
            "contents": {"kind": "markdown", "value": value},
            "range": {
                "start": {"line": line, "character": start},
                "end": {"line": line, "character": end},
            },
        }

    def _hover_text(
        self, document: TextDocument, word: str, line: int
    ) -> str | None:
        """Markdown hover for ``word`` at ``line`` inside ``document``.

        A checked definition wins over a binding, and a binding (a parameter, an
        annotated local, a ``for`` target, a field) wins over a builtin: the
        innermost scope is what the name means where the cursor is.
        """
        interface = self.check(document).interface
        docstring = _docstring_of(document.text, word)
        function = interface.function(word)
        if function is not None:
            return _with_docstring(_code_block(_signature_of(function)), docstring)
        cls = interface.class_(word)
        if cls is not None:
            return _with_docstring(_code_block(_class_signature_of(cls)), docstring)
        for variable in interface.variables:
            if variable.name == word:
                annotation = (
                    f": {variable.type}" if variable.type is not None else ""
                )
                return _code_block(f"{variable.name}{annotation}")
        binding = _binding_hover(document.text, word, line)
        if binding is not None:
            return binding
        if docstring:
            return docstring
        return BUILTINS.get(word) or PRIMITIVES.get(word) or KEYWORDS.get(word)

    def _completion(self, params: dict) -> dict | None:
        """Answers ``textDocument/completion`` with the names visible here.

        The trailing word of the line is the prefix the client is typing, so the
        server only offers what can complete it.  A ``.`` before that prefix
        switches the answer to the members of the declared type.
        """
        document = self.documents.get(_uri_of(params))
        if document is None:
            return None
        line, character = _cursor(params)
        lines = document.text.splitlines()
        if line < 0 or line >= len(lines):
            return None
        before = lines[line][:character]
        prefix = _trailing_word(before)
        qualifier = _qualifier_before(before[: len(before) - len(prefix)])
        if qualifier is None:
            items = self._scope_items(document, line)
        else:
            items = self._member_items(document, line, qualifier)
        wanted = prefix.lower()
        seen: set[str] = set()
        offered: list[dict] = []
        for item in items:
            label = item["label"]
            if not label.lower().startswith(wanted) or label in seen:
                continue
            seen.add(label)
            offered.append(item)
        return {"isIncomplete": False, "items": offered}

    def _scope_items(self, document: TextDocument, line: int) -> list[dict]:
        """Every name the cursor at ``line`` can use, most local first."""
        interface = self.check(document).interface
        items: list[dict] = []
        for binding in _bindings_at(document.text, line):
            items.append(
                {
                    "label": binding.name,
                    "kind": COMPLETION_KINDS[_BINDING_KINDS[binding.kind]],
                    "detail": binding.signature(),
                }
            )
        for function in interface.functions:
            items.append(_function_item(function, "function"))
        for cls in interface.classes:
            items.append(_class_item(cls))
        for variable in interface.variables:
            items.append(
                {
                    "label": variable.name,
                    "kind": COMPLETION_KINDS["variable"],
                    "detail": _variable_detail(variable),
                }
            )
        for name, text in BUILTINS.items():
            items.append(
                {
                    "label": name,
                    "kind": COMPLETION_KINDS[
                        "class" if name in _TYPE_NAMES else "function"
                    ],
                    "detail": _call_shape(text),
                }
            )
        for name, text in PRIMITIVES.items():
            items.append(
                {
                    "label": name,
                    "kind": COMPLETION_KINDS["function"],
                    "detail": _call_shape(text),
                }
            )
        for name in KEYWORDS:
            items.append({"label": name, "kind": COMPLETION_KINDS["keyword"]})
        return items

    def _member_items(
        self, document: TextDocument, line: int, qualifier: str
    ) -> list[dict]:
        """The members of ``qualifier``'s declared type, if it declares any."""
        type_ = self._qualifier_type(document, line, qualifier)
        if type_ is None:
            return []
        interface = self.check(document).interface
        cls = interface.class_(type_.name)
        if cls is not None:
            return _class_member_items(cls, interface)
        if type_.is_adt or type_.is_nothing:
            return _adt_member_items(type_)
        # ``str``, ``list``, ``dict`` and friends expose no attributes at all:
        # the checker answers ``VRT280`` for every one of them, so completion
        # has nothing to offer.
        return []

    def _qualifier_type(
        self, document: TextDocument, line: int, qualifier: str
    ) -> VerityType | None:
        """The declared type of the expression ``qualifier`` names, if any."""
        if qualifier in ("self", "cls"):
            try:
                module = py_ast.parse(document.text)
            except SyntaxError:
                return None
            scopes = _scopes_at(module, line + 1)
            enclosing = next(
                (
                    node.name
                    for node in reversed(scopes)
                    if isinstance(node, py_ast.ClassDef)
                ),
                None,
            )
            return VerityType(enclosing) if enclosing is not None else None
        for binding in _bindings_at(document.text, line):
            if binding.name == qualifier:
                return _annotation_type(binding.annotation)
        for variable in self.check(document).interface.variables:
            if variable.name == qualifier:
                return variable.type
        return None

    def _definition(self, params: dict) -> dict | None:
        """Answers ``textDocument/definition`` with the declaration of a name."""
        document = self.documents.get(_uri_of(params))
        if document is None:
            return None
        line, character = _cursor(params)
        lines = document.text.splitlines()
        if line < 0 or line >= len(lines):
            return None
        word, start, _end = _word_at(lines[line], character)
        if word is None:
            return None
        found = self._declaration_of(document, lines, word, line, start)
        if found is None:
            return None
        found_line, found_character = found
        return {
            "uri": document.uri,
            "range": _name_range(lines, found_line, word, found_character),
        }

    def _declaration_of(
        self,
        document: TextDocument,
        lines: list[str],
        word: str,
        line: int,
        start: int,
    ) -> tuple[int, int] | None:
        """Where ``word`` is declared, as a zero-based ``(line, character)``.

        A name after a ``.`` is a member of its qualifier's class; any other
        name is a module-level definition, then a binding in the enclosing
        scopes, then a module-level annotated variable.  Builtins, primitives
        and keywords have no declaration in the buffer, so they answer ``None``
        rather than a guess.
        """
        interface = self.check(document).interface
        qualifier = _qualifier_before(lines[line][:start])
        if qualifier is not None:
            type_ = self._qualifier_type(document, line, qualifier)
            cls = interface.class_(type_.name) if type_ is not None else None
            if cls is None:
                return None
            for signature in interface.mro(cls.name):
                method = signature.method(word)
                if method is not None and method.lineno:
                    return method.lineno - 1, 0
                if signature.field(word) is not None:
                    found = _class_field_line(document.text, signature.name, word)
                    return None if found is None else (found - 1, 0)
            return None
        function = interface.function(word)
        if function is not None and function.lineno:
            return function.lineno - 1, 0
        cls = interface.class_(word)
        if cls is not None and cls.lineno:
            return cls.lineno - 1, 0
        for binding in _bindings_at(document.text, line):
            if binding.name == word:
                return binding.line, binding.character
        found = _module_variable_line(document.text, word)
        return None if found is None else (found - 1, 0)

    def _document_symbol(self, params: dict) -> list[dict] | None:
        """Answers ``textDocument/documentSymbol`` with the buffer's outline.

        ``None`` (the protocol's "no symbols") for a buffer the server has not
        opened and for text that does not parse: an outline of a half-written
        ``def`` is nothing, not a failure.  A class carries its fields and its
        methods as children, so the outline nests the way the language does.
        """
        document = self.documents.get(_uri_of(params))
        if document is None:
            return None
        return _outline(document.text, _path_label(document.uri))

    def _references(self, params: dict) -> list[dict] | None:
        """Answers ``textDocument/references`` with every use of a declaration.

        Each candidate position is resolved with :meth:`_declaration_of`, the
        function ``textDocument/definition`` answers with, and kept only when it
        resolves to the same declaration as the name under the cursor.  The
        search therefore inherits every rule the definition has -- module-level
        definitions before bindings, the enclosing scope for a local, the
        qualifier's class for a member -- instead of restating them.
        """
        document = self.documents.get(_uri_of(params))
        if document is None:
            return None
        line, character = _cursor(params)
        lines = document.text.splitlines()
        if line < 0 or line >= len(lines):
            return None
        word, start, _end = _word_at(lines[line], character)
        if word is None:
            return None
        found = self._declaration_of(document, lines, word, line, start)
        if found is None:
            return None
        context = params.get("context")
        include = True
        if isinstance(context, dict):
            flag = context.get("includeDeclaration")
            if isinstance(flag, bool):
                include = flag
        found_line, found_character = found
        declaration = _name_range(lines, found_line, word, found_character)
        ranges: list[dict] = [declaration] if include else []
        for use_line, use_start in _uses_of(document.text, word):
            range_ = _name_range(lines, use_line, word, use_start)
            if range_ == declaration or range_ in ranges:
                # The assignment that declares the name is not a use of it, and
                # one position is reported once even when two nodes meet there.
                continue
            use = self._declaration_of(document, lines, word, use_line, use_start)
            if use != found:
                continue
            ranges.append(range_)
        return [{"uri": document.uri, "range": range_} for range_ in ranges]

    def _formatting(self, params: dict) -> list[dict]:
        document = self._require(_uri_of(params))
        options = params.get("options")
        tab_size = 4
        insert_spaces = True
        if isinstance(options, dict):
            raw_size = options.get("tabSize")
            if isinstance(raw_size, int) and 1 <= raw_size <= 16:
                tab_size = raw_size
            insert_spaces = options.get("insertSpaces") is not False
        indent = " " * tab_size if insert_spaces else "\t"
        formatted = format_source(
            document.text, indent=indent, tab_width=tab_size
        )
        if formatted == document.text:
            return []
        lines = document.text.split("\n")
        return [
            {
                "range": {
                    "start": {"line": 0, "character": 0},
                    "end": {"line": len(lines) - 1, "character": len(lines[-1])},
                },
                "newText": formatted,
            }
        ]

    def _did_change_configuration(self, params: dict) -> None:
        """Acknowledge a settings change; it cannot relax the type checker.

        The handler stays registered so a client that forwards
        ``workspace/didChangeConfiguration`` is never answered with an error,
        but no setting changes the verdict: an unannotated definition is a
        ``VRT110`` error in the editor exactly as it is in ``verity check``.
        """
        return


# ---------------------------------------------------------------------------
# Message helpers
# ---------------------------------------------------------------------------


def _uri_of(params: dict) -> str:
    """The ``textDocument.uri`` of ``params``, or an ``INVALID_PARAMS`` error."""
    payload = params.get("textDocument")
    uri = payload.get("uri") if isinstance(payload, dict) else None
    if not isinstance(uri, str):
        raise ServerError(INVALID_PARAMS, "textDocument.uri is required")
    return uri


def _root_of(params: dict) -> Path | None:
    """The workspace root advertised by an ``initialize`` request."""
    root = params.get("rootUri") or params.get("rootPath")
    if isinstance(root, str) and root:
        try:
            return uri_to_path(root) if "://" in root else Path(root)
        except ValueError:
            return None
    folders = params.get("workspaceFolders")
    if isinstance(folders, list):
        for folder in folders:
            uri = folder.get("uri") if isinstance(folder, dict) else None
            if not isinstance(uri, str) or not uri:
                continue
            try:
                return uri_to_path(uri)
            except ValueError:
                continue
    return None


def _path_label(uri: str) -> str:
    """A diagnostic-friendly path for ``uri`` (the URI when it is not a file)."""
    try:
        return str(uri_to_path(uri))
    except ValueError:
        return uri


def _word_at(line: str, character: int) -> tuple[str | None, int, int]:
    """The identifier at ``character`` in ``line`` plus its span."""
    for match in _WORD.finditer(line):
        start, end = match.span()
        if start <= character <= end:
            return match.group(0), start, end
    return None, 0, 0


def _cursor(params: dict) -> tuple[int, int]:
    """The ``(line, character)`` of a request's ``position``, or an error."""
    position = params.get("position")
    if not isinstance(position, dict):
        raise ServerError(INVALID_PARAMS, "position is required")
    line = position.get("line")
    character = position.get("character")
    if not isinstance(line, int) or not isinstance(character, int):
        raise ServerError(
            INVALID_PARAMS, "position.line and position.character are required"
        )
    return line, character


def _trailing_word(text: str) -> str:
    """The identifier the cursor sits at the end of (``""`` when there is none)."""
    match = re.search(r"\w*$", text)
    return match.group(0) if match is not None else ""


def _qualifier_before(text: str) -> str | None:
    """The name a trailing ``.`` is applied to, if the text ends in one."""
    match = _MEMBER_ACCESS.search(text)
    return match.group(1) if match is not None else None


def _name_range(lines: list[str], line: int, name: str, column: int = 0) -> dict:
    """The range ``name`` occupies on ``lines[line]``, starting at ``column``."""
    text = lines[line] if 0 <= line < len(lines) else ""
    start = column
    end = column + len(name)
    for match in _WORD.finditer(text):
        if match.group(0) != name or match.start() < column:
            continue
        start = match.start()
        end = match.end()
        break
    else:
        start = min(column, len(text))
        end = min(start + len(name), len(text))
    return {
        "start": {"line": line, "character": start},
        "end": {"line": line, "character": end},
    }


def _uses_of(source: str, word: str) -> list[tuple[int, int]]:
    """Every place ``word`` is written in ``source``, as zero-based positions.

    Both a plain name and the attribute of a member access (``self.x``) count:
    they are the two things ``textDocument/definition`` resolves, so the
    reference search and the definition answer can never disagree.  A buffer
    that does not parse has no uses to report.
    """
    try:
        module = py_ast.parse(source)
    except SyntaxError:
        return []
    uses: list[tuple[int, int]] = []
    for node in py_ast.walk(module):
        if isinstance(node, py_ast.Name):
            if node.id == word:
                uses.append((node.lineno - 1, node.col_offset))
        elif isinstance(node, py_ast.Attribute) and node.attr == word:
            # ``point.norm()`` spans from ``point`` to ``norm``: the attribute
            # starts where the access ends.
            if node.end_lineno is not None and node.end_col_offset is not None:
                uses.append(
                    (node.end_lineno - 1, node.end_col_offset - len(node.attr))
                )
    uses.sort()
    return uses


def _block_range(node: py_ast.AST) -> dict:
    """The whole span of ``node``, the body it owns included."""
    end_line = node.end_lineno if node.end_lineno is not None else node.lineno
    return {
        "start": {"line": node.lineno - 1, "character": node.col_offset},
        "end": {"line": end_line - 1, "character": node.end_col_offset or 0},
    }


def _symbol(
    name: str, kind: str, detail: str, node: py_ast.AST, lines: list[str]
) -> dict:
    """One ``DocumentSymbol``: a kind, a detail line and two ranges.

    ``range`` is the block the symbol owns and ``selectionRange`` the name
    alone, which is what an editor highlights and what it matches a reference
    against.
    """
    return {
        "name": name,
        "kind": SYMBOL_KINDS[kind],
        "detail": detail,
        "range": _block_range(node),
        "selectionRange": _name_range(lines, node.lineno - 1, name),
    }


def _variable_symbol(node: py_ast.AST, lines: list[str]) -> dict | None:
    """The ``name: type`` a module-level ``AnnAssign`` declares, if it is one."""
    if not isinstance(node, py_ast.AnnAssign):
        return None
    target = node.target
    if not isinstance(target, py_ast.Name):
        return None
    detail = f"{target.id}: {py_ast.unparse(node.annotation)}"
    return _symbol(target.id, "variable", detail, node, lines)


def _class_symbol(cls: ClassDoc, node: py_ast.ClassDef, lines: list[str]) -> dict:
    """One class symbol, its annotated fields and its methods as children.

    Fields come first and methods after them, the order ``verity doc`` renders a
    class in, so an outline and the generated Markdown list a class the same way.
    """
    symbol = _symbol(cls.name, "class", cls.signature, node, lines)
    children: list[dict] = []
    for statement in node.body:
        if not isinstance(statement, py_ast.AnnAssign):
            continue
        target = statement.target
        if not isinstance(target, py_ast.Name):
            continue
        detail = f"{target.id}: {py_ast.unparse(statement.annotation)}"
        children.append(_symbol(target.id, "field", detail, statement, lines))
    declared = {
        statement.name: statement
        for statement in node.body
        if isinstance(statement, (py_ast.FunctionDef, py_ast.AsyncFunctionDef))
    }
    for method in cls.methods:
        found = declared.get(method.name)
        if found is not None:
            children.append(
                _symbol(method.name, "method", method.signature, found, lines)
            )
    symbol["children"] = children
    return symbol


def _outline(source: str, path: str) -> list[dict] | None:
    """The symbols of ``source`` in source order, or ``None`` when it has no tree.

    The outline and ``verity doc`` read the same tree: a function, a method and a
    class carry the signature :func:`verity.doc.document_source` rebuilds as their
    detail line, so the editor's Outline view and the generated Markdown cannot
    disagree.  Variables are read from the tree directly -- ``verity doc``
    documents the callable surface, but an outline that dropped ``value: int``
    would be missing half the module.
    """
    try:
        documented = document_source(source, path=path)
        tree = py_ast.parse(source)
    except (VerityError, SyntaxError):
        # A buffer in the middle of being typed parses as nothing at all.  An
        # empty outline is the honest answer; an error for every keystroke is not.
        return None
    lines = source.splitlines()
    blocks: dict[tuple[str, str], py_ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
            blocks[("function", node.name)] = node
        elif isinstance(node, py_ast.ClassDef):
            blocks[("class", node.name)] = node
    symbols: list[dict] = []
    for function in documented.functions:
        node = blocks.get(("function", function.name))
        if node is not None:
            symbols.append(
                _symbol(function.name, "function", function.signature, node, lines)
            )
    for cls in documented.classes:
        node = blocks.get(("class", cls.name))
        if node is not None:
            symbols.append(_class_symbol(cls, node, lines))
    for node in tree.body:
        variable = _variable_symbol(node, lines)
        if variable is not None:
            symbols.append(variable)
    symbols.sort(key=lambda symbol: symbol["range"]["start"]["line"])
    return symbols


def _position(line: int, column: int, source: str) -> dict:
    """Convert a one-based diagnostic position into a zero-based LSP one."""
    if line <= 0:
        return {"line": 0, "character": 0}
    lines = source.splitlines() or [""]
    index = min(line, len(lines)) - 1
    text = lines[index]
    character = 0 if column <= 0 else min(column, len(text) + 1) - 1
    return {"line": index, "character": character}


def _diagnostic_json(diagnostic: Diagnostic, source: str) -> dict:
    """Convert one :class:`verity.errors.Diagnostic` into LSP JSON."""
    start = _position(diagnostic.line, diagnostic.column, source)
    lines = source.splitlines() or [""]
    text = lines[start["line"]] if start["line"] < len(lines) else ""
    end = min(start["character"] + 1, len(text))
    end = max(end, start["character"])
    return {
        "range": {
            "start": start,
            "end": {"line": start["line"], "character": end},
        },
        "severity": (
            SEVERITY_ERROR if diagnostic.severity == "error" else SEVERITY_WARNING
        ),
        "code": diagnostic.code,
        "source": "verity",
        "message": diagnostic.message,
    }


def _code_block(text: str) -> str:
    """Wrap ``text`` in a fenced ``verity`` block."""
    return f"```verity\n{text}\n```"


def _with_docstring(block: str, docstring: str) -> str:
    """Append ``docstring`` to a hover block when there is one."""
    return f"{block}\n\n{docstring}" if docstring else block


def _signature_of(function: FunctionSignature) -> str:
    """Rebuild a ``def`` line from a checked function signature."""
    parts: list[str] = []
    for param in function.params:
        text = param.name
        if param.type is not None:
            text += f": {param.type}"
        if param.default is not None:
            text += f" = {param.default}"
        parts.append(text)
    returns = f" -> {function.returns}" if function.returns is not None else ""
    return f"def {function.name}({', '.join(parts)}){returns}:"


def _class_signature_of(cls: ClassSignature) -> str:
    """Rebuild a class body from a checked class signature."""
    bases = f"({', '.join(cls.bases)})" if cls.bases else ""
    lines = [f"class {cls.name}{bases}:"]
    for field in cls.fields:
        annotation = f": {field.type}" if field.type is not None else ""
        lines.append(f"    {field.name}{annotation}")
    for method in cls.methods:
        lines.append("")
        lines.append("    " + _signature_of(method))
    return "\n".join(lines)


def _variable_detail(variable: Parameter) -> str:
    """A checked variable as ``name: type`` (``name`` alone when unannotated)."""
    if variable.type is None:
        return variable.name
    return f"{variable.name}: {variable.type}"


def _function_item(function: FunctionSignature, kind: str) -> dict:
    """One completion entry for a checked ``def``."""
    return {
        "label": function.name,
        "kind": COMPLETION_KINDS[kind],
        "detail": _signature_of(function),
    }


def _class_item(cls: ClassSignature) -> dict:
    """One completion entry for a checked ``class``."""
    return {
        "label": cls.name,
        "kind": COMPLETION_KINDS["class"],
        "detail": f"class {cls.name}:",
    }


def _declared_member_items(cls: ClassSignature) -> list[dict]:
    """Completion for the fields and methods ``cls`` declares, in source order."""
    return [
        *(
            {
                "label": field.name,
                "kind": COMPLETION_KINDS["field"],
                "detail": _variable_detail(field),
            }
            for field in cls.fields
        ),
        *(_function_item(method, "method") for method in cls.methods),
    ]


def _class_member_items(
    cls: ClassSignature, interface: ModuleInterface
) -> list[dict]:
    """Completion for the members of ``cls``, inherited ones included.

    The names come from the same MRO the checker resolves an attribute through,
    so completion offers exactly what ``verity check`` accepts and a member
    redeclared by a subclass is listed once, under the subclass' declaration.
    """
    items: list[dict] = []
    seen: set[str] = set()
    for signature in interface.mro(cls.name):
        for item in _declared_member_items(signature):
            if item["label"] not in seen:
                seen.add(item["label"])
                items.append(item)
    return items


def _adt_member_items(type_: VerityType) -> list[dict]:
    """Completion for the members of ``Option[T]`` / ``Result[T, E]``.

    The names and arities come from the checker's tables, so an editor cannot
    offer a method ``verity check`` would reject with ``VRT280``.
    """
    methods, attributes = (
        (RESULT_METHODS, RESULT_ATTRIBUTES)
        if type_.is_result
        else (OPTION_METHODS, OPTION_ATTRIBUTES)
    )
    items = []
    for name, (low, _high) in sorted(methods.items()):
        parameters = ", ".join([_ADT_PARAMETERS.get(name, "value")] * low)
        items.append(
            {
                "label": name,
                "kind": COMPLETION_KINDS["method"],
                "detail": f"{name}({parameters})",
            }
        )
    for name in attributes:
        items.append(
            {
                "label": name,
                "kind": COMPLETION_KINDS["property"],
                "detail": f"{name}: {_adt_member_type(type_, name)}",
            }
        )
    return items


def _adt_member_type(type_: VerityType, name: str) -> str:
    """The type an ``Option``/``Result`` member yields."""
    if name == "value":
        found = type_.ok_type if type_.is_result else type_.payload_type
    elif name == "error":
        found = type_.error_type
    else:
        return "bool"
    return str(found) if found is not None else "Any"


def _call_shape(text: str) -> str:
    """The code part of a one-line note (``len(value)`` for a builtin)."""
    return text.split(" -- ")[0].replace("`", "").strip()


def _docstring_of(source: str, name: str) -> str:
    """The docstring of the top-level ``def``/``class`` called ``name``."""
    try:
        module = py_ast.parse(source)
    except SyntaxError:
        return ""
    for node in module.body:
        if isinstance(
            node, (py_ast.FunctionDef, py_ast.AsyncFunctionDef, py_ast.ClassDef)
        ) and node.name == name:
            return py_ast.get_docstring(node, clean=True) or ""
    return ""


def _scopes_at(module: py_ast.Module, lineno: int) -> list[py_ast.AST]:
    """The ``def``/``class`` nodes whose body contains the one-based ``lineno``."""
    scopes: list[py_ast.AST] = []
    node: py_ast.AST = module
    while True:
        inner: py_ast.AST | None = None
        for child in py_ast.iter_child_nodes(node):
            if not isinstance(
                child, (py_ast.FunctionDef, py_ast.AsyncFunctionDef, py_ast.ClassDef)
            ):
                continue
            end = child.end_lineno or child.lineno
            if child.lineno <= lineno <= end:
                inner = child
                break
        if inner is None:
            return scopes
        scopes.append(inner)
        node = inner


def _own_nodes(scope: py_ast.AST) -> list[py_ast.AST]:
    """The nodes of ``scope``'s own body, never the body of a nested scope."""
    pending = list(py_ast.iter_child_nodes(scope))
    nodes: list[py_ast.AST] = []
    while pending:
        node = pending.pop()
        nodes.append(node)
        if isinstance(
            node,
            (
                py_ast.FunctionDef,
                py_ast.AsyncFunctionDef,
                py_ast.ClassDef,
                py_ast.Lambda,
            ),
        ):
            continue
        pending.extend(py_ast.iter_child_nodes(node))
    return nodes


def _annotated_locals(scope: py_ast.AST, lineno: int) -> list[py_ast.AnnAssign]:
    """The ``word: type`` bindings of ``scope``'s own body up to ``lineno``.

    Each name appears once, at its last declaration before the cursor, which is
    the binding that is in effect there.
    """
    latest: dict[str, py_ast.AnnAssign] = {}
    for node in _own_nodes(scope):
        if not isinstance(node, py_ast.AnnAssign):
            continue
        target = node.target
        if not isinstance(target, py_ast.Name) or node.lineno > lineno:
            continue
        if target.id not in latest or node.lineno >= latest[target.id].lineno:
            latest[target.id] = node
    return list(latest.values())


def _loop_targets(scope: py_ast.AST, lineno: int) -> list[py_ast.Name]:
    """The names the ``for`` statements of ``scope``'s own body bind."""
    found: list[py_ast.Name] = []
    for node in _own_nodes(scope):
        if not isinstance(node, py_ast.For) or node.lineno > lineno:
            continue
        if isinstance(node.target, py_ast.Name):
            found.append(node.target)
    return found


def _parameters(function: py_ast.AST) -> list[py_ast.arg]:
    """Every parameter ``function`` declares, in source order."""
    arguments: py_ast.arguments = function.args
    declared = [
        *arguments.posonlyargs,
        *arguments.args,
        *arguments.kwonlyargs,
    ]
    if arguments.vararg is not None:
        declared.append(arguments.vararg)
    if arguments.kwarg is not None:
        declared.append(arguments.kwarg)
    return declared


def _bindings_at(source: str, line: int) -> list[Binding]:
    """Every name a scope binds that is visible at ``line``.

    Parameters, annotated locals, ``for`` targets and class fields -- the names
    the checker resolves to a declaration in the same buffer.  ``line`` is
    zero-based and the list puts the innermost scope first, so both the hover
    and the completion see a name the way the checker resolves it.

    Returns:
        The bindings in scope, empty when the source does not parse.
    """
    try:
        module = py_ast.parse(source)
    except SyntaxError:
        return []
    lineno = line + 1
    scopes = _scopes_at(module, lineno)
    enclosing = next(
        (node.name for node in reversed(scopes) if isinstance(node, py_ast.ClassDef)),
        None,
    )
    bindings: list[Binding] = []
    seen: set[str] = set()

    def add(binding: Binding) -> None:
        if binding.name not in seen:
            seen.add(binding.name)
            bindings.append(binding)

    for scope in reversed(scopes):
        if isinstance(scope, (py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
            for parameter in _parameters(scope):
                declared = parameter.annotation
                annotation = (
                    py_ast.unparse(declared) if declared is not None else None
                )
                if parameter.arg == "self" and enclosing is not None:
                    annotation = enclosing
                add(
                    Binding(
                        name=parameter.arg,
                        annotation=annotation,
                        kind="parameter",
                        owner=scope.name,
                        line=parameter.lineno - 1,
                        character=parameter.col_offset,
                    )
                )
            for node in _annotated_locals(scope, lineno):
                target = node.target
                if not isinstance(target, py_ast.Name):
                    continue
                add(
                    Binding(
                        name=target.id,
                        annotation=py_ast.unparse(node.annotation),
                        kind="local",
                        owner=scope.name,
                        line=target.lineno - 1,
                        character=target.col_offset,
                    )
                )
            for target in _loop_targets(scope, lineno):
                add(
                    Binding(
                        name=target.id,
                        annotation=None,
                        kind="loop",
                        owner=scope.name,
                        line=target.lineno - 1,
                        character=target.col_offset,
                    )
                )
        elif isinstance(scope, py_ast.ClassDef):
            for node in _annotated_locals(scope, lineno):
                target = node.target
                if not isinstance(target, py_ast.Name):
                    continue
                add(
                    Binding(
                        name=target.id,
                        annotation=py_ast.unparse(node.annotation),
                        kind="field",
                        owner=scope.name,
                        line=target.lineno - 1,
                        character=target.col_offset,
                    )
                )
    return bindings


def _binding_hover(source: str, word: str, line: int) -> str | None:
    """Hover for a parameter, an annotated local or a field visible at ``line``.

    Verity has no inferred locals -- every binding is annotated -- so the
    annotation in the source is exactly the type the checker knows, and no
    inference is needed to answer the hover.
    """
    for binding in _bindings_at(source, line):
        if binding.name != word:
            continue
        if word == "self" and binding.annotation:
            return _with_docstring(
                _code_block(binding.signature()),
                f"The `{binding.annotation}` instance this method runs on.",
            )
        return _with_docstring(_code_block(binding.signature()), binding.note())
    return None


def _annotation_type(text: str | None) -> VerityType | None:
    """Parse an annotation written in the source, or ``None`` when Verity cannot."""
    if not text:
        return None
    try:
        return VerityType.parse(text)
    except VerityError:
        return None


def _class_field_line(source: str, class_name: str, field: str) -> int | None:
    """The one-based line ``field`` is declared on inside ``class_name``."""
    try:
        module = py_ast.parse(source)
    except SyntaxError:
        return None
    for node in module.body:
        if not isinstance(node, py_ast.ClassDef) or node.name != class_name:
            continue
        for statement in _annotated_locals(node, node.end_lineno or node.lineno):
            target = statement.target
            if isinstance(target, py_ast.Name) and target.id == field:
                return statement.lineno
    return None


def _module_variable_line(source: str, word: str) -> int | None:
    """The one-based line a module-level ``word: type`` is declared on."""
    try:
        module = py_ast.parse(source)
    except SyntaxError:
        return None
    for statement in _annotated_locals(module, len(source.splitlines())):
        target = statement.target
        if isinstance(target, py_ast.Name) and target.id == word:
            return statement.lineno
    return None


def serve_stdio(
    *,
    root: str | Path | None = None,
    reader: BinaryIO | None = None,
    writer: BinaryIO | None = None,
) -> int:
    """Serve LSP over ``reader``/``writer`` (stdin/stdout by default).

    Returns:
        The process exit code: ``0`` after a clean shutdown, ``1`` otherwise.
    """
    server = LanguageServer(root=root)
    return server.run(
        sys.stdin.buffer if reader is None else reader,
        sys.stdout.buffer if writer is None else writer,
    )
