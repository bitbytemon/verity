"""Tests for :mod:`verity.toolchain`, the one-call driver builder.

Stage one lowers ``src/driver/driver.vty`` with the frontend and links it;
stage two hands the same source to that binary and links *its* unit.  The
builds are skipped when the machine has no C compiler, exactly like
``tests/test_driver.py``, and each binary is exercised the way a user would:
by running ``check`` on the driver's own source, by formatting, documenting
and language-serving a throwaway module, and by talking LSP over a pair of
pipes.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from verity.fmt import format_source
from verity.lsp.protocol import encode_message, path_to_uri, read_message
from verity.native import DRIVER_SOURCE, ToolchainError, discover_compiler
from verity.runner import EXIT_FAILURE, EXIT_OK, EXIT_USAGE, main
from verity.toolchain import (
    DriverBuild,
    bootstrap,
    build_driver,
    build_stage_two,
    driver_program,
    driver_source_text,
    stage_two_unit,
)


def run(executable: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """Run a built binary and capture both streams."""
    return subprocess.run(
        [str(executable), *arguments], capture_output=True, text=True, check=False
    )


def serve(executable: Path, *messages: dict) -> tuple[int, io.BytesIO]:
    """Feed `messages` to the binary's `lsp` command; answer status and replies."""
    completed = subprocess.run(
        [str(executable), "lsp"],
        input=b"".join(encode_message(message) for message in messages),
        capture_output=True,
        check=False,
    )
    assert completed.stderr == b"", completed.stderr.decode("utf-8", "replace")
    return completed.returncode, io.BytesIO(completed.stdout)


@pytest.fixture(scope="module")
def host():
    """A usable host C compiler, or a skip when the machine has none."""
    compiler = discover_compiler()
    if compiler is None:
        pytest.skip("no C compiler available (set VERITY_CC to enable)")
    return compiler


@pytest.fixture(scope="module")
def driver_build(host, tmp_path_factory) -> Path:
    """Build the stage-one driver once for every test in this module."""
    directory = tmp_path_factory.mktemp("toolchain-driver")
    return build_driver(directory=directory, compiler=host)


# ---------------------------------------------------------------------------
# Lowering without a compiler
# ---------------------------------------------------------------------------


def test_driver_source_text_is_the_driver_module() -> None:
    text = driver_source_text()

    assert text == DRIVER_SOURCE.read_text(encoding="utf-8")
    assert "def main(" in text


def test_driver_program_is_a_single_translation_unit() -> None:
    program = driver_program()

    assert program.path == str(DRIVER_SOURCE)
    assert "int main(" in program.source
    assert len(program.source) > 1000


def test_driver_program_records_the_version_in_its_banner() -> None:
    assert "9.9.9" in driver_program(version="9.9.9").source


def test_stage_two_needs_an_existing_driver(tmp_path: Path) -> None:
    with pytest.raises(ToolchainError, match="no driver executable"):
        stage_two_unit(tmp_path / "absent")


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def test_build_driver_writes_the_unit_beside_the_binary(driver_build: Path) -> None:
    assert driver_build.exists()
    assert (driver_build.parent / "driver.c").exists()
    assert (driver_build.parent / "verity_runtime.h").exists()


def test_build_driver_builds_a_driver_that_checks_itself(driver_build: Path) -> None:
    completed = run(driver_build, "check", str(DRIVER_SOURCE))

    assert completed.returncode == EXIT_OK, completed.stderr
    assert completed.stderr == ""
    assert completed.stdout.strip() == f"{DRIVER_SOURCE}: ok"


def test_build_stage_two_round_trips(driver_build: Path, host, tmp_path: Path) -> None:
    second = build_stage_two(driver_build, directory=tmp_path, compiler=host)

    assert second.exists()
    assert (tmp_path / "driver2.c").exists()
    completed = run(second, "check", str(DRIVER_SOURCE))
    assert completed.returncode == EXIT_OK, completed.stderr
    assert completed.stdout.strip() == f"{DRIVER_SOURCE}: ok"
    formatted = run(second, "fmt", "--check", str(DRIVER_SOURCE))
    assert formatted.returncode == EXIT_OK, formatted.stderr
    documented = run(second, "doc", str(DRIVER_SOURCE))
    assert documented.returncode == EXIT_OK, documented.stderr


