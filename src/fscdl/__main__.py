"""Allow running fscdl via `python -m fscdl`."""

from fscdl.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
