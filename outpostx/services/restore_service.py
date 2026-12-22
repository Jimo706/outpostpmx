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

import sqlite3
from contextlib import closing
from pathlib import Path

from services.backup_service import (
    BackupError,
    validate_database,
)


class RestoreError(RuntimeError):
    """Raised when a database restore or compatibility check fails."""
    pass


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