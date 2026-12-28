# services/restore_service.py
"""
OutpostX database restore service.

ER #212 - Database Backup and Restore.

Responsibilities:
    - Validate database restore compatibility.
    - Stage a database restore for the next application startup.
    - Protect the operational database during restoration.
    - Recover safely from restore failures.

This module is independent of Qt and the user interface.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import time

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from services.backup_service import (
    BackupError,
    backup_database,
    validate_database,
)

from services.database_maintenance_log import (
    write_maintenance_log,
)


class RestoreError(RuntimeError):
    """Raised when a database restore or compatibility check fails."""
    pass

class DatabaseReplacementError(RestoreError):
    """
    Raised when database content replacement fails.

    replacement_started indicates whether the destination
    database may have been modified.
    """

    def __init__(
        self,
        message: str,
        replacement_started: bool,
    ):
        super().__init__(message)

        self.replacement_started = replacement_started


class RestoreRecoveredError(RestoreError):
    """
    Raised when database restoration fails but automatic
    recovery successfully restores and validates the
    original operational database.
    """

    def __init__(
        self,
        message: str,
        safety_backup_path: Path,
        restore_error: Exception,
    ):
        super().__init__(message)

        self.safety_backup_path = safety_backup_path
        self.restore_error = restore_error


class RestoreRecoveryFailedError(RestoreError):
    """
    Raised when both database restoration and automatic
    recovery fail.

    The operational database must not be considered safe
    for normal OutpostX operation.
    """

    def __init__(
        self,
        message: str,
        safety_backup_path: Path | None,
        restore_error: Exception,
        recovery_error: Exception,
    ):
        super().__init__(message)

        self.safety_backup_path = safety_backup_path
        self.restore_error = restore_error
        self.recovery_error = recovery_error


# ----------------------------------------------------------------------
# Restore execution result
# ----------------------------------------------------------------------

@dataclass
class RestoreResult:
    """
    Result of a successfully completed database restoration.

    Recovery paths are populated only when applicable
    to the restoration method used.
    """

    operational_db_path: Path
    safety_backup_path: Path | None = None
    damaged_database_dir: Path | None = None


# ----------------------------------------------------------------------
# Database maintenance diagnostic logging
# ----------------------------------------------------------------------

def _log_restore(
    logs_dir: Path | str | None,
    message: str,
    *,
    level: int = logging.INFO,
) -> None:
    """
    Write an optional database restoration diagnostic entry.

    Logging must not control restoration or recovery operations.
    """

    if logs_dir is not None:
        write_maintenance_log(
            logs_dir,
            message,
            level=level,
        )

# ----------------------------------------------------------------------
# Restore staging configuration
# ----------------------------------------------------------------------

_PENDING_DATABASE_FILENAME = "pending_restore.db"
_PENDING_MANIFEST_FILENAME = "pending_restore.json"

_RESTORE_FORMAT_VERSION = 2

_RESTORE_STATE_STAGED = "STAGED"
_RESTORE_STATE_RESTORING = "RESTORING"
_RESTORE_STATE_COMPLETED = "COMPLETED"
_RESTORE_STATE_ACCEPTED = "ACCEPTED"

_RESTORE_VALID_STATES = (
    _RESTORE_STATE_STAGED,
    _RESTORE_STATE_RESTORING,
    _RESTORE_STATE_COMPLETED,
    _RESTORE_STATE_ACCEPTED,
)

# ----------------------------------------------------------------------
# Database replacement configuration
# ----------------------------------------------------------------------

_REPLACEMENT_BUSY_TIMEOUT = 1.0
_REPLACEMENT_LOCK_TIMEOUT = 10.0
_REPLACEMENT_RETRY_INTERVAL = 0.1
_REPLACEMENT_PAGES_PER_STEP = 128

# SQLite result codes for Python 3.10 compatibility.
_SQLITE_BUSY = 5
_SQLITE_LOCKED = 6

# ----------------------------------------------------------------------
# Required database schema
# ----------------------------------------------------------------------
#
# These definitions represent the minimum database structures required
# by the current OutpostX application.
#
# Update these definitions whenever required database columns are added,
# removed, or renamed.
#
# Additional tables and columns are permitted by this baseline check.
# SQLite internal tables are not explicitly checked.
#

_REQUIRED_TABLE_COLUMNS = {

    "folders": {
        "folderidx",
        "name",
        "parentidx",
    },

    "messages": {
        "msgidx",
        "bbs_call",
        "bbsmsgno",
        "from_call",
        "to_call",
        "subject",
        "messagelen",
        "sent_at",
        "rcvd_at",
        "mstate",
        "direction",
        "is_read",
        "is_deleted",
        "is_urgent",
        "is_encoded",
        "is_locked",
        "is_msgdelreq",
        "has_attachment",
        "header",
        "folderidx",
        "mtype",
        "messageid",
        "formtype",
        "recvmsgid",
        "is_rdr",
        "is_rrr",
    },

    "message_bodies": {
        "msgidx",
        "message",
    },

    "station_profiles": {
        "id",
        "legal_call_sign",
        "user_name",
        "msg_id_prefix",
        "signature",
        "is_active",
    },

    "tactical_profiles": {
        "id",
        "tactical_call_sign",
        "tactical_location",
        "msg_id_prefix",
        "signature",
        "is_active",
    },

    "interface_profiles": {
        "id",
        "interface_name",
        "is_active",
        "payload",
    },

    "bbs_profiles": {
        "id",
        "friendly_name",
        "connect_call",
        "description",
        "interface_name",
        "cmd_send_private",
        "cmd_send_bcast",
        "cmd_send_nts",
        "cmd_list_mine",
        "cmd_list_bcast",
        "cmd_list_nts",
        "cmd_list_filtered",
        "cmd_read_msg",
        "cmd_kill_msg",
        "cmd_bye",
        "use_init_cmd",
        "cmd_before",
        "cmd_after",
        "retrieve_private",
        "retrieve_nts",
        "retrieve_bulletins",
        "delete_on_bbs",
        "skip_my_nts",
        "skip_my_bulletins",
        "retrieve_bulletins_mode",
        "retrieve_selected",
        "retrieve_custom",
        "retrieve_my_bulletins",
        "retrieve_my_nts",
        "path_type",
        "path_via",
        "digipeater_list",
        "path_script",
        "path_script_timeout",
        "is_active",
    },

    "bbs_logons": {
        "id",
        "bbs_connect_call",
        "login_username",
        "account_password",
        "access_password",
    },

    "node_paths": {
        "id",
        "bbs_profile_id",
        "created_utc",
        "updated_utc",
    },

    "node_hops": {
        "id",
        "node_path_id",
        "hop_order",
        "node_name",
        "connect_cmd",
        "use_next_name",
        "port_num",
        "success_markers",
        "failure_markers",
    },
}


_REQUIRED_ROOT_FOLDERS = {
    "Inbox",
    "Outbox",
    "Sent",
    "Drafts",
    "Trash",
}


_REQUIRED_VIEW_COLUMNS = (
    _REQUIRED_TABLE_COLUMNS["messages"] | {"body"}
)


# ----------------------------------------------------------------------
# Restore compatibility validation
# ----------------------------------------------------------------------

def validate_restore_compatibility(db_path: Path | str) -> None:
    """
    Validate a database for restoration into OutpostX.

    Validation includes:
        - Existing database integrity checks.
        - Required tables.
        - Required table columns.
        - Required message view and columns.
        - Required root folders.
        - Critical message relationships.

    The database is opened read-only.

    No database changes or schema migrations are performed.

    Raises:
        RestoreError: If validation fails.
    """
    path = Path(db_path).expanduser().resolve()

    # Reuse the existing database integrity validator.
    try:
        validate_database(path)

    except BackupError as exc:
        raise RestoreError(str(exc)) from exc

    try:
        uri = path.as_uri() + "?mode=ro"

        with closing(sqlite3.connect(uri, uri=True)) as conn:

            conn.execute("PRAGMA query_only = ON;")
            conn.execute("BEGIN;")

            _validate_required_tables(conn)
            _validate_required_columns(conn)
            _validate_required_view(conn)
            _validate_root_folders(conn)
            _validate_message_relationships(conn)

    except sqlite3.Error as exc:
        raise RestoreError(
            f"Database compatibility validation failed:\n{exc}"
        ) from exc


# ----------------------------------------------------------------------
# Internal validation helpers
# ----------------------------------------------------------------------

def _validate_required_tables(conn: sqlite3.Connection) -> None:
    """Verify that all required OutpostX tables exist."""

    existing_tables = {
        row[0]
        for row in conn.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            """
        )
    }

    missing_tables = (
        set(_REQUIRED_TABLE_COLUMNS) - existing_tables
    )

    if missing_tables:
        names = ", ".join(sorted(missing_tables))

        raise RestoreError(
            "Database is not compatible with this version "
            "of OutpostX.\n"
            f"Missing tables: {names}"
        )


