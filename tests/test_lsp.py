"""Tests for the stdio language server in :mod:`verity.lsp`.

Two layers are covered.  :meth:`verity.lsp.LanguageServer.handle` is driven
directly for the semantics (capabilities, diagnostics, hover, formatting), and
the ``Content-Length`` framing in :mod:`verity.lsp.protocol` is exercised both in
memory and against a real ``python -m verity lsp`` process -- the latter is
exactly the conversation the VS Code extension has.
"""

from __future__ import annotations

import io
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from verity import __version__
from verity.checker import (
    OPTION_ATTRIBUTES,
    OPTION_METHODS,
    RESULT_ATTRIBUTES,
    RESULT_METHODS,
)
from verity.doc import document_source
from verity.fmt import format_source
from verity.lsp import LanguageServer, path_to_uri, uri_to_path
from verity.lsp.server import SYMBOL_KINDS
from verity.lsp.protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SERVER_NOT_INITIALIZED,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    encode_message,
    read_message,
    write_message,
)
from verity.runner import EXIT_OK, main

CLEAN = (
    '"""A tiny module."""\n'
    "\n"
    "\n"
    "def add(a: int, b: int) -> int:\n"
    '    """Add two numbers."""\n'
    "    return a + b\n"
    "\n"
    "\n"
    "value: int = add(1, 2)\n"
    "print(value)\n"
)

BROKEN = (
    "def add(a: int, b: int) -> int:\n"
    "    return a\n"
    "\n"
    "\n"
    "value: int = add(1, True)\n"
)

UNTYPED = "def identity(value):\n    return value\n"

CLASS = (
    "class Point:\n"
    '    """A point."""\n'
    "\n"
    "    x: int\n"
    "\n"
    "    def norm(self) -> int:\n"
    "        return self.x\n"
)

LOCAL = (
    "def total(values: list[int]) -> int:\n"
    "    running: int = 0\n"
    "    return running\n"
)

MEMBERS = (
    "class Point:\n"
    "    x: int\n"
    "\n"
    "    def norm(self) -> int:\n"
    "        return self.x\n"
    "\n\n"
    "def scaled(point: Point) -> int:\n"
    "    return point.norm()\n"
)

BASES = (
    "class Shape:\n"
    "    sides: int\n"
    "\n"
    "    def scaled(self, factor: int) -> int:\n"
    "        return self.sides * factor\n"
    "\n\n"
    "class Square(Shape):\n"
    "    edge: int\n"
    "\n"
    "    def grow(self) -> int:\n"
    "        return self.scaled(2)\n"
    "\n\n"
    "square: Square = Square()\n"
    "sides: int = square.sides\n"
    "value: int = square.scaled(2)\n"
)

ADTS = (
    "maybe: Option[int] = Some(1)\n"
    "parsed: Result[int, str] = Ok(1)\n"
    "print(maybe.unwrap_or(0), parsed.unwrap_or(0))\n"
)

MESSY = (
    "def add(a: int, b: int) -> int:   \n"
    "\treturn a + b\n"
    "\n"
    "\n"
    "\n"
    "print(add(1, 2))   \n"
)

URI = "file:///workspace/module.vty"


def start_server(**kwargs) -> LanguageServer:
    """A server that has completed the handshake, with no pending notifications."""
    server = LanguageServer(**kwargs)
    response = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )
    assert "capabilities" in response["result"]
    server.handle({"jsonrpc": "2.0", "method": "initialized", "params": {}})
    server.take_notifications()
    return server


def open_document(
    server: LanguageServer, text: str, *, uri: str = URI, version: int = 1
):
    """Send ``textDocument/didOpen`` for ``text``."""
    return server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {
                    "uri": uri,
                    "languageId": "verity",
                    "version": version,
                    "text": text,
                }
            },
        }
    )


def change_document(
    server: LanguageServer, text: str, *, uri: str = URI, version: int = 2
):
    """Send a full-sync ``textDocument/didChange`` for ``text``."""
    return server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {
                "textDocument": {"uri": uri, "version": version},
                "contentChanges": [{"text": text}],
            },
        }
    )


def published(server: LanguageServer) -> list[dict]:
    """Drain the queued diagnostics of the single open document."""
    notes = [
        note
        for note in server.take_notifications()
        if note["method"] == "textDocument/publishDiagnostics"
    ]
    assert len(notes) == 1, notes
    return notes[0]["params"]["diagnostics"]


def request(server: LanguageServer, method: str, params: dict, *, id: int = 2):
    """Send a request and return its result."""
    response = server.handle(
        {"jsonrpc": "2.0", "id": id, "method": method, "params": params}
    )
    assert response is not None
    return response["result"]


# ---------------------------------------------------------------------------
# Handshake and JSON-RPC plumbing
# ---------------------------------------------------------------------------


