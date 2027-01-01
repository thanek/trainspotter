from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from .static_db import import_timetable

NICENESS = 10


def main(db_path: str) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.nice(NICENESS)
    try:
        import_timetable(Path(db_path))
    except Exception as e:  # noqa: BLE001 – the parent process reports it via /sources
        logging.getLogger(__name__).exception("Import rozkładu nie powiódł się")
        print(f"{type(e).__name__}: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
