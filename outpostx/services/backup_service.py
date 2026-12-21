# services/backup_service.py
"""
OutpostX Database Backup and Restore Service.

ER #212

Responsibilities:
    - Generate default database backup filenames.
    - Create consistent SQLite database backups.
    - Validate database integrity.
    - Identify core OutpostX database objects.

Design principles:
    - No Qt dependencies.
    - No third-party dependencies.
    - No dependencies on application repositories.
    - Explicitly close all database connections.
    - Never modify the source database during backup.

Future enhancements:
    - Database restoration.
    - Complete application backup.
    - Automatic backup and retention.
"""

from __future__ import annotations

import errno
import os
import shutil
import sqlite3
import tempfile

from contextlib import closing
from datetime import datetime
from pathlib import Path


class BackupError(RuntimeError):
    """Raised when a database backup or validation fails."""
    pass


# Core database objects that identify the OutpostX message schema.
_REQUIRED_OBJECTS = {
    ("table", "folders"),
    ("table", "messages"),
    ("table", "message_bodies"),
    ("view", "v_messages_full"),
}


# ------------------------------------------------------------------
# Backup filename
# ------------------------------------------------------------------

def default_backup_filename() -> str:
    """Return a timestamped database backup filename."""

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    return f"OutpostX-DB-{timestamp}.db"


# ------------------------------------------------------------------
# Database validation
# ------------------------------------------------------------------

def validate_database(db_path: Path | str) -> None:
    """
    Validate a SQLite database containing the core OutpostX
    message schema.

    Checks:
        - File exists.
        - File is a readable SQLite database.
        - SQLite integrity check passes.
        - Foreign key check passes.
        - Required OutpostX database objects exist.

    Raises:
        BackupError if validation fails.
    """

    path = Path(db_path).expanduser().resolve()

    if not path.is_file():
        raise BackupError(
            f"Database file does not exist:\n{path}"
        )

    try:
        # Read-only mode prevents SQLite from creating or
        # modifying the database being validated.
        uri = path.as_uri() + "?mode=ro"

        with closing(sqlite3.connect(uri, uri=True)) as conn:

            # Check physical and structural integrity.
            rows = conn.execute(
                "PRAGMA integrity_check;"
            ).fetchall()

            if rows != [("ok",)]:
                raise BackupError(
                    f"Database integrity check failed:\n{rows}"
                )

            # Check declared foreign key relationships.
            violations = conn.execute(
                "PRAGMA foreign_key_check;"
            ).fetchall()

            if violations:
                raise BackupError(
                    "Database contains foreign key violations."
                )

            # Identify core OutpostX database objects.
            objects = set(
                conn.execute(
                    """
                    SELECT type, name
                    FROM sqlite_master
                    WHERE type IN ('table', 'view')
                    """
                ).fetchall()
            )

            missing = _REQUIRED_OBJECTS - objects

            if missing:
                names = ", ".join(
                    sorted(name for _, name in missing)
                )

                raise BackupError(
                    "File is not a recognized OutpostX database.\n"
                    f"Missing database objects: {names}"
                )

    except sqlite3.Error as exc:
        raise BackupError(
            f"Database validation failed:\n{exc}"
        ) from exc

# ------------------------------------------------------------------
# Backup file publication
# ------------------------------------------------------------------

def _publish_backup(
    temp_path: Path,
    destination: Path,
) -> None:
    """
    Publish a verified temporary database without overwriting
    an existing backup.

    Prefer atomic publication using a hard link.

    If the destination filesystem does not support hard links,
    fall back to an exclusive file copy.

    The caller is responsible for removing the temporary file.
    """

    # Flush the completed temporary database to storage.
    with temp_path.open("r+b") as temp_file:
        os.fsync(temp_file.fileno())

    # --------------------------------------------------------------
    # Preferred method: atomic, no-overwrite publication.
    # --------------------------------------------------------------

    try:
        os.link(temp_path, destination)
        return

    except FileExistsError as exc:
        raise BackupError(
            f"Backup file already exists:\n{destination}"
        ) from exc

    except OSError as exc:

        # Fall back only for errors that may indicate that
        # hard links are unsupported or prohibited.
        fallback_errors = {
            errno.EPERM,
            errno.EACCES,
            errno.ENOSYS,
            errno.ENOTSUP,
            errno.EOPNOTSUPP,
            errno.EXDEV,
            errno.EMLINK,
        }

        if (
            exc.errno not in fallback_errors
            and getattr(exc, "winerror", None) not in (1, 50)
        ):
            raise

    # --------------------------------------------------------------
    # Fallback method: exclusive file copy.
    #
    # Required for filesystems such as FAT32 and exFAT.
    # --------------------------------------------------------------

    destination_created = False

    try:
        with destination.open("xb") as output_file:

            destination_created = True

            with temp_path.open("rb") as input_file:
                shutil.copyfileobj(input_file, output_file)

            # Flush Python's file buffers.
            output_file.flush()

            # Request synchronization to storage.
            os.fsync(output_file.fileno())

        # Verify the actual published backup.
        validate_database(destination)

    except Exception:

        # Remove only a file that we successfully created.
        # Never remove a pre-existing backup.
        if destination_created:
            destination.unlink(missing_ok=True)

        raise
    

# ------------------------------------------------------------------
# Database backup
# ------------------------------------------------------------------

def backup_database(
    source_path: Path | str,
    backup_path: Path | str,
) -> Path:
    """
    Create a consistent backup of an OutpostX SQLite database.

    The source database may be in use by OutpostX.

    The backup is first created in a temporary file,
    validated, and then published to the requested destination.

    Atomic publication is used where supported by the
    destination filesystem.

    Existing backup files are not overwritten.

    Returns:
        Path to the completed backup file.

    Raises:
        BackupError if the backup fails.
    """

    source = Path(source_path).expanduser().resolve()
    destination = Path(backup_path).expanduser().resolve()

    if not source.is_file():
        raise BackupError(
            f"Source database does not exist:\n{source}"
        )

    if source == destination:
        raise BackupError(
            "Backup destination cannot be the source database."
        )

    if destination.exists():
        raise BackupError(
            f"Backup file already exists:\n{destination}"
        )

    if not destination.parent.is_dir():
        raise BackupError(
            "Backup destination directory does not exist:\n"
            f"{destination.parent}"
        )

    temp_path = None

    try:
        # Create a temporary file in the destination directory.
        with tempfile.NamedTemporaryFile(
            prefix=".outpostx-backup-",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temp_file:

            temp_path = Path(temp_file.name)

        # Open the operational database in read-only mode.
        source_uri = source.as_uri() + "?mode=ro"

        with closing(
            sqlite3.connect(source_uri, uri=True)
        ) as source_conn:

            with closing(
                sqlite3.connect(str(temp_path))
            ) as backup_conn:

                # Native SQLite online backup API.
                source_conn.backup(backup_conn)

                # Ensure the backup is a standalone database file.
                backup_conn.execute(
                    "PRAGMA journal_mode=DELETE;"
                )

        # Both database connections are now closed.

        # Validate the completed backup before publishing it.
        validate_database(temp_path)

        # Publish the verified backup without overwriting
        # an existing file.
        _publish_backup(temp_path, destination)

        return destination

    except (sqlite3.Error, OSError) as exc:
        raise BackupError(
            f"Database backup failed:\n{exc}"
        ) from exc

    finally:
        # Remove temporary files on success or failure.
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)