def test_initialize_advertises_the_features_the_extension_uses() -> None:
    server = LanguageServer()
    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"rootUri": "file:///workspace"},
        }
    )

    result = response["result"]
    capabilities = result["capabilities"]
    assert capabilities["hoverProvider"] is True
    assert capabilities["documentFormattingProvider"] is True
    assert capabilities["completionProvider"] == {
        "triggerCharacters": ["."],
        "resolveProvider": False,
    }
    assert capabilities["definitionProvider"] is True
    assert capabilities["documentSymbolProvider"] is True
    assert capabilities["referencesProvider"] is True
    assert capabilities["textDocumentSync"] == {
        "openClose": True,
        "change": 1,
        "save": False,
    }
    assert result["serverInfo"]["name"] == "verity"
    assert str(server.root).endswith("workspace")


def test_every_advertised_provider_is_answered() -> None:
    server = start_server()
    open_document(server, CLEAN)

    capabilities = server.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )["result"]["capabilities"]
    # The mapping a client reads to decide what to register.  Advertising a
    # provider the server then answers with `MethodNotFound` is the one mistake
    # every editor feature dies on: the editor shows the action, the user
    # invokes it, and nothing happens.  So every flag has a method behind it.
    providers = {
        "hoverProvider": "textDocument/hover",
        "completionProvider": "textDocument/completion",
        "definitionProvider": "textDocument/definition",
        "documentSymbolProvider": "textDocument/documentSymbol",
        "referencesProvider": "textDocument/references",
        "documentFormattingProvider": "textDocument/formatting",
    }
    params = {
        "textDocument": {"uri": URI},
        "position": {"line": 8, "character": 14},
        "options": {"tabSize": 4, "insertSpaces": True},
    }
    for capability, method in providers.items():
        assert capabilities[capability], capability
        response = server.handle(
            {"jsonrpc": "2.0", "id": 2, "method": method, "params": params}
        )
        assert "error" not in response, method


def test_requests_before_initialize_are_refused() -> None:
    response = LanguageServer().handle(
        {"jsonrpc": "2.0", "id": 1, "method": "textDocument/hover", "params": {}}
    )

    assert response["error"]["code"] == SERVER_NOT_INITIALIZED


def test_unknown_methods_are_reported() -> None:
    server = start_server()

    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/rename",
            "params": {},
        }
    )

    assert response["error"]["code"] == METHOD_NOT_FOUND
    assert "textDocument/rename" in response["error"]["message"]


def test_notifications_never_get_a_response() -> None:
    server = start_server()

    assert (
        server.handle({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        is None
    )
    assert server.handle({"jsonrpc": "2.0", "method": "exit", "params": {}}) is None


def test_invalid_messages_are_rejected() -> None:
    server = start_server()

    wrong_version = server.handle({"jsonrpc": "1.0", "id": 1, "method": "initialize"})
    assert wrong_version["error"]["code"] == INVALID_REQUEST

    bad_params = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/hover",
            "params": [],
        }
    )
    assert bad_params["error"]["code"] == INVALID_PARAMS


def test_requests_for_unopened_documents_answer_without_a_buffer() -> None:
    server = start_server()

    hovered = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/hover",
            "params": {
                "textDocument": {"uri": URI},
                "position": {"line": 0, "character": 0},
            },
        }
    )
    # Nothing was ever sent for this buffer, so there is nothing to report; an
    # error would only add noise to the client's log for a hover that is empty
    # anyway.
    assert hovered["result"] is None

    edits = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "textDocument/formatting",
            "params": {
                "textDocument": {"uri": URI},
                "options": {"tabSize": 4, "insertSpaces": True},
            },
        }
    )
    # Formatting rewrites the text, so it needs the text: refusing is the honest
    # answer, and the extension reports the refusal instead of pretending the
    # buffer was already formatted.
    assert edits["error"]["code"] == INVALID_PARAMS
    assert "not open" in edits["error"]["message"]


# ---------------------------------------------------------------------------
# Diagnostics
# ---------------------------------------------------------------------------


def test_clean_module_publishes_no_diagnostics() -> None:
    server = start_server()
    open_document(server, CLEAN, version=7)

    notes = server.take_notifications()

    assert len(notes) == 1
    assert notes[0]["params"]["uri"] == URI
    assert notes[0]["params"]["version"] == 7
    assert notes[0]["params"]["diagnostics"] == []


def test_broken_module_publishes_checker_diagnostics() -> None:
    server = start_server()
    open_document(server, BROKEN)

    diagnostics = published(server)

    assert len(diagnostics) == 1
    diagnostic = diagnostics[0]
    assert diagnostic["code"] == "VRT230"
    assert diagnostic["severity"] == SEVERITY_ERROR
    assert diagnostic["source"] == "verity"
    assert "bool" in diagnostic["message"]
    assert diagnostic["range"]["start"]["line"] == 4
    assert diagnostic["range"]["start"]["character"] >= 0


