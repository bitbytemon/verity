"""Find a host C compiler and turn a generated unit into an executable.

The native backend emits one ``.c`` file that includes ``verity_runtime.h`` and
nothing else, so "building" is only: copy the header beside the source, invoke
the host compiler, and run the result.  This module owns the boring parts of
that -- discovery, platform-specific command lines, and readable failure
messages:

* ``cc``, ``gcc``, ``clang``, ``cl``, ``tcc`` and ``zig`` are tried, in that
  order, on ``PATH``;
* ``VERITY_CC`` (or an explicit ``--cc``) wins over discovery;
* MSVC is usually not on ``PATH`` at all, so ``VsDevCmd.bat`` is located through
  ``vswhere``/the standard install roots and a tiny batch file is generated to
  enter the developer environment;
* when no compiler is installed, :func:`discover_compiler` returns ``None`` so
  callers can skip cleanly instead of failing.

A build never reuses state: the source, header and executable all live in the
directory the caller names (a temporary directory for ``verity run --target c``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from ..errors import VerityRuntimeError
from .codegen_c import CProgram

__all__ = [
    "CANDIDATES",
    "HostCompiler",
    "ToolchainError",
    "build_program",
    "discover_compiler",
    "run_executable",
]

#: Compiler drivers tried during discovery, in priority order.
CANDIDATES = ("cc", "gcc", "clang", "tcc", "zig")

#: Compiler families, which decide the command line shape.
GNU = "gnu"
MSVC = "msvc"
TINY = "tiny"
ZIG = "zig"


class ToolchainError(VerityRuntimeError):
    """Raised when no compiler is usable or a build fails.

    Attributes:
        command: The command line that failed, when one was run.
        output: Combined compiler output, when there is any.
    """

    def __init__(
        self,
        message: str,
        *,
        command: str | None = None,
        output: str = "",
        phase: str = "native",
    ) -> None:
        super().__init__(message, phase=phase)
        self.command = command
        self.output = output


@dataclass(frozen=True)
class HostCompiler:
    """One usable C compiler driver.

    Attributes:
        name: The driver name, as reported to the user (``gcc``, ``cl``, ...).
        path: Absolute path of the driver, when it is directly runnable.
        family: The command-line family (:data:`GNU`, :data:`MSVC`,
            :data:`TINY` or :data:`ZIG`).
        environment_script: ``VsDevCmd.bat`` to enter before running ``cl``.
    """

    name: str
    family: str
    path: str | None = None
    environment_script: Path | None = None

    @property
    def label(self) -> str:
        """A short human readable description."""
        if self.path is not None:
            return f"{self.name} ({self.path})"
        return f"{self.name} (developer prompt)"

    def arguments(self, source: str, executable: str) -> list[str]:
        """Return the driver arguments (everything after the driver itself)."""
        if self.family == ZIG:
            return ["cc", "-std=c11", "-O2", "-o", executable, source]
        if self.family == TINY:
            return ["-o", executable, source]
        if self.family == MSVC:
            return [
                "/nologo",
                "/std:c11",
                "/W3",
                "/O2",
                source,
                f"/Fe:{executable}",
            ]
        return ["-std=c11", "-O2", "-o", executable, source, "-lm"]


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _which(name: str) -> str | None:
    """Return the absolute path of ``name`` if it is executable, else ``None``."""
    return shutil.which(name)


def _family_for(name: str) -> str:
    """Map a driver executable name to its command-line family."""
    stem = Path(name).stem.lower()
    if stem in {"cl", "clang-cl"}:
        return MSVC
    if stem in {"tcc"}:
        return TINY
    if stem in {"zig"}:
        return ZIG
    return GNU


def _vsdevcmd_candidates() -> list[Path]:
    """Return plausible ``VsDevCmd.bat`` locations, best first."""
    roots = [
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
    ]
    found: list[Path] = []

    vswhere = Path(roots[0]) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if vswhere.exists():
        try:
            completed = subprocess.run(
                [
                    str(vswhere),
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:  # pragma: no cover - unreadable installer
            completed = None
        if completed is not None and completed.returncode == 0:
            install = completed.stdout.strip().splitlines()
            if install:
                found.append(
                    Path(install[0].strip())
                    / "Common7"
                    / "Tools"
                    / "VsDevCmd.bat"
                )

    for root in roots:
        base = Path(root) / "Microsoft Visual Studio"
        for year in ("2022", "2019", "2017"):
            for edition in ("Enterprise", "Professional", "Community", "BuildTools"):
                found.append(
                    base / year / edition / "Common7" / "Tools" / "VsDevCmd.bat"
                )
    return [item for item in found if item.exists()]


def _find_vsdevcmd() -> Path | None:
    """Return an existing ``VsDevCmd.bat``, honouring ``VERITY_VSDEVCMD``."""
    override = os.environ.get("VERITY_VSDEVCMD")
    if override:
        candidate = Path(override)
        if candidate.exists():
            return candidate
    candidates = _vsdevcmd_candidates()
    return candidates[0] if candidates else None


def _compiler_for(path: str) -> HostCompiler:
    """Describe the driver at ``path``."""
    name = Path(path).stem
    family = _family_for(name)
    script = _find_vsdevcmd() if family == MSVC else None
    return HostCompiler(name=name, family=family, path=path, environment_script=script)


def discover_compiler(override: str | None = None) -> HostCompiler | None:
    """Return a usable compiler, or ``None`` when the host has none.

    Args:
        override: An explicit driver path or name (``--cc``); when given it is
            trusted, so an unusable value raises :class:`ToolchainError` instead
            of silently falling back to discovery.

    The ``VERITY_CC`` environment variable is consulted before discovery but after
    ``override``.
    """
    requested = override or os.environ.get("VERITY_CC") or ""
    if requested:
        resolved = _which(requested)
        if resolved is None and Path(requested).exists():
            resolved = str(Path(requested).resolve())
        if resolved is None:
            raise ToolchainError(f"cannot find C compiler {requested!r}")
        return _compiler_for(resolved)

    for candidate in CANDIDATES:
        resolved = _which(candidate)
        if resolved is not None:
            return _compiler_for(resolved)

    # ``cl.exe`` is rarely on PATH: it lives inside the developer environment.
    script = _find_vsdevcmd()
    if script is not None:
        return HostCompiler(
            name="cl", family=MSVC, path=None, environment_script=script
        )
    return None


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def _quote(argument: str) -> str:
    """Quote one argument for a ``cmd.exe`` command line."""
    return f'"{argument}"' if " " in argument else argument


def _executable_suffix() -> str:
    """Return the platform's executable suffix."""
    return ".exe" if os.name == "nt" else ""


