# test_restore_service.py
"""
Standalone tests for the OutpostX database restore service.

ER #212 - Database Backup and Restore.

R1D - Database compatibility validation.
R2E - Database restore staging and failure tests.

Usage:
    python test_restore_service.py <database_path>

The source database is never intentionally modified.
All destructive tests are performed on disposable database copies.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile

from datetime import datetime
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from services.backup_service import (
    BackupError,
    backup_database,
)

import services.restore_service as restore_service

from services.restore_service import (
    RestoreError,
    validate_restore_compatibility,
    stage_restore,
    has_pending_restore,
    validate_pending_restore,
    cancel_pending_restore,
    pre_restore_backup_path,
    create_pre_restore_backup,    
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


def expect_operation_error(
    description: str,
    operation,
    expected_text: str = "",
) -> None:
    """
    Verify that a restore service operation raises RestoreError.

    Optionally verify that the error contains expected text.
    """

    try:
        operation()

    except RestoreError as exc:

        if expected_text:
            success = (
                expected_text.lower() in str(exc).lower()
            )
        else:
            success = True

        report(description, success)
        print(f"      {exc}")

    except Exception as exc:

        report(description, False)
        print(f"      Unexpected exception: {exc}")

    else:

        report(description, False)
        print("      Operation unexpectedly succeeded.")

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
    print("ER #212 - R1D / R2E")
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

        # Run restore staging and source protection tests.
        run_staging_tests(
            reference,
            test_dir,
        )

        # Run manifest validation and cancellation tests.
        run_manifest_tests(
            reference,
            test_dir,
        )

        # Run simulated failures and cleanup tests.
        run_staging_failure_tests(
            reference,
            test_dir,
        )

        run_safety_backup_tests(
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
# R2E-A - Restore staging and source protection tests
# ----------------------------------------------------------------------

def run_staging_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R2E-A - RESTORE STAGING AND SOURCE PROTECTION")
    print("=" * 70)

    # Create an isolated environment for staging tests.

    staging_test_dir = test_dir / "staging_tests"
    staging_test_dir.mkdir()

    restore_dir = staging_test_dir / "restore"
    restore_dir.mkdir()

    # Use disposable copies for BOTH the operational
    # database and the selected backup.

    operational = make_test_copy(
        reference,
        staging_test_dir,
        "operational.db",
    )

    source = make_test_copy(
        reference,
        staging_test_dir,
        "selected_backup.db",
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    # Capture original database fingerprints.

    original_source_hash = file_hash(source)
    original_source_content = database_content_hash(source)

    original_operational_hash = file_hash(operational)
    original_operational_content = database_content_hash(
        operational
    )

    # ------------------------------------------------------------------
    # R2-01: Empty restore directory
    # ------------------------------------------------------------------

    report(
        "R2-01: No pending restore in empty directory",
        not has_pending_restore(restore_dir),
    )

    # ------------------------------------------------------------------
    # R2-02: Stage a valid database
    # ------------------------------------------------------------------

    result = stage_restore(
        source,
        operational,
        restore_dir,
    )

    report(
        "R2-02: Valid database successfully staged",
        result == staged_database
        and staged_database.is_file()
        and manifest_path.is_file(),
    )

    # ------------------------------------------------------------------
    # R2-03: Pending restore detected
    # ------------------------------------------------------------------

    report(
        "R2-03: Pending restore detected",
        has_pending_restore(restore_dir),
    )

    # ------------------------------------------------------------------
    # R2-04: Staged database compatibility
    # ------------------------------------------------------------------

    expect_valid(
        "R2-04: Staged database is compatible",
        staged_database,
    )

    # ------------------------------------------------------------------
    # R2-05: Staged database logical contents
    # ------------------------------------------------------------------

    report(
        "R2-05: Staged database contents match selected backup",
        database_content_hash(staged_database)
        == original_source_content,
    )

    # ------------------------------------------------------------------
    # R2-06: Manifest contents
    # ------------------------------------------------------------------

    manifest = json.loads(
        manifest_path.read_text(encoding="utf-8")
    )

    required_fields = {
        "format_version",
        "staged_at",
        "source_file",
        "database_file",
        "database_size",
        "sha256",
    }

    report(
        "R2-06: Pending restore manifest contents correct",
        required_fields.issubset(manifest)
        and manifest["format_version"] == 1
        and manifest["source_file"] == str(source.resolve())
        and manifest["database_file"] == "pending_restore.db"
        and manifest["database_size"]
            == staged_database.stat().st_size,
    )

    # ------------------------------------------------------------------
    # R2-07: Manifest checksum
    # ------------------------------------------------------------------

    report(
        "R2-07: Manifest SHA-256 checksum correct",
        manifest["sha256"] == file_hash(staged_database),
    )

    # ------------------------------------------------------------------
    # R2-08: Complete pending restore validation
    # ------------------------------------------------------------------

    result = validate_pending_restore(restore_dir)

    report(
        "R2-08: Pending restore successfully validated",
        result == staged_database,
    )

    # ------------------------------------------------------------------
    # R2-09: Reject second staging operation
    # ------------------------------------------------------------------

    staged_hash = file_hash(staged_database)
    manifest_hash = file_hash(manifest_path)

    expect_operation_error(
        "R2-09: Second staging operation rejected",
        lambda: stage_restore(
            source,
            operational,
            restore_dir,
        ),
        "already exists",
    )

    # ------------------------------------------------------------------
    # R2-10: Existing staging files preserved
    # ------------------------------------------------------------------

    report(
        "R2-10: Existing staging files remain unchanged",
        staged_database.is_file()
        and manifest_path.is_file()
        and file_hash(staged_database) == staged_hash
        and file_hash(manifest_path) == manifest_hash,
    )

    # Cancel the successful staging operation before
    # testing additional invalid source selections.

    cancel_pending_restore(restore_dir)

    # ------------------------------------------------------------------
    # R2-11: Reject nonexistent backup
    # ------------------------------------------------------------------

    expect_operation_error(
        "R2-11: Nonexistent backup rejected",
        lambda: stage_restore(
            staging_test_dir / "nonexistent.db",
            operational,
            restore_dir,
        ),
        "does not exist",
    )

    # ------------------------------------------------------------------
    # R2-12: Reject invalid database
    # ------------------------------------------------------------------

    invalid = staging_test_dir / "invalid.db"

    invalid.write_text(
        "This is not an SQLite database.",
        encoding="utf-8",
    )

    expect_operation_error(
        "R2-12: Invalid database rejected",
        lambda: stage_restore(
            invalid,
            operational,
            restore_dir,
        ),
    )

    # ------------------------------------------------------------------
    # R2-13: Reject incompatible database
    # ------------------------------------------------------------------

    incompatible = make_test_copy(
        reference,
        staging_test_dir,
        "incompatible.db",
    )

    modify_database(
        incompatible,
        """
        DROP TABLE interface_profiles;
        """,
    )

    expect_operation_error(
        "R2-13: Incompatible database rejected",
        lambda: stage_restore(
            incompatible,
            operational,
            restore_dir,
        ),
        "Missing tables: interface_profiles",
    )

    # ------------------------------------------------------------------
    # R2-14: Reject operational database
    # ------------------------------------------------------------------

    expect_operation_error(
        "R2-14: Operational database rejected",
        lambda: stage_restore(
            operational,
            operational,
            restore_dir,
        ),
        "operational OutpostX database",
    )

    # ------------------------------------------------------------------
    # R2-15: Source protection and staging cleanup
    # ------------------------------------------------------------------

    report(
        "R2-15: Original databases unchanged and staging clean",
        file_hash(source) == original_source_hash
        and database_content_hash(source)
            == original_source_content
        and file_hash(operational)
            == original_operational_hash
        and database_content_hash(operational)
            == original_operational_content
        and not list(restore_dir.iterdir()),
    )


# ----------------------------------------------------------------------
# R2E-B - Manifest validation and cancellation tests
# ----------------------------------------------------------------------

def run_manifest_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R2E-B - MANIFEST VALIDATION AND CANCELLATION")
    print("=" * 70)

    # Establish an isolated test environment.

    manifest_test_dir = test_dir / "manifest_tests"
    manifest_test_dir.mkdir()

    restore_dir = manifest_test_dir / "restore"
    restore_dir.mkdir()

    operational = make_test_copy(
        reference,
        manifest_test_dir,
        "operational.db",
    )

    source = make_test_copy(
        reference,
        manifest_test_dir,
        "selected_backup.db",
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    original_source_hash = file_hash(source)
    original_operational_hash = file_hash(operational)

    # --------------------------------------------------------------
    # Local test helpers
    # --------------------------------------------------------------

    def fresh_stage() -> None:
        """Cancel previous staging and create a fresh restore."""

        cancel_pending_restore(restore_dir)

        stage_restore(
            source,
            operational,
            restore_dir,
        )

    def read_manifest() -> dict:
        """Read the current pending restore control record."""

        return json.loads(
            manifest_path.read_text(encoding="utf-8")
        )

    def write_manifest(manifest: dict) -> None:
        """Write a deliberately modified control record."""

        manifest_path.write_text(
            json.dumps(manifest, indent=4) + "\n",
            encoding="utf-8",
        )

    def change_manifest(field: str, value) -> None:
        """Change one field in the pending restore manifest."""

        manifest = read_manifest()
        manifest[field] = value
        write_manifest(manifest)

    def staging_is_empty() -> bool:
        """Verify that no staging files remain."""

        return (
            not has_pending_restore(restore_dir)
            and not list(restore_dir.iterdir())
        )

    # ------------------------------------------------------------------
    # R2-16: Incomplete staging - database only
    # ------------------------------------------------------------------

    fresh_stage()

    manifest_path.unlink()

    expect_operation_error(
        "R2-16: Database-only staging rejected",
        lambda: validate_pending_restore(restore_dir),
        "control record is missing",
    )

    # ------------------------------------------------------------------
    # R2-17: Incomplete staging - manifest only
    # ------------------------------------------------------------------

    fresh_stage()

    staged_database.unlink()

    expect_operation_error(
        "R2-17: Manifest-only staging rejected",
        lambda: validate_pending_restore(restore_dir),
        "database is missing",
    )

    # ------------------------------------------------------------------
    # R2-18: Reject staging over incomplete restore
    # ------------------------------------------------------------------

    fresh_stage()

    manifest_path.unlink()

    expect_operation_error(
        "R2-18: Staging over incomplete restore rejected",
        lambda: stage_restore(
            source,
            operational,
            restore_dir,
        ),
        "incomplete database restore staging",
    )

    # ------------------------------------------------------------------
    # R2-19: Invalid JSON control record
    # ------------------------------------------------------------------

    fresh_stage()

    manifest_path.write_text(
        "{ This is not valid JSON.",
        encoding="utf-8",
    )

    expect_operation_error(
        "R2-19: Invalid JSON control record rejected",
        lambda: validate_pending_restore(restore_dir),
        "Pending restore validation failed",
    )

    # ------------------------------------------------------------------
    # R2-20: Invalid JSON object type
    # ------------------------------------------------------------------

    fresh_stage()

    manifest_path.write_text(
        json.dumps(["not", "a", "manifest"]),
        encoding="utf-8",
    )

    expect_operation_error(
        "R2-20: Invalid JSON object type rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore control record",
    )

    # ------------------------------------------------------------------
    # R2-21: Missing required manifest field
    # ------------------------------------------------------------------

    fresh_stage()

    manifest = read_manifest()
    del manifest["sha256"]
    write_manifest(manifest)

    expect_operation_error(
        "R2-21: Missing required manifest field rejected",
        lambda: validate_pending_restore(restore_dir),
        "Missing fields: sha256",
    )

    # ------------------------------------------------------------------
    # R2-22: Unsupported manifest version
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest("format_version", 999)

    expect_operation_error(
        "R2-22: Unsupported manifest version rejected",
        lambda: validate_pending_restore(restore_dir),
        "Unsupported pending restore control record format",
    )

    # ------------------------------------------------------------------
    # R2-23: Invalid manifest timestamp
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest("staged_at", "not-a-timestampZ")

    expect_operation_error(
        "R2-23: Invalid manifest timestamp rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore timestamp",
    )

    # ------------------------------------------------------------------
    # R2-24: Invalid source filename
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest("source_file", "")

    expect_operation_error(
        "R2-24: Invalid source filename rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore source filename",
    )

    # ------------------------------------------------------------------
    # R2-25: Unexpected staged database filename
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest(
        "database_file",
        "../operational.db",
    )

    expect_operation_error(
        "R2-25: Unexpected staged database filename rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore database filename",
    )

    # ------------------------------------------------------------------
    # R2-26: Invalid database size field
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest("database_size", -1)

    expect_operation_error(
        "R2-26: Invalid database size field rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore database size",
    )

    # ------------------------------------------------------------------
    # R2-27: Database size mismatch
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest(
        "database_size",
        staged_database.stat().st_size + 1,
    )

    expect_operation_error(
        "R2-27: Database size mismatch rejected",
        lambda: validate_pending_restore(restore_dir),
        "Pending restore database size mismatch",
    )

    # ------------------------------------------------------------------
    # R2-28: Invalid checksum format
    # ------------------------------------------------------------------

    fresh_stage()

    change_manifest("sha256", "Z" * 64)

    expect_operation_error(
        "R2-28: Invalid checksum format rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore database checksum",
    )

    # ------------------------------------------------------------------
    # R2-29: Database checksum mismatch
    # ------------------------------------------------------------------

    fresh_stage()

    # Modify one byte without changing the file size.

    with staged_database.open("r+b") as staged_file:

        staged_file.seek(100)
        original_byte = staged_file.read(1)

        staged_file.seek(100)
        staged_file.write(
            bytes([original_byte[0] ^ 1])
        )

    expect_operation_error(
        "R2-29: Database checksum mismatch rejected",
        lambda: validate_pending_restore(restore_dir),
        "Pending restore database checksum mismatch",
    )

    # ------------------------------------------------------------------
    # R2-30: Incompatible database with matching checksum
    # ------------------------------------------------------------------

    fresh_stage()

    # Make a valid SQLite database incompatible with OutpostX.

    modify_database(
        staged_database,
        """
        DROP TABLE interface_profiles;
        """,
    )

    # Recalculate the manifest size and checksum so that
    # both checks pass despite the incompatible schema.

    manifest = read_manifest()

    manifest["database_size"] = (
        staged_database.stat().st_size
    )

    manifest["sha256"] = file_hash(staged_database)

    write_manifest(manifest)

    expect_operation_error(
        "R2-30: Incompatible database with matching checksum rejected",
        lambda: validate_pending_restore(restore_dir),
        "Missing tables: interface_profiles",
    )

    # ------------------------------------------------------------------
    # R2-31: Original backup no longer accessible
    # ------------------------------------------------------------------

    fresh_stage()

    unavailable_source = (
        manifest_test_dir / "unavailable_backup.db"
    )

    source.rename(unavailable_source)

    try:

        result = validate_pending_restore(restore_dir)

        report(
            "R2-31: Pending restore valid without original backup",
            result == staged_database
            and not source.exists(),
        )

    finally:

        unavailable_source.rename(source)

    # ------------------------------------------------------------------
    # R2-32: Cancel valid pending restore
    # ------------------------------------------------------------------

    fresh_stage()

    validate_pending_restore(restore_dir)

    cancel_pending_restore(restore_dir)

    report(
        "R2-32: Valid pending restore successfully cancelled",
        staging_is_empty(),
    )

    # ------------------------------------------------------------------
    # R2-33: Cancel invalid pending restore
    # ------------------------------------------------------------------

    fresh_stage()

    manifest_path.write_text(
        "Invalid manifest",
        encoding="utf-8",
    )

    cancel_pending_restore(restore_dir)

    report(
        "R2-33: Invalid pending restore successfully cancelled",
        staging_is_empty(),
    )

    # ------------------------------------------------------------------
    # R2-34: Cancel incomplete pending restore
    # ------------------------------------------------------------------

    # Test database-only staging.

    fresh_stage()

    manifest_path.unlink()

    cancel_pending_restore(restore_dir)

    database_only_cancelled = staging_is_empty()

    # Test manifest-only staging.

    fresh_stage()

    staged_database.unlink()

    cancel_pending_restore(restore_dir)

    manifest_only_cancelled = staging_is_empty()

    report(
        "R2-34: Both incomplete staging conditions cancelled",
        database_only_cancelled
        and manifest_only_cancelled,
    )

    # ------------------------------------------------------------------
    # R2-35: Repeated cancellation and successful restaging
    # ------------------------------------------------------------------

    cancel_pending_restore(restore_dir)
    cancel_pending_restore(restore_dir)

    repeated_cancellation_ok = staging_is_empty()

    fresh_stage()

    result = validate_pending_restore(restore_dir)

    restaging_ok = (
        result == staged_database
        and has_pending_restore(restore_dir)
    )

    cancel_pending_restore(restore_dir)

    report(
        "R2-35: Repeated cancellation and restaging successful",
        repeated_cancellation_ok
        and restaging_ok
        and staging_is_empty()
        and file_hash(source) == original_source_hash
        and file_hash(operational)
            == original_operational_hash,
    )

# ----------------------------------------------------------------------
# R2E-C - Simulated failures and cleanup tests
# ----------------------------------------------------------------------

def run_staging_failure_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R2E-C - SIMULATED FAILURES AND CLEANUP")
    print("=" * 70)

    # Establish an isolated test environment.

    failure_test_dir = test_dir / "failure_tests"
    failure_test_dir.mkdir()

    restore_dir = failure_test_dir / "restore"
    restore_dir.mkdir()

    operational = make_test_copy(
        reference,
        failure_test_dir,
        "operational.db",
    )

    source = make_test_copy(
        reference,
        failure_test_dir,
        "selected_backup.db",
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    # Capture original database fingerprints.

    original_source_hash = file_hash(source)
    original_source_content = database_content_hash(source)

    original_operational_hash = file_hash(operational)
    original_operational_content = database_content_hash(
        operational
    )

    # Save references to the real functions before patching.

    real_validate = (
        restore_service.validate_restore_compatibility
    )

    real_fsync = os.fsync
    real_unlink = Path.unlink

    # --------------------------------------------------------------
    # Local test helpers
    # --------------------------------------------------------------

    def staging_is_empty() -> bool:
        """Verify that no staging files remain."""

        return (
            not has_pending_restore(restore_dir)
            and not list(restore_dir.iterdir())
        )

    def attempt_stage() -> Path:
        """Attempt a normal database staging operation."""

        return stage_restore(
            source,
            operational,
            restore_dir,
        )

    def databases_unchanged() -> bool:
        """Verify physical and logical database protection."""

        return (
            file_hash(source) == original_source_hash
            and database_content_hash(source)
                == original_source_content
            and file_hash(operational)
                == original_operational_hash
            and database_content_hash(operational)
                == original_operational_content
        )

    def failure_and_cleanup_verified(
        operation,
        expected_text: str,
    ) -> bool:
        """
        Verify the expected RestoreError, staging cleanup,
        and protection of the original databases.
        """

        try:
            operation()

        except RestoreError as exc:

            print(f"      {exc}")

            return (
                expected_text.lower() in str(exc).lower()
                and staging_is_empty()
                and databases_unchanged()
            )

        except Exception as exc:

            print(f"      Unexpected exception: {exc}")
            return False

        else:

            print("      Operation unexpectedly succeeded.")
            return False

    # ------------------------------------------------------------------
    # R2-36: Nonexistent restore directory
    # ------------------------------------------------------------------

    missing_directory = (
        failure_test_dir / "nonexistent_restore"
    )

    expect_operation_error(
        "R2-36: Nonexistent restore directory rejected",
        lambda: stage_restore(
            source,
            operational,
            missing_directory,
        ),
        "Restore directory does not exist",
    )

    # ------------------------------------------------------------------
    # R2-37: Physical file alias of operational database
    # ------------------------------------------------------------------

    # A hard link has a different filename but refers to
    # the same physical file as the operational database.

    alias = failure_test_dir / "operational_alias.db"

    os.link(operational, alias)

    try:

        expect_operation_error(
            "R2-37: Operational database file alias rejected",
            lambda: stage_restore(
                alias,
                operational,
                restore_dir,
            ),
            "operational OutpostX database",
        )

    finally:

        alias.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # R2-38: Unexpected SQLite staging sidecar files
    # ------------------------------------------------------------------

    sidecar_tests_ok = True

    for suffix in ("-journal", "-wal", "-shm"):

        sidecar = staged_database.with_name(
            staged_database.name + suffix
        )

        sidecar_content = b"Simulated SQLite sidecar file"

        sidecar.write_bytes(sidecar_content)

        try:

            rejected = False

            try:
                attempt_stage()

            except RestoreError as exc:

                print(f"      {exc}")

                rejected = (
                    "unexpected SQLite staging file"
                    in str(exc)
                )

            sidecar_tests_ok = (
                sidecar_tests_ok
                and rejected
                and sidecar.is_file()
                and sidecar.read_bytes() == sidecar_content
                and not staged_database.exists()
                and not manifest_path.exists()
            )

        finally:

            sidecar.unlink(missing_ok=True)

    report(
        "R2-38: All unexpected SQLite sidecar files rejected",
        sidecar_tests_ok
        and staging_is_empty()
        and databases_unchanged(),
    )

    # ------------------------------------------------------------------
    # R2-39: Simulated database backup failure
    # ------------------------------------------------------------------

    with patch.object(
        restore_service,
        "backup_database",
        side_effect=BackupError(
            "Simulated database backup failure."
        ),
    ):

        success = failure_and_cleanup_verified(
            attempt_stage,
            "Simulated database backup failure",
        )

    report(
        "R2-39: Database backup failure handled safely",
        success,
    )

    # ------------------------------------------------------------------
    # R2-40: Simulated staged database validation failure
    # ------------------------------------------------------------------

    def fail_staged_validation(db_path):

        path = Path(db_path).resolve()

        if path == staged_database.resolve():

            raise RestoreError(
                "Simulated staged database validation failure."
            )

        return real_validate(db_path)

    with patch.object(
        restore_service,
        "validate_restore_compatibility",
        side_effect=fail_staged_validation,
    ):

        success = failure_and_cleanup_verified(
            attempt_stage,
            "Simulated staged database validation failure",
        )

    report(
        "R2-40: Staged database validation failure handled safely",
        success,
    )

    # ------------------------------------------------------------------
    # R2-41: Simulated manifest checksum calculation failure
    # ------------------------------------------------------------------

    with patch.object(
        restore_service,
        "_calculate_sha256",
        side_effect=OSError(
            "Simulated checksum calculation failure."
        ),
    ):

        success = failure_and_cleanup_verified(
            attempt_stage,
            "Simulated checksum calculation failure",
        )

    report(
        "R2-41: Checksum calculation failure handled safely",
        success,
    )

    # ------------------------------------------------------------------
    # R2-42: Simulated manifest synchronization failure
    # ------------------------------------------------------------------

    # Allow database backup synchronization to succeed.
    # Fail synchronization only while writing the manifest.

    real_write_manifest = (
        restore_service._write_pending_manifest
    )

    def fail_manifest_sync(manifest_file, manifest):

        with patch.object(
            restore_service.os,
            "fsync",
            side_effect=OSError(
                "Simulated manifest synchronization failure."
            ),
        ):

            return real_write_manifest(
                manifest_file,
                manifest,
            )

    with patch.object(
        restore_service,
        "_write_pending_manifest",
        side_effect=fail_manifest_sync,
    ):

        success = failure_and_cleanup_verified(
            attempt_stage,
            "Simulated manifest synchronization failure",
        )

    report(
        "R2-42: Manifest synchronization failure handled safely",
        success,
    )

    # ------------------------------------------------------------------
    # R2-43: Simulated manifest publication failure
    # ------------------------------------------------------------------

    real_replace = os.replace

    def fail_manifest_publication(
        source_path,
        destination_path,
        *args,
        **kwargs,
    ):

        if (
            Path(destination_path).resolve()
            == manifest_path.resolve()
        ):

            raise OSError(
                "Simulated manifest publication failure."
            )

        return real_replace(
            source_path,
            destination_path,
            *args,
            **kwargs,
        )

    with patch.object(
        restore_service.os,
        "replace",
        side_effect=fail_manifest_publication,
    ):

        success = failure_and_cleanup_verified(
            attempt_stage,
            "Simulated manifest publication failure",
        )

    report(
        "R2-43: Manifest publication failure handled safely",
        success,
    )

    # ------------------------------------------------------------------
    # R2-44: Simulated cancellation failure and recovery
    # ------------------------------------------------------------------

    attempt_stage()

    staged_hash_before_cancel = file_hash(
        staged_database
    )

    def fail_staged_unlink(path, *args, **kwargs):

        if path.resolve() == staged_database.resolve():

            raise PermissionError(
                "Simulated staged database removal failure."
            )

        return real_unlink(
            path,
            *args,
            **kwargs,
        )

    cancellation_rejected = False

    with patch.object(
        Path,
        "unlink",
        new=fail_staged_unlink,
    ):

        try:

            cancel_pending_restore(restore_dir)

        except RestoreError as exc:

            print(f"      {exc}")

            cancellation_rejected = (
                "Simulated staged database removal failure"
                in str(exc)
            )

    # The manifest should have been removed FIRST.
    # The staged database should remain intact.

    incomplete_state_ok = (
        not manifest_path.exists()
        and not has_pending_restore(restore_dir)
        and staged_database.is_file()
        and file_hash(staged_database)
            == staged_hash_before_cancel
    )

    # With the simulated failure removed, retry cancellation.

    cancel_pending_restore(restore_dir)

    report(
        "R2-44: Interrupted cancellation safely recovered",
        cancellation_rejected
        and incomplete_state_ok
        and staging_is_empty()
        and databases_unchanged(),
    )

    # ------------------------------------------------------------------
    # R2-45: Successful restaging and final protection
    # ------------------------------------------------------------------

    result = attempt_stage()

    restaging_ok = (
        result == staged_database
        and has_pending_restore(restore_dir)
        and validate_pending_restore(restore_dir)
            == staged_database
        and database_content_hash(staged_database)
            == original_source_content
    )

    cancel_pending_restore(restore_dir)

    report(
        "R2-45: Restaging, database protection and cleanup verified",
        restaging_ok
        and staging_is_empty()
        and databases_unchanged(),
    )

# ----------------------------------------------------------------------
# R3B: Pre-restore safety backup tests
# ----------------------------------------------------------------------

def run_safety_backup_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify pre-restore safety backup filename generation,
    backup creation, validation, and failure handling.

    All tests operate on disposable database copies.
    """

    print("\n--- R3B: Pre-restore safety backup tests ---")

    work_dir = test_dir / "safety_backup_tests"
    work_dir.mkdir()

    backup_dir = work_dir / "backup"
    backup_dir.mkdir()

    operational = make_test_copy(
        reference,
        work_dir,
        "operational.db",
    )

    original_hash = file_hash(operational)
    original_content = database_content_hash(operational)

    frozen_time = datetime(2026, 12, 23, 12, 0, 0)
    stem = "OutpostX-PreRestore-20261223-120000"

    # --------------------------------------------------------------
    # Filename generation
    # --------------------------------------------------------------

    with patch.object(restore_service, "datetime") as mock_dt:
        mock_dt.now.return_value = frozen_time

        p1 = pre_restore_backup_path(backup_dir)

        report(
            "R3B-24: Correct safety backup filename",
            p1 == backup_dir / f"{stem}.db",
        )

        report(
            "R3B-25: Filename generation creates no file",
            not p1.exists(),
        )

        p1.write_bytes(b"Existing backup 1")
        p1_hash = file_hash(p1)

        p2 = pre_restore_backup_path(backup_dir)

        report(
            "R3B-26: Single filename collision",
            p2.name == f"{stem}-001.db",
        )

        p2.write_bytes(b"Existing backup 2")
        p2_hash = file_hash(p2)

        p3 = pre_restore_backup_path(backup_dir)

        report(
            "R3B-27: Multiple filename collisions",
            p3.name == f"{stem}-002.db",
        )

        report(
            "R3B-28: Existing backup contents preserved",
            file_hash(p1) == p1_hash
            and file_hash(p2) == p2_hash
            and not p3.exists(),
        )

    expect_operation_error(
        "R3B-29: Reject nonexistent backup directory",
        lambda: pre_restore_backup_path(
            work_dir / "missing_directory"
        ),
        "Backup directory does not exist",
    )

    # Remove filename test placeholders.
    p1.unlink()
    p2.unlink()

    # --------------------------------------------------------------
    # Successful safety backup creation
    # --------------------------------------------------------------

    with patch.object(restore_service, "datetime") as mock_dt:
        mock_dt.now.return_value = frozen_time

        safety1 = create_pre_restore_backup(
            operational,
            backup_dir,
        )

        report(
            "R3B-30: Create safety backup",
            safety1.is_file()
            and safety1.name == f"{stem}.db",
        )

        expect_valid(
            "R3B-31: Safety backup compatibility",
            safety1,
        )

        report(
            "R3B-32: Safety backup logical contents match",
            database_content_hash(safety1)
            == original_content,
        )

        safety1_hash = file_hash(safety1)

        safety2 = create_pre_restore_backup(
            operational,
            backup_dir,
        )

        report(
            "R3B-33: Multiple safety backups preserved",
            safety2.is_file()
            and safety2.name == f"{stem}-001.db"
            and file_hash(safety1) == safety1_hash
            and database_content_hash(safety2)
            == original_content,
        )

    # --------------------------------------------------------------
    # Invalid source and destination tests
    # --------------------------------------------------------------

    expect_operation_error(
        "R3B-34: Reject missing operational database",
        lambda: create_pre_restore_backup(
            work_dir / "missing.db",
            backup_dir,
        ),
        "Database file does not exist",
    )

    invalid_db = work_dir / "invalid.db"
    invalid_db.write_text(
        "This is not a SQLite database.",
        encoding="utf-8",
    )

    expect_operation_error(
        "R3B-35: Reject invalid operational database",
        lambda: create_pre_restore_backup(
            invalid_db,
            backup_dir,
        ),
        "Pre-restore safety backup failed",
    )

    incompatible_db = make_test_copy(
        reference,
        work_dir,
        "incompatible.db",
    )

    modify_database(
        incompatible_db,
        "DROP TABLE interface_profiles;",
    )

    expect_operation_error(
        "R3B-36: Reject incompatible operational database",
        lambda: create_pre_restore_backup(
            incompatible_db,
            backup_dir,
        ),
        "interface_profiles",
    )

    expect_operation_error(
        "R3B-37: Reject missing backup destination",
        lambda: create_pre_restore_backup(
            operational,
            work_dir / "missing_backup",
        ),
        "Backup directory does not exist",
    )

    # --------------------------------------------------------------
    # Simulated backup creation failure
    # --------------------------------------------------------------

    files_before = set(backup_dir.iterdir())

    with patch.object(
        restore_service,
        "backup_database",
        side_effect=BackupError(
            "Simulated safety backup creation failure"
        ),
    ):
        expect_operation_error(
            "R3B-38: Simulated backup creation failure",
            lambda: create_pre_restore_backup(
                operational,
                backup_dir,
            ),
            "Simulated safety backup creation failure",
        )

    report(
        "R3B-38A: Failed creation leaves backups unchanged",
        set(backup_dir.iterdir()) == files_before
        and file_hash(safety1) == safety1_hash,
    )

    # --------------------------------------------------------------
    # Simulated post-backup compatibility validation failure
    # --------------------------------------------------------------

    real_validate = restore_service.validate_restore_compatibility

    def simulated_validation_failure(db_path):
        if Path(db_path).resolve() == operational.resolve():
            real_validate(db_path)
        else:
            raise RestoreError(
                "Simulated safety backup validation failure"
            )

    files_before = set(backup_dir.iterdir())

    with patch.object(
        restore_service,
        "validate_restore_compatibility",
        side_effect=simulated_validation_failure,
    ):
        expect_operation_error(
            "R3B-39: Simulated safety backup validation failure",
            lambda: create_pre_restore_backup(
                operational,
                backup_dir,
            ),
            "Simulated safety backup validation failure",
        )

    files_after = set(backup_dir.iterdir())
    retained_files = files_after - files_before

    report(
        "R3B-40: Failed validation retains published backup",
        len(retained_files) == 1
        and all(p.is_file() for p in retained_files)
        and files_before.issubset(files_after)
        and file_hash(safety1) == safety1_hash,
    )

    # --------------------------------------------------------------
    # Final operational database protection checks
    # --------------------------------------------------------------

    report(
        "R3B-41: Operational database physical contents unchanged",
        file_hash(operational) == original_hash,
    )

    report(
        "R3B-42: Operational database logical contents unchanged",
        database_content_hash(operational) == original_content,
    )


# ----------------------------------------------------------------------
# Program entry point
# ----------------------------------------------------------------------

def main() -> int:

    parser = argparse.ArgumentParser(
        description="OutpostX database restore service tests."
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