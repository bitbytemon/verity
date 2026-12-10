"""The native backend: lower a verified Verity module to C99 and build it.

Two layers live here:

* :mod:`verity.native.codegen_c` turns the verified AST into one self-contained C
  translation unit plus ``verity_runtime.h``;
* :mod:`verity.native.toolchain` finds a host C compiler and turns that unit into
  an executable.

The public surface stays small on purpose::

    from verity.native import compile_to_c, build

    program = compile_to_c(source, path="hello.vty")
    executable = build(program)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from verity._paths import source_file

from .codegen_c import (
    RUNTIME_HEADER,
    CBackend,
    CProgram,
    compile_module_to_c,
    compile_result_to_c,
    compile_source_to_c,
    write_runtime_header,
)
from .model import (
    ADT_MEMBERS,
    SCALAR_CTYPES,
    AdtRegistry,
    NativeError,
    RecordField,
    RecordRegistry,
    RecordType,
    c_name,
    ctype,
    is_native_type,
    mangle,
    native_type,
    zero_expression,
)
from .toolchain import (
    CANDIDATES,
    HostCompiler,
    ToolchainError,
    build_program,
    discover_compiler,
    run_executable,
)

#: Verity source of the self-hosted driver, which this backend compiles itself.
DRIVER_SOURCE = source_file("driver", "driver.vty")

__all__ = [
    "ADT_MEMBERS",
    "CANDIDATES",
    "DRIVER_SOURCE",
    "RUNTIME_HEADER",
    "SCALAR_CTYPES",
    "AdtRegistry",
    "CBackend",
    "CProgram",
    "HostCompiler",
    "NativeError",
    "RecordField",
    "RecordRegistry",
    "RecordType",
    "ToolchainError",
    "build",
    "build_program",
    "c_name",
    "compile_module_to_c",
    "compile_result_to_c",
    "compile_source_to_c",
    "compile_to_c",
    "ctype",
    "discover_compiler",
    "is_native_type",
    "mangle",
    "native_type",
    "run_executable",
    "write_runtime_header",
    "zero_expression",
]


def compile_to_c(source: Any, *, path: str = "<string>", version: str = "") -> CProgram:
    """Lower a module to C, accepting either source text or a check result.

    Args:
        source: Verity source text, or a ``CheckResult`` from the checker.
        path: Module path, used in the generated banner and error messages.
        version: Version string recorded in the banner.

    Raises:
        NativeError: The module uses a construct the backend cannot represent.
    """
    if isinstance(source, str):
        return compile_source_to_c(source, path=path, version=version)
    return compile_result_to_c(source, version=version)


def build(
    program: CProgram,
    *,
    directory: str | Path | None = None,
    name: str = "program",
    cc: str | None = None,
) -> Path:
    """Compile a generated unit into an executable and return its path."""
    return build_program(program, directory=directory, name=name, cc=cc)
