"""Command line interface for the Verity bootstrap kernel.

The runner exposes these verbs:

``verity check``
    Type-check ``.vty``/``.py`` files (or directories, recursively) and report
    every :class:`verity.errors.Diagnostic`; exit code ``0`` means clean.
``verity compile``
    Check a module, lower it to Verity bytecode with :mod:`verity.compiler` and
    write the ``.vbc`` file next to the source. With ``--target c`` it lowers
    to C99 instead, and ``--build`` also invokes the host C compiler.
``verity run``
    Check a module and, when it verifies, execute it as ``__main__`` on the
    :mod:`verity.vm` stack machine. ``.vbc`` files run directly. With
    ``--target c`` the module is lowered to C, compiled and executed as a
    native binary instead.
``verity trace``
    Check a module, replay its top-level steps as a verified execution DAG and
    print the proof trace (including its SHA-256 fingerprint).
``verity fmt``
    Normalise the whitespace of source files with :mod:`verity.fmt` (``--check``
    and ``--diff`` report instead of writing).
``verity doc``
    Render a module's docstrings and signatures as Markdown with
    :mod:`verity.doc`.
``verity lsp``
    Serve the language server of :mod:`verity.lsp` over stdin/stdout; this is
    what the VS Code extension launches.
``verity driver``
    Build the self-hosted native driver with :mod:`verity.toolchain`
    (``--stage two`` lets the driver compile itself).

Exit codes: ``0`` success, ``1`` diagnostics/runtime failure, ``2`` usage error.
"""

from __future__ import annotations

import argparse
import builtins
import json
import sys
import traceback
from collections.abc import Sequence
from difflib import unified_diff
from pathlib import Path
from typing import Any

from . import __version__
from .adt import runtime_namespace
from .ast import VerityModule
from .checker import CheckResult, check_file
from .compiler import (
    BYTECODE_SUFFIX,
    bytecode_path,
    compile_result,
    load_code,
    save_code,
)
from .dag import RegisteredInvariant, State, TraceLog, audit_path, format_path
from .doc import document_file, render_markdown
from .errors import VerityError, VerityRuntimeError
from .fmt import format_source
from .opcodes import disassemble
from .vm import execute_code

__all__ = [
    "BYTECODE_SUFFIX",
    "C_SUFFIX",
    "EXIT_FAILURE",
    "EXIT_OK",
    "EXIT_USAGE",
    "SOURCE_SUFFIXES",
    "TARGETS",
    "TARGET_BYTECODE",
    "TARGET_C",
    "build_bytecode",
    "build_parser",
    "build_trace",
    "check_paths",
    "compile_native",
    "execute",
    "execute_bytecode",
    "gather_files",
    "is_ignored",
    "main",
    "module_namespace",
    "run_bytecode",
    "run_native",
    "trace_invariant",
]

#: Suffixes the runner treats as Verity source files.  Verity has exactly one
#: extension: ``.vty``.  A ``.py`` file is the seed's implementation, never a
#: Verity module, and ``.pp`` was a legacy spelling that no longer exists.
SOURCE_SUFFIXES = (".vty",)

#: Targets ``verity compile`` and ``verity run`` understand.
TARGET_BYTECODE = "bytecode"
TARGET_C = "c"
TARGETS = (TARGET_BYTECODE, TARGET_C)

#: Suffix of the C units the native backend emits.
C_SUFFIX = ".c"

#: Target used when ``verity check`` is called without arguments.
DEFAULT_TARGET = "."

#: Directories never scanned when a target is a directory.
SKIP_DIRECTORIES = frozenset(
    {"__pycache__", "build", "dist", "node_modules", "venv"}
)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


# ---------------------------------------------------------------------------
# Path handling
# ---------------------------------------------------------------------------


def is_ignored(path: Path, root: Path) -> bool:
    """``True`` when ``path`` lives in a hidden or generated directory."""
    for part in path.relative_to(root).parts:
        if part.startswith(".") or part in SKIP_DIRECTORIES:
            return True
    return False