def _msvc_script(
    compiler: HostCompiler, source: Path, executable: Path, directory: Path
) -> str:
    """Return the body of a batch file that builds one unit with ``cl``."""
    lines = ["@echo off", "setlocal"]
    if compiler.environment_script is not None:
        lines.append(
            f"call {_quote(str(compiler.environment_script))} "
            "-arch=amd64 -host_arch=amd64 >nul"
        )
        lines.append("if errorlevel 1 exit /b 1")
    arguments = compiler.arguments(str(source), str(executable))
    object_file = directory / (executable.stem + ".obj")
    lines.append(
        " ".join([_quote("cl"), *(_quote(item) for item in arguments)])
        + f" /Fo:{_quote(str(object_file))}"
    )
    return "\n".join(lines) + "\n"


def _invocation(
    compiler: HostCompiler, source: Path, executable: Path, directory: Path
) -> list[str]:
    """Return the command line that builds ``source`` into ``executable``."""
    if compiler.family == MSVC and compiler.path is None:
        script = directory / "build.bat"
        script.write_text(
            _msvc_script(compiler, source, executable, directory), encoding="utf-8"
        )
        return ["cmd", "/c", str(script)]
    driver = compiler.path or compiler.name
    return [driver, *compiler.arguments(str(source), str(executable))]


def build_program(
    program: CProgram,
    *,
    compiler: HostCompiler | None = None,
    directory: str | Path | None = None,
    name: str = "program",
    cc: str | None = None,
) -> Path:
    """Compile ``program`` and return the path of the executable.

    Args:
        program: The generated unit to build.
        compiler: A compiler from :func:`discover_compiler`; discovered when
            omitted.
        directory: Where to put the source, header, objects and executable.
            Defaults to a fresh temporary directory.
        name: Stem of the generated files.
        cc: A compiler name or path; equivalent to passing ``--cc``.

    Raises:
        ToolchainError: No compiler is available, or the build failed.
    """
    host = compiler or discover_compiler(cc)
    if host is None:
        raise ToolchainError(
            "no C compiler found; install gcc, clang, tcc or the MSVC build "
            "tools, or point VERITY_CC at a driver"
        )
    target = Path(directory) if directory is not None else Path(
        tempfile.mkdtemp(prefix="verity-native-")
    )
    target.mkdir(parents=True, exist_ok=True)
    target = target.resolve()
    source = program.write(target / f"{name}.c")
    executable = target / f"{name}{_executable_suffix()}"
    if executable.exists():
        executable.unlink()
    argv = _invocation(host, source, executable, target)
    try:
        completed = subprocess.run(
            argv, cwd=str(target), capture_output=True, text=True, check=False
        )
    except OSError as exc:
        raise ToolchainError(f"cannot run {host.name}: {exc}") from exc
    if completed.returncode != 0:
        output = (completed.stdout or "") + (completed.stderr or "")
        raise ToolchainError(
            f"{host.name} failed with exit code {completed.returncode}",
            command=subprocess.list2cmdline(argv),
            output=output.strip(),
        )
    if not executable.exists():
        raise ToolchainError(
            f"{host.name} reported success but produced no executable",
            command=subprocess.list2cmdline(argv),
        )
    return executable


def run_executable(
    executable: str | Path,
    *,
    arguments: tuple[str, ...] = (),
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a built executable and return the completed process.

    Args:
        executable: Path of the program to run.
        arguments: Command-line arguments to forward.
        capture: Capture stdout/stderr instead of inheriting the terminal.
    """
    argv = [str(executable), *arguments]
    try:
        return subprocess.run(
            argv, capture_output=capture, text=True, check=False
        )
    except OSError as exc:
        raise ToolchainError(f"cannot run {executable}: {exc}") from exc
