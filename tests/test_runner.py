"""Tests for the Verity command line runner (:mod:`verity.runner`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from verity import __version__
from verity.checker import check_source
from verity.compiler import load_code
from verity.dag import State
from verity.errors import Violation
from verity.runner import (
    EXIT_FAILURE,
    EXIT_OK,
    EXIT_USAGE,
    SOURCE_SUFFIXES,
    build_trace,
    check_paths,
    execute,
    gather_files,
    main,
    trace_invariant,
)

CLEAN = """
LIMIT: int = 3


def add(a: int, b: int) -> int:
    return a + b


def total(step: int) -> int:
    return add(LIMIT, step)


print(total(2))
"""

BROKEN = """
def add(a: int, b: int) -> int:
    return a


value: int = add(1, True)
print("ran")
"""

UNTYPED = """
def identity(value):
    return value
"""


def write(tmp_path: Path, name: str, text: str = CLEAN) -> Path:
    """Write ``text`` to ``tmp_path / name`` (creating parents) and return it."""
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.lstrip("\n"), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Path discovery and checking
# ---------------------------------------------------------------------------


def test_source_suffixes_are_verity_only() -> None:
    assert SOURCE_SUFFIXES == (".vty",)


def test_gather_files_recurses_and_filters(tmp_path: Path) -> None:
    kept = write(tmp_path, "a.vty")
    # Legacy spellings are not Verity sources: `.py` is the seed's own code and
    # `.pp` is not a Verity extension at all.
    write(tmp_path, "pkg/deep/b.py")
    write(tmp_path, "pkg/c.pp")
    ignored = tmp_path / "notes.txt"
    ignored.write_text("not source\n", encoding="utf-8")

    files, missing = gather_files([str(tmp_path)])

    assert files == [kept]
    assert ignored not in files
    assert missing == []


def test_gather_files_deduplicates_targets(tmp_path: Path) -> None:
    target = write(tmp_path, "once.vty")

    files, missing = gather_files([str(tmp_path), str(target), str(tmp_path)])

    assert files == [target]
    assert missing == []


def test_gather_files_skips_hidden_and_generated_directories(
    tmp_path: Path,
) -> None:
    kept = write(tmp_path, "src/kept.vty")
    write(tmp_path, ".hidden/skipped.vty")
    write(tmp_path, "__pycache__/skipped.vty")
    write(tmp_path, "build/skipped.vty")

    files, missing = gather_files([str(tmp_path)])

    assert files == [kept]
    assert missing == []


def test_gather_files_reports_missing_targets(tmp_path: Path) -> None:
    absent = tmp_path / "absent.vty"

    files, missing = gather_files([str(absent)])

    assert files == []
    assert missing == [str(absent)]


def test_check_paths_returns_results(tmp_path: Path) -> None:
    clean = write(tmp_path, "clean.vty", CLEAN)
    broken = write(tmp_path, "broken.vty", BROKEN)

    results, missing = check_paths([str(tmp_path)])

    assert missing == []
    assert {result.path for result in results} == {str(clean), str(broken)}
    assert results[0].ok != results[1].ok


def test_check_paths_reports_untyped_sources(tmp_path: Path) -> None:
    target = write(tmp_path, "loose.vty", UNTYPED)

    results, _ = check_paths([str(target)])

    assert not results[0].ok
    assert results[0].warnings == ()
    assert {diagnostic.code for diagnostic in results[0].errors} == {"VRT110"}


# ---------------------------------------------------------------------------
# verity check
# ---------------------------------------------------------------------------


def test_check_clean_module(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    status = main(["check", str(target)])

    assert status == EXIT_OK
    captured = capsys.readouterr()
    assert "checked 1 file(s): 0 error(s), 0 warning(s)" in captured.out
    assert captured.err == ""


def test_check_reports_diagnostics(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    status = main(["check", str(target)])

    assert status == EXIT_FAILURE
    captured = capsys.readouterr()
    assert "VRT230" in captured.err
    assert "1 error(s)" in captured.err


def test_check_json_output(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    status = main(["check", "--json", str(target)])

    assert status == EXIT_FAILURE
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["errors"] >= 1
    assert payload["files"][0]["path"] == str(target)
    assert payload["files"][0]["ok"] is False


def test_check_directory_checks_every_file(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    write(tmp_path, "clean.vty", CLEAN)
    write(tmp_path, "pkg/broken.vty", BROKEN)

    status = main(["check", "--json", str(tmp_path)])

    assert status == EXIT_FAILURE
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["files"]) == 2
    assert payload["errors"] >= 1


def test_check_quiet_keeps_summary(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    status = main(["check", "--quiet", str(target)])

    assert status == EXIT_OK
    captured = capsys.readouterr()
    assert "checked 1 file(s)" in captured.out
    assert "VRT" not in captured.out


def test_the_cli_has_no_untyped_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "loose.vty", UNTYPED)

    with pytest.raises(SystemExit) as excinfo:
        main(["check", "--allow-untyped", str(target)])

    assert excinfo.value.code == EXIT_USAGE
    assert "--allow-untyped" in capsys.readouterr().err
    assert main(["check", str(target)]) == EXIT_FAILURE


def test_check_missing_target_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    absent = tmp_path / "absent.py"

    status = main(["check", str(absent)])

    assert status == EXIT_USAGE
    assert str(absent) in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def test_execute_runs_module(capsys: pytest.CaptureFixture) -> None:
    result = check_source(CLEAN, path="clean.vty")

    assert execute(result) == EXIT_OK
    assert capsys.readouterr().out.strip() == "5"


def test_execute_passes_system_exit_code(capsys: pytest.CaptureFixture) -> None:
    result = check_source("raise SystemExit(7)\n", path="exit.vty")

    assert execute(result) == 7
    assert capsys.readouterr().err == ""


HIERARCHY = """
class Shape:

    sides: int = 0

    def __init__(self, sides: int) -> None:
        self.sides = sides

    def label(self) -> str:
        return "shape"


