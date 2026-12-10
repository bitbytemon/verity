"""Allow ``python -m verity`` to behave exactly like the ``verity`` console script."""

from .runner import main

if __name__ == "__main__":  # pragma: no cover - exercised via subprocess
    raise SystemExit(main())