def _validate_required_columns(conn: sqlite3.Connection) -> None:
    """Verify that each required table contains its required columns."""

    for table_name, required_columns in (
        _REQUIRED_TABLE_COLUMNS.items()
    ):

        existing_columns = {
            row[1]
            for row in conn.execute(
                f'PRAGMA table_info("{table_name}");'
            )
        }

        missing_columns = required_columns - existing_columns

        if missing_columns:
            names = ", ".join(sorted(missing_columns))

            raise RestoreError(
                "Database is not compatible with this version "
                "of OutpostX.\n"
                f"Table: {table_name}\n"
                f"Missing columns: {names}"
            )


def _validate_required_view(conn: sqlite3.Connection) -> None:
    """Verify that the required message view can be queried."""

    cursor = conn.execute(
        "SELECT * FROM v_messages_full LIMIT 1;"
    )

    existing_columns = {
        column[0] for column in cursor.description
    }

    missing_columns = (
        _REQUIRED_VIEW_COLUMNS - existing_columns
    )

    if missing_columns:
        names = ", ".join(sorted(missing_columns))

        raise RestoreError(
            "Database message view is not compatible.\n"
            f"Missing view columns: {names}"
        )


def _validate_root_folders(conn: sqlite3.Connection) -> None:
    """Verify that each required root folder exists exactly once."""

    rows = conn.execute(
        """
        SELECT name, COUNT(*)
        FROM folders
        WHERE parentidx IS NULL
        GROUP BY name
        """
    ).fetchall()

    root_counts = dict(rows)

    for folder_name in sorted(_REQUIRED_ROOT_FOLDERS):

        count = root_counts.get(folder_name, 0)

        if count == 0:
            raise RestoreError(
                f"Required root folder is missing: {folder_name}"
            )

        if count > 1:
            raise RestoreError(
                f"Duplicate root folder found: {folder_name}"
            )


def _validate_message_relationships(
    conn: sqlite3.Connection,
) -> None:
    """Verify critical message, folder, and body relationships."""

    # Every message must reference an existing folder.
    row = conn.execute(
        """
        SELECT m.msgidx
        FROM messages AS m
        LEFT JOIN folders AS f
            ON m.folderidx = f.folderidx
        WHERE f.folderidx IS NULL
        LIMIT 1
        """
    ).fetchone()

    if row is not None:
        raise RestoreError(
            f"Message {row[0]} references a missing folder."
        )

    # Every message must have a corresponding body record.
    row = conn.execute(
        """
        SELECT m.msgidx
        FROM messages AS m
        LEFT JOIN message_bodies AS b
            ON m.msgidx = b.msgidx
        WHERE b.msgidx IS NULL
        LIMIT 1
        """
    ).fetchone()

    if row is not None:
        raise RestoreError(
            f"Message {row[0]} has no message body record."
        )

    # Every message body must reference an existing message.
    row = conn.execute(
        """
        SELECT b.msgidx
        FROM message_bodies AS b
        LEFT JOIN messages AS m
            ON b.msgidx = m.msgidx
        WHERE m.msgidx IS NULL
        LIMIT 1
        """
    ).fetchone()

    if row is not None:
        raise RestoreError(
            f"Message body {row[0]} has no corresponding message."
        )

# ----------------------------------------------------------------------
# Restore staging helpers
# ----------------------------------------------------------------------

def _calculate_sha256(file_path: Path) -> str:
    """
    Calculate the SHA-256 checksum (a fingerprint) of a file (staged database).
    """

    digest = hashlib.sha256()

    with file_path.open("rb") as source:

        while True:
            block = source.read(65536)

            if not block:
                break

            digest.update(block)

    return digest.hexdigest()


def _path_exists(path: Path) -> bool:
    """
    Detect an existing path, including a dangling symbolic link.  
    """

    return path.exists() or path.is_symlink()


def _same_file(first: Path, second: Path) -> bool:
    """
    Determine whether two paths refer to the same file.
    """

    if first == second:
        return True

    if first.exists() and second.exists():
        return first.samefile(second)

    return False

# ----------------------------------------------------------------------
# Pre-restore safety backup filename
# ----------------------------------------------------------------------

def pre_restore_backup_path(backup_dir: Path | str) -> Path:
    """
    Generate an available pre-restore safety backup path.

    Use a timestamped filename. If the filename already exists,
    append a sequence number to avoid overwriting an existing backup.

    This function does not create the backup file.
    """

    directory = Path(backup_dir).expanduser().resolve()

    if not directory.is_dir():
        raise RestoreError(
            f"Backup directory does not exist:\n{directory}"
        )

    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    stem = f"OutpostX-PreRestore-{timestamp}"

    candidate = directory / f"{stem}.db"

    sequence = 1

    while _path_exists(candidate):
        candidate = directory / f"{stem}-{sequence:03d}.db"
        sequence += 1

    return candidate

# ----------------------------------------------------------------------
# Pre-restore safety backup creation
# ----------------------------------------------------------------------

def create_pre_restore_backup(
    operational_db_path: Path | str,
    backup_dir: Path | str,
) -> Path:
    """
    Create and verify a pre-restore safety backup of a healthy
    operational OutpostX database.

    The operational database is not modified.

    The safety backup is retained for possible recovery
    if the subsequent database restoration fails.

    Returns:
        Path to the verified safety backup.

    Raises:
        RestoreError if the safety backup cannot be created
        or fails validation.
    """

    try:
        operational = (
            Path(operational_db_path).expanduser().resolve()
        )

        # Verify that the operational database is healthy
        # and compatible with OutpostX.
        validate_restore_compatibility(operational)

        # Generate an available safety backup filename.
        backup_path = pre_restore_backup_path(backup_dir)

        # Create a complete, verified SQLite backup.
        completed_path = backup_database(
            source_path=operational,
            backup_path=backup_path,
        )

        # Verify that the safety backup is suitable
        # for subsequent database recovery.
        validate_restore_compatibility(completed_path)

        return completed_path

    except (RestoreError, BackupError, OSError, RuntimeError) as exc:
        raise RestoreError(
            f"Pre-restore safety backup failed:\n\n{exc}"
        ) from exc

# ----------------------------------------------------------------------
# Database content replacement
# ----------------------------------------------------------------------

def _replace_database_contents(
    source_path: Path | str,
    destination_path: Path | str,
) -> None:
    """
    Replace the contents of an existing SQLite database
    using the SQLite Backup API.

    The source database is opened read-only.

    The destination database must already exist.

    IMPORTANT:
        This is a destructive operation against the destination.

        The caller is responsible for:
        - Ensuring exclusive operational access.
        - Creating a verified safety backup.
        - Recording restore progress.
        - Validating the replacement results.
        - Recovering from replacement failures.

    Raises:
        RestoreError if database replacement fails.
    """

    replacement_started = False

    try:
        source = Path(source_path).expanduser().resolve()
        destination = (
            Path(destination_path).expanduser().resolve()
        )

        # --------------------------------------------------------------
        # Validate replacement prerequisites.
        # --------------------------------------------------------------

        if not source.is_file():
            raise RestoreError(
                "Replacement source database does not exist:\n"
                f"{source}"
            )

        if not destination.is_file():
            raise RestoreError(
                "Replacement destination database does not exist:\n"
                f"{destination}"
            )

        if _same_file(source, destination):
            raise RestoreError(
                "Replacement source and destination refer "
                "to the same physical database."
            )

        # Reject unexpected SQLite sidecar files.
        # Never remove them as part of replacement.

        for database in (source, destination):

            for suffix in ("-journal", "-wal", "-shm"):

                sidecar = database.with_name(
                    database.name + suffix
                )

                if _path_exists(sidecar):
                    raise RestoreError(
                        "An unexpected SQLite sidecar file exists:\n"
                        f"{sidecar}"
                    )

        # Verify that the replacement source is suitable
        # for use by OutpostX.

        validate_restore_compatibility(source)

        # --------------------------------------------------------------
        # Replace destination database contents.
        # --------------------------------------------------------------

        source_uri = source.as_uri() + "?mode=ro"
        destination_uri = destination.as_uri() + "?mode=rw"

        progress_callback = (
            _create_replacement_progress_callback()
        )

        with closing(
            sqlite3.connect(
                source_uri,
                uri=True,
                timeout=_REPLACEMENT_BUSY_TIMEOUT,
            )
        ) as source_conn:

            with closing(
                sqlite3.connect(
                    destination_uri,
                    uri=True,
                    timeout=_REPLACEMENT_BUSY_TIMEOUT,
                )
            ) as destination_conn:

                destination_conn.execute(
                    "PRAGMA synchronous = FULL;"
                )

                replacement_started = True

                source_conn.backup(
                    destination_conn,
                    pages=_REPLACEMENT_PAGES_PER_STEP,
                    progress=progress_callback,
                    sleep=_REPLACEMENT_RETRY_INTERVAL,
                )

    except RestoreError as exc:
        raise DatabaseReplacementError(
            str(exc),
            replacement_started=replacement_started,
        ) from exc

    except Exception as exc:
        raise DatabaseReplacementError(
            f"Database content replacement failed:\n\n{exc}",
            replacement_started=replacement_started,
        ) from exc