def gather_files(targets: Sequence[str]) -> tuple[list[Path], list[str]]:
    """Resolve CLI ``targets`` into checkable files and missing paths.

    Directories are scanned recursively for :data:`SOURCE_SUFFIXES`, skipping
    hidden and generated directories; the result keeps the order in which
    targets were given and never yields duplicates.
    """
    files: list[Path] = []
    missing: list[str] = []
    seen: set = set()

    for raw in targets:
        target = Path(raw)
        if target.is_dir():
            for candidate in sorted(target.rglob("*")):
                if not candidate.is_file():
                    continue
                if candidate.suffix not in SOURCE_SUFFIXES:
                    continue
                if is_ignored(candidate, target):
                    continue
                key = str(candidate.resolve())
                if key not in seen:
                    seen.add(key)
                    files.append(candidate)
        elif target.is_file():
            key = str(target.resolve())
            if key not in seen:
                seen.add(key)
                files.append(target)
        else:
            missing.append(raw)

    return files, missing


def check_paths(
    targets: Sequence[str],
) -> tuple[list[CheckResult], list[str]]:
    """Check every file reachable from ``targets``."""
    files, missing = gather_files(targets)
    results = [check_file(path) for path in files]
    return results, missing


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------


def _emit_check(
    results: Sequence[CheckResult], *, as_json: bool, quiet: bool
) -> int:
    """Print check results and return the matching exit code."""
    failures = sum(len(result.errors) for result in results)
    warnings = sum(len(result.warnings) for result in results)
    ok = failures == 0

    if as_json:
        payload = {
            "ok": ok,
            "errors": failures,
            "warnings": warnings,
            "files": [result.as_dict() for result in results],
        }
        print(json.dumps(payload, indent=2, default=str))
        return EXIT_OK if ok else EXIT_FAILURE

    if not quiet:
        for result in results:
            for diagnostic in result.diagnostics:
                stream = sys.stderr if diagnostic.severity == "error" else sys.stdout
                print(str(diagnostic), file=stream)

    summary = (
        f"checked {len(results)} file(s): "
        f"{failures} error(s), {warnings} warning(s)"
    )
    print(summary, file=sys.stderr if not ok else sys.stdout)

    return EXIT_OK if ok else EXIT_FAILURE


def _load(path: str) -> CheckResult | None:
    """Check one file, printing (and returning ``None`` for) unreadable paths."""
    try:
        return check_file(path)
    except VerityRuntimeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return None


def _gate(result: CheckResult) -> bool:
    """Print the diagnostics of ``result`` and report whether it may run."""
    if result.ok:
        return True
    for diagnostic in result.errors:
        print(str(diagnostic), file=sys.stderr)
    print(
        f"verity: {len(result.errors)} error(s) in {result.path}; refusing to run",
        file=sys.stderr,
    )
    return False


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def module_namespace(path: str) -> dict[str, Any]:
    """Return the namespace a module runs in, as ``__main__``.

    Phase 1.5 names (``Option``, ``Some``, ``verification_scope``, …) are part of
    the language, so a verified program never imports them itself.
    """
    namespace: dict[str, Any] = {
        "__name__": "__main__",
        "__file__": path,
        "__doc__": None,
        "__package__": None,
        "__builtins__": builtins,
    }
    namespace.update(runtime_namespace())
    return namespace


def execute_bytecode(code: Any, *, path: str = "<bytecode>") -> int:
    """Run a compiled code object as ``__main__`` and return its exit code."""
    try:
        execute_code(code, namespace=module_namespace(path), path=path)
    except SystemExit as exc:
        status = exc.code
        if status is None:
            return EXIT_OK
        if isinstance(status, int):
            return status
        print(status, file=sys.stderr)
        return EXIT_FAILURE
    except VerityError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    except BaseException:
        traceback.print_exc()
        return EXIT_FAILURE
    return EXIT_OK


def execute(result: CheckResult) -> int:
    """Compile and execute a verified module as ``__main__``.

    Returns:
        The module's exit code: ``0`` on success, the ``SystemExit`` payload when
        the module exits explicitly, and :data:`EXIT_FAILURE` on any error.
    """
    try:
        code = compile_result(result)
    except VerityRuntimeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    return execute_bytecode(code, path=result.path)


def run_bytecode(path: Any) -> int:
    """Load a ``.vbc`` file and execute it."""
    try:
        code = load_code(path)
    except VerityRuntimeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_USAGE
    return execute_bytecode(code, path=str(path))


def build_bytecode(result: CheckResult, *, output: str | None = None) -> Path:
    """Compile ``result`` into ``.vbc`` bytecode and return the written path.

    The file is written next to the source unless ``output`` says otherwise.
    """
    code = compile_result(result)
    target = Path(output) if output else bytecode_path(result.path)
    return save_code(code, target)