class Square(Shape):
    edge: int = 0

    def __init__(self, edge: int) -> None:
        super().__init__(4)
        self.edge = edge

    def label(self) -> str:
        return super().label() + "!"


square: Square = Square(3)
shape: Shape = square
if isinstance(shape, Square):
    print(square.label(), shape.sides, square.edge)
else:
    print("not a square")
"""


def test_run_executes_an_inheriting_module(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """Inheritance, ``super()`` and ``isinstance`` survive checking and running."""
    target = write(tmp_path, "hierarchy.vty", HIERARCHY)

    assert main(["run", str(target)]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "shape! 4 3"


def test_execute_maps_empty_system_exit_to_success(
    capsys: pytest.CaptureFixture,
) -> None:
    result = check_source("raise SystemExit()\n", path="exit.vty")

    assert execute(result) == EXIT_OK
    assert capsys.readouterr().err == ""


def test_execute_reports_system_exit_message(
    capsys: pytest.CaptureFixture,
) -> None:
    result = check_source('raise SystemExit("bye")\n', path="exit.vty")

    assert execute(result) == EXIT_FAILURE
    assert "bye" in capsys.readouterr().err


def test_execute_reports_runtime_failure(capsys: pytest.CaptureFixture) -> None:
    result = check_source("value: int = 1 / 0\n", path="boom.vty")

    assert execute(result) == EXIT_FAILURE
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_run_executes_verified_module(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    assert main(["run", str(target)]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "5"


def test_run_refuses_to_execute_invalid_module(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    status = main(["run", str(target)])

    assert status == EXIT_FAILURE
    captured = capsys.readouterr()
    assert "refusing to run" in captured.err
    assert "ran" not in captured.out


def test_run_no_check_executes_invalid_module(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    status = main(["run", "--no-check", str(target)])

    assert status == EXIT_OK
    assert capsys.readouterr().out.strip() == "ran"


def test_run_missing_path_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    status = main(["run", str(tmp_path / "absent.vty")])

    assert status == EXIT_USAGE
    assert "absent.vty" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# verity compile
# ---------------------------------------------------------------------------


def test_compile_writes_bytecode_next_to_the_source(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    assert main(["compile", str(target)]) == EXIT_OK
    bytecode = target.with_suffix(".vbc")
    assert bytecode.exists()
    assert f"wrote {bytecode}" in capsys.readouterr().out
    assert load_code(bytecode).filename == str(target)


def test_compile_output_option_creates_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)
    destination = tmp_path / "cache" / "nested" / "clean.vbc"

    assert main(["compile", "-o", str(destination), str(target)]) == EXIT_OK

    assert destination.exists()
    assert f"wrote {destination}" in capsys.readouterr().out
    assert not target.with_suffix(".vbc").exists()


def test_compile_disassemble_prints_the_listing(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    assert main(["compile", "--disassemble", str(target)]) == EXIT_OK

    captured = capsys.readouterr()
    assert "LOAD_CONST" in captured.out
    assert "RETURN_VALUE" in captured.out
    assert "consts:" in captured.out
    assert "wrote" not in captured.out
    assert not target.with_suffix(".vbc").exists()


def test_compile_refuses_an_invalid_module(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    status = main(["compile", str(target)])

    assert status == EXIT_FAILURE
    captured = capsys.readouterr()
    assert "VRT230" in captured.err
    assert "refusing to run" in captured.err
    assert not target.with_suffix(".vbc").exists()


def test_compile_no_check_writes_bytecode_anyway(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    assert main(["compile", "--no-check", str(target)]) == EXIT_OK
    assert target.with_suffix(".vbc").exists()
    capsys.readouterr()

    assert main(["run", str(target.with_suffix(".vbc"))]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "ran"


def test_run_executes_bytecode_without_checking(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)
    assert main(["compile", str(target)]) == EXIT_OK
    capsys.readouterr()

    assert main(["run", str(target.with_suffix(".vbc"))]) == EXIT_OK
    assert capsys.readouterr().out.strip() == "5"


def test_run_reports_bytecode_runtime_failures(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "boom.vty", "value: int = 1 // 0\n")
    assert main(["compile", str(target)]) == EXIT_OK
    capsys.readouterr()

    assert main(["run", str(target.with_suffix(".vbc"))]) == EXIT_FAILURE
    assert "ZeroDivisionError" in capsys.readouterr().err


def test_run_rejects_a_corrupt_bytecode_file(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    broken = tmp_path / "broken.vbc"
    broken.write_bytes(b"not bytecode")

    status = main(["run", str(broken)])

    assert status == EXIT_USAGE
    assert "verity:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Verification traces
# ---------------------------------------------------------------------------


def test_trace_invariant_accepts_numbered_steps() -> None:
    check = trace_invariant()

    assert check.name == "trace_steps"
    assert check.evaluate(State({"step": 0, "op": "init"})) is None


def test_trace_invariant_rejects_foreign_payloads() -> None:
    check = trace_invariant()

    violation = check.evaluate(State({"op": "init"}))

    assert isinstance(violation, Violation)
    assert violation.invariant == "trace_steps"


def test_build_trace_records_every_statement() -> None:
    result = check_source(CLEAN, path="clean.vty")

    goal, log = build_trace(result)

    assert log.ops[0] == "init"
    assert log.goal_op == "module"
    assert "module" in log.ops
    assert len(log) == goal.depth + 1
    assert log.is_valid
    assert len(log.digest) == 64


def test_build_trace_digest_is_stable() -> None:
    first = build_trace(check_source(CLEAN, path="clean.vty"))[1].digest
    second = build_trace(check_source(CLEAN, path="clean.vty"))[1].digest
    other = build_trace(check_source("X: int = 1\n", path="other.vty"))[1].digest

    assert first == second
    assert first != other


def test_trace_command_prints_proof(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    status = main(["trace", str(target)])

    assert status == EXIT_OK
    captured = capsys.readouterr()
    assert "path to S" in captured.out
    assert "verified" in captured.out
    assert "trace digest" in captured.out


def test_trace_command_json_payload(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "clean.vty", CLEAN)

    status = main(["trace", "--json", str(target)])

    assert status == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["report"]["ok"] is True
    assert payload["report"]["states"] == len(payload["trace"]["entries"])
    assert payload["trace"]["is_valid"] is True


def test_trace_command_refuses_invalid_module(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    assert main(["trace", str(target)]) == EXIT_FAILURE
    assert "refusing to run" in capsys.readouterr().err


def test_trace_command_no_check_still_traces(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    target = write(tmp_path, "broken.vty", BROKEN)

    assert main(["trace", "--no-check", str(target)]) == EXIT_OK
    assert "trace digest" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# CLI surface
# ---------------------------------------------------------------------------


def test_version_flag(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])

    assert excinfo.value.code == EXIT_OK
    assert __version__ in capsys.readouterr().out


def test_command_is_required(capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([])

    assert excinfo.value.code == EXIT_USAGE
    assert "usage:" in capsys.readouterr().err


def test_check_empty_directory_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    status = main(["check", str(tmp_path)])

    assert status == EXIT_USAGE
    assert "nothing to check" in capsys.readouterr().err