def test_did_change_replaces_the_buffer() -> None:
    server = start_server()
    open_document(server, CLEAN)
    assert published(server) == []

    change_document(server, BROKEN, version=5)

    notes = server.take_notifications()
    assert notes[0]["params"]["version"] == 5
    assert notes[0]["params"]["diagnostics"][0]["code"] == "VRT230"


def test_did_change_adopts_a_document_that_was_never_opened() -> None:
    server = start_server()

    changed = change_document(server, BROKEN, version=4)

    assert changed is None
    notes = server.take_notifications()
    assert notes[0]["params"]["uri"] == URI
    assert notes[0]["params"]["version"] == 4
    assert notes[0]["params"]["diagnostics"][0]["code"] == "VRT230"


def test_did_close_clears_the_diagnostics() -> None:
    server = start_server()
    open_document(server, BROKEN)
    published(server)

    closed = server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didClose",
            "params": {"textDocument": {"uri": URI}},
        }
    )

    assert closed is None
    notes = server.take_notifications()
    assert notes[0]["params"] == {"uri": URI, "diagnostics": []}
    assert server.documents == {}


def test_missing_annotations_are_always_errors() -> None:
    server = start_server()
    open_document(server, UNTYPED)

    assert published(server)[0]["severity"] == SEVERITY_ERROR


def test_initialization_options_cannot_relax_the_checker() -> None:
    server = LanguageServer()
    server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"initializationOptions": {"allowUntyped": True}},
        }
    )
    server.take_notifications()

    open_document(server, UNTYPED)

    assert not hasattr(server, "allow_untyped")
    assert published(server)[0]["severity"] == SEVERITY_ERROR


def test_configuration_changes_cannot_relax_the_checker() -> None:
    server = start_server()
    open_document(server, UNTYPED)
    assert published(server)[0]["severity"] == SEVERITY_ERROR

    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "workspace/didChangeConfiguration",
            "params": {"settings": {"verity": {"allowUntyped": True}}},
        }
    )

    document = server.documents[URI]
    assert not hasattr(server, "allow_untyped")
    assert server.diagnostics_for(document)[0]["severity"] == SEVERITY_ERROR


# ---------------------------------------------------------------------------
# Hover
# ---------------------------------------------------------------------------


def hover(server: LanguageServer, line: int, character: int, *, uri: str = URI):
    """Ask for the hover at ``(line, character)``."""
    return request(
        server,
        "textDocument/hover",
        {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": character},
        },
    )


def test_hover_reports_the_inferred_signature_and_docstring() -> None:
    server = start_server()
    open_document(server, CLEAN)

    result = hover(server, 8, 14)

    assert "def add(a: int, b: int) -> int:" in result["contents"]["value"]
    assert "Add two numbers." in result["contents"]["value"]
    assert result["contents"]["kind"] == "markdown"
    assert result["range"] == {
        "start": {"line": 8, "character": 13},
        "end": {"line": 8, "character": 16},
    }


def test_hover_for_a_class_lists_fields_and_methods() -> None:
    server = start_server()
    open_document(server, CLASS)

    result = hover(server, 0, 7)

    value = result["contents"]["value"]
    assert "class Point:" in value
    assert "x: int" in value
    assert "def norm(self) -> int:" in value
    assert "A point." in value
    assert result["range"]["start"] == {"line": 0, "character": 6}


def test_hover_shows_the_bases_of_a_class() -> None:
    server = start_server()
    open_document(server, BASES)

    value = hover(server, 7, 7)["contents"]["value"]
    assert "class Square(Shape):" in value
    assert "edge: int" in value
    assert "def grow(self) -> int:" in value

    # The base it names answers with its own signature.
    base = hover(server, 7, 14)["contents"]["value"]
    assert "class Shape:" in base
    assert "def scaled(self, factor: int) -> int:" in base


def test_hover_reports_builtins_and_keywords() -> None:
    server = start_server()
    open_document(server, CLEAN)

    builtin = hover(server, 9, 1)
    assert "write the values" in builtin["contents"]["value"]

    open_document(server, "if True:\n    pass\n", version=2)
    keyword = hover(server, 0, 0)
    assert "run the block" in keyword["contents"]["value"]


def test_hover_returns_none_outside_an_identifier() -> None:
    server = start_server()
    open_document(server, CLEAN)

    assert hover(server, 1, 0) is None
    assert hover(server, 0, 0) is None


def test_hover_returns_none_for_undeclared_names() -> None:
    server = start_server()
    open_document(server, "print(undefined_name)\n")

    assert hover(server, 0, 8) is None