# ---------------------------------------------------------------------------
# Native target
# ---------------------------------------------------------------------------


def compile_native(
    result: CheckResult, *, output: str | Path | None = None
) -> tuple[Any, Path]:
    """Lower ``result`` to C and write it, returning the program and its path.

    Args:
        result: The verified module.
        output: Destination of the ``.c`` file (default: beside the source).

    Raises:
        NativeError: The module uses a construct the backend cannot represent.
    """
    from .native import compile_result_to_c

    program = compile_result_to_c(result)
    destination = (
        Path(output) if output else Path(result.path).with_suffix(C_SUFFIX)
    )
    written = program.write(destination)
    return program, written


def run_native(
    result: CheckResult,
    *,
    cc: str | None = None,
    emit_c: str | Path | None = None,
) -> int:
    """Lower, build and execute ``result`` natively; return the exit code.

    Args:
        result: The verified module.
        cc: Compiler name or path, overriding discovery.
        emit_c: Keep the generated C at this path and build beside it.

    The executable is deleted with its temporary directory unless ``emit_c``
    names a location, in which case the build artefacts stay next to it.
    """
    from .native import (
        NativeError,
        ToolchainError,
        build_program,
        compile_result_to_c,
        run_executable,
    )

    try:
        if emit_c is None:
            program, written, name = compile_result_to_c(result), None, "program"
        else:
            program, written = compile_native(result, output=emit_c)
            name = written.stem
            print(f"wrote {written}", file=sys.stderr)
        executable = build_program(
            program,
            directory=written.parent if written is not None else None,
            name=name,
            cc=cc,
        )
    except NativeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    except ToolchainError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        if exc.output:
            print(exc.output, file=sys.stderr)
        return EXIT_FAILURE
    completed = run_executable(executable, capture=False)
    return int(completed.returncode)


# ---------------------------------------------------------------------------
# Verification traces
# ---------------------------------------------------------------------------


def trace_invariant() -> RegisteredInvariant:
    """The structural invariant every step of a module trace must satisfy."""

    def numbered(state: State) -> bool:
        data = state.data
        return (
            isinstance(data, dict)
            and isinstance(data.get("step"), int)
            and data["step"] >= 0
            and isinstance(data.get("op"), str)
        )

    return RegisteredInvariant(
        name="trace_steps",
        fn=numbered,
        reason="every trace step carries a non-negative index and an op name",
    )


def build_trace(result: CheckResult) -> tuple[State, TraceLog]:
    """Replay the top-level steps of ``result`` as a verified execution DAG.

    The root is the ``init`` state; every module-level statement appends a node
    named after its AST kind, and the goal records the inferred interface.  The
    returned log is the tamper-evident proof of that ordering.
    """
    module = VerityModule.parse(result.source, path=result.path)
    state = State(
        {"step": 0, "op": "init", "line": 0, "path": result.path}, op="init"
    )
    for index, statement in enumerate(module.body, start=1):
        op = type(statement).__name__.lower()
        state = State(
            {
                "step": index,
                "op": op,
                "line": getattr(statement, "lineno", 0),
                "path": result.path,
            },
            prev=state,
            op=op,
        )
    goal = State(
        {
            "step": len(module.body) + 1,
            "op": "module",
            "line": 0,
            "interface": result.interface.as_dict(),
        },
        prev=state,
        op="module",
    )
    return goal, TraceLog.of(goal, path=result.path)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _cmd_check(args: argparse.Namespace) -> int:
    targets = list(args.targets) or [DEFAULT_TARGET]
    results, missing = check_paths(targets)
    for raw in missing:
        print(f"verity: no such file or directory: {raw}", file=sys.stderr)
    if not results:
        if not missing:
            print(f"verity: nothing to check in {', '.join(targets)}", file=sys.stderr)
        return EXIT_USAGE
    status = _emit_check(results, as_json=args.as_json, quiet=args.quiet)
    return EXIT_USAGE if missing else status