def _create_replacement_progress_callback():
    """
    Create a SQLite Backup API progress callback that
    limits continuous database lock contention.

    Successful backup steps reset the lock timer.

    Each replacement operation receives its own callback
    and independent lock timer.
    """

    lock_started_at = None

    def progress(
        status: int,
        remaining: int,
        total: int,
    ) -> None:

        nonlocal lock_started_at

        if status in (
            _SQLITE_BUSY,
            _SQLITE_LOCKED,
        ):

            now = time.monotonic()

            if lock_started_at is None:
                lock_started_at = now

            elif (
                now - lock_started_at
                >= _REPLACEMENT_LOCK_TIMEOUT
            ):
                raise RestoreError(
                    "Database replacement timed out while "
                    "waiting for a SQLite database lock."
                )

        else:

            # A successful backup step indicates that
            # continuous lock contention has ended.

            lock_started_at = None

    return progress


# ----------------------------------------------------------------------
# Database rollback and recovery
# ----------------------------------------------------------------------

def _rollback_database(
    operational_db_path: Path | str,
    safety_backup_path: Path | str,
) -> None:
    """
    Recover an operational database from a verified
    pre-restore safety backup.

    The safety backup is opened read-only and retained.

    No restore staging files are removed.

    Raises:
        RestoreError if database recovery cannot be
        completed or validated.
    """

    try:
        operational = (
            Path(operational_db_path).expanduser().resolve()
        )

        safety_backup = (
            Path(safety_backup_path).expanduser().resolve()
        )

        # --------------------------------------------------------------
        # Verify recovery prerequisites.
        # --------------------------------------------------------------

        if not safety_backup.is_file():
            raise RestoreError(
                "Pre-restore safety backup does not exist:\n"
                f"{safety_backup}"
            )

        if not operational.is_file():
            raise RestoreError(
                "Operational database does not exist:\n"
                f"{operational}"
            )

        if _same_file(safety_backup, operational):
            raise RestoreError(
                "The safety backup and operational database "
                "refer to the same physical file."
            )

        # --------------------------------------------------------------
        # Revalidate the safety backup before using it.
        # --------------------------------------------------------------

        validate_restore_compatibility(safety_backup)

        # --------------------------------------------------------------
        # Recover the original operational database contents.
        # --------------------------------------------------------------

        _replace_database_contents(
            source_path=safety_backup,
            destination_path=operational,
        )

        # --------------------------------------------------------------
        # Validate the recovered operational database.
        # --------------------------------------------------------------

        validate_restore_compatibility(operational)

    except Exception as exc:
        raise RestoreError(
            f"Database rollback failed:\n\n{exc}"
        ) from exc


def _write_pending_manifest(
    manifest_path: Path,
    manifest: dict,
    *,
    replace_existing: bool = False,
) -> None:
    """
    Publish or update the pending restore control record.

    Write and synchronize a temporary file before publishing
    the completed control record.

    By default, an existing control record is protected
    against replacement.

    Controlled state transitions may explicitly authorize
    replacement of an existing control record.
    """

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix=".outpostx-restore-",
            suffix=".tmp",
            dir=manifest_path.parent,
            delete=False,
        ) as temp_file:

            temp_path = Path(temp_file.name)

            json.dump(
                manifest,
                temp_file,
                indent=4,
            )

            temp_file.write("\n")
            temp_file.flush()

            os.fsync(temp_file.fileno())

        if replace_existing:

            if (
                manifest_path.is_symlink()
                or not manifest_path.is_file()
            ):
                raise RestoreError(
                    "The existing pending restore control record "
                    "is missing or is not a regular file."
                )

        elif _path_exists(manifest_path):

            raise RestoreError(
                "A pending restore control record already exists."
            )

        os.replace(temp_path, manifest_path)

    finally:

        if temp_path is not None:
            temp_path.unlink(missing_ok=True)  

# ----------------------------------------------------------------------
# Restore staging
# ----------------------------------------------------------------------

def stage_restore(
    source_path: Path | str,
    operational_db_path: Path | str,
    restore_dir: Path | str,
) -> Path:
    """
    Stage an OutpostX database restore for the next startup.

    The selected backup is validated and copied into the
    local restore directory.

    The staged database is validated again before the
    pending restore control record is published.

    Neither the selected backup nor the operational database
    is intentionally modified.

    Returns:
        Path to the staged database.

    Raises:
        RestoreError: If staging cannot be completed.
    """

    staged_created = False
    staged_database = None

    try:
        source = Path(source_path).expanduser().resolve()

        operational = (
            Path(operational_db_path).expanduser().resolve()
        )

        directory = Path(restore_dir).expanduser().resolve()

        staged_database = (
            directory / _PENDING_DATABASE_FILENAME
        )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        # --------------------------------------------------------------
        # Validate staging prerequisites.
        # --------------------------------------------------------------

        if not directory.is_dir():
            raise RestoreError(
                "Restore directory does not exist:\n"
                f"{directory}"
            )

        if not source.is_file():
            raise RestoreError(
                "Selected backup database does not exist:\n"
                f"{source}"
            )

        if _same_file(source, operational):
            raise RestoreError(
                "The selected backup is the operational "
                "OutpostX database.\n\n"
                "Select a separate database backup file."
            )

        if (
            _same_file(staged_database, operational)
            or _same_file(manifest_path, operational)
        ):
            raise RestoreError(
                "A restore staging path refers to the "
                "operational database."
            )

        if _path_exists(manifest_path):
            raise RestoreError(
                "A pending database restore already exists.\n\n"
                "Complete or cancel the pending restore "
                "before staging another one."
            )

        if _path_exists(staged_database):
            raise RestoreError(
                "An incomplete database restore staging "
                "operation was detected.\n\n"
                f"Staged database:\n{staged_database}"
            )

        # Reject unexpected SQLite sidecar files rather
        # than deleting them or reusing the staging path.

        for suffix in ("-journal", "-wal", "-shm"):

            sidecar = staged_database.with_name(
                staged_database.name + suffix
            )

            if _path_exists(sidecar):
                raise RestoreError(
                    "An unexpected SQLite staging file exists:\n"
                    f"{sidecar}"
                )

        # --------------------------------------------------------------
        # Validate the selected backup.
        # --------------------------------------------------------------

        validate_restore_compatibility(source)

        # --------------------------------------------------------------
        # Create a verified local database copy.
        # --------------------------------------------------------------

        backup_database(
            source_path=source,
            backup_path=staged_database,
        )

        staged_created = True

        # --------------------------------------------------------------
        # Validate the staged database.
        # --------------------------------------------------------------

        validate_restore_compatibility(staged_database)

        # --------------------------------------------------------------
        # Construct the pending restore control record.
        # --------------------------------------------------------------

        manifest = {
            "format_version": _RESTORE_FORMAT_VERSION,

            "state": _RESTORE_STATE_STAGED,

            "staged_at": datetime.now(
                timezone.utc
            ).isoformat(
                timespec="seconds"
            ).replace("+00:00", "Z"),

            "source_file": str(source),

            "database_file": _PENDING_DATABASE_FILENAME,

            "database_size": staged_database.stat().st_size,

            "sha256": _calculate_sha256(staged_database),
        }

        # --------------------------------------------------------------
        # Publish the control record LAST.
        # --------------------------------------------------------------

        _write_pending_manifest(
            manifest_path,
            manifest,
        )

        return staged_database

    except (RestoreError, BackupError, OSError, RuntimeError) as exc:

        # Remove only the staged database created by
        # this staging operation.

        if staged_created and staged_database is not None:

            try:
                staged_database.unlink(missing_ok=True)

            except OSError as cleanup_error:
                raise RestoreError(
                    f"Database restore staging failed:\n{exc}\n\n"
                    "The incomplete staged database could "
                    "not be removed:\n"
                    f"{staged_database}\n\n"
                    f"{cleanup_error}"
                ) from exc

        if isinstance(exc, RestoreError):
            raise

        raise RestoreError(
            f"Database restore staging failed:\n{exc}"
        ) from exc  

# ----------------------------------------------------------------------
# Pending restore detection
# ----------------------------------------------------------------------

def has_pending_restore(
    restore_dir: Path | str,
) -> bool:
    """
    Determine whether a pending restore control record exists.

    This function detects the control record only.
    It does not establish that the staged restore is valid.

    Call validate_pending_restore() before performing
    a database restore.
    """

    directory = Path(restore_dir).expanduser().resolve()

    manifest_path = (
        directory / _PENDING_MANIFEST_FILENAME
    )

    return _path_exists(manifest_path)


