# services/database_maintenance_log.py
from __future__ import annotations

import logging
from pathlib import Path


# ----------------------------------------------------------------------
# #212 - Database maintenance diagnostic logging
# ----------------------------------------------------------------------

_LOG_FILENAME = "database_maintenance.log"


def write_maintenance_log(
    logs_dir: Path | str,
    message: str,
    *,
    level: int = logging.INFO,
) -> bool:
    """
    Append a timestamped entry to the database maintenance log.

    Return True if the entry was written successfully.

    Return False if logging failed. Diagnostic logging must not
    interfere with database backup, restoration, or recovery.

    Sample Log entries:
    2026-12-27 21:15:02 INFO    Starting database restoration.
    2026-12-27 21:15:03 WARNING An interrupted database restoration was detected.
    2026-12-27 21:15:04 ERROR   Database restoration failed.
    
    """

    try:
        directory = Path(logs_dir)
        directory.mkdir(parents=True, exist_ok=True)

        log_path = directory / _LOG_FILENAME

        record = logging.LogRecord(
            name="database_maintenance",
            level=level,
            pathname=__file__,
            lineno=0,
            msg=message,
            args=(),
            exc_info=None,
        )

        formatter = logging.Formatter(
            fmt="%(asctime)s %(levelname)-7s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )

        with log_path.open(
            "a",
            encoding="utf-8",
            newline="\n",
        ) as log_file:
            log_file.write(formatter.format(record) + "\n")

        return True

    except (OSError, ValueError):
        return False