def test_hover_reports_a_parameter_and_a_local() -> None:
    server = start_server()
    open_document(server, CLEAN)

    parameter = hover(server, 5, 11)

    assert "a: int" in parameter["contents"]["value"]
    assert "Parameter of `add`" in parameter["contents"]["value"]

    open_document(server, LOCAL, version=2)
    local = hover(server, 2, 12)

    assert "running: int" in local["contents"]["value"]
    assert "Local of `total`" in local["contents"]["value"]


def test_hover_reports_the_field_and_the_instance_of_a_method() -> None:
    server = start_server()
    open_document(server, CLASS)

    field = hover(server, 6, 20)
    assert "x: int" in field["contents"]["value"]
    assert "Field of `Point`" in field["contents"]["value"]

    instance = hover(server, 6, 16)
    assert "self: Point" in instance["contents"]["value"]


def test_hover_reports_a_for_target() -> None:
    server = start_server()
    open_document(
        server,
        "def total(values: list[int]) -> int:\n"
        "    for value in values:\n"
        "        print(value)\n"
        "    return 0\n",
    )

    result = hover(server, 2, 15)

    assert "```verity\nvalue\n```" in result["contents"]["value"]
    assert "Loop variable of `total`" in result["contents"]["value"]


def test_hover_reports_a_native_primitive() -> None:
    server = start_server()
    open_document(server, "handle: int = buffer_new()\n")

    result = hover(server, 0, 20)

    value = result["contents"]["value"]
    assert "buffer_new() -> int" in value
    assert "native target" in value.lower()


# ---------------------------------------------------------------------------
# Completion
# ---------------------------------------------------------------------------


def complete(server: LanguageServer, line: int, character: int, *, uri: str = URI):
    """Ask for the completion at ``(line, character)``."""
    return request(
        server,
        "textDocument/completion",
        {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": character},
        },
    )


def labels(result: dict) -> list[str]:
    """The labels a completion list offers, in the order it offers them."""
    return [item["label"] for item in result["items"]]


def entry(result: dict, label: str) -> dict:
    """The single completion item called ``label``."""
    found = [item for item in result["items"] if item["label"] == label]
    assert len(found) == 1, (label, result["items"])
    return found[0]


def test_completion_offers_the_module_the_environment_and_the_keywords() -> None:
    server = start_server()
    open_document(server, CLEAN)

    result = complete(server, 1, 0)

    assert result["isIncomplete"] is False
    offered = labels(result)
    # The module's own definitions, then the frontend's builtins, primitives
    # and keywords -- one list, no duplicates.
    assert {"add", "value", "print", "len", "buffer_new", "def"} <= set(offered)
    assert len(offered) == len(set(offered))
    assert entry(result, "add") == {
        "label": "add",
        "kind": 3,
        "detail": "def add(a: int, b: int) -> int:",
    }
    assert entry(result, "value")["detail"] == "value: int"
    assert entry(result, "def")["kind"] == 14
    assert entry(result, "buffer_new")["detail"] == "buffer_new() -> int"
    assert entry(result, "Option")["kind"] == 7


def test_completion_filters_by_the_word_under_the_cursor() -> None:
    server = start_server()
    open_document(server, MEMBERS)

    assert labels(complete(server, 8, 18)) == ["norm"]

    open_document(server, "def add(a: int) -> int:\n    return a\n\n\nvalue: int = ad\n")
    assert labels(complete(server, 4, 15)) == ["add"]


def test_completion_offers_the_bindings_of_the_enclosing_scope() -> None:
    server = start_server()
    open_document(server, LOCAL)

    result = complete(server, 2, 4)

    assert entry(result, "running") == {
        "label": "running",
        "kind": 6,
        "detail": "running: int",
    }
    assert entry(result, "values")["detail"] == "values: list[int]"
    # ``total`` is a module definition, not a binding, and it is offered too.
    assert entry(result, "total")["kind"] == 3


def test_completion_leaves_out_a_local_before_its_declaration() -> None:
    server = start_server()
    open_document(
        server,
        "def total(values: list[int]) -> int:\n"
        "    return running\n"
        "    running: int = 0\n",
    )

    # The local is declared below the cursor, so it is not in scope here; the
    # parameter is.
    offered = labels(complete(server, 1, 11))
    assert "running" not in offered
    assert "values" in offered


def test_completion_offers_a_for_target() -> None:
    server = start_server()
    open_document(
        server,
        "def total(values: list[int]) -> int:\n"
        "    for value in values:\n"
        "        print(value)\n"
        "    return 0\n",
    )

    result = complete(server, 2, 15)

    assert entry(result, "value") == {"label": "value", "kind": 6, "detail": "value"}
    assert "values" in labels(result)


def test_completion_offers_the_members_of_a_declared_class() -> None:
    server = start_server()
    open_document(server, MEMBERS)

    inside = complete(server, 4, 20)
    assert entry(inside, "x") == {"label": "x", "kind": 5, "detail": "x: int"}
    assert entry(inside, "norm") == {
        "label": "norm",
        "kind": 2,
        "detail": "def norm(self) -> int:",
    }

    # The same members through a parameter whose annotation names the class.
    through = complete(server, 8, 17)
    assert labels(through) == ["x", "norm"]