def test_bootstrap_builds_both_stages(tmp_path: Path) -> None:
    build = bootstrap(directory=tmp_path)

    assert isinstance(build, DriverBuild)
    assert build.stage_one.exists()
    assert build.stage_two.exists()
    assert build.stage_one != build.stage_two
    assert build.directory == tmp_path.resolve()
    assert build.as_dict() == {
        "stage_one": str(build.stage_one),
        "stage_two": str(build.stage_two),
        "directory": str(build.directory),
    }


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def test_driver_command_needs_a_stage_one_binary(tmp_path: Path, capsys) -> None:
    assert main(["driver", "--stage", "two", "-o", str(tmp_path)]) == EXIT_USAGE

    assert "--stage two needs --driver PATH" in capsys.readouterr().err


def test_driver_command_reports_the_built_stage(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    from verity import toolchain

    executable = tmp_path / "driver.exe"
    monkeypatch.setattr(
        toolchain, "build_driver", lambda **kwargs: executable
    )

    assert main(["driver", "-o", str(tmp_path), "--json"]) == EXIT_OK

    assert json.loads(capsys.readouterr().out) == {
        "stage_one": str(executable)
    }


# ---------------------------------------------------------------------------
# The other commands the same binary dispatches
# ---------------------------------------------------------------------------


#: A module the formatter rewrites: trailing blanks and a run of blank lines.
MESSY = "def f(a: int) -> int:   \n\n\n    return a + 1\n"

#: A module the checker rejects: the body of ``main`` is not indented.
BROKEN = "def main() -> int:\nreturn 1\n"


def test_build_driver_formats_a_module(driver_build: Path, tmp_path: Path) -> None:
    module = tmp_path / "sample.vty"
    module.write_text(MESSY, encoding="utf-8")

    dry = run(driver_build, "fmt", "--check", str(module))
    assert dry.returncode == EXIT_FAILURE
    assert dry.stdout.splitlines() == [
        str(module),
        "1 of 1 file(s) would be reformatted",
    ]

    applied = run(driver_build, "fmt", str(module))
    assert applied.returncode == EXIT_OK
    assert applied.stderr == ""
    assert applied.stdout.splitlines() == [
        f"formatted {module}",
        "formatted 1 of 1 file(s)",
    ]
    assert module.read_text(encoding="utf-8") == format_source(MESSY)

    settled = run(driver_build, "fmt", "--check", str(module))
    assert settled.returncode == EXIT_OK
    assert settled.stdout.strip() == "0 of 1 file(s) would be reformatted"


def test_build_driver_documents_a_module(driver_build: Path, tmp_path: Path) -> None:
    module = tmp_path / "documented.vty"
    module.write_text(
        'def add(a: int, b: int) -> int:\n    """Add two numbers."""\n'
        "    return a + b\n",
        encoding="utf-8",
    )

    markdown = run(driver_build, "doc", str(module))
    assert markdown.returncode == EXIT_OK, markdown.stderr
    assert markdown.stderr == ""
    assert markdown.stdout.startswith(f"# {module}\n")
    assert "Add two numbers." in markdown.stdout
    assert "def add(a: int, b: int) -> int:" in markdown.stdout

    payload = json.loads(run(driver_build, "doc", "--json", str(module)).stdout)
    documented = payload["modules"][0]
    assert documented["path"] == str(module)
    assert documented["functions"] == [
        {
            "name": "add",
            "signature": "def add(a: int, b: int) -> int:",
            "docstring": "Add two numbers.",
            "lineno": 1,
            "decorators": [],
            "is_method": False,
        }
    ]
    assert documented["classes"] == []


def test_build_driver_serves_the_language_server(
    driver_build: Path, tmp_path: Path
) -> None:
    module = tmp_path / "sample.vty"
    module.write_text(BROKEN, encoding="utf-8")
    checked = run(driver_build, "check", str(module))
    assert checked.returncode == EXIT_FAILURE
    [printed] = [text for text in checked.stderr.splitlines() if ": error " in text]

    uri = path_to_uri(module)
    status, replies = serve(
        driver_build,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "initialized", "params": {}},
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {
                "textDocument": {
                    "uri": uri,
                    "languageId": "verity",
                    "version": 1,
                    "text": BROKEN,
                }
            },
        },
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {
                "textDocument": {"uri": uri, "version": 2},
                "contentChanges": [{"text": MESSY}],
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "textDocument/formatting",
            "params": {
                "textDocument": {"uri": uri},
                "options": {"tabSize": 4, "insertSpaces": True},
            },
        },
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didClose",
            "params": {"textDocument": {"uri": uri}},
        },
        {"jsonrpc": "2.0", "id": 3, "method": "shutdown", "params": {}},
        {"jsonrpc": "2.0", "method": "exit"},
    )
    assert status == EXIT_OK

    greeting = read_message(replies)
    assert greeting["id"] == 1
    capabilities = greeting["result"]["capabilities"]
    assert capabilities["textDocumentSync"]["change"] == 1
    assert capabilities["documentFormattingProvider"] is True
    # The driver has no symbol tables to complete or jump from -- those live in
    # ``verity.lsp.server`` -- so it says so by not advertising them.
    assert "hoverProvider" not in capabilities
    assert "completionProvider" not in capabilities
    assert "definitionProvider" not in capabilities
    assert "documentSymbolProvider" not in capabilities
    assert "referencesProvider" not in capabilities
    assert greeting["result"]["serverInfo"]["name"] == "verity"

    opened = read_message(replies)
    assert opened["method"] == "textDocument/publishDiagnostics"
    assert opened["params"]["uri"] == uri
    assert opened["params"]["version"] == 1
    [reported] = opened["params"]["diagnostics"]
    assert reported["severity"] == 1
    assert reported["source"] == "verity"
    assert reported["code"] in printed
    assert reported["message"] in printed
    start = reported["range"]["start"]
    assert f":{start['line'] + 1}:{start['character'] + 1}:" in printed
    end = reported["range"]["end"]
    assert end["line"] == start["line"]
    assert end["character"] - start["character"] in (0, 1)

    changed = read_message(replies)
    assert changed["params"]["version"] == 2
    assert changed["params"]["diagnostics"] == []

    formatted = read_message(replies)
    assert formatted["id"] == 2
    [edit] = formatted["result"]
    assert edit["range"] == {
        "start": {"line": 0, "character": 0},
        "end": {"line": 3, "character": 16},
    }
    assert edit["newText"] == format_source(MESSY)

    closed = read_message(replies)
    assert closed["params"]["uri"] == uri
    assert closed["params"]["diagnostics"] == []

    shutdown = read_message(replies)
    assert shutdown["id"] == 3
    assert shutdown["result"] is None
    assert read_message(replies) is None