# ----------------------------------------------------------------------
# Pending restore state inspection
# ----------------------------------------------------------------------

def inspect_pending_restore(
    restore_dir: Path | str,
) -> str | None:
    """
    Inspect the persistent state of a pending database restore.

    Returns:
        None:
            No pending restoration exists.

        STAGED:
            A valid pending restoration awaits execution.

        RESTORING:
            A restoration was started but was not confirmed
            complete.

        COMPLETED:
            A restoration completed and requires cleanup.

        ACCEPTED:
            The current operational database was explicitly
            accepted and restoration cleanup is required.
    Raises:
        RestoreError:
            An invalid or unexpected staging condition
            prevents safe continuation.

    This function does not modify any restoration files
    or the operational database.
    """

    try:
        directory = (
            Path(restore_dir).expanduser().resolve()
        )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        staged_database = (
            directory / _PENDING_DATABASE_FILENAME
        )

        # ----------------------------------------------------------
        # Verify the restore directory, if present.
        # ----------------------------------------------------------

        if not _path_exists(directory):
            return None

        if not directory.is_dir():
            raise RestoreError(
                "The restore directory is not a directory:\n"
                f"{directory}"
            )

        # ----------------------------------------------------------
        # Reject unexpected SQLite staging sidecar files.
        # ----------------------------------------------------------

        for suffix in ("-journal", "-wal", "-shm"):

            sidecar = staged_database.with_name(
                staged_database.name + suffix
            )

            if _path_exists(sidecar):
                raise RestoreError(
                    "An unexpected SQLite staging file exists:\n"
                    f"{sidecar}"
                )

        # ----------------------------------------------------------
        # Determine whether a pending restoration exists.
        # ----------------------------------------------------------

        manifest_exists = _path_exists(manifest_path)

        database_exists = _path_exists(staged_database)

        if not manifest_exists:

            if database_exists:
                raise RestoreError(
                    "An incomplete database restore staging "
                    "operation was detected.\n\n"
                    "The pending restore control record "
                    "is missing."
                )

            return None

        # ----------------------------------------------------------
        # Verify and read the persistent control record.
        # ----------------------------------------------------------

        if (
            manifest_path.is_symlink()
            or not manifest_path.is_file()
        ):
            raise RestoreError(
                "The pending restore control record "
                "is not a regular file."
            )

        with manifest_path.open(
            "r",
            encoding="utf-8",
        ) as manifest_file:

            manifest = json.load(manifest_file)

        if not isinstance(manifest, dict):
            raise RestoreError(
                "Invalid pending restore control record."
            )

        # ----------------------------------------------------------
        # Verify the control record format and state.
        # ----------------------------------------------------------

        version = manifest.get("format_version")

        if (
            type(version) is not int
            or version != _RESTORE_FORMAT_VERSION
        ):
            raise RestoreError(
                "Unsupported pending restore control "
                "record format."
            )

        state = manifest.get("state")

        if (
            not isinstance(state, str)
            or state not in _RESTORE_VALID_STATES
        ):
            raise RestoreError(
                "Invalid pending restore state."
            )

        # ----------------------------------------------------------
        # Detect an interrupted or accepted restoration.
        #
        # Neither condition requires a valid staged database.
        # ----------------------------------------------------------

        if state in (
            _RESTORE_STATE_RESTORING,
            _RESTORE_STATE_ACCEPTED,
        ):

            return state

        # ----------------------------------------------------------
        # Detect interrupted successful restoration cleanup.
        #
        # The staged database may already have been removed.
        # ----------------------------------------------------------

        if (
            state == _RESTORE_STATE_COMPLETED
            and not database_exists
        ):

            if (
                manifest.get("database_file")
                != _PENDING_DATABASE_FILENAME
            ):
                raise RestoreError(
                    "Invalid pending restore database filename."
                )

            return state

        # ----------------------------------------------------------
        # Validate the remaining pending restoration.
        #
        # Applies to STAGED and COMPLETED when the staged
        # database is still present.
        # ----------------------------------------------------------

        validate_pending_restore(directory)

        return state

    except RestoreError:
        raise

    except (OSError, ValueError, RuntimeError) as exc:

        raise RestoreError(
            "Pending restore inspection failed:\n\n"
            f"{exc}"
        ) from exc


# ----------------------------------------------------------------------
# Pending restore validation
# ----------------------------------------------------------------------

def validate_pending_restore(
    restore_dir: Path | str,
) -> Path:
    """
    Validate a staged database restore.

    Validation includes:
        - Presence of both staging files.
        - Valid JSON control record.
        - Supported control record format.
        - Required control record fields.
        - Expected staged database filename.
        - Expected database file size.
        - SHA-256 checksum.
        - Database restore compatibility.

    Returns:
        Path to the verified staged database.

    Raises:
        RestoreError: If the pending restore is invalid.
    """

    try:
        directory = (
            Path(restore_dir).expanduser().resolve()
        )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        staged_database = (
            directory / _PENDING_DATABASE_FILENAME
        )

        # --------------------------------------------------------------
        # Verify the staging files.
        # --------------------------------------------------------------

        if not directory.is_dir():
            raise RestoreError(
                "Restore directory does not exist:\n"
                f"{directory}"
            )

        if not _path_exists(manifest_path):

            if _path_exists(staged_database):
                raise RestoreError(
                    "An incomplete database restore staging "
                    "operation was detected.\n\n"
                    "The pending restore control record is missing."
                )

            raise RestoreError(
                "No pending database restore was found."
            )

        if (
            manifest_path.is_symlink()
            or not manifest_path.is_file()
        ):
            raise RestoreError(
                "The pending restore control record "
                "is not a regular file."
            )

        if (
            staged_database.is_symlink()
            or not staged_database.is_file()
        ):
            raise RestoreError(
                "The pending restore database is missing "
                "or is not a regular file:\n"
                f"{staged_database}"
            )

        if _same_file(manifest_path, staged_database):
            raise RestoreError(
                "The pending restore files refer "
                "to the same physical file."
            )

        # Reject unexpected SQLite sidecar files.

        for suffix in ("-journal", "-wal", "-shm"):

            sidecar = staged_database.with_name(
                staged_database.name + suffix
            )

            if _path_exists(sidecar):
                raise RestoreError(
                    "An unexpected SQLite staging file exists:\n"
                    f"{sidecar}"
                )

        # --------------------------------------------------------------
        # Read the pending restore control record.
        # --------------------------------------------------------------

        with manifest_path.open(
            "r",
            encoding="utf-8",
        ) as manifest_file:

            manifest = json.load(manifest_file)

        if not isinstance(manifest, dict):
            raise RestoreError(
                "Invalid pending restore control record."
            )

        # --------------------------------------------------------------
        # Verify required control record fields.
        # --------------------------------------------------------------

        required_fields = {
            "format_version",
            "state",
            "staged_at",
            "source_file",
            "database_file",
            "database_size",
            "sha256",
        }

        missing_fields = (
            required_fields - set(manifest)
        )

        if missing_fields:
            names = ", ".join(sorted(missing_fields))

            raise RestoreError(
                "Pending restore control record is incomplete.\n"
                f"Missing fields: {names}"
            )

        # --------------------------------------------------------------
        # Verify the control record format version.
        # --------------------------------------------------------------

        if (
            type(manifest["format_version"]) is not int
            or manifest["format_version"]
                != _RESTORE_FORMAT_VERSION
        ):
            raise RestoreError(
                "Unsupported pending restore control "
                "record format."
            )

        # --------------------------------------------------------------
        # Verify the persistent restore state.
        # --------------------------------------------------------------

        state = manifest["state"]

        if (
            not isinstance(state, str)
            or state not in _RESTORE_VALID_STATES
        ):
            raise RestoreError(
                "Invalid pending restore state."
            )

        # --------------------------------------------------------------
        # Verify informational fields.
        # --------------------------------------------------------------

        staged_at = manifest["staged_at"]

        if (
            not isinstance(staged_at, str)
            or not staged_at.endswith("Z")
        ):
            raise RestoreError(
                "Invalid pending restore timestamp."
            )

        try:
            datetime.fromisoformat(
                staged_at[:-1] + "+00:00"
            )

        except ValueError as exc:
            raise RestoreError(
                "Invalid pending restore timestamp."
            ) from exc

        source_file = manifest["source_file"]

        if (
            not isinstance(source_file, str)
            or not source_file.strip()
        ):
            raise RestoreError(
                "Invalid pending restore source filename."
            )

        # --------------------------------------------------------------
        # Verify the staged database filename.
        # --------------------------------------------------------------

        if (
            manifest["database_file"]
            != _PENDING_DATABASE_FILENAME
        ):
            raise RestoreError(
                "Invalid pending restore database filename."
            )

        # --------------------------------------------------------------
        # Verify the staged database size.
        # --------------------------------------------------------------

        expected_size = manifest["database_size"]

        if (
            type(expected_size) is not int
            or expected_size <= 0
        ):
            raise RestoreError(
                "Invalid pending restore database size."
            )

        actual_size = staged_database.stat().st_size

        if actual_size != expected_size:
            raise RestoreError(
                "Pending restore database size mismatch.\n\n"
                f"Expected: {expected_size:,} bytes\n"
                f"Actual: {actual_size:,} bytes"
            )

        # --------------------------------------------------------------
        # Verify the staged database checksum.
        # --------------------------------------------------------------

        expected_checksum = manifest["sha256"]

        if (
            not isinstance(expected_checksum, str)
            or len(expected_checksum) != 64
            or any(
                character not in "0123456789abcdefABCDEF"
                for character in expected_checksum
            )
        ):
            raise RestoreError(
                "Invalid pending restore database checksum."
            )

        actual_checksum = _calculate_sha256(
            staged_database
        )

        if actual_checksum != expected_checksum.lower():
            raise RestoreError(
                "Pending restore database checksum mismatch.\n\n"
                "The staged database may have been modified "
                "or damaged."
            )

        # --------------------------------------------------------------
        # Verify database compatibility.
        # --------------------------------------------------------------

        validate_restore_compatibility(staged_database)

        return staged_database

    except RestoreError:
        raise

    except (OSError, ValueError, RuntimeError) as exc:
        raise RestoreError(
            f"Pending restore validation failed:\n{exc}"
        ) from exc


