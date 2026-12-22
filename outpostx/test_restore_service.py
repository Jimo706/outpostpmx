# test_restore_service.py
"""
Standalone tests for the OutpostX database restore service.

ER #212 - Database Backup and Restore.

R1D - Database compatibility validation.

Usage:
    python test_restore_service.py <database_path>

The source database is never intentionally modified.
All destructive tests are performed on disposable database copies.
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sqlite3
import tempfile

from contextlib import closing
from pathlib import Path

from services.backup_service import backup_database

from services.restore_service import (
    RestoreError,
    validate_restore_compatibility,
)


# ----------------------------------------------------------------------
# Test counters
# ----------------------------------------------------------------------

passed = 0
failed = 0


# ----------------------------------------------------------------------
# Test reporting
# ----------------------------------------------------------------------

def report(description: str, success: bool) -> None:
    global passed, failed

    if success:
        passed += 1
        print(f"PASS: {description}")
    else:
        failed += 1
        print(f"FAIL: {description}")


def expect_valid(description: str, db_path: Path) -> None:
    """Verify that compatibility validation succeeds."""

    try:
        validate_restore_compatibility(db_path)

    except Exception as exc:
        report(description, False)
        print(f"      Unexpected error: {exc}")

    else:
        report(description, True)


def expect_restore_error(
    description: str,
    db_path: Path,
    expected_text: str = "",
) -> None:
    """Verify that compatibility validation rejects a database."""

    try:
        validate_restore_compatibility(db_path)

    except RestoreError as exc:

        if expected_text:
            success = expected_text.lower() in str(exc).lower()
        else:
            success = True

        report(description, success)
        print(f"      {exc}")

    except Exception as exc:
        report(description, False)
        print(f"      Unexpected exception: {exc}")

    else:
        report(description, False)
        print("      Database was unexpectedly accepted.")


# ----------------------------------------------------------------------
# Database inspection helpers
# ----------------------------------------------------------------------

def open_readonly(db_path: Path) -> sqlite3.Connection:
    """Open a database using SQLite read-only mode."""

    uri = db_path.resolve().as_uri() + "?mode=ro"

    return sqlite3.connect(uri, uri=True)


def file_hash(path: Path) -> str:
    """Return the SHA-256 hash of a file."""

    digest = hashlib.sha256()

    with path.open("rb") as source:

        while True:
            block = source.read(65536)

            if not block:
                break

            digest.update(block)

    return digest.hexdigest()


def database_content_hash(db_path: Path) -> str:
    """Return a SHA-256 hash of the logical database contents."""

    digest = hashlib.sha256()

    with closing(open_readonly(db_path)) as conn:

        for line in conn.iterdump():
            digest.update(line.encode("utf-8"))
            digest.update(b"\n")

    return digest.hexdigest()


# ----------------------------------------------------------------------
# Disposable database helpers
# ----------------------------------------------------------------------

def make_test_copy(
    reference: Path,
    test_dir: Path,
    filename: str,
) -> Path:
    """Create an independent disposable database copy."""

    destination = test_dir / filename

    shutil.copy2(reference, destination)

    return destination


def modify_database(
    db_path: Path,
    statements: str,
) -> None:
    """
    Modify a disposable test database.

    Foreign key enforcement is disabled intentionally so that
    invalid database relationships can be introduced for testing.

    Never call this function against the operational database.
    """

    with closing(sqlite3.connect(str(db_path))) as conn:

        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.executescript(statements)
        conn.commit()


# ----------------------------------------------------------------------
# Compatibility validation tests
# ----------------------------------------------------------------------

def run_compatibility_tests(
    source: Path,
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R1D - DATABASE COMPATIBILITY VALIDATION")
    print("=" * 70)

    # ------------------------------------------------------------------
    # R1-04: Known-good source database
    # ------------------------------------------------------------------

    expect_valid(
        "R1-04: Known-good OutpostX database accepted",
        source,
    )

    # ------------------------------------------------------------------
    # R1-05: Newly created backup
    # ------------------------------------------------------------------

    expect_valid(
        "R1-05: Newly created backup accepted",
        reference,
    )

    # ------------------------------------------------------------------
    # R1-06: Nonexistent database
    # ------------------------------------------------------------------

    expect_restore_error(
        "R1-06: Nonexistent database rejected",
        test_dir / "nonexistent.db",
        "does not exist",
    )

    # ------------------------------------------------------------------
    # R1-07: Invalid database file
    # ------------------------------------------------------------------

    db = test_dir / "invalid.db"

    db.write_text(
        "This is not an SQLite database.",
        encoding="utf-8",
    )

    expect_restore_error(
        "R1-07: Invalid database file rejected",
        db,
    )

    # ------------------------------------------------------------------
    # R1-08: Unrelated SQLite database
    # ------------------------------------------------------------------

    db = test_dir / "unrelated.db"

    with closing(sqlite3.connect(str(db))) as conn:

        conn.execute(
            """
            CREATE TABLE unrelated (
                id INTEGER PRIMARY KEY,
                description TEXT
            );
            """
        )

        conn.commit()

    expect_restore_error(
        "R1-08: Unrelated SQLite database rejected",
        db,
        "Missing database objects",
    )

    # ------------------------------------------------------------------
    # R1-09: Missing required table
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "missing_table.db",
    )

    modify_database(
        db,
        """
        DROP TABLE interface_profiles;
        """,
    )

    expect_restore_error(
        "R1-09: Missing required table rejected",
        db,
        "Missing tables: interface_profiles",
    )

    # ------------------------------------------------------------------
    # R1-10: Missing required column
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "missing_column.db",
    )

    modify_database(
        db,
        """
        ALTER TABLE station_profiles
        RENAME COLUMN signature TO removed_signature;
        """,
    )

    expect_restore_error(
        "R1-10: Missing required column rejected",
        db,
        "Missing columns: signature",
    )

    # ------------------------------------------------------------------
    # R1-11: Missing required view
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "missing_view.db",
    )

    modify_database(
        db,
        """
        DROP VIEW v_messages_full;
        """,
    )

    expect_restore_error(
        "R1-11: Missing required view rejected",
        db,
        "v_messages_full",
    )

    # ------------------------------------------------------------------
    # R1-12: View missing required columns
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "incomplete_view.db",
    )

    modify_database(
        db,
        """
        DROP VIEW v_messages_full;

        CREATE VIEW v_messages_full AS
        SELECT msgidx, subject
        FROM messages;
        """,
    )

    expect_restore_error(
        "R1-12: Incomplete message view rejected",
        db,
        "Missing view columns",
    )

    # ------------------------------------------------------------------
    # R1-13: Invalid view definition
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "invalid_view.db",
    )

    modify_database(
        db,
        """
        DROP VIEW v_messages_full;

        CREATE VIEW v_messages_full AS
        SELECT *
        FROM nonexistent_table;
        """,
    )

    expect_restore_error(
        "R1-13: Invalid message view rejected",
        db,
    )

    # ------------------------------------------------------------------
    # R1-14: Missing required root folder
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "missing_root.db",
    )

    modify_database(
        db,
        """
        UPDATE folders
        SET name = 'Renamed Inbox'
        WHERE name = 'Inbox'
          AND parentidx IS NULL;
        """,
    )

    expect_restore_error(
        "R1-14: Missing required root folder rejected",
        db,
        "Required root folder is missing: Inbox",
    )

    # ------------------------------------------------------------------
    # R1-15: Duplicate required root folder
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "duplicate_root.db",
    )

    modify_database(
        db,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('Inbox', NULL);
        """,
    )

    expect_restore_error(
        "R1-15: Duplicate root folder rejected",
        db,
        "Duplicate root folder found: Inbox",
    )

    # ------------------------------------------------------------------
    # R1-16: Message references nonexistent folder
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "missing_message_folder.db",
    )

    modify_database(
        db,
        """
        UPDATE messages
        SET folderidx = (
            SELECT COALESCE(MAX(folderidx), 0) + 1
            FROM folders
        )
        WHERE msgidx = (
            SELECT MIN(msgidx)
            FROM messages
        );
        """,
    )

    expect_restore_error(
        "R1-16: Invalid message folder reference rejected",
        db,
    )

    # ------------------------------------------------------------------
    # R1-17: Message missing its body record
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "missing_message_body.db",
    )

    modify_database(
        db,
        """
        DELETE FROM message_bodies
        WHERE msgidx = (
            SELECT MIN(msgidx)
            FROM messages
        );
        """,
    )

    expect_restore_error(
        "R1-17: Missing message body rejected",
        db,
        "has no message body record",
    )

    # ------------------------------------------------------------------
    # R1-18: Message body without corresponding message
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "orphan_message_body.db",
    )

    modify_database(
        db,
        """
        INSERT INTO message_bodies (msgidx, message)
        VALUES (
            (
                SELECT COALESCE(MAX(msgidx), 0) + 1
                FROM messages
            ),
            'Orphan test message body'
        );
        """,
    )

    expect_restore_error(
        "R1-18: Orphan message body rejected",
        db,
    )

    # ------------------------------------------------------------------
    # R1-19: Foreign key violation
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "foreign_key_violation.db",
    )

    modify_database(
        db,
        """
        INSERT INTO node_paths (bbs_profile_id)
        VALUES (
            (
                SELECT COALESCE(MAX(id), 0) + 1
                FROM bbs_profiles
            )
        );
        """,
    )

    expect_restore_error(
        "R1-19: Foreign key violation rejected",
        db,
        "foreign key",
    )

    # ------------------------------------------------------------------
    # R1-20: Additional harmless table
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "additional_table.db",
    )

    modify_database(
        db,
        """
        CREATE TABLE future_feature (
            id INTEGER PRIMARY KEY,
            description TEXT
        );
        """,
    )

    expect_valid(
        "R1-20: Additional harmless table accepted",
        db,
    )

    # ------------------------------------------------------------------
    # R1-21: Additional harmless column
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "additional_column.db",
    )

    modify_database(
        db,
        """
        ALTER TABLE station_profiles
        ADD COLUMN future_setting TEXT;
        """,
    )

    expect_valid(
        "R1-21: Additional harmless column accepted",
        db,
    )

    # ------------------------------------------------------------------
    # R1-22: Empty optional configuration tables
    # ------------------------------------------------------------------

    db = make_test_copy(
        reference,
        test_dir,
        "empty_optional_tables.db",
    )

    modify_database(
        db,
        """
        DELETE FROM node_hops;
        DELETE FROM node_paths;
        DELETE FROM tactical_profiles;
        DELETE FROM bbs_logons;
        """,
    )

    expect_valid(
        "R1-22: Empty optional configuration tables accepted",
        db,
    )


