"""``python -m verity.lsp`` -- serve the Verity language server on stdin/stdout."""

from __future__ import annotations

from .server import serve_stdio

if __name__ == "__main__":
    raise SystemExit(serve_stdio())