# ----------------------------------------------------------------------
# Pending restore state transitions
# ----------------------------------------------------------------------

def _transition_restore_state(
    restore_dir: Path | str,
    new_state: str,
) -> None:
    """
    Perform a persistent pending restore state transition.

    Supported transitions:

        STAGED    -> RESTORING
        RESTORING -> COMPLETED
        RESTORING -> ACCEPTED

    Preserve all other manifest fields.

    Raise RestoreError if the pending restore is invalid
    or the requested state transition cannot be completed.
    """

    try:
        directory = (
            Path(restore_dir).expanduser().resolve()
        )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        # --------------------------------------------------------------
        # Validate the requested state.
        # --------------------------------------------------------------

        if (
            not isinstance(new_state, str)
            or new_state not in _RESTORE_VALID_STATES
        ):
            raise RestoreError(
                "Invalid requested restore state."
            )

        # --------------------------------------------------------------
        # Validate the existing pending restore.
        # --------------------------------------------------------------

        if new_state == _RESTORE_STATE_ACCEPTED:

            if inspect_pending_restore(directory) != (
                _RESTORE_STATE_RESTORING
            ):
                raise RestoreError(
                    "Only an interrupted database restoration "
                    "may be accepted."
                )

        else:
            validate_pending_restore(directory)

        # --------------------------------------------------------------
        # Read the existing control record.
        # --------------------------------------------------------------

        with manifest_path.open(
            "r",
            encoding="utf-8",
        ) as manifest_file:

            manifest = json.load(manifest_file)

        current_state = manifest["state"]

        # --------------------------------------------------------------
        # Permit only forward state transitions.
        # --------------------------------------------------------------

        allowed_transitions = {
            _RESTORE_STATE_STAGED: (
                _RESTORE_STATE_RESTORING,
            ),

            _RESTORE_STATE_RESTORING: (
                _RESTORE_STATE_COMPLETED,
                _RESTORE_STATE_ACCEPTED,
            ),
        }

        if new_state not in allowed_transitions.get(
            current_state, ()
        ):

            raise RestoreError(
                "Invalid pending restore state transition:\n"
                f"{current_state} -> {new_state}"
            )

        # --------------------------------------------------------------
        # Update only the persistent state.
        # --------------------------------------------------------------

        manifest["state"] = new_state

        # --------------------------------------------------------------
        # Publish the updated control record.
        # --------------------------------------------------------------

        _write_pending_manifest(
            manifest_path,
            manifest,
            replace_existing=True,
        )

    except (OSError, ValueError, RuntimeError) as exc:

        raise RestoreError(
            "Pending restore state transition failed:\n\n"
            f"{exc}\n\n"
            "Do not continue normal OutpostX operation."
        ) from exc

# ----------------------------------------------------------------------
# Pending restore cancellation
# ----------------------------------------------------------------------

def cancel_pending_restore(
    restore_dir: Path | str,
) -> None:
    """
    Cancel a pending database restore that has not started.

    Cancellation is permitted only when no pending
    restoration exists or the persistent control record
    establishes that the restoration is STAGED.

    Remove the staged database first, followed by the
    pending restore control record.

    A STAGED restoration may be cancelled even when
    the staged database is missing or invalid.

    No operational database, original backup, or
    pre-restore safety backup is intentionally modified.

    Raises:
        RestoreError: If cancellation is unsafe or
        cannot be completed.
    """

    try:
        directory = (
            Path(restore_dir).expanduser().resolve()
        )

        if not directory.is_dir():
            raise RestoreError(
                "Restore directory does not exist:\n"
                f"{directory}"
            )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        staged_database = (
            directory / _PENDING_DATABASE_FILENAME
        )

        # ----------------------------------------------------------
        # Reject unexpected directory entries.
        # ----------------------------------------------------------

        for path in (manifest_path, staged_database):

            if (
                _path_exists(path)
                and (
                    path.is_symlink()
                    or not path.is_file()
                )
            ):
                raise RestoreError(
                    "Unexpected restore staging entry:\n"
                    f"{path}"
                )

        # ----------------------------------------------------------
        # Do not remove SQLite sidecar files.
        # ----------------------------------------------------------

        for suffix in ("-journal", "-wal", "-shm"):

            sidecar = staged_database.with_name(
                staged_database.name + suffix
            )

            if _path_exists(sidecar):
                raise RestoreError(
                    "Cannot cancel the pending restore while "
                    "an unexpected SQLite staging file exists:\n"
                    f"{sidecar}"
                )

        # ----------------------------------------------------------
        # Determine whether anything needs to be cancelled.
        # ----------------------------------------------------------

        if not _path_exists(manifest_path):

            if _path_exists(staged_database):
                raise RestoreError(
                    "Cannot cancel the pending restore.\n\n"
                    "The pending restore control record "
                    "is missing."
                )

            return

        # ----------------------------------------------------------
        # Read and verify the persistent control record.
        # ----------------------------------------------------------

        with manifest_path.open(
            "r",
            encoding="utf-8",
        ) as manifest_file:

            manifest = json.load(manifest_file)

        if not isinstance(manifest, dict):
            raise RestoreError(
                "Invalid pending restore control record."
            )

        version = manifest.get("format_version")

        if (
            type(version) is not int
            or version != _RESTORE_FORMAT_VERSION
        ):
            raise RestoreError(
                "Unsupported pending restore control "
                "record format."
            )

        state = manifest.get("state")

        if (
            not isinstance(state, str)
            or state not in _RESTORE_VALID_STATES
        ):
            raise RestoreError(
                "Invalid pending restore state."
            )

        # ----------------------------------------------------------
        # Permit cancellation only before restoration starts.
        # ----------------------------------------------------------

        if state != _RESTORE_STATE_STAGED:

            raise RestoreError(
                "Cannot cancel the pending restore.\n\n"
                f"Current restoration state: {state}\n\n"
                "The pending restoration files have "
                "been retained."
            )

        # ----------------------------------------------------------
        # Remove the staged database FIRST.
        # ----------------------------------------------------------

        staged_database.unlink(missing_ok=True)

        # ----------------------------------------------------------
        # Remove the persistent control record LAST.
        # ----------------------------------------------------------

        manifest_path.unlink(missing_ok=True)

    except RestoreError:
        raise

    except (OSError, ValueError, RuntimeError) as exc:

        raise RestoreError(
            f"Pending restore cancellation failed:\n{exc}"
        ) from exc

# ----------------------------------------------------------------------
# R3G-5 - Completed restoration cleanup
# ----------------------------------------------------------------------