def _cmd_run(args: argparse.Namespace) -> int:
    path = Path(args.path)
    if args.emit_c and args.target != TARGET_C:
        print("verity: --emit-c needs --target c", file=sys.stderr)
        return EXIT_USAGE
    if args.target == TARGET_C:
        if path.suffix == BYTECODE_SUFFIX:
            print(
                "verity: --target c needs Verity source, not bytecode",
                file=sys.stderr,
            )
            return EXIT_USAGE
        result = _load(args.path)
        if result is None:
            return EXIT_USAGE
        if not args.no_check and not _gate(result):
            return EXIT_FAILURE
        return run_native(result, cc=args.cc, emit_c=args.emit_c)
    if path.suffix == BYTECODE_SUFFIX:
        return run_bytecode(path)
    result = _load(args.path)
    if result is None:
        return EXIT_USAGE
    if not args.no_check and not _gate(result):
        return EXIT_FAILURE
    return execute(result)


def _cmd_compile(args: argparse.Namespace) -> int:
    if args.build and args.target != TARGET_C:
        print("verity: --build needs --target c", file=sys.stderr)
        return EXIT_USAGE
    result = _load(args.path)
    if result is None:
        return EXIT_USAGE
    if not args.no_check and not _gate(result):
        return EXIT_FAILURE
    if args.target == TARGET_C:
        return _compile_to_c(args, result)
    try:
        code = compile_result(result)
    except VerityRuntimeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    if args.disassemble:
        print(disassemble(code))
        return EXIT_OK
    try:
        target = save_code(
            code, Path(args.output) if args.output else bytecode_path(result.path)
        )
    except VerityRuntimeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"wrote {target}")
    return EXIT_OK