# ----------------------------------------------------------------------
# Main test execution
# ----------------------------------------------------------------------

def run_tests(source: Path) -> None:

    print("=" * 70)
    print("OUTPOSTX RESTORE SERVICE TESTS")
    print("ER #212 - R1D")
    print("=" * 70)

    print(f"Source database: {source}")

    if not source.is_file():
        raise RuntimeError(
            f"Source database does not exist:\n{source}"
        )

    # Establish that the source is suitable for these tests.
    validate_restore_compatibility(source)

    # Some destructive tests require an existing message.
    with closing(open_readonly(source)) as conn:

        message_count = conn.execute(
            "SELECT COUNT(*) FROM messages;"
        ).fetchone()[0]

    if message_count == 0:
        raise RuntimeError(
            "The source database must contain at least one message "
            "for the message relationship tests."
        )

    print(f"Source database size: {source.stat().st_size:,} bytes")
    print(f"Source message count: {message_count:,}")

    # Capture the original source database fingerprints.
    original_file_hash = file_hash(source)
    original_content_hash = database_content_hash(source)

    with tempfile.TemporaryDirectory(
        prefix="outpostx-restore-test-"
    ) as temporary_directory:

        test_dir = Path(temporary_directory)

        print(f"Temporary directory: {test_dir}")

        # Create a verified, standalone reference database.
        reference = test_dir / "reference.db"

        backup_database(
            source_path=source,
            backup_path=reference,
        )

        print(f"Reference database: {reference}")

        # Run the destructive and nondestructive tests.
        run_compatibility_tests(
            source,
            reference,
            test_dir,
        )

    # ------------------------------------------------------------------
    # R1-23: Original source database file unchanged
    # ------------------------------------------------------------------

    print()
    print("=" * 70)
    print("SOURCE DATABASE PROTECTION")
    print("=" * 70)

    report(
        "R1-23: Original source database file unchanged",
        file_hash(source) == original_file_hash,
    )

    # ------------------------------------------------------------------
    # R1-24: Original source logical contents unchanged
    # ------------------------------------------------------------------

    report(
        "R1-24: Original source database logical contents unchanged",
        database_content_hash(source) == original_content_hash,
    )


# ----------------------------------------------------------------------
# Program entry point
# ----------------------------------------------------------------------

def main() -> int:

    parser = argparse.ArgumentParser(
        description="OutpostX restore compatibility validation tests."
    )

    parser.add_argument(
        "database",
        type=Path,
        help="Path to an existing OutpostX database.",
    )

    args = parser.parse_args()

    source = args.database.expanduser().resolve()

    try:
        run_tests(source)

    except Exception as exc:

        report("Test execution completed without errors", False)
        print(f"      {exc}")

    print()
    print("=" * 70)
    print("TEST SUMMARY")
    print("=" * 70)
    print(f"Passed: {passed}")
    print(f"Failed: {failed}")
    print(f"Total:  {passed + failed}")
    print("=" * 70)

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())