def cleanup_pending_restore(
    restore_dir: Path | str,
    *,
    logs_dir: Path | str | None = None,
) -> None:
    """
    Remove pending restoration files following a completed
    or explicitly accepted database restoration.

    Cleanup is permitted only in COMPLETED or ACCEPTED state.

    If no pending restoration exists, return successfully.

    Remove the staged database first and the control record
    last so cleanup can be repeated following an interruption.

    The operational database, original backup, safety backups,
    and preserved damaged database files are not removed.

    Raise RestoreError if cleanup cannot be safely completed.
    """

    try:

        directory = Path(
            restore_dir
        ).expanduser().resolve()

        # ----------------------------------------------------------
        # Determine the current persistent restoration state.
        # ----------------------------------------------------------

        state = inspect_pending_restore(directory)

        if state is None:

            return

        _log_restore(
            logs_dir,
            f"Restoration cleanup requested. Current state: {state}",
        )

        # ----------------------------------------------------------
        # Cleanup is permitted only for terminal states.
        # ----------------------------------------------------------

        if state not in (
            _RESTORE_STATE_COMPLETED,
            _RESTORE_STATE_ACCEPTED,
        ):

            raise RestoreError(
                "Cannot clean up the pending restoration.\n\n"
                f"Current restoration state: {state}\n\n"
                "The pending restoration files have been retained."
            )

        # ----------------------------------------------------------
        # Identify the two restoration staging files.
        # ----------------------------------------------------------

        staged_database = (
            directory / _PENDING_DATABASE_FILENAME
        )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        # ----------------------------------------------------------
        # Reject unexpected filesystem entries.
        # ----------------------------------------------------------

        for path in (staged_database, manifest_path):

            if (
                _path_exists(path)
                and (
                    path.is_symlink()
                    or not path.is_file()
                )
            ):

                raise RestoreError(
                    "Unexpected restore staging entry:\n"
                    f"{path}"
                )

        # ----------------------------------------------------------
        # Remove the staged database first.
        #
        # A missing staged database is permitted when resuming
        # cleanup or following controlled acceptance.
        # ----------------------------------------------------------

        staged_database.unlink(missing_ok=True)

        # ----------------------------------------------------------
        # Remove the control record last.
        # ----------------------------------------------------------

        manifest_path.unlink(missing_ok=True)

        _log_restore(
            logs_dir,
            "Restoration staging cleanup completed successfully. "
            "Backup and recovery files retained.",
        )

    except RestoreError as exc:

        _log_restore(
            logs_dir,
            f"Restoration cleanup failed: {exc}",
            level=logging.ERROR,
        )

        raise

    except (OSError, ValueError, RuntimeError) as exc:

        _log_restore(
            logs_dir,
            f"Restoration cleanup failed: {exc}",
            level=logging.ERROR,
        )

        raise RestoreError(
            "Pending restoration cleanup failed:\n\n"
            f"{exc}\n\n"
            "Restoration cleanup has not been confirmed complete."
        ) from exc


# ----------------------------------------------------------------------
# Restore an existing operational database
# ----------------------------------------------------------------------

def restore_existing_database(
    operational_db_path: Path | str,
    restore_dir: Path | str,
    backup_dir: Path | str,
    *,
    logs_dir: Path | str | None = None,
) -> Path:
    """
    Restore an existing healthy OutpostX operational database
    from a previously staged database backup.

    A verified pre-restore safety backup is created before
    replacing the operational database contents.

    IMPORTANT:
        Development implementation for disposable database
        testing only.

        Automatic rollback is attempted if database
        replacement or post-replacement validation fails.

        Persistent restore-state tracking must be
        implemented before production use.

    Returns:
        Path to the verified pre-restore safety backup.

    Raises:
        RestoreError:
            Restoration could not proceed before database
            replacement began.

        RestoreRecoveredError:
            Restoration failed, but automatic recovery
            successfully restored and validated the
            original operational database.

        RestoreRecoveryFailedError:
            Restoration failed and automatic recovery
            could not be completed or validated.
            Normal OutpostX operation must not continue.
    """

    safety_backup = None
    replacement_started = False

    try:
        operational = (
            Path(operational_db_path).expanduser().resolve()
        )

        directory = Path(restore_dir).expanduser().resolve()

        # --------------------------------------------------------------
        # Validate the pending restore.
        # --------------------------------------------------------------

        staged_database = validate_pending_restore(directory)

        # --------------------------------------------------------------
        # Validate the operational database.
        # --------------------------------------------------------------

        if not operational.is_file():
            raise RestoreError(
                "Operational database does not exist:\n"
                f"{operational}"
            )

        if _same_file(staged_database, operational):
            raise RestoreError(
                "The staged database and operational database "
                "refer to the same physical file."
            )

        validate_restore_compatibility(operational)

        # --------------------------------------------------------------
        # Create and verify the pre-restore safety backup.
        # --------------------------------------------------------------

        safety_backup = create_pre_restore_backup(
            operational_db_path=operational,
            backup_dir=backup_dir,
        )

        _log_restore(
            logs_dir,
            f"Verified pre-restore safety backup created: "
            f"{safety_backup}",
        )


        # --------------------------------------------------------------
        # Revalidate the pending restore immediately before
        # replacing the operational database.
        # --------------------------------------------------------------

        staged_database = validate_pending_restore(directory)

        # --------------------------------------------------------------
        # TODO R3G:
        # Persist RESTORING state and safety backup information
        # before modifying the operational database.
        # --------------------------------------------------------------

        # --------------------------------------------------------------
        # Replace the operational database contents.
        # --------------------------------------------------------------

        _log_restore(
            logs_dir,
            "Replacing operational database contents.",
        )

        try:
            _replace_database_contents(
                source_path=staged_database,
                destination_path=operational,
            )

        except DatabaseReplacementError as exc:
            replacement_started = exc.replacement_started
            raise

        except Exception:
            # Conservatively assume that replacement may
            # have occurred if an unexpected error escapes.
            replacement_started = True
            raise

        replacement_started = True

        # --------------------------------------------------------------
        # Validate the restored operational database.
        # --------------------------------------------------------------

        validate_restore_compatibility(operational)

        _log_restore(
            logs_dir,
            "Database replacement and compatibility "
            "validation completed successfully.",
        )

        # --------------------------------------------------------------
        # TODO R3F:
        # Perform post-restore processing and final validation.
        #
        # TODO R3G:
        # Record successful restoration before staging cleanup.
        # --------------------------------------------------------------

        return safety_backup

    except Exception as exc:

        _log_restore(
            logs_dir,
            f"Existing database restoration failed: {exc}",
            level=logging.ERROR,
        )

        # --------------------------------------------------------------
        # Failure before database replacement.
        # --------------------------------------------------------------

        if not replacement_started:
            raise RestoreError(
                "Database restoration could not proceed:\n\n"
                f"{exc}"
            ) from exc

        # --------------------------------------------------------------
        # Database replacement may have modified the
        # operational database. Attempt automatic recovery.
        # --------------------------------------------------------------

        try:
            if safety_backup is None:
                raise RestoreError(
                    "No pre-restore safety backup is available."
                )

            _rollback_database(
                operational_db_path=operational,
                safety_backup_path=safety_backup,
            )

        except Exception as rollback_error:

            # ----------------------------------------------------------
            # Both restoration and recovery failed.
            # Preserve all available recovery files.
            # ----------------------------------------------------------

            raise RestoreRecoveryFailedError(
                "CRITICAL: Database restoration and "
                "automatic recovery failed.\n\n"
                f"Restore error:\n{exc}\n\n"
                f"Recovery error:\n{rollback_error}\n\n"
                "The operational database may be unusable.\n\n"
                "Pre-restore safety backup:\n"
                f"{safety_backup}\n\n"
                "Do not continue normal OutpostX operation.",
                safety_backup_path=safety_backup,
                restore_error=exc,
                recovery_error=rollback_error,
            ) from rollback_error

        # --------------------------------------------------------------
        # Restoration failed, but recovery succeeded.
        # --------------------------------------------------------------

        raise RestoreRecoveredError(
            "Database restoration failed:\n\n"
            f"{exc}\n\n"
            "Automatic recovery completed successfully.\n"
            "The original operational database contents "
            "have been restored and validated.\n\n"
            "Pre-restore safety backup:\n"
            f"{safety_backup}",
            safety_backup_path=safety_backup,
            restore_error=exc,
        ) from exc    

# ----------------------------------------------------------------------
# Missing operational database restoration
# ----------------------------------------------------------------------

def restore_missing_database(
    operational_db_path: Path | str,
    restore_dir: Path | str,
) -> Path:
    """
    Restore an OutpostX database when the operational
    database does not exist.

    The pending restore must be valid.

    No pre-restore safety backup is created because
    there is no existing operational database to protect.

    The selected backup and staged restore are preserved.

    Returns:
        Path to the restored operational database.

    Raises:
        RestoreError if restoration cannot be completed
        or the restored database fails validation.
    """

    try:
        operational = Path(operational_db_path).expanduser()
        directory = Path(restore_dir).expanduser().resolve()

        # --------------------------------------------------------------
        # Validate the pending restore.
        # --------------------------------------------------------------

        staged_database = validate_pending_restore(directory)

        # --------------------------------------------------------------
        # Confirm the operational database does not exist.
        # --------------------------------------------------------------

        if _path_exists(operational):
            raise RestoreError(
                "Operational database already exists:\n"
                f"{operational}"
            )

        operational = operational.resolve()

        # --------------------------------------------------------------
        # Check for residual SQLite sidecar files.
        # Do not delete or modify these files.
        # --------------------------------------------------------------

        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = operational.with_name(
                operational.name + suffix
            )

            if _path_exists(sidecar):
                raise RestoreError(
                    "Residual SQLite database file exists:\n"
                    f"{sidecar}\n\n"
                    "Restoration cannot safely proceed."
                )

        # --------------------------------------------------------------
        # TODO R3G:
        # Persist RESTORING state before recreating
        # the operational database.
        # --------------------------------------------------------------

        # --------------------------------------------------------------
        # Recreate the operational database using the
        # existing verified database backup mechanism.
        # --------------------------------------------------------------

        restored_path = backup_database(
            source_path=staged_database,
            backup_path=operational,
        )

        # --------------------------------------------------------------
        # Validate the restored operational database.
        # --------------------------------------------------------------

        validate_restore_compatibility(restored_path)

        # --------------------------------------------------------------
        # TODO R3F:
        # Perform post-restore processing and final validation.
        #
        # TODO R3G:
        # Record successful restoration before staging cleanup.
        # --------------------------------------------------------------

        return restored_path

    except (RestoreError, BackupError, OSError, RuntimeError) as exc:
        raise RestoreError(
            "Missing database restoration failed:\n\n"
            f"{exc}\n\n"
            "Do not continue normal OutpostX operation."
        ) from exc