def test_build_driver_refuses_traffic_it_cannot_serve(driver_build: Path) -> None:
    status, replies = serve(
        driver_build,
        {"jsonrpc": "2.0", "id": 1, "method": "textDocument/formatting"},
        {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "workspace/nothing"},
        {"jsonrpc": "2.0", "id": 4, "method": "shutdown", "params": {}},
        {"jsonrpc": "2.0", "method": "exit"},
    )

    assert status == EXIT_OK
    early = read_message(replies)
    assert early["id"] == 1
    assert early["error"]["code"] == -32002
    assert read_message(replies)["id"] == 2
    unknown = read_message(replies)
    assert unknown["id"] == 3
    assert unknown["error"]["code"] == -32601
    assert read_message(replies)["id"] == 4
    assert read_message(replies) is None


def test_build_driver_reports_a_broken_frame(driver_build: Path) -> None:
    completed = subprocess.run(
        [str(driver_build), "lsp"],
        input=b"Content-Length: nope\r\n\r\n",
        capture_output=True,
        check=False,
    )

    assert completed.returncode == EXIT_FAILURE
    assert completed.stderr == b""
    reply = read_message(io.BytesIO(completed.stdout))
    assert reply["error"]["code"] == -32700
    assert reply["id"] is None


def test_build_driver_needs_a_shutdown_before_exit(driver_build: Path) -> None:
    status, replies = serve(
        driver_build,
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "exit"},
    )

    assert status == EXIT_FAILURE
    assert read_message(replies)["id"] == 1
    assert read_message(replies) is None
