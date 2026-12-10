"""One-call native builds for the Verity self-hosted driver.

:mod:`verity.native` owns the two halves a native build needs -- lowering a
module to a single C translation unit, and finding a host compiler and
invoking it.  The bootstrap pipeline composes those halves into two stages::

    stage one   frontend  --[lower + cc]-->  driver
    stage two   driver    --[lower + cc]-->  driver2

If the second binary checks its own source the driver has reproduced the
frontend, which is what "self-hosted" means for this project.

The composition is small but easy to get subtly wrong (the stage-two unit has
to be written somewhere the compiler can see ``verity_runtime.h``, a failed
driver invocation must surface the driver's own stderr, ...), so it lives here
instead of being repeated by every caller::

    from verity.toolchain import build_driver, build_stage_two

    driver = build_driver()                 # stage one
    second = build_stage_two(driver)        # stage two
    assert second.exists()

:func:`bootstrap` runs both stages in one directory and reports both paths,
which is what the ``verity driver`` command prints.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .native import (
    DRIVER_SOURCE,
    CProgram,
    HostCompiler,
    ToolchainError,
    build_program,
    compile_to_c,
    run_executable,
)

__all__ = [
    "DRIVER_SOURCE",
    "STAGE_ONE_NAME",
    "STAGE_TWO_NAME",
    "DriverBuild",
    "bootstrap",
    "build_driver",
    "build_stage_two",
    "driver_program",
    "driver_source_text",
    "stage_two_unit",
]

#: Name stem used for the stage-one executable.
STAGE_ONE_NAME = "driver"

#: Name stem used for the stage-two executable.
STAGE_TWO_NAME = "driver2"


def driver_source_text() -> str:
    """Return the Verity source of the self-hosted driver."""
    return DRIVER_SOURCE.read_text(encoding="utf-8")


def driver_program(*, version: str = __version__) -> CProgram:
    """Lower the driver source to C without touching a host compiler.

    This is the unit stage one builds; it is also the cheapest way to assert
    that ``driver.vty`` stays inside the subset the backend can lower.
    """
    return compile_to_c(
        driver_source_text(), path=str(DRIVER_SOURCE), version=version
    )


def build_driver(
    *,
    directory: str | Path | None = None,
    name: str = STAGE_ONE_NAME,
    compiler: HostCompiler | None = None,
    cc: str | None = None,
) -> Path:
    """Build ``driver.vty`` with the frontend and return the executable.

    Args:
        directory: Where to put the generated C and the binary.  Defaults to
            a fresh temporary directory.
        name: Stem of the generated files.
        compiler: A compiler from :func:`verity.native.discover_compiler`;
            discovered when omitted.
        cc: A compiler name or path; equivalent to ``--cc``/``VERITY_CC``.

    Raises:
        ToolchainError: No compiler is available, or the build failed.
    """
    return build_program(
        driver_program(),
        compiler=compiler,
        directory=directory,
        name=name,
        cc=cc,
    )


def stage_two_unit(
    driver: str | Path,
    *,
    directory: str | Path | None = None,
    name: str = STAGE_TWO_NAME,
) -> Path:
    """Ask ``driver`` to lower its own source to C and return the unit path.

    Args:
        driver: The stage-one executable built by :func:`build_driver`.
        directory: Where to write the unit.  Defaults to a temporary directory.
        name: Stem of the generated ``.c`` file.

    Raises:
        ToolchainError: The driver is missing, or it refused the source.
    """
    executable = Path(driver)
    if not executable.exists():
        raise ToolchainError(f"no driver executable at {executable}")
    target = (
        Path(directory)
        if directory is not None
        else Path(tempfile.mkdtemp(prefix="verity-stage-two-"))
    )
    target.mkdir(parents=True, exist_ok=True)
    unit = target.resolve() / f"{name}.c"
    if unit.exists():
        unit.unlink()
    completed = run_executable(
        executable,
        arguments=("compile", str(DRIVER_SOURCE), "-o", str(unit)),
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode != 0:
        raise ToolchainError(
            f"the stage-one driver failed with exit code {completed.returncode}",
            command=f"{executable} compile {DRIVER_SOURCE} -o {unit}",
            output=output.strip(),
        )
    if not unit.exists():
        raise ToolchainError(
            "the stage-one driver reported success but wrote no C unit",
            command=f"{executable} compile {DRIVER_SOURCE} -o {unit}",
        )
    return unit


def build_stage_two(
    driver: str | Path,
    *,
    directory: str | Path | None = None,
    name: str = STAGE_TWO_NAME,
    compiler: HostCompiler | None = None,
    cc: str | None = None,
) -> Path:
    """Let ``driver`` compile itself and build that unit into an executable.

    Args:
        driver: The stage-one executable built by :func:`build_driver`.
        directory: Where to put the unit and the binary.  Defaults to a
            temporary directory.
        name: Stem of the generated files.
        compiler: A compiler from :func:`verity.native.discover_compiler`;
            discovered when omitted.
        cc: A compiler name or path; equivalent to ``--cc``/``VERITY_CC``.

    Raises:
        ToolchainError: The driver refused the source, no compiler is
            available, or the build failed.
    """
    unit = stage_two_unit(driver, directory=directory, name=name)
    program = CProgram(
        source=unit.read_text(encoding="utf-8"), path=str(DRIVER_SOURCE)
    )
    return build_program(
        program,
        compiler=compiler,
        directory=unit.parent,
        name=name,
        cc=cc,
    )


@dataclass(frozen=True)
class DriverBuild:
    """Both stages of a bootstrap build.

    Attributes:
        stage_one: Executable the frontend lowered and built.
        stage_two: Executable the stage-one driver lowered and the host
            compiler built.
        directory: Directory that holds the units and both executables.
    """

    stage_one: Path
    stage_two: Path
    directory: Path

    def as_dict(self) -> dict:
        """Return a JSON-friendly representation of this build."""
        return {
            "stage_one": str(self.stage_one),
            "stage_two": str(self.stage_two),
            "directory": str(self.directory),
        }


def bootstrap(
    *,
    directory: str | Path | None = None,
    cc: str | None = None,
    compiler: HostCompiler | None = None,
) -> DriverBuild:
    """Build both stages of the self-hosted driver in one directory.

    Args:
        directory: Where to put both units and both executables.  Defaults to
            a temporary directory shared by the two stages.
        cc: A compiler name or path; equivalent to ``--cc``/``VERITY_CC``.
        compiler: A compiler from :func:`verity.native.discover_compiler`;
            discovered when omitted.

    Raises:
        ToolchainError: No compiler is available, or either stage failed.
    """
    target = (
        Path(directory)
        if directory is not None
        else Path(tempfile.mkdtemp(prefix="verity-bootstrap-"))
    )
    target.mkdir(parents=True, exist_ok=True)
    target = target.resolve()
    stage_one = build_driver(
        directory=target, name=STAGE_ONE_NAME, compiler=compiler, cc=cc
    )
    stage_two = build_stage_two(
        stage_one,
        directory=target,
        name=STAGE_TWO_NAME,
        compiler=compiler,
        cc=cc,
    )
    return DriverBuild(stage_one=stage_one, stage_two=stage_two, directory=target)