def test_completion_offers_the_members_a_class_inherits() -> None:
    server = start_server()
    open_document(server, BASES)

    # Declared members first, then the ones the base contributes.
    through_instance = complete(server, 15, 20)
    assert labels(through_instance) == ["edge", "grow", "sides", "scaled"]
    assert entry(through_instance, "edge")["detail"] == "edge: int"
    assert entry(through_instance, "scaled")["detail"] == (
        "def scaled(self, factor: int) -> int:"
    )

    # `self` inside the subclass answers from the same MRO.
    inside = complete(server, 11, 20)
    assert labels(inside) == ["edge", "grow", "sides", "scaled"]


def test_completion_offers_the_members_the_checker_accepts() -> None:
    server = start_server()
    open_document(server, ADTS)

    option = complete(server, 2, 12)
    assert set(labels(option)) == set(OPTION_METHODS) | set(OPTION_ATTRIBUTES)
    assert entry(option, "unwrap_or")["detail"] == "unwrap_or(default)"
    assert entry(option, "value")["detail"] == "value: int"

    result = complete(server, 2, 33)
    assert set(labels(result)) == set(RESULT_METHODS) | set(RESULT_ATTRIBUTES)
    assert entry(result, "error")["detail"] == "error: str"

    # ``str`` exposes no attributes at all, so completion offers nothing for
    # one -- the checker answers ``VRT280`` for every attribute of a scalar.
    open_document(server, 'text: str = "x"\nvalue: int = text.\n')
    assert labels(complete(server, 1, 20)) == []


def test_completion_answers_without_a_buffer() -> None:
    server = start_server()

    assert complete(server, 0, 0, uri="file:///workspace/never-opened.vty") is None


def test_completion_needs_a_position() -> None:
    server = start_server()
    open_document(server, CLEAN)

    response = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/completion",
            "params": {"textDocument": {"uri": URI}},
        }
    )

    assert response["error"]["code"] == INVALID_PARAMS


def test_one_buffer_is_checked_once_per_edit(monkeypatch: pytest.MonkeyPatch) -> None:
    from verity.lsp import server as module

    checked: list[str] = []
    original = module.check_source

    def counting(text: str, **kwargs):
        checked.append(text)
        return original(text, **kwargs)

    monkeypatch.setattr(module, "check_source", counting)
    server = start_server()
    open_document(server, CLEAN)
    server.take_notifications()

    # The four read-only features of one buffer share a single pass through the
    # checker; only a new text pays for another one.
    complete(server, 1, 0)
    hover(server, 8, 14)
    definition(server, 8, 14)
    assert len(checked) == 1

    change_document(server, CLEAN + "\nprint(1)\n")
    server.take_notifications()
    hover(server, 8, 14)
    assert len(checked) == 2

    # Closing the buffer forgets its verdict with it.
    server.handle(
        {"jsonrpc": "2.0", "method": "textDocument/didClose", "params": {"textDocument": {"uri": URI}}}
    )
    assert URI not in server._checked


# ---------------------------------------------------------------------------
# Definition
# ---------------------------------------------------------------------------


def definition(server: LanguageServer, line: int, character: int, *, uri: str = URI):
    """Ask for the definition at ``(line, character)``."""
    return request(
        server,
        "textDocument/definition",
        {
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": character},
        },
    )


def range_of(line: int, start: int, end: int) -> dict:
    """The range a name occupies on ``line`` of the open document."""
    return {
        "start": {"line": line, "character": start},
        "end": {"line": line, "character": end},
    }


def span(line: int, start: int, end: int) -> dict:
    """The location of a name on ``line`` in the open document."""
    return {"uri": URI, "range": range_of(line, start, end)}


def test_definition_points_at_a_function_and_a_variable() -> None:
    server = start_server()
    open_document(server, CLEAN)

    assert definition(server, 8, 14) == span(3, 4, 7)  # add(1, 2)
    assert definition(server, 9, 7) == span(8, 0, 5)  # print(value)


def test_definition_points_at_a_parameter_a_local_and_a_class() -> None:
    server = start_server()
    open_document(server, CLEAN)

    assert definition(server, 5, 11) == span(3, 8, 9)  # the ``a`` of add

    open_document(server, LOCAL, version=2)
    assert definition(server, 2, 12) == span(1, 4, 11)  # running: int

    open_document(server, MEMBERS, version=3)
    assert definition(server, 7, 22) == span(0, 6, 11)  # Point in an annotation


def test_definition_points_at_a_for_target() -> None:
    server = start_server()
    open_document(
        server,
        "def total(values: list[int]) -> int:\n"
        "    for value in values:\n"
        "        print(value)\n"
        "    return 0\n",
    )

    assert definition(server, 2, 15) == span(1, 8, 13)