# ----------------------------------------------------------------------
# Damaged operational database detection
# ----------------------------------------------------------------------

def _is_database_damaged(
    database_path: Path | str,
) -> bool:
    """
    Determine whether an operational database is
    demonstrably damaged.

    Returns:
        True  - Database damage confirmed.
        False - No database damage detected.

    Raises:
        RestoreError if the database cannot be safely
        examined or its condition cannot be established.

    Compatible with Python 3.10.
    """

    database = Path(database_path).expanduser()

    try:
        # Reject missing files, directories, and symbolic links

        if database.is_symlink() or not database.is_file():
            raise RestoreError(
                "Operational database is not a regular file:\n"
                f"{database}"
            )

        # Check the SQLite file header.

        with database.open("rb") as stream:
            header = stream.read(16)

        if header != b"SQLite format 3\x00":
            return True

        # Avoid opening a suspect database with residual
        # SQLite sidecar files.

        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = database.with_name(
                database.name + suffix
            )

            if _path_exists(sidecar):
                raise RestoreError(
                    "Database damage cannot be safely "
                    "established with residual SQLite files:\n"
                    f"{sidecar}"
                )

        # Check internal SQLite database integrity.

        uri = database.resolve().as_uri() + "?mode=ro"

        connection = sqlite3.connect(uri, uri=True)

        try:
            results = connection.execute(
                "PRAGMA integrity_check"
            ).fetchall()

        finally:
            connection.close()

        if results == [("ok",)]:
            return False

        if results:
            return True

        raise RestoreError(
            "Database integrity check returned no results."
        )

    except (OSError, sqlite3.Error, RuntimeError) as exc:
        raise RestoreError(
            "Unable to establish operational database "
            "condition:\n"
            f"{database}\n\n"
            f"{exc}"
        ) from exc

# ----------------------------------------------------------------------
# Damaged operational database restoration
# ----------------------------------------------------------------------

def restore_damaged_database(
    operational_db_path: Path | str,
    restore_dir: Path | str,
    backup_dir: Path | str,
    *,
    logs_dir: Path | str | None = None,
) -> tuple[Path, Path]:
    """
    Preserve a damaged operational database and restore
    a verified staged database.

    The damaged database and associated SQLite files
    are moved into a unique preservation directory.

    No attempt is made to repair the damaged database
    or automatically reverse a partial preservation.

    Returns:
        Tuple containing:
            Restored operational database path.
            Damaged database preservation directory.

    Raises:
        RestoreError if preservation or restoration fails.
    """

    damaged_dir = None

    try:
        operational = Path(operational_db_path).expanduser()
        directory = Path(restore_dir).expanduser().resolve()
        backups = Path(backup_dir).expanduser().resolve()

        # --------------------------------------------------------------
        # Validate pending restore before modifying any files.
        # --------------------------------------------------------------

        validate_pending_restore(directory)

        # --------------------------------------------------------------
        # Confirm operational database damage.
        # --------------------------------------------------------------

        if not _is_database_damaged(operational):
            raise RestoreError(
                "Operational database damage was not detected:\n"
                f"{operational}"
            )

        operational = operational.resolve()

        # --------------------------------------------------------------
        # Identify files requiring preservation.
        # --------------------------------------------------------------

        files_to_preserve = [operational]

        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = operational.with_name(
                operational.name + suffix
            )

            if _path_exists(sidecar):
                if sidecar.is_symlink() or not sidecar.is_file():
                    raise RestoreError(
                        "SQLite sidecar is not a regular file:\n"
                        f"{sidecar}"
                    )

                files_to_preserve.append(sidecar)

        # --------------------------------------------------------------
        # Create a unique damaged database preservation directory.
        # --------------------------------------------------------------

        backups.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")

        base_name = f"OutpostX-Damaged-{timestamp}"
        candidate = backups / base_name

        counter = 0

        while True:
            try:
                candidate.mkdir(exist_ok=False)
                damaged_dir = candidate
                break

            except FileExistsError:
                counter += 1
                candidate = backups / (
                    f"{base_name}-{counter:03d}"
                )

        # --------------------------------------------------------------
        # TODO R3G:
        # Persist RESTORING state and preservation directory
        # before moving any operational database files.
        # --------------------------------------------------------------

        # --------------------------------------------------------------
        # Preserve the damaged database and SQLite sidecar files.
        # --------------------------------------------------------------

        _log_restore(
            logs_dir,
            f"Preserving damaged database files in: {damaged_dir}",
            level=logging.WARNING,
        )

        for source in files_to_preserve:

            destination = damaged_dir / source.name

            if _path_exists(destination):
                raise RestoreError(
                    "Preservation destination already exists:\n"
                    f"{destination}"
                )

            source.rename(destination)

        _log_restore(
            logs_dir,
            "Damaged database files successfully preserved.",
        )

        # --------------------------------------------------------------
        # Reuse missing database restoration.
        # --------------------------------------------------------------

        restored_path = restore_missing_database(
            operational_db_path=operational,
            restore_dir=directory,
        )

        _log_restore(
            logs_dir,
            f"Operational database successfully recreated: "
            f"{restored_path}",
        )

        return restored_path, damaged_dir

    except (RestoreError, OSError, RuntimeError) as exc:

        preservation_info = ""

        if damaged_dir is not None:
            preservation_info = (
                "\n\nDamaged database preservation directory:\n"
                f"{damaged_dir}\n\n"
                "Original database files may be located in "
                "this directory or their original location."
            )

        raise RestoreError(
            "Damaged database restoration failed:\n\n"
            f"{exc}"
            f"{preservation_info}\n\n"
            "Do not continue normal OutpostX operation."
        ) from exc    

# ----------------------------------------------------------------------
# R3F - Post-restore database processing
# ----------------------------------------------------------------------

def finalize_restored_database(
    operational_db_path: Path | str,
) -> None:
    """
    Prepare a restored operational database for normal OutpostX use.

    Clear persistent message locks and perform final database
    compatibility validation.

    Raise RestoreError if post-restore processing fails.
    """

    try:
        operational = Path(
            operational_db_path
        ).expanduser().resolve()

        # Open the existing database in read/write mode.
        # Do not allow SQLite to create a missing database.

        uri = operational.as_uri() + "?mode=rw"

        with closing(sqlite3.connect(uri, uri=True)) as connection:

            # Clear stale message locks in a single transaction.
            # Preserve all other message fields and states.

            with connection:
                connection.execute(
                    """
                    UPDATE messages
                    SET is_locked = 0
                    WHERE is_locked = 1
                    """
                )

        # Perform final compatibility validation after
        # the database connection has been closed.

        validate_restore_compatibility(operational)

    except (RestoreError, sqlite3.Error, OSError, RuntimeError) as exc:

        raise RestoreError(
            "Post-restore database processing failed:\n\n"
            f"{exc}\n\n"
            "Do not continue normal OutpostX operation."
        ) from exc


# ----------------------------------------------------------------------
# R3G - Pending restore execution coordinator
# ----------------------------------------------------------------------

