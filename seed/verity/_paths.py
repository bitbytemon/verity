"""Locate the Verity sources the seed kernel drives.

The Verity sources are not Python modules: nothing imports them, the seed *reads*
them.  They are compiled by :mod:`verity.compiler`, executed on :class:`verity.vm.VerityVM`
or handed to a C compiler, so they live in their own tree instead of inside the
package::

    src/frontend/   ast.vty, checker.vty, compiler.vty, frontend.vty
    src/driver/     driver.vty
    src/runtime/    verity_runtime.h

That tree sits at the repository root, one level above ``seed/``, so every path
is resolved from the repository rather than from ``__file__`` -- the package
moved once already and must not need editing again.  A wheel that ships the
sources anyway keeps working because the lookup also accepts ``<package>/src``.

Set :data:`SOURCE_ROOT_ENV` to point at the tree explicitly, which is what an
installed package without the repository around it needs::

    VERITY_SOURCE_ROOT=/opt/verity/src verity check demo.vty
"""

from __future__ import annotations

import os
from pathlib import Path

from .errors import VerityRuntimeError

__all__ = [
    "SOURCE_DIRECTORY",
    "SOURCE_ROOT_ENV",
    "source_file",
    "source_root",
]

#: Environment variable that overrides discovery.
SOURCE_ROOT_ENV = "VERITY_SOURCE_ROOT"

#: Name of the directory that holds the Verity sources, inside the repository.
SOURCE_DIRECTORY = "src"

#: Subdirectory whose presence identifies a directory as the source root.
MARKER = "frontend"


def _candidates() -> tuple[Path, ...]:
    """Return the directories :func:`source_root` will try, in order."""
    override = os.environ.get(SOURCE_ROOT_ENV)
    if override:
        return (Path(override),)
    location = Path(__file__).resolve()
    return tuple(parent / SOURCE_DIRECTORY for parent in location.parents)


def source_root() -> Path:
    """Return the directory that holds the Verity sources.

    Returns:
        The first candidate that contains :data:`MARKER`, so ``src`` in a
        checkout and the bundled copy in an installed package both resolve.

    Raises:
        VerityRuntimeError: No candidate looks like the source tree; the message
            names :data:`SOURCE_ROOT_ENV` because that is the way out.
    """
    tried = _candidates()
    for candidate in tried:
        if (candidate / MARKER).is_dir():
            return candidate
    raise VerityRuntimeError(
        f"cannot find the Verity sources; set {SOURCE_ROOT_ENV} to the directory "
        f"that holds {SOURCE_DIRECTORY}/ (tried: "
        + ", ".join(str(candidate) for candidate in tried)
        + ")",
        phase="bootstrap",
    )


def source_file(*parts: str) -> Path:
    """Return ``parts`` joined below :func:`source_root`.

    Args:
        *parts: Path components below the source root, such as
            ``"frontend", "ast.vty"``.

    Raises:
        VerityRuntimeError: The source root itself cannot be found.
    """
    return source_root().joinpath(*parts)