def test_definition_points_at_a_field_and_a_method_of_a_class() -> None:
    server = start_server()
    open_document(server, MEMBERS)

    assert definition(server, 4, 20) == span(1, 4, 5)  # self.x
    assert definition(server, 8, 17) == span(3, 8, 12)  # point.norm()


def test_definition_reaches_a_member_declared_by_a_base() -> None:
    server = start_server()
    open_document(server, BASES)

    # An inherited method, through `self` and through an instance.
    assert definition(server, 11, 21) == span(3, 8, 14)  # self.scaled(2)
    assert definition(server, 16, 21) == span(3, 8, 14)  # square.scaled(2)
    # An inherited field belongs to the class that declares it.
    assert definition(server, 15, 21) == span(1, 4, 9)  # square.sides
    # A base named in a class header is a module-level class.
    assert definition(server, 7, 14) == span(0, 6, 11)  # class Square(Shape)


def test_definition_is_empty_without_a_declaration() -> None:
    server = start_server()
    open_document(server, CLEAN)

    # A builtin, a keyword and an operator have no declaration in the buffer.
    assert definition(server, 9, 1) is None
    assert definition(server, 5, 5) is None
    assert definition(server, 5, 13) is None
    # A buffer the server never opened has no declarations to point at.
    assert definition(server, 0, 0, uri="file:///workspace/never-opened.vty") is None


# ---------------------------------------------------------------------------
# Outline
# ---------------------------------------------------------------------------


def outline(server: LanguageServer, *, uri: str = URI):
    """Ask for the outline of the open document."""
    return request(
        server, "textDocument/documentSymbol", {"textDocument": {"uri": uri}}
    )


def test_outline_lists_a_function_and_a_variable() -> None:
    server = start_server()
    open_document(server, CLEAN)

    symbols = outline(server)

    assert [symbol["name"] for symbol in symbols] == ["add", "value"]
    function, variable = symbols
    assert function["kind"] == SYMBOL_KINDS["function"]
    assert function["detail"] == "def add(a: int, b: int) -> int:"
    # The name is what the editor highlights; the block is what it folds.
    assert function["selectionRange"] == range_of(3, 4, 7)
    assert function["range"] == {
        "start": {"line": 3, "character": 0},
        "end": {"line": 5, "character": 16},
    }
    assert variable["kind"] == SYMBOL_KINDS["variable"]
    assert variable["detail"] == "value: int"
    assert variable["selectionRange"] == range_of(8, 0, 5)


def test_outline_nests_a_class_with_its_fields_and_methods() -> None:
    server = start_server()
    open_document(server, MEMBERS)

    symbols = outline(server)

    assert [symbol["name"] for symbol in symbols] == ["Point", "scaled"]
    point = symbols[0]
    assert point["kind"] == SYMBOL_KINDS["class"]
    assert point["detail"] == "class Point:"
    assert point["selectionRange"] == range_of(0, 6, 11)
    # The outline nests the way the language does: a field and a method belong
    # to their class, so they arrive as its children rather than beside it.
    assert [child["name"] for child in point["children"]] == ["x", "norm"]
    field, method = point["children"]
    assert field["kind"] == SYMBOL_KINDS["field"]
    assert field["detail"] == "x: int"
    assert method["kind"] == SYMBOL_KINDS["method"]
    assert method["detail"] == "def norm(self) -> int:"
    assert method["selectionRange"] == range_of(3, 8, 12)
    assert "children" not in symbols[1]


def test_the_outline_and_verity_doc_share_their_signatures() -> None:
    server = start_server()
    open_document(server, MEMBERS)

    symbols = {symbol["name"]: symbol for symbol in outline(server)}
    documented = document_source(MEMBERS, path="module.vty")

    # `verity doc` and the Outline view have no business disagreeing about what a
    # callable looks like, so the detail line is the documented signature.
    for function in documented.functions:
        assert symbols[function.name]["detail"] == function.signature
    for cls in documented.classes:
        assert symbols[cls.name]["detail"] == cls.signature
        children = {child["name"]: child for child in symbols[cls.name]["children"]}
        for method in cls.methods:
            assert children[method.name]["detail"] == method.signature


def test_outline_is_empty_when_there_is_nothing_to_list() -> None:
    server = start_server()
    open_document(server, CLEAN)

    # A buffer the server never opened has no symbols to report, and neither
    # does an empty one.
    assert outline(server, uri="file:///workspace/never-opened.vty") is None

    change_document(server, "")
    assert outline(server) == []

    # A buffer in the middle of being typed does not parse; an outline that
    # raised for every keystroke would flash an error on each one.
    change_document(server, "def broken(\n", version=3)
    assert outline(server) is None


# ---------------------------------------------------------------------------
# References
# ---------------------------------------------------------------------------