def execute_pending_restore(
    operational_db_path: Path | str,
    restore_dir: Path | str,
    backup_dir: Path | str,
    *,
    logs_dir: Path | str | None = None,
) -> RestoreResult:
    """
    Execute a previously staged OutpostX database restore.

    Responsibilities:
        - Validate the pending restore.
        - Determine the operational database condition.
        - Persist RESTORING state.
        - Execute the appropriate restoration method.
        - Perform post-restore processing.
        - Persist COMPLETED state.
        - Return the restoration result.

    Pending restore files are retained for subsequent cleanup.

    Raise RestoreError if restoration cannot be completed.
    """

    _log_restore(
        logs_dir,
        "---------------------------------------------------",
    )

    _log_restore(
        logs_dir,
        "Database restoration execution started.",
    )

    _log_restore(
        logs_dir,
        f"Operational database: {operational_db_path}",
    )

    _log_restore(
        logs_dir,
        f"Restore staging directory: {restore_dir}",
    )

    _log_restore(
        logs_dir,
        f"Backup directory: {backup_dir}",
    )

    operational = Path(
        operational_db_path
    ).expanduser()

    directory = Path(
        restore_dir
    ).expanduser().resolve()

    backups = Path(
        backup_dir
    ).expanduser().resolve()

    # --------------------------------------------------------------
    # Inspect the persistent restoration state.
    # --------------------------------------------------------------

    state = inspect_pending_restore(directory)

    if state is None:

        raise RestoreError(
            "No pending database restoration exists."
        )

    if state == _RESTORE_STATE_RESTORING:

        raise RestoreError(
            "A previous database restoration was started "
            "but was not confirmed complete.\n\n"
            "The pending restoration files have been retained.\n\n"
            "Do not repeat the database restoration."
        )

    if state == _RESTORE_STATE_COMPLETED:

        raise RestoreError(
            "The pending database restoration has "
            "already completed.\n\n"
            "Restoration cleanup is required."
        )

    if state == _RESTORE_STATE_ACCEPTED:

        raise RestoreError(
            "The current operational database has "
            "already been accepted.\n\n"
            "Restoration cleanup is required."
        )
    

    # --------------------------------------------------------------
    # Identify the validated staged database.
    # --------------------------------------------------------------

    staged_database = (
        directory / _PENDING_DATABASE_FILENAME
    )

    # --------------------------------------------------------------
    # Verify that the operational database is not a staging file.
    # --------------------------------------------------------------

    manifest_path = directory / _PENDING_MANIFEST_FILENAME

    if (
        _same_file(operational, staged_database)
        or _same_file(operational, manifest_path)
    ):
        raise RestoreError(
            "The operational database refers to a "
            "pending restore staging file."
        )

    # --------------------------------------------------------------
    # Determine the operational database condition.
    # --------------------------------------------------------------

    if not _path_exists(operational):

        database_condition = "MISSING"

    elif _is_database_damaged(operational):

        database_condition = "DAMAGED"

    else:

        # A database may be healthy but incompatible
        # with the current version of OutpostX.

        validate_restore_compatibility(operational)

        database_condition = "HEALTHY"

    operational = operational.resolve()

    _log_restore(
        logs_dir,
        f"Operational database condition: {database_condition}",
    )

    # --------------------------------------------------------------
    # Persist RESTORING before executing any restoration method.
    # --------------------------------------------------------------

    _transition_restore_state(
        directory,
        _RESTORE_STATE_RESTORING,
    )

    _log_restore(
        logs_dir,
        "Restoration state recorded: RESTORING",
    )

    # --------------------------------------------------------------
    # Execute the appropriate restoration method.
    # --------------------------------------------------------------

    result = RestoreResult(
        operational_db_path=operational,
    )

    try:

        if database_condition == "MISSING":

            _log_restore(
                logs_dir,
                "Recreating missing operational database.",
            )

            result.operational_db_path = restore_missing_database(
                operational_db_path=operational,
                restore_dir=directory,
            )

        elif database_condition == "DAMAGED":

            (
                result.operational_db_path,
                result.damaged_database_dir,
            ) = restore_damaged_database(
                operational_db_path=operational,
                restore_dir=directory,
                backup_dir=backups,
                logs_dir=logs_dir,
            )

        else:

            result.safety_backup_path = restore_existing_database(
                operational_db_path=operational,
                restore_dir=directory,
                backup_dir=backups,
                logs_dir=logs_dir,
            )

        _log_restore(
            logs_dir,
            "Database restoration method completed.",
        )

        # ----------------------------------------------------------
        # Perform common post-restore processing and final validation.
        # ----------------------------------------------------------

        _log_restore(
            logs_dir,
            "Starting post-restore processing and final validation.",
        )

        finalize_restored_database(
            result.operational_db_path
        )

        _log_restore(
            logs_dir,
            "Post-restore processing and final validation completed.",
        )

        # ----------------------------------------------------------
        # Persist successful restoration.
        # ----------------------------------------------------------

        _transition_restore_state(
            directory,
            _RESTORE_STATE_COMPLETED,
        )

        _log_restore(
            logs_dir,
            "Restoration state recorded: COMPLETED",
        )

        _log_restore(
            logs_dir,
            "Database restoration successfully completed.",
        )

        return result

    except RestoreRecoveredError as exc:

        _log_restore(
            logs_dir,
            "Database restoration failed, but the original "
            "operational database was successfully recovered "
            "and validated.",
            level=logging.WARNING,
        )

        _log_restore(
            logs_dir,
            f"Safety backup retained: {exc.safety_backup_path}",
        )

        _log_restore(
            logs_dir,
            str(exc),
            level=logging.WARNING,
        )

        raise

    except RestoreRecoveryFailedError as exc:

        _log_restore(
            logs_dir,
            "Database restoration and automatic recovery failed.",
            level=logging.ERROR,
        )

        if exc.safety_backup_path is not None:
            _log_restore(
                logs_dir,
                f"Safety backup location: {exc.safety_backup_path}",
            )

        _log_restore(
            logs_dir,
            str(exc),
            level=logging.ERROR,
        )

        raise

    except Exception as exc:

        _log_restore(
            logs_dir,
            f"Database restoration could not be completed: {exc}",
            level=logging.ERROR,
        )

        raise

# ----------------------------------------------------------------------
# R3G-4D - Controlled acceptance of the current operational database
# ----------------------------------------------------------------------

def accept_current_database(
    operational_db_path: Path | str,
    restore_dir: Path | str,
    *,
    logs_dir: Path | str | None = None,
) -> Path:
    """
    Accept the current operational database following an
    interrupted database restoration.

    The caller must obtain explicit operator authorization
    before invoking this function.

    Responsibilities:
        - Require RESTORING state.
        - Protect pending restoration files.
        - Validate the current operational database.
        - Perform post-restore database processing.
        - Persist ACCEPTED state.

    No database replacement or automatic rollback is performed.

    Pending restoration files and recovery files are retained
    for subsequent cleanup.

    Return the accepted operational database path.

    Raise RestoreError if acceptance cannot be completed.
    """

    _log_restore(
        logs_dir,
        f"Current database acceptance requested: "
        f"{operational_db_path}",
    )

    try:

        operational = Path(
            operational_db_path
        ).expanduser()

        directory = Path(
            restore_dir
        ).expanduser().resolve()

        # ----------------------------------------------------------
        # Acceptance is permitted only following an
        # interrupted restoration.
        # ----------------------------------------------------------

        state = inspect_pending_restore(directory)

        if state != _RESTORE_STATE_RESTORING:

            raise RestoreError(
                "Only an interrupted database restoration "
                "may be accepted."
            )

        # ----------------------------------------------------------
        # Verify that the operational database is not a
        # pending restoration staging file.
        # ----------------------------------------------------------

        staged_database = (
            directory / _PENDING_DATABASE_FILENAME
        )

        manifest_path = (
            directory / _PENDING_MANIFEST_FILENAME
        )

        if (
            _same_file(operational, staged_database)
            or _same_file(operational, manifest_path)
        ):
            raise RestoreError(
                "The operational database refers to a "
                "pending restore staging file."
            )

        # ----------------------------------------------------------
        # Require an existing regular operational database.
        # ----------------------------------------------------------

        if (
            operational.is_symlink()
            or not operational.is_file()
        ):
            raise RestoreError(
                "The operational database is missing "
                "or is not a regular file:\n"
                f"{operational}"
            )

        operational = operational.resolve()

        # ----------------------------------------------------------
        # Validate the operational database BEFORE making
        # any post-restore changes.
        # ----------------------------------------------------------

        validate_restore_compatibility(operational)

        _log_restore(
            logs_dir,
            "Current operational database passed "
            "compatibility validation.",
        )

        # ----------------------------------------------------------
        # Reuse existing post-restore processing and
        # final database validation.
        # ----------------------------------------------------------

        finalize_restored_database(operational)

        _log_restore(
            logs_dir,
            "Post-restore processing and final validation completed.",
        )

        # ----------------------------------------------------------
        # Persist explicit acceptance.
        # ----------------------------------------------------------

        _transition_restore_state(
            directory,
            _RESTORE_STATE_ACCEPTED,
        )

        _log_restore(
            logs_dir,
            "Restoration state recorded: ACCEPTED",
        )

        _log_restore(
            logs_dir,
            "Current operational database successfully accepted. "
            "No additional database replacement performed.",
        )

        return operational

    except (RestoreError, OSError, RuntimeError) as exc:

        _log_restore(
            logs_dir,
            f"Current database acceptance failed: {exc}",
            level=logging.ERROR,
        )

        raise RestoreError(
            "Current database acceptance failed:\n\n"
            f"{exc}\n\n"
            "Do not continue normal OutpostX operation."
        ) from exc
