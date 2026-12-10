"""Drive the VS Code client against the real ``verity lsp`` server.

``editors/vscode/src/extension.js`` is plain Node with no runtime dependency and
no build step, so the client can be exercised for real: ``tests/editor/
extension-probe.js`` swaps ``require("vscode")`` for ``tests/editor/
vscode-mock.js`` and then does what the editor does — open a buffer before the
handshake finishes, edit it, hover a parameter, complete a name and the members
after a ``.``, jump to a definition, format with the editor's tab size, format a
buffer the server has never seen, and restart onto a missing executable to prove
the client fails fast instead of hanging.

The probe prints one line per assertion, so the checks live beside the mock
rather than being re-implemented here.  Node is the only requirement; without it
this test skips for the same reason the native tests skip without a C compiler.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tests" / "editor" / "extension-probe.js"
SUMMARY = re.compile(r"(\d+)/(\d+) checks passed")


def probe_environment() -> dict[str, str]:
    """``os.environ`` with the interpreter this suite runs under, nothing else."""
    env = dict(os.environ, VERITY_PYTHON=sys.executable)
    for name in ("PROBE_LSP_EXE", "PROBE_LSP_ARGS", "PROBE_EXTENSION"):
        env.pop(name, None)
    return env


def test_the_extension_drives_the_real_server() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")

    completed = subprocess.run(
        [node, str(PROBE)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        env=probe_environment(),
        check=False,
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    summary = SUMMARY.search(completed.stdout)
    assert summary is not None, output
    passed, total = (int(group) for group in summary.groups())
    assert passed == total, output
    assert total > 0, output