def references(
    server: LanguageServer,
    line: int,
    character: int,
    *,
    include_declaration: bool | None = None,
    uri: str = URI,
):
    """Ask for the references of the name at ``(line, character)``."""
    params = {
        "textDocument": {"uri": uri},
        "position": {"line": line, "character": character},
    }
    if include_declaration is not None:
        params["context"] = {"includeDeclaration": include_declaration}
    return request(server, "textDocument/references", params)


def test_references_find_the_declaration_and_every_use() -> None:
    server = start_server()
    open_document(server, CLEAN)

    # From the call site: the `def` and the call itself.
    assert references(server, 8, 14) == [span(3, 4, 7), span(8, 13, 16)]
    # From the declaration: the same answer, so both ends of a jump agree.
    assert references(server, 3, 4) == [span(3, 4, 7), span(8, 13, 16)]
    # The declaration is left out only when the client asks for that.
    assert references(server, 8, 14, include_declaration=False) == [span(8, 13, 16)]
    assert references(server, 9, 7, include_declaration=False) == [span(9, 6, 11)]


def test_references_follow_the_declaration_the_definition_points_at() -> None:
    server = start_server()
    open_document(
        server,
        "def total(values: list[int]) -> int:\n"
        "    running: int = 0\n"
        "    for value in values:\n"
        "        running = running + value\n"
        "    return running\n",
    )

    # Every `running` is the same local: the declaration, the assignment and the
    # two reads.  `value` is a different name and stays out of the answer.
    assert references(server, 4, 13) == [
        span(1, 4, 11),
        span(3, 8, 15),
        span(3, 18, 25),
        span(4, 11, 18),
    ]
    assert definition(server, 3, 30) == span(2, 8, 13)


def test_references_of_a_member_stay_with_their_class() -> None:
    server = start_server()
    open_document(server, MEMBERS)

    # `x` is only ever the field of `Point`, both through `self` and through an
    # instance of the class.
    assert references(server, 4, 20) == [span(1, 4, 5), span(4, 20, 21)]
    # A method's uses are anchored on its `def`, not on every call spelling.
    assert references(server, 8, 17) == [span(3, 8, 12), span(8, 17, 21)]

    open_document(server, BASES, version=2)
    # `sides` is declared by the base, read by the base and read by a square.
    assert references(server, 15, 22) == [
        span(1, 4, 9),
        span(4, 20, 25),
        span(15, 20, 25),
    ]


def test_references_are_empty_without_a_declaration() -> None:
    server = start_server()
    open_document(server, CLEAN)

    # A builtin, a keyword and an operator have no declaration to search for.
    assert references(server, 9, 1) is None
    assert references(server, 5, 5) is None
    assert references(server, 5, 13) is None
    assert references(server, 0, 0, uri="file:///workspace/never-opened.vty") is None


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def formatting(
    server: LanguageServer, *, options: dict | None = None, uri: str = URI
) -> list[dict]:
    """Ask for the formatting edits of the open document."""
    return request(
        server,
        "textDocument/formatting",
        {
            "textDocument": {"uri": uri},
            "options": options or {"tabSize": 4, "insertSpaces": True},
        },
    )


def test_formatting_returns_one_full_document_edit() -> None:
    server = start_server()
    open_document(server, MESSY)
    server.take_notifications()

    edits = formatting(server)

    assert len(edits) == 1
    edit = edits[0]
    assert edit["range"]["start"] == {"line": 0, "character": 0}
    lines = MESSY.split("\n")
    assert edit["range"]["end"] == {
        "line": len(lines) - 1,
        "character": len(lines[-1]),
    }
    assert edit["newText"] == format_source(MESSY)
    assert edit["newText"] == (
        "def add(a: int, b: int) -> int:\n"
        "    return a + b\n"
        "\n"
        "\n"
        "print(add(1, 2))\n"
    )


def test_formatting_a_formatted_document_returns_no_edits() -> None:
    server = start_server()
    open_document(server, CLEAN)

    assert formatting(server) == []


def test_formatting_honours_tab_indentation() -> None:
    server = start_server()
    open_document(server, MESSY)

    edits = formatting(server, options={"tabSize": 4, "insertSpaces": False})

    assert "\n\treturn a + b\n" in edits[0]["newText"]
    assert edits[0]["newText"] == format_source(MESSY, indent="\t")


def test_formatting_honours_the_tab_size() -> None:
    server = start_server()
    open_document(server, MESSY)

    edits = formatting(server, options={"tabSize": 2, "insertSpaces": True})

    assert "\n  return a + b\n" in edits[0]["newText"]


# ---------------------------------------------------------------------------
# Framing and the stdio loop
# ---------------------------------------------------------------------------


def test_read_message_returns_none_at_end_of_stream() -> None:
    assert read_message(io.BytesIO(b"")) is None


