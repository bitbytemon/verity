"""The wire layer of the Language Server Protocol.

LSP frames every JSON-RPC message with a ``Content-Length`` header::

    Content-Length: 143\\r\\n
    \\r\\n
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

This module owns that framing plus the few conversions the server needs --
URIs to paths and back, JSON-RPC error codes, and the position vocabulary --
so :mod:`verity.lsp.server` can stay about semantics.

Nothing here prints: the server's stdout is the protocol stream, so a stray
``print`` would corrupt the session.  Diagnostics and tracebacks go to stderr
(or, in tests, into the response).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote, unquote, urlsplit

__all__ = [
    "CONTENT_LIMIT",
    "HEADER_LIMIT",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "JSONRPC_VERSION",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "SERVER_NOT_INITIALIZED",
    "SEVERITY_ERROR",
    "SEVERITY_HINT",
    "SEVERITY_INFORMATION",
    "SEVERITY_WARNING",
    "TEXT_DOCUMENT_SYNC_FULL",
    "ProtocolError",
    "encode_message",
    "error_response",
    "path_to_uri",
    "read_message",
    "success_response",
    "uri_to_path",
    "write_message",
]

#: Version string every message carries.
JSONRPC_VERSION = "2.0"

#: Largest header block accepted before the body starts.
HEADER_LIMIT = 64 * 1024

#: Largest body accepted, in bytes (LSP allows big payloads; this is a guard).
CONTENT_LIMIT = 64 * 1024 * 1024

#: JSON-RPC error codes used by the server.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
SERVER_NOT_INITIALIZED = -32002

#: ``DiagnosticSeverity`` values.
SEVERITY_ERROR = 1
SEVERITY_WARNING = 2
SEVERITY_INFORMATION = 3
SEVERITY_HINT = 4

#: ``TextDocumentSyncKind.full`` -- every change carries the whole buffer.
TEXT_DOCUMENT_SYNC_FULL = 1

_WINDOWS_DRIVE = re.compile(r"^/[A-Za-z]:")


class ProtocolError(Exception):
    """Raised when the byte stream is not a well framed JSON-RPC message."""


def encode_message(payload: dict) -> bytes:
    """Return ``payload`` framed as one ``Content-Length`` message."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    return header + body


def write_message(stream: BinaryIO, payload: dict) -> None:
    """Write one framed ``payload`` to ``stream`` and flush it."""
    stream.write(encode_message(payload))
    stream.flush()


def _read_exact(stream: BinaryIO, size: int) -> bytes | None:
    """Read exactly ``size`` bytes, or ``None`` at end of stream."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_message(stream: BinaryIO) -> dict | None:
    """Read one framed message from ``stream``, or ``None`` at end of stream.

    Raises:
        ProtocolError: The headers or the body are not valid JSON-RPC.
    """
    length: int | None = None
    header_bytes = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        header_bytes += len(line)
        if header_bytes > HEADER_LIMIT:
            raise ProtocolError("message header is too large")
        stripped = line.strip()
        if not stripped:
            if length is None:
                continue
            break
        name, separator, value = stripped.partition(b":")
        if not separator:
            continue
        if name.strip().lower() != b"content-length":
            continue
        try:
            length = int(value.strip())
        except ValueError as exc:
            raise ProtocolError(f"invalid Content-Length: {value!r}") from exc
        if length < 0 or length > CONTENT_LIMIT:
            raise ProtocolError(f"Content-Length out of range: {length}")
    if length is None:
        raise ProtocolError("message header carried no Content-Length")
    body = _read_exact(stream, length)
    if body is None:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"invalid JSON payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProtocolError("message payload is not a JSON object")
    return payload


def success_response(request_id: Any, result: Any) -> dict:
    """Return a JSON-RPC success response for ``request_id``."""
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def error_response(request_id: Any, code: int, message: str) -> dict:
    """Return a JSON-RPC error response for ``request_id``."""
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def uri_to_path(uri: str) -> Path:
    """Convert a ``file:`` URI into a :class:`Path`.

    Raises:
        ValueError: The URI is not a local file URI.
    """
    parts = urlsplit(uri)
    if parts.scheme and parts.scheme != "file":
        raise ValueError(f"not a file URI: {uri}")
    path = unquote(parts.path)
    if parts.netloc and parts.netloc not in ("", "localhost"):
        path = f"//{parts.netloc}{path}"
    if os.name == "nt" and _WINDOWS_DRIVE.match(path):
        path = path[1:]
    return Path(path)


def path_to_uri(path: str | Path) -> str:
    """Convert a filesystem path into an absolute ``file:`` URI."""
    text = Path(path).resolve().as_posix()
    if not text.startswith("/"):
        text = "/" + text
    return "file://" + quote(text, safe="/:")