def _compile_to_c(args: argparse.Namespace, result: CheckResult) -> int:
    """``verity compile --target c``: write the unit, optionally build it."""
    from .native import NativeError, ToolchainError, build_program

    if args.disassemble:
        print("verity: --disassemble needs --target bytecode", file=sys.stderr)
        return EXIT_USAGE
    try:
        program, written = compile_native(result, output=args.output)
    except NativeError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    except OSError as exc:
        print(f"verity: cannot write C output: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"wrote {written}")
    if not args.build:
        return EXIT_OK
    try:
        executable = build_program(
            program, directory=written.parent, name=written.stem, cc=args.cc
        )
    except ToolchainError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        if exc.output:
            print(exc.output, file=sys.stderr)
        return EXIT_FAILURE
    print(f"wrote {executable}")
    return EXIT_OK


def _cmd_trace(args: argparse.Namespace) -> int:
    result = _load(args.path)
    if result is None:
        return EXIT_USAGE
    if not args.no_check and not _gate(result):
        return EXIT_FAILURE

    goal, log = build_trace(result)
    report = audit_path(goal, path=result.path, invariants=(trace_invariant(),))

    if args.as_json:
        payload = {"trace": log.as_dict(), "report": report.as_dict()}
        print(json.dumps(payload, indent=2, default=str))
        return EXIT_OK if report.ok else EXIT_FAILURE

    print(format_path(goal))
    for failure in report.failures:
        print(f"verity: {failure}", file=sys.stderr)
    print(report.summary())
    print(f"trace digest {log.short_digest} ({len(log)} state(s))")
    return EXIT_OK if report.ok else EXIT_FAILURE


def _cmd_fmt(args: argparse.Namespace) -> int:
    """``verity fmt``: normalise whitespace, or report what would change."""
    targets = list(args.targets) or [DEFAULT_TARGET]
    files, missing = gather_files(targets)
    for raw in missing:
        print(f"verity: no such file or directory: {raw}", file=sys.stderr)
    if not files:
        if not missing:
            print(
                f"verity: nothing to format in {', '.join(targets)}", file=sys.stderr
            )
        return EXIT_USAGE

    read_failures = 0
    changed = 0
    for path in files:
        try:
            original = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            print(
                f"verity: cannot read {path}: {exc.strerror or exc}", file=sys.stderr
            )
            read_failures += 1
            continue
        formatted = format_source(original)
        if formatted == original:
            continue
        changed += 1
        if args.diff:
            if not args.quiet:
                diff = unified_diff(
                    original.splitlines(),
                    formatted.splitlines(),
                    fromfile=str(path),
                    tofile=f"{path} (formatted)",
                    lineterm="",
                )
                print("\n".join(diff))
            continue
        if args.check:
            if not args.quiet:
                print(path)
            continue
        try:
            path.write_text(formatted, encoding="utf-8", newline="\n")
        except OSError as exc:
            print(
                f"verity: cannot write {path}: {exc.strerror or exc}", file=sys.stderr
            )
            read_failures += 1
            continue
        if not args.quiet:
            print(f"formatted {path}")

    if args.check or args.diff:
        print(f"{changed} of {len(files)} file(s) would be reformatted")
        status = EXIT_FAILURE if changed else EXIT_OK
    else:
        print(f"formatted {changed} of {len(files)} file(s)")
        status = EXIT_OK
    return EXIT_USAGE if missing or read_failures else status


def _cmd_doc(args: argparse.Namespace) -> int:
    """``verity doc``: render signatures and docstrings as Markdown."""
    targets = list(args.targets) or [DEFAULT_TARGET]
    if args.output and len(targets) != 1:
        print("verity: -o needs exactly one target", file=sys.stderr)
        return EXIT_USAGE
    files, missing = gather_files(targets)
    for raw in missing:
        print(f"verity: no such file or directory: {raw}", file=sys.stderr)
    if not files:
        if not missing:
            print(
                f"verity: nothing to document in {', '.join(targets)}",
                file=sys.stderr,
            )
        return EXIT_USAGE

    documents = []
    failures = 0
    for path in files:
        try:
            documents.append(document_file(path))
        except VerityError as exc:
            print(f"verity: {exc}", file=sys.stderr)
            failures += 1

    if args.as_json:
        payload = {"modules": [module.as_dict() for module in documents]}
        text = json.dumps(payload, indent=2, default=str) + "\n"
    else:
        text = "\n\n---\n\n".join(
            render_markdown(module) for module in documents
        )

    if args.output:
        destination = Path(args.output)
        try:
            destination.write_text(text, encoding="utf-8", newline="\n")
        except OSError as exc:
            print(
                f"verity: cannot write {destination}: {exc.strerror or exc}",
                file=sys.stderr,
            )
            return EXIT_FAILURE
        print(f"wrote {destination}")
    else:
        print(text, end="")

    return EXIT_USAGE if missing else (EXIT_FAILURE if failures else EXIT_OK)


def _cmd_lsp(args: argparse.Namespace) -> int:
    """``verity lsp``: serve the language server on stdin/stdout."""
    from .lsp import serve_stdio

    return serve_stdio(root=args.root)


def _cmd_driver(args: argparse.Namespace) -> int:
    """``verity driver``: build the self-hosted driver (one or both stages)."""
    from .native import ToolchainError
    from .toolchain import bootstrap, build_driver, build_stage_two

    try:
        if args.stage == "one":
            executable = build_driver(directory=args.output, cc=args.cc)
            result = {"stage_one": str(executable)}
        elif args.stage == "two":
            if not args.driver:
                print("verity: --stage two needs --driver PATH", file=sys.stderr)
                return EXIT_USAGE
            result = {
                "stage_one": str(args.driver),
                "stage_two": str(
                    build_stage_two(args.driver, directory=args.output, cc=args.cc)
                ),
            }
        else:
            result = bootstrap(directory=args.output, cc=args.cc).as_dict()
    except ToolchainError as exc:
        print(f"verity: {exc}", file=sys.stderr)
        if exc.output:
            print(exc.output, file=sys.stderr)
        return EXIT_FAILURE

    if args.as_json:
        print(json.dumps(result, indent=2))
        return EXIT_OK
    for name, value in result.items():
        print(f"{name}: {value}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Build the ``verity`` argument parser."""
    parser = argparse.ArgumentParser(
        prog="verity",
        description="Verity language toolchain: check, compile, run, trace, format, document.",
    )
    parser.add_argument(
        "--version", action="version", version=f"verity {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    check = subparsers.add_parser("check", help="type check Verity sources")
    check.add_argument(
        "targets", nargs="*", help="files or directories (default: current dir)"
    )
    check.add_argument(
        "--json", action="store_true", dest="as_json", help="machine readable output"
    )
    check.add_argument(
        "--quiet", action="store_true", help="suppress diagnostics, keep the summary"
    )
    check.set_defaults(handler=_cmd_check)

    compile_parser = subparsers.add_parser(
        "compile", help="check then compile a Verity module to .vbc bytecode"
    )
    compile_parser.add_argument(
        "path", help="module to compile"
    )
    compile_parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="destination (default: next to the source)",
    )
    compile_parser.add_argument(
        "--target",
        choices=TARGETS,
        default=TARGET_BYTECODE,
        help="lowering target (default: bytecode)",
    )
    compile_parser.add_argument(
        "--build",
        action="store_true",
        help="with --target c, also compile the unit with the host C compiler",
    )
    compile_parser.add_argument(
        "--cc",
        default=None,
        help="C compiler to use with --build (default: discovered)",
    )
    compile_parser.add_argument(
        "--no-check", action="store_true", help="skip type checking before compiling"
    )
    compile_parser.add_argument(
        "--disassemble",
        action="store_true",
        help="print the bytecode listing instead of writing the file",
    )
    compile_parser.set_defaults(handler=_cmd_compile)

    run = subparsers.add_parser("run", help="check then execute a Verity module")
    run.add_argument("path", help="module (.vty/.py) or bytecode (.vbc) to run")
    run.add_argument(
        "--target",
        choices=TARGETS,
        default=TARGET_BYTECODE,
        help="execution engine (default: bytecode virtual machine)",
    )
    run.add_argument(
        "--cc",
        default=None,
        help="C compiler to use with --target c (default: discovered)",
    )
    run.add_argument(
        "--emit-c",
        default=None,
        dest="emit_c",
        help="with --target c, keep the generated C at this path",
    )
    run.add_argument(
        "--no-check", action="store_true", help="skip type checking before running"
    )
    run.set_defaults(handler=_cmd_run)

    trace = subparsers.add_parser(
        "trace", help="emit a verified execution trace for a module"
    )
    trace.add_argument("path", help="module to trace")
    trace.add_argument(
        "--json", action="store_true", dest="as_json", help="machine readable output"
    )
    trace.add_argument(
        "--no-check", action="store_true", help="skip type checking before tracing"
    )
    trace.set_defaults(handler=_cmd_trace)

    fmt = subparsers.add_parser(
        "fmt", help="normalise the whitespace of Verity sources"
    )
    fmt.add_argument(
        "targets", nargs="*", help="files or directories (default: current dir)"
    )
    fmt.add_argument(
        "--check",
        action="store_true",
        help="report the files that would change instead of writing them",
    )
    fmt.add_argument(
        "--diff",
        action="store_true",
        help="print a unified diff instead of writing (implies --check)",
    )
    fmt.add_argument(
        "--quiet", action="store_true", help="suppress per-file output"
    )
    fmt.set_defaults(handler=_cmd_fmt)

    doc = subparsers.add_parser(
        "doc", help="render module documentation as Markdown"
    )
    doc.add_argument(
        "targets", nargs="*", help="files or directories (default: current dir)"
    )
    doc.add_argument(
        "--json", action="store_true", dest="as_json", help="machine readable output"
    )
    doc.add_argument(
        "-o",
        "--output",
        default=None,
        help="write the rendered documentation to this file",
    )
    doc.set_defaults(handler=_cmd_doc)

    lsp = subparsers.add_parser(
        "lsp", help="serve the Verity language server on stdin/stdout"
    )
    lsp.add_argument(
        "--root", default=None, help="workspace root to advertise to clients"
    )
    lsp.set_defaults(handler=_cmd_lsp)

    driver = subparsers.add_parser(
        "driver", help="build the self-hosted native driver"
    )
    driver.add_argument(
        "--stage",
        choices=("one", "two", "all"),
        default="one",
        help="bootstrap stage to build (default: one)",
    )
    driver.add_argument(
        "--driver",
        default=None,
        help="stage-one executable to use with --stage two",
    )
    driver.add_argument(
        "-o",
        "--output",
        default=None,
        help="directory for the generated C and the binaries",
    )
    driver.add_argument(
        "--cc", default=None, help="C compiler to use (default: discovered)"
    )
    driver.add_argument(
        "--json", action="store_true", dest="as_json", help="machine readable output"
    )
    driver.set_defaults(handler=_cmd_driver)

    return parser


def _tolerate_unencodable_output() -> None:
    """Never fail because a console cannot encode a docstring or diagnostic.

    Windows consoles still default to a legacy code page (cp1252 in many
    locales), and ``verity doc`` prints whatever a module's docstrings contain.
    Replacing the few characters the stream cannot encode keeps the command
    useful instead of turning it into a ``UnicodeEncodeError`` traceback.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except (OSError, ValueError):  # pragma: no cover - exotic streams
            continue


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return the process exit code."""
    _tolerate_unencodable_output()
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:  # pragma: no cover - argparse enforces a subcommand
        parser.print_usage(sys.stderr)
        return EXIT_USAGE
    return int(handler(args))