def test_encode_and_read_round_trip() -> None:
    payloads = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "exit", "params": {}},
    ]
    stream = io.BytesIO(
        b"".join(encode_message(payload) for payload in payloads)
    )

    assert read_message(stream) == payloads[0]
    assert read_message(stream) == payloads[1]
    assert read_message(stream) is None


def test_encoded_frames_carry_a_content_length_header() -> None:
    frame = encode_message({"jsonrpc": "2.0", "id": 1, "method": "shutdown"})

    header, _, body = frame.partition(b"\r\n\r\n")
    assert header == f"Content-Length: {len(body)}".encode("ascii")


def test_run_serves_a_complete_session() -> None:
    stream = io.BytesIO(
        b"".join(
            [
                encode_message(
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
                ),
                encode_message(
                    {
                        "jsonrpc": "2.0",
                        "method": "textDocument/didOpen",
                        "params": {
                            "textDocument": {
                                "uri": URI,
                                "languageId": "verity",
                                "version": 1,
                                "text": CLEAN,
                            }
                        },
                    }
                ),
                encode_message(
                    {"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": {}}
                ),
                encode_message({"jsonrpc": "2.0", "method": "exit", "params": {}}),
            ]
        )
    )
    writer = io.BytesIO()

    assert LanguageServer().run(stream, writer) == 0

    writer.seek(0)
    messages = []
    while True:
        message = read_message(writer)
        if message is None:
            break
        messages.append(message)

    assert [message["id"] for message in messages if "id" in message] == [1, 2]
    notes = [
        message
        for message in messages
        if message.get("method") == "textDocument/publishDiagnostics"
    ]
    assert len(notes) == 1
    assert notes[0]["params"]["diagnostics"] == []


def test_run_returns_one_when_the_client_disconnects() -> None:
    stream = io.BytesIO(
        encode_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        )
    )

    assert LanguageServer().run(stream, io.BytesIO()) == 1


def test_run_reports_a_malformed_frame() -> None:
    writer = io.BytesIO()

    assert LanguageServer().run(io.BytesIO(b"Content-Length: 4\r\n\r\nnope"), writer) == 1

    writer.seek(0)
    message = read_message(writer)
    assert message["id"] is None
    assert message["error"]["code"] == PARSE_ERROR


# ---------------------------------------------------------------------------
# Paths and the command line
# ---------------------------------------------------------------------------


def test_uri_helpers_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "module.vty"
    path.write_text("x: int = 1\n", encoding="utf-8")

    uri = path_to_uri(path)

    assert uri.startswith("file://")
    assert uri.endswith("/module.vty")
    assert uri_to_path(uri) == path.resolve()


def test_uri_to_path_rejects_remote_uris() -> None:
    with pytest.raises(ValueError, match="not a file URI"):
        uri_to_path("https://example.com/module.vty")


def test_lsp_command_is_wired(monkeypatch) -> None:
    from verity import lsp

    seen: dict = {}

    def fake_serve_stdio(**kwargs):
        seen.update(kwargs)
        return EXIT_OK

    monkeypatch.setattr(lsp, "serve_stdio", fake_serve_stdio)

    assert main(["lsp", "--root", "workspace"]) == EXIT_OK
    assert seen == {"root": "workspace"}

    with pytest.raises(SystemExit):
        main(["lsp", "--allow-untyped"])


def read_with_timeout(stream, *, timeout: float = 60.0):
    """Read one framed message, failing the test instead of hanging."""
    outcome: dict = {}

    def target() -> None:
        outcome["message"] = read_message(stream)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise AssertionError("the language server did not answer in time")
    return outcome["message"]


def test_verity_lsp_serves_a_real_pipe_session() -> None:
    root = Path(__file__).resolve().parent.parent
    process = subprocess.Popen(
        [sys.executable, "-m", "verity", "lsp"],
        cwd=str(root),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None

        write_message(
            process.stdin,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        response = read_with_timeout(process.stdout)
        assert response["result"]["serverInfo"] == {
            "name": "verity",
            "version": __version__,
        }

        write_message(
            process.stdin,
            {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": URI,
                        "languageId": "verity",
                        "version": 1,
                        "text": BROKEN,
                    }
                },
            },
        )
        note = read_with_timeout(process.stdout)
        assert note["method"] == "textDocument/publishDiagnostics"
        assert note["params"]["diagnostics"][0]["code"] == "VRT230"

        write_message(
            process.stdin,
            {"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": {}},
        )
        assert read_with_timeout(process.stdout) == {
            "jsonrpc": "2.0",
            "id": 2,
            "result": None,
        }

        write_message(process.stdin, {"jsonrpc": "2.0", "method": "exit", "params": {}})
        try:
            process.stdin.close()
        except OSError:  # the server may already have closed its end
            pass
        assert process.wait(timeout=60) == 0
        assert process.stderr.read() == b""
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
