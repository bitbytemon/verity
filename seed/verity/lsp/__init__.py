"""Language Server Protocol support for Verity.

``verity lsp`` starts the server described in :mod:`verity.lsp.server`; the VS Code
extension in ``editors/vscode`` spawns exactly that command.  Nothing in this
package writes to stdout except the protocol stream itself, which is why the
framing lives in its own module (:mod:`verity.lsp.protocol`).

A minimal in-process session looks like this::

    from verity.lsp import LanguageServer

    server = LanguageServer()
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": "file:///m.vty", "text": "x: int = 1\\n"}},
        }
    )
    diagnostics = server.take_notifications()[0]["params"]["diagnostics"]
"""

from .protocol import (
    ProtocolError,
    error_response,
    path_to_uri,
    read_message,
    uri_to_path,
    write_message,
)
from .server import (
    BUILTINS,
    KEYWORDS,
    LanguageServer,
    ServerError,
    TextDocument,
    serve_stdio,
)

__all__ = [
    "BUILTINS",
    "KEYWORDS",
    "LanguageServer",
    "ProtocolError",
    "ServerError",
    "TextDocument",
    "error_response",
    "path_to_uri",
    "read_message",
    "serve_stdio",
    "uri_to_path",
    "write_message",
]
