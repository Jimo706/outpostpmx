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
import os
import sqlite3
import tempfile

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from services.backup_service import (
    BackupError,
    backup_database,
    validate_database,
)


class RestoreError(RuntimeError):
    """Raised when a database restore or compatibility check fails."""
    pass

# ----------------------------------------------------------------------
# Restore staging configuration
# ----------------------------------------------------------------------

_PENDING_DATABASE_FILENAME = "pending_restore.db"
_PENDING_MANIFEST_FILENAME = "pending_restore.json"

_RESTORE_FORMAT_VERSION = 1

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


def _write_pending_manifest(
    manifest_path: Path,
    manifest: dict,
) -> None:
    """
    Publish the pending restore control record.

    Write and flush a temporary file before publishing the
    completed control record.

    The control record is the final staging completion marker.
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

        if _path_exists(manifest_path):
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
# Pending restore cancellation
# ----------------------------------------------------------------------

def cancel_pending_restore(
    restore_dir: Path | str,
) -> None:
    """
    Cancel a pending or incomplete database restore.

    Remove the pending restore control record first,
    followed by the staged database.

    No operational database, original backup, or
    pre-restore safety backup is intentionally modified.

    Cancellation is permitted even when the pending
    restore is incomplete or invalid.

    Raises:
        RestoreError: If cancellation cannot be completed.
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

        # --------------------------------------------------------------
        # Reject unexpected directory entries.
        # --------------------------------------------------------------

        for path in (manifest_path, staged_database):

            if (
                _path_exists(path)
                and not path.is_symlink()
                and not path.is_file()
            ):
                raise RestoreError(
                    "Unexpected restore staging entry:\n"
                    f"{path}"
                )

        # Do not remove SQLite sidecar files.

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

        # --------------------------------------------------------------
        # Remove the completion marker FIRST.
        # --------------------------------------------------------------

        manifest_path.unlink(missing_ok=True)

        # --------------------------------------------------------------
        # Remove the staged database.
        # --------------------------------------------------------------

        staged_database.unlink(missing_ok=True)

    except RestoreError:
        raise

    except (OSError, RuntimeError) as exc:
        raise RestoreError(
            f"Pending restore cancellation failed:\n{exc}"
        ) from exc