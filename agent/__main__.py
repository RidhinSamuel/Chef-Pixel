"""Entry point: ``python -m agent`` runs the whole inbox once and exits (ticket T01)."""
from __future__ import annotations

import logging
import sys


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        from .runner import main as run
    except Exception:  # noqa: BLE001 - an import error must not hide behind a traceback only
        logging.getLogger("agent").exception("cannot import the runner")
        return 1
    try:
        code = run()
    except KeyboardInterrupt:
        return 130
    return int(code or 0)


if __name__ == "__main__":
    sys.exit(main())
