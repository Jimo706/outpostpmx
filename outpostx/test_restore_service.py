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
import time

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
    DatabaseReplacementError,    
    restore_existing_database,
    RestoreRecoveredError,
    RestoreRecoveryFailedError,
    restore_missing_database,
    restore_damaged_database,
    finalize_restored_database,
    RestoreResult,
    execute_pending_restore,
    inspect_pending_restore,
    accept_current_database,
    cleanup_pending_restore,
    _transition_restore_state,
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


        # Sequence thfougo all automated restore tests
        run_compatibility_tests(source, reference, test_dir)    # Run the destructive and nondestructive tests.
        run_staging_tests(reference, test_dir)                  # Run restore staging and source protection tests.
        run_manifest_tests(reference, test_dir)                 # Run manifest validation and cancellation tests.
        run_staging_failure_tests(reference, test_dir)          # Run simulated failures and cleanup tests.
        run_safety_backup_tests(reference, test_dir)
        run_replacement_tests(reference, test_dir)
        run_restore_orchestration_tests(reference, test_dir)
        run_lock_handling_tests(reference, test_dir)
        run_successful_recovery_tests(reference, test_dir)
        run_failed_recovery_tests(reference, test_dir)
        run_exception_regression_tests(reference, test_dir)    
        run_missing_database_tests(reference, test_dir,)        # Run missing operational database restoration tests.
        run_damaged_database_tests(reference, test_dir,)        # Run damaged operational database restoration tests.
        run_post_restore_tests(reference, test_dir)
        run_restore_state_tests(reference, test_dir)
        run_restore_coordinator_tests(reference, test_dir)
        run_restore_acceptance_tests(reference, test_dir)
        run_restore_cleanup_tests(reference, test_dir)    
        run_manifest_filename_tests(reference, test_dir)            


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
        "state",
        "staged_at",
        "source_file",
        "database_file",
        "database_size",
        "sha256",
    }

    report(
        "R2-06: Pending restore manifest contents correct",
        required_fields.issubset(manifest)
        and manifest["format_version"] == 2
        and manifest["state"] == "STAGED"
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
        """Reset disposable test staging and create a fresh restore."""

        staged_database.unlink(missing_ok=True)
        manifest_path.unlink(missing_ok=True)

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
    # R2-33: Reject cancellation of an unreadable manifest
    # ------------------------------------------------------------------

    fresh_stage()

    manifest_path.write_text(
        "Invalid manifest",
        encoding="utf-8",
    )

    original_manifest = manifest_path.read_bytes()
    original_staged_hash = file_hash(staged_database)

    cancellation_rejected = False

    try:
        cancel_pending_restore(restore_dir)

    except RestoreError as exc:

        print(f"      {exc}")

        cancellation_rejected = True

    report(
        "R2-33: Invalid manifest cancellation rejected",
        cancellation_rejected
        and manifest_path.is_file()
        and staged_database.is_file()
        and manifest_path.read_bytes() == original_manifest
        and file_hash(staged_database) == original_staged_hash,
    )

    # ------------------------------------------------------------------
    # R2-34: Cancellation of incomplete staging
    # ------------------------------------------------------------------

    # Test database-only staging.

    fresh_stage()

    manifest_path.unlink()

    original_staged_hash = file_hash(staged_database)

    database_only_rejected = False

    try:
        cancel_pending_restore(restore_dir)

    except RestoreError as exc:

        print(f"      {exc}")

        database_only_rejected = (
            "control record is missing" in str(exc)
        )

    database_only_preserved = (
        not manifest_path.exists()
        and staged_database.is_file()
        and file_hash(staged_database) == original_staged_hash
    )

    # Test STAGED manifest-only staging.

    fresh_stage()

    staged_database.unlink()

    cancel_pending_restore(restore_dir)

    manifest_only_cancelled = staging_is_empty()

    report(
        "R2-34: Incomplete staging cancellation protection",
        database_only_rejected
        and database_only_preserved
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

    # Both files should remain intact because the staged
    # database could not be removed.

    incomplete_state_ok = (
        manifest_path.is_file()
        and has_pending_restore(restore_dir)
        and staged_database.is_file()
        and file_hash(staged_database)
            == staged_hash_before_cancel
        and json.loads(
            manifest_path.read_text(encoding="utf-8")
        )["state"] == "STAGED"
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
# R3C-6A - Database replacement and prerequisite tests
# ----------------------------------------------------------------------

def run_replacement_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify database content replacement and prerequisite
    protection using disposable database copies.

    The original reference database must remain unchanged.
    """

    print()
    print("=" * 70)
    print("R3C-6A - Database replacement and prerequisites")
    print("=" * 70)

    work_dir = test_dir / "replacement_tests"
    work_dir.mkdir()

    # --------------------------------------------------------------
    # Prepare independent source and destination databases.
    # --------------------------------------------------------------

    reference_hash = file_hash(reference)
    reference_content = database_content_hash(reference)

    source = make_test_copy(
        reference,
        work_dir,
        "replacement_source.db",
    )

    destination = make_test_copy(
        reference,
        work_dir,
        "replacement_destination.db",
    )

    modify_database(
        source,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C REPLACEMENT SOURCE TEST', NULL);
        """,
    )

    modify_database(
        destination,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C REPLACEMENT DESTINATION TEST', NULL);
        """,
    )

    source_hash = file_hash(source)
    source_content = database_content_hash(source)
    destination_content = database_content_hash(destination)

    # Preserve the original destination for reverse replacement.

    original_destination = work_dir / "original_destination.db"

    backup_database(
        destination,
        original_destination,
    )

    original_destination_hash = file_hash(original_destination)

    replace_database = restore_service._replace_database_contents

    # --------------------------------------------------------------
    # Internal test helpers.
    # --------------------------------------------------------------

    def folder_exists(db_path, folder_name):

        with closing(open_readonly(db_path)) as conn:

            row = conn.execute(
                """
                SELECT COUNT(*)
                FROM folders
                WHERE name = ?
                AND parentidx IS NULL;
                """,
                (folder_name,),
            ).fetchone()

        return row[0] == 1

    def expect_replacement_error(
        description,
        source_path,
        destination_path,
        expected_text,
    ):
        """
        Verify that a replacement prerequisite failure
        raises DatabaseReplacementError and reports that
        replacement has not started.
        """

        try:

            replace_database(
                source_path,
                destination_path,
            )

        except DatabaseReplacementError as exc:

            success = (
                expected_text.lower() in str(exc).lower()
                and exc.replacement_started is False
            )

            report(description, success)

            print(f"    {exc}")
            print(
                "    Replacement started:",
                exc.replacement_started,
            )

        except Exception as exc:

            report(description, False)

            print(
                "    Unexpected exception:",
                type(exc).__name__,
                str(exc),
            )

        else:

            report(description, False)

            print("    Replacement unexpectedly succeeded.")

    # --------------------------------------------------------------
    # R3C-A01 - Successful replacement.
    # --------------------------------------------------------------

    replace_database(source, destination)

    report(
        "R3C-A01 - Successful database content replacement",
        (
            source_content != destination_content
            and database_content_hash(destination)
                == source_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-A02 - Validate the replacement database.
    # --------------------------------------------------------------

    expect_valid(
        "R3C-A02 - Replacement database is compatible",
        destination,
    )

    # --------------------------------------------------------------
    # R3C-A03 - Verify replacement rather than merging.
    # --------------------------------------------------------------

    report(
        "R3C-A03 - Database contents replaced, not merged",
        (
            folder_exists(
                destination,
                "R3C REPLACEMENT SOURCE TEST",
            )
            and not folder_exists(
                destination,
                "R3C REPLACEMENT DESTINATION TEST",
            )
        ),
    )

    # --------------------------------------------------------------
    # R3C-A04 - Physical source protection.
    # --------------------------------------------------------------

    report(
        "R3C-A04 - Replacement source physically unchanged",
        file_hash(source) == source_hash,
    )

    # --------------------------------------------------------------
    # R3C-A05 - Logical source protection.
    # --------------------------------------------------------------

    report(
        "R3C-A05 - Replacement source logically unchanged",
        database_content_hash(source) == source_content,
    )

    # --------------------------------------------------------------
    # R3C-A06 - Reverse replacement.
    # --------------------------------------------------------------

    replace_database(
        original_destination,
        destination,
    )

    report(
        "R3C-A06 - Successful reverse replacement",
        (
            database_content_hash(destination)
                == destination_content
            and folder_exists(
                destination,
                "R3C REPLACEMENT DESTINATION TEST",
            )
            and not folder_exists(
                destination,
                "R3C REPLACEMENT SOURCE TEST",
            )
        ),
    )

    # Capture the destination fingerprint before testing
    # unsuccessful replacement attempts.

    destination_hash = file_hash(destination)

    # --------------------------------------------------------------
    # R3C-A07 - Missing source.
    # --------------------------------------------------------------

    missing_source = work_dir / "missing_source.db"

    expect_replacement_error(
        "R3C-A07 - Missing replacement source rejected",
        missing_source,
        destination,
        "source database does not exist",
    )

    # --------------------------------------------------------------
    # R3C-A08 - Missing destination.
    # --------------------------------------------------------------

    missing_destination = work_dir / "missing_destination.db"

    expect_replacement_error(
        "R3C-A08 - Missing replacement destination rejected",
        source,
        missing_destination,
        "destination database does not exist",
    )

    report(
        "R3C-A08A - Missing destination was not created",
        not missing_destination.exists(),
    )

    # --------------------------------------------------------------
    # R3C-A09 - Identical database paths.
    # --------------------------------------------------------------

    expect_replacement_error(
        "R3C-A09 - Identical database paths rejected",
        source,
        source,
        "same physical database",
    )

    # --------------------------------------------------------------
    # R3C-A10 - Hard link to the same physical database.
    # --------------------------------------------------------------

    alias = work_dir / "replacement_alias.db"

    os.link(source, alias)

    try:

        expect_replacement_error(
            "R3C-A10 - Same physical database rejected",
            source,
            alias,
            "same physical database",
        )

    finally:

        alias.unlink(missing_ok=True)

    # --------------------------------------------------------------
    # R3C-A11 - Invalid SQLite source.
    # --------------------------------------------------------------

    invalid_source = work_dir / "invalid_source.db"

    invalid_source.write_bytes(
        b"This is not a SQLite database."
    )

    invalid_hash = file_hash(invalid_source)

    expect_replacement_error(
        "R3C-A11 - Invalid replacement source rejected",
        invalid_source,
        destination,
        "database",
    )

    report(
        "R3C-A11A - Invalid source remains unchanged",
        file_hash(invalid_source) == invalid_hash,
    )

    # --------------------------------------------------------------
    # R3C-A12 - Incompatible OutpostX source.
    # --------------------------------------------------------------

    incompatible_source = make_test_copy(
        reference,
        work_dir,
        "incompatible_source.db",
    )

    modify_database(
        incompatible_source,
        "DROP TABLE interface_profiles;",
    )

    incompatible_hash = file_hash(incompatible_source)

    expect_replacement_error(
        "R3C-A12 - Incompatible replacement source rejected",
        incompatible_source,
        destination,
        "interface_profiles",
    )

    report(
        "R3C-A12A - Incompatible source remains unchanged",
        file_hash(incompatible_source) == incompatible_hash,
    )

    # --------------------------------------------------------------
    # R3C-A13 through R3C-A18 - SQLite sidecar protection.
    #
    # Test each sidecar type independently against both
    # the source and destination database.
    #
    # These are deliberately created test files, not active
    # SQLite transaction files.
    # --------------------------------------------------------------

    sidecar_tests = (
        ("R3C-A13", source, "-journal", "Source"),
        ("R3C-A14", source, "-wal", "Source"),
        ("R3C-A15", source, "-shm", "Source"),
        ("R3C-A16", destination, "-journal", "Destination"),
        ("R3C-A17", destination, "-wal", "Destination"),
        ("R3C-A18", destination, "-shm", "Destination"),
    )

    for test_id, database, suffix, role in sidecar_tests:

        sidecar = database.with_name(
            database.name + suffix
        )

        sidecar.write_bytes(
            b"Simulated SQLite sidecar file."
        )

        sidecar_hash = file_hash(sidecar)

        try:

            expect_replacement_error(
                f"{test_id} - {role} {suffix} rejected",
                source,
                destination,
                "unexpected SQLite sidecar file",
            )

            report(
                f"{test_id}A - Sidecar file preserved",
                (
                    sidecar.is_file()
                    and file_hash(sidecar) == sidecar_hash
                ),
            )

        finally:

            sidecar.unlink(missing_ok=True)

    # --------------------------------------------------------------
    # R3C-A19 - Destination protection.
    # --------------------------------------------------------------

    report(
        "R3C-A19 - Destination physically unchanged after failures",
        file_hash(destination) == destination_hash,
    )

    # --------------------------------------------------------------
    # R3C-A20 - Destination logical protection.
    # --------------------------------------------------------------

    report(
        "R3C-A20 - Destination logically unchanged after failures",
        database_content_hash(destination)
            == destination_content,
    )

    # --------------------------------------------------------------
    # R3C-A21 - Source protection after all tests.
    # --------------------------------------------------------------

    report(
        "R3C-A21 - Replacement source remains protected",
        (
            file_hash(source) == source_hash
            and database_content_hash(source)
                == source_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-A22 - Reverse replacement source protection.
    # --------------------------------------------------------------

    report(
        "R3C-A22 - Original destination backup remains protected",
        (
            file_hash(original_destination)
                == original_destination_hash
            and database_content_hash(original_destination)
                == destination_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-A23 - Reference database protection.
    # --------------------------------------------------------------

    report(
        "R3C-A23 - Reference database remains protected",
        (
            file_hash(reference) == reference_hash
            and database_content_hash(reference)
                == reference_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-A24 - Final destination compatibility.
    # --------------------------------------------------------------

    expect_valid(
        "R3C-A24 - Final destination database is compatible",
        destination,
    )


# ----------------------------------------------------------------------
# R3C-6B - Restore orchestration and safety backup protection
# ----------------------------------------------------------------------

def run_restore_orchestration_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify orchestration of an existing operational database
    restoration using disposable database copies.

    Verify that restoration prerequisites are enforced,
    safety backups are created before replacement, and
    protected database files remain unchanged.
    """

    print()
    print("=" * 70)
    print("R3C-6B - Restore orchestration and safety backup protection")
    print("=" * 70)

    work_dir = test_dir / "orchestration_tests"
    work_dir.mkdir()

    backup_dir = work_dir / "backup"
    restore_dir = work_dir / "restore"

    backup_dir.mkdir()
    restore_dir.mkdir()

    # --------------------------------------------------------------
    # Prepare independent test databases.
    # --------------------------------------------------------------

    reference_hash = file_hash(reference)
    reference_content = database_content_hash(reference)

    source = make_test_copy(
        reference,
        work_dir,
        "selected_backup.db",
    )

    operational = make_test_copy(
        reference,
        work_dir,
        "operational.db",
    )

    modify_database(
        source,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C ORCHESTRATION SOURCE TEST', NULL);
        """,
    )

    modify_database(
        operational,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C ORCHESTRATION OPERATIONAL TEST', NULL);
        """,
    )

    source_hash = file_hash(source)
    source_content = database_content_hash(source)

    operational_hash = file_hash(operational)
    operational_content = database_content_hash(operational)

    staged = restore_dir / "pending_restore.db"
    manifest = restore_dir / "pending_restore.json"

    real_replace = restore_service._replace_database_contents

    real_validate_pending = (
        restore_service.validate_pending_restore
    )

    real_create_safety = (
        restore_service.create_pre_restore_backup
    )

    # --------------------------------------------------------------
    # Internal test helpers.
    # --------------------------------------------------------------

    def attempt_restore(
        operational_path=operational,
        safety_directory=backup_dir,
    ):

        return restore_existing_database(
            operational_db_path=operational_path,
            restore_dir=restore_dir,
            backup_dir=safety_directory,
        )

    def operational_unchanged():

        return (
            file_hash(operational) == operational_hash
            and database_content_hash(operational)
                == operational_content
        )

    def source_unchanged():

        return (
            file_hash(source) == source_hash
            and database_content_hash(source)
                == source_content
        )

    def backup_inventory():

        return {
            path: file_hash(path)
            for path in backup_dir.glob(
                "OutpostX-PreRestore-*.db"
            )
        }

    def fresh_stage():

        cancel_pending_restore(restore_dir)

        return stage_restore(
            source,
            operational,
            restore_dir,
        )

    def expect_orchestration_error(
        description,
        operation,
        expected_text,
    ):
        """
        Verify that a prerequisite failure raises the
        general RestoreError without invoking replacement
        or automatic rollback.
        """

        with patch.object(
            restore_service,
            "_replace_database_contents",
            wraps=real_replace,
        ) as replacement_mock, patch.object(
            restore_service,
            "_rollback_database",
        ) as rollback_mock:

            try:

                operation()

            except RestoreError as exc:

                success = (
                    type(exc) is RestoreError
                    and expected_text.lower()
                        in str(exc).lower()
                    and replacement_mock.call_count == 0
                    and rollback_mock.call_count == 0
                )

                report(description, success)

                print(f"    {exc}")

                print(
                    "    Replacement calls:",
                    replacement_mock.call_count,
                )

                print(
                    "    Rollback calls:",
                    rollback_mock.call_count,
                )

            except Exception as exc:

                report(description, False)

                print(
                    "    Unexpected exception:",
                    type(exc).__name__,
                    str(exc),
                )

            else:

                report(description, False)

                print(
                    "    Restoration unexpectedly succeeded."
                )

    # --------------------------------------------------------------
    # R3C-B01 - No pending restore.
    # --------------------------------------------------------------

    expect_orchestration_error(
        "R3C-B01 - No pending restore rejected",
        attempt_restore,
        "No pending database restore",
    )

    # Create a valid pending restore for subsequent tests.

    fresh_stage()

    # --------------------------------------------------------------
    # R3C-B02 - Missing operational database.
    # --------------------------------------------------------------

    missing_operational = (
        work_dir / "missing_operational.db"
    )

    expect_orchestration_error(
        "R3C-B02 - Missing operational database rejected",
        lambda: attempt_restore(
            operational_path=missing_operational,
        ),
        "Operational database does not exist",
    )

    report(
        "R3C-B02A - Missing operational database not created",
        not missing_operational.exists(),
    )

    # --------------------------------------------------------------
    # R3C-B03 - Invalid operational database.
    # --------------------------------------------------------------

    invalid_operational = (
        work_dir / "invalid_operational.db"
    )

    invalid_operational.write_bytes(
        b"This is not a SQLite database."
    )

    invalid_hash = file_hash(invalid_operational)

    expect_orchestration_error(
        "R3C-B03 - Invalid operational database rejected",
        lambda: attempt_restore(
            operational_path=invalid_operational,
        ),
        "Database validation failed",
    )

    report(
        "R3C-B03A - Invalid operational database unchanged",
        file_hash(invalid_operational) == invalid_hash,
    )

    # --------------------------------------------------------------
    # R3C-B04 - Incompatible operational database.
    # --------------------------------------------------------------

    incompatible_operational = make_test_copy(
        reference,
        work_dir,
        "incompatible_operational.db",
    )

    modify_database(
        incompatible_operational,
        "DROP TABLE interface_profiles;",
    )

    incompatible_hash = file_hash(
        incompatible_operational
    )

    expect_orchestration_error(
        "R3C-B04 - Incompatible operational database rejected",
        lambda: attempt_restore(
            operational_path=incompatible_operational,
        ),
        "interface_profiles",
    )

    report(
        "R3C-B04A - Incompatible operational database unchanged",
        file_hash(incompatible_operational)
            == incompatible_hash,
    )

    # --------------------------------------------------------------
    # R3C-B05 - Staged and operational database identity.
    # --------------------------------------------------------------

    staged_hash = file_hash(staged)

    expect_orchestration_error(
        "R3C-B05 - Staged and operational identity conflict rejected",
        lambda: attempt_restore(
            operational_path=staged,
        ),
        "same physical file",
    )

    report(
        "R3C-B05A - Staged database unchanged after identity conflict",
        file_hash(staged) == staged_hash,
    )

    # --------------------------------------------------------------
    # R3C-B06 - Invalid pending restore.
    # --------------------------------------------------------------

    with manifest.open(
        "r",
        encoding="utf-8",
    ) as manifest_file:

        invalid_manifest = json.load(manifest_file)

    invalid_manifest["sha256"] = "0" * 64

    with manifest.open(
        "w",
        encoding="utf-8",
    ) as manifest_file:

        json.dump(
            invalid_manifest,
            manifest_file,
            indent=4,
        )

    expect_orchestration_error(
        "R3C-B06 - Invalid pending restore rejected",
        attempt_restore,
        "checksum mismatch",
    )

    # Recreate a valid pending restore.

    fresh_stage()

    # --------------------------------------------------------------
    # R3C-B07 - Missing safety backup directory.
    # --------------------------------------------------------------

    missing_backup_dir = (
        work_dir / "missing_backup_directory"
    )

    expect_orchestration_error(
        "R3C-B07 - Missing safety backup directory rejected",
        lambda: attempt_restore(
            safety_directory=missing_backup_dir,
        ),
        "Backup directory does not exist",
    )

    report(
        "R3C-B07A - Missing backup directory not created",
        not missing_backup_dir.exists(),
    )

    # --------------------------------------------------------------
    # R3C-B08 - Safety backup creation failure.
    # --------------------------------------------------------------

    backups_before = backup_inventory()

    with patch.object(
        restore_service,
        "create_pre_restore_backup",
        side_effect=RestoreError(
            "Simulated safety backup creation failure."
        ),
    ):

        expect_orchestration_error(
            "R3C-B08 - Safety backup failure prevents replacement",
            attempt_restore,
            "Simulated safety backup creation failure",
        )

    report(
        "R3C-B08A - Failed safety backup created no new files",
        backup_inventory() == backups_before,
    )

    report(
        "R3C-B08B - Operational database unchanged after safety failure",
        operational_unchanged(),
    )

    # --------------------------------------------------------------
    # R3C-B09 - Pending restore revalidation failure.
    #
    # The first validation succeeds.
    # The safety backup is created.
    # The second validation fails.
    # Replacement must not begin.
    # --------------------------------------------------------------

    validation_calls = []
    revalidation_safety = {}

    def fail_second_validation(directory):

        validation_calls.append(directory)

        if len(validation_calls) == 2:

            raise RestoreError(
                "Simulated pending restore revalidation failure."
            )

        return real_validate_pending(directory)

    def capture_revalidation_safety(
        operational_db_path,
        backup_dir,
    ):

        path = real_create_safety(
            operational_db_path,
            backup_dir,
        )

        revalidation_safety["path"] = path
        revalidation_safety["hash"] = file_hash(path)

        return path

    with patch.object(
        restore_service,
        "validate_pending_restore",
        side_effect=fail_second_validation,
    ), patch.object(
        restore_service,
        "create_pre_restore_backup",
        side_effect=capture_revalidation_safety,
    ):

        expect_orchestration_error(
            "R3C-B09 - Pending restore revalidation failure prevents replacement",
            attempt_restore,
            "Simulated pending restore revalidation failure",
        )

    report(
        "R3C-B09A - Pending restore validated twice",
        len(validation_calls) == 2,
    )

    report(
        "R3C-B09B - Operational database unchanged after revalidation failure",
        operational_unchanged(),
    )

    revalidation_backup = revalidation_safety.get("path")

    report(
        "R3C-B09C - Safety backup retained after revalidation failure",
        (
            revalidation_backup is not None
            and revalidation_backup.is_file()
            and file_hash(revalidation_backup)
                == revalidation_safety["hash"]
            and database_content_hash(revalidation_backup)
                == operational_content
        ),
    )

    report(
        "R3C-B09D - Pending restore remains valid",
        validate_pending_restore(restore_dir) == staged,
    )

    # --------------------------------------------------------------
    # Verify all prerequisite failures left the original
    # operational database and selected backup unchanged.
    # --------------------------------------------------------------

    report(
        "R3C-B09E - Operational database protected during prerequisite failures",
        operational_unchanged(),
    )

    report(
        "R3C-B09F - Selected backup protected during prerequisite failures",
        source_unchanged(),
    )

    # --------------------------------------------------------------
    # Prepare for successful restoration.
    # --------------------------------------------------------------

    staged_hash = file_hash(staged)
    staged_content = database_content_hash(staged)

    manifest_hash = file_hash(manifest)

    existing_backups = backup_inventory()

    operation_sequence = []
    captured_safety = {}
    replacement_checks = {}

    # --------------------------------------------------------------
    # Capture the newly created safety backup.
    # --------------------------------------------------------------

    def capture_safety_backup(
        operational_db_path,
        backup_dir,
    ):

        path = real_create_safety(
            operational_db_path,
            backup_dir,
        )

        captured_safety["path"] = path
        captured_safety["hash"] = file_hash(path)

        operation_sequence.append("safety_backup")

        return path

    # --------------------------------------------------------------
    # Verify safety protection at the point of replacement.
    # --------------------------------------------------------------

    def verify_and_replace(
        source_path,
        destination_path,
    ):

        operation_sequence.append("replacement")

        safety_path = captured_safety.get("path")

        replacement_checks["safety_exists"] = (
            safety_path is not None
            and safety_path.is_file()
        )

        replacement_checks["safety_matches_original"] = (
            replacement_checks["safety_exists"]
            and database_content_hash(safety_path)
                == operational_content
        )

        replacement_checks["operational_unchanged"] = (
            operational_unchanged()
        )

        replacement_checks["correct_source"] = (
            Path(source_path) == staged
        )

        replacement_checks["correct_destination"] = (
            Path(destination_path) == operational
        )

        real_replace(
            source_path,
            destination_path,
        )

    # --------------------------------------------------------------
    # R3C-B10 - Successful orchestrated restoration.
    # --------------------------------------------------------------

    with patch.object(
        restore_service,
        "create_pre_restore_backup",
        side_effect=capture_safety_backup,
    ) as safety_mock, patch.object(
        restore_service,
        "_replace_database_contents",
        side_effect=verify_and_replace,
    ) as replacement_mock, patch.object(
        restore_service,
        "_rollback_database",
    ) as rollback_mock:

        safety = attempt_restore()

        report(
            "R3C-B10 - Successful orchestrated restoration",
            (
                isinstance(safety, Path)
                and safety_mock.call_count == 1
                and replacement_mock.call_count == 1
                and rollback_mock.call_count == 0
            ),
        )

    # --------------------------------------------------------------
    # R3C-B11 - Safety backup precedes replacement.
    # --------------------------------------------------------------

    report(
        "R3C-B11 - Safety backup created before replacement",
        (
            operation_sequence == [
                "safety_backup",
                "replacement",
            ]
            and replacement_checks.get(
                "safety_exists",
                False,
            )
            and replacement_checks.get(
                "safety_matches_original",
                False,
            )
            and replacement_checks.get(
                "operational_unchanged",
                False,
            )
            and replacement_checks.get(
                "correct_source",
                False,
            )
            and replacement_checks.get(
                "correct_destination",
                False,
            )
        ),
    )

    # --------------------------------------------------------------
    # R3C-B12 - Correct safety backup path returned.
    # --------------------------------------------------------------

    report(
        "R3C-B12 - Correct safety backup path returned",
        (
            safety == captured_safety.get("path")
            and safety.is_file()
            and safety.parent == backup_dir
        ),
    )

    # --------------------------------------------------------------
    # R3C-B13 - Safety backup content protection.
    # --------------------------------------------------------------

    report(
        "R3C-B13 - Safety backup matches original operational contents",
        (
            database_content_hash(safety)
                == operational_content
            and file_hash(safety)
                == captured_safety["hash"]
        ),
    )

    expect_valid(
        "R3C-B13A - Safety backup is compatible",
        safety,
    )

    # --------------------------------------------------------------
    # R3C-B14 - Restored operational database contents.
    # --------------------------------------------------------------

    report(
        "R3C-B14 - Restored operational database matches selected backup",
        (
            source_content != operational_content
            and database_content_hash(operational)
                == source_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-B15 - Restored database compatibility.
    # --------------------------------------------------------------

    expect_valid(
        "R3C-B15 - Restored operational database is compatible",
        operational,
    )

    # --------------------------------------------------------------
    # R3C-B16 - Original selected backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-B16 - Original selected backup remains unchanged",
        source_unchanged(),
    )

    # --------------------------------------------------------------
    # R3C-B17 - Staged database protection.
    # --------------------------------------------------------------

    report(
        "R3C-B17 - Staged database remains unchanged",
        (
            file_hash(staged) == staged_hash
            and database_content_hash(staged)
                == staged_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-B18 - Pending restore manifest protection.
    # --------------------------------------------------------------

    report(
        "R3C-B18 - Pending restore manifest remains unchanged",
        file_hash(manifest) == manifest_hash,
    )

    report(
        "R3C-B18A - Pending restore remains valid after restoration",
        validate_pending_restore(restore_dir) == staged,
    )

    # --------------------------------------------------------------
    # R3C-B19 - Previous safety backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-B19 - Previously created safety backups remain protected",
        (
            len(existing_backups) >= 1
            and all(
                path.is_file()
                and file_hash(path) == digest
                for path, digest in existing_backups.items()
            )
        ),
    )

    final_backups = backup_inventory()

    report(
        "R3C-B19A - Exactly one new safety backup created",
        (
            set(final_backups) - set(existing_backups)
                == {safety}
            and len(final_backups)
                == len(existing_backups) + 1
        ),
    )

    # --------------------------------------------------------------
    # R3C-B20 - Original reference database protection.
    # --------------------------------------------------------------

    report(
        "R3C-B20 - Reference database remains protected",
        (
            file_hash(reference) == reference_hash
            and database_content_hash(reference)
                == reference_content
        ),
    )

# ----------------------------------------------------------------------
# R3C-6C - SQLite lock handling and timeout
# ----------------------------------------------------------------------

def run_lock_handling_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify replacement lock handling using deterministic
    callback tests and actual SQLite database contention.

    Production timeout settings are temporarily overridden
    during the actual lock tests to reduce test duration.

    All database replacement operations use disposable
    database copies.
    """

    print()
    print("=" * 70)
    print("R3C-6C - SQLite lock handling and timeout")
    print("=" * 70)

    # --------------------------------------------------------------
    # Preserve production configuration.
    # --------------------------------------------------------------

    original_settings = (
        restore_service._REPLACEMENT_BUSY_TIMEOUT,
        restore_service._REPLACEMENT_LOCK_TIMEOUT,
        restore_service._REPLACEMENT_RETRY_INTERVAL,
        restore_service._REPLACEMENT_PAGES_PER_STEP,
    )

    lock_timeout = restore_service._REPLACEMENT_LOCK_TIMEOUT

    sqlite_busy = restore_service._SQLITE_BUSY
    sqlite_locked = restore_service._SQLITE_LOCKED

    # SQLite result codes for Python 3.10 compatibility.

    sqlite_ok = 0
    sqlite_done = 101

    create_callback = (
        restore_service._create_replacement_progress_callback
    )

    # --------------------------------------------------------------
    # Internal callback test helper.
    # --------------------------------------------------------------

    def expect_callback_result(
        description,
        events,
        expect_timeout=False,
    ):
        """
        Execute a sequence of simulated SQLite progress
        events using a controlled monotonic clock.

        Each event contains:
            (SQLite status, simulated time)
        """

        callback = create_callback()

        completed_events = 0

        try:

            for status, simulated_time in events:

                with patch.object(
                    restore_service.time,
                    "monotonic",
                    return_value=simulated_time,
                ):

                    callback(status, 10, 20)

                completed_events += 1

        except RestoreError as exc:

            success = (
                expect_timeout
                and "timed out" in str(exc).lower()
                and completed_events == len(events) - 1
            )

            report(description, success)

            print(f"    {exc}")

        except Exception as exc:

            report(description, False)

            print(
                "    Unexpected exception:",
                type(exc).__name__,
                str(exc),
            )

        else:

            report(
                description,
                not expect_timeout,
            )

            if expect_timeout:

                print(
                    "    Expected timeout did not occur."
                )

    # ==============================================================
    # GROUP 1 - Deterministic callback testing
    # ==============================================================

    # --------------------------------------------------------------
    # R3C-C01 - Successful SQLite progress.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C01 - Successful SQLite progress accepted",
        [
            (sqlite_ok, 100.0),
            (sqlite_ok, 200.0),
            (sqlite_done, 300.0),
        ],
    )

    # --------------------------------------------------------------
    # R3C-C02 - Initial SQLITE_BUSY.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C02 - Initial SQLITE_BUSY starts lock timer",
        [
            (sqlite_busy, 100.0),
        ],
    )

    # --------------------------------------------------------------
    # R3C-C03 - Initial SQLITE_LOCKED.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C03 - Initial SQLITE_LOCKED starts lock timer",
        [
            (sqlite_locked, 100.0),
        ],
    )

    # --------------------------------------------------------------
    # R3C-C04 - Lock contention below timeout.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C04 - Lock contention below timeout accepted",
        [
            (sqlite_busy, 100.0),
            (
                sqlite_busy,
                100.0 + lock_timeout / 2,
            ),
            (
                sqlite_busy,
                100.0 + lock_timeout - 0.25,
            ),
        ],
    )

    # --------------------------------------------------------------
    # R3C-C05 - Lock contention at timeout.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C05 - Lock contention at timeout rejected",
        [
            (sqlite_busy, 100.0),
            (
                sqlite_busy,
                100.0 + lock_timeout,
            ),
        ],
        expect_timeout=True,
    )

    # --------------------------------------------------------------
    # R3C-C06 - Lock contention beyond timeout.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C06 - Lock contention beyond timeout rejected",
        [
            (sqlite_locked, 100.0),
            (
                sqlite_locked,
                100.0 + lock_timeout + 5.0,
            ),
        ],
        expect_timeout=True,
    )

    # --------------------------------------------------------------
    # R3C-C07 - Successful progress resets the lock timer.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C07 - Successful progress resets lock timer",
        [
            (sqlite_busy, 100.0),
            (
                sqlite_busy,
                100.0 + lock_timeout - 0.25,
            ),
            (
                sqlite_ok,
                100.0 + lock_timeout,
            ),
            (
                sqlite_busy,
                100.0 + lock_timeout + 1.0,
            ),
            (
                sqlite_busy,
                100.0 + 2 * lock_timeout + 0.75,
            ),
            (
                sqlite_busy,
                100.0 + 2 * lock_timeout + 1.0,
            ),
        ],
        expect_timeout=True,
    )

    # --------------------------------------------------------------
    # R3C-C08 - Alternating BUSY and LOCKED.
    # --------------------------------------------------------------

    expect_callback_result(
        "R3C-C08 - Alternating BUSY and LOCKED maintains timer",
        [
            (sqlite_busy, 100.0),
            (
                sqlite_locked,
                100.0 + lock_timeout / 2,
            ),
            (
                sqlite_busy,
                100.0 + lock_timeout,
            ),
        ],
        expect_timeout=True,
    )

    # --------------------------------------------------------------
    # R3C-C09 - Independent callback timers.
    # --------------------------------------------------------------

    callback_one = create_callback()
    callback_two = create_callback()

    try:

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=100.0,
        ):

            callback_one(sqlite_busy, 10, 20)

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=100.0 + lock_timeout,
        ):

            callback_two(sqlite_busy, 10, 20)

        callback_one_timed_out = False

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=100.0 + lock_timeout,
        ):

            try:

                callback_one(sqlite_busy, 10, 20)

            except RestoreError as exc:

                callback_one_timed_out = (
                    "timed out" in str(exc).lower()
                )

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=100.0 + lock_timeout + 0.25,
        ):

            callback_two(sqlite_busy, 10, 20)

        report(
            "R3C-C09 - Independent callbacks maintain independent timers",
            callback_one_timed_out,
        )

    except Exception as exc:

        report(
            "R3C-C09 - Independent callbacks maintain independent timers",
            False,
        )

        print(f"    {exc}")

    # --------------------------------------------------------------
    # R3C-C10 - New callback after an earlier timeout.
    # --------------------------------------------------------------

    old_callback = create_callback()
    old_callback_timed_out = False

    try:

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=100.0,
        ):

            old_callback(sqlite_busy, 10, 20)

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=100.0 + lock_timeout,
        ):

            try:

                old_callback(sqlite_busy, 10, 20)

            except RestoreError as exc:

                old_callback_timed_out = (
                    "timed out" in str(exc).lower()
                )

        new_callback = create_callback()

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=1000.0,
        ):

            new_callback(sqlite_busy, 10, 20)

        with patch.object(
            restore_service.time,
            "monotonic",
            return_value=1000.0 + lock_timeout / 2,
        ):

            new_callback(sqlite_busy, 10, 20)

        report(
            "R3C-C10 - New callback starts with a fresh timer",
            old_callback_timed_out,
        )

    except Exception as exc:

        report(
            "R3C-C10 - New callback starts with a fresh timer",
            False,
        )

        print(f"    {exc}")

    # ==============================================================
    # GROUP 2 - Actual SQLite lock testing
    # ==============================================================

    print()
    print("Actual SQLite database lock testing")
    print("-" * 70)

    work_dir = test_dir / "lock_handling_tests"
    work_dir.mkdir()

    reference_hash = file_hash(reference)
    reference_content = database_content_hash(reference)

    source = make_test_copy(
        reference,
        work_dir,
        "lock_source.db",
    )

    destination = make_test_copy(
        reference,
        work_dir,
        "lock_destination.db",
    )

    modify_database(
        source,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C LOCK SOURCE TEST', NULL);
        """,
    )

    modify_database(
        destination,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C LOCK DESTINATION TEST', NULL);
        """,
    )

    source_hash = file_hash(source)
    source_content = database_content_hash(source)

    destination_content = database_content_hash(destination)

    original_destination = (
        work_dir / "original_destination.db"
    )

    backup_database(
        destination,
        original_destination,
    )

    original_destination_hash = file_hash(
        original_destination
    )

    replace_database = (
        restore_service._replace_database_contents
    )

    # --------------------------------------------------------------
    # R3C-C11 - Normal replacement without contention.
    # --------------------------------------------------------------

    replace_database(
        source,
        destination,
    )

    report(
        "R3C-C11 - Normal replacement succeeds without contention",
        (
            source_content != destination_content
            and database_content_hash(destination)
                == source_content
        ),
    )

    # Restore the original destination contents before
    # introducing actual SQLite lock contention.

    replace_database(
        original_destination,
        destination,
    )

    destination_hash = file_hash(destination)

    # --------------------------------------------------------------
    # Reduced timeout settings for automated testing.
    #
    # Production settings are not permanently modified.
    # --------------------------------------------------------------

    test_busy_timeout = 0.1
    test_lock_timeout = 1.0
    test_retry_interval = 0.05

    # Allow scheduling and SQLite internal waiting overhead.
    # This is not intended as a strict performance benchmark.

    maximum_elapsed = 5.0

    replacement_error = None
    unexpected_error = None
    elapsed = None

    lock_acquired = False
    sidecars_absent = False

    observed_statuses = []

    # --------------------------------------------------------------
    # Wrap the real callback to record actual SQLite
    # result codes while preserving timeout behavior.
    # --------------------------------------------------------------

    def capture_progress_callback():

        real_callback = create_callback()

        def progress(status, remaining, total):

            observed_statuses.append(status)

            real_callback(
                status,
                remaining,
                total,
            )

        return progress

    # --------------------------------------------------------------
    # R3C-C12 through C15 - Actual SQLite lock contention.
    #
    # BEGIN IMMEDIATE obtains a write reservation without
    # modifying database contents.
    #
    # This should allow the replacement prerequisites to
    # succeed while preventing the Backup API from writing
    # to the destination.
    # --------------------------------------------------------------

    with closing(
        sqlite3.connect(destination)
    ) as lock_conn:

        journal_mode = lock_conn.execute(
            "PRAGMA journal_mode = DELETE;"
        ).fetchone()[0]

        if journal_mode.lower() != "delete":

            raise RuntimeError(
                "Unable to establish DELETE journal mode "
                "for SQLite lock testing."
            )

        # Recalculate the fingerprint after establishing
        # the required journal mode.

        destination_hash = file_hash(destination)

        lock_conn.execute("BEGIN IMMEDIATE;")

        lock_acquired = lock_conn.in_transaction

        try:

            sidecars_absent = all(
                not destination.with_name(
                    destination.name + suffix
                ).exists()
                for suffix in (
                    "-journal",
                    "-wal",
                    "-shm",
                )
            )

            with patch.object(
                restore_service,
                "_REPLACEMENT_BUSY_TIMEOUT",
                test_busy_timeout,
            ), patch.object(
                restore_service,
                "_REPLACEMENT_LOCK_TIMEOUT",
                test_lock_timeout,
            ), patch.object(
                restore_service,
                "_REPLACEMENT_RETRY_INTERVAL",
                test_retry_interval,
            ), patch.object(
                restore_service,
                "_create_replacement_progress_callback",
                side_effect=capture_progress_callback,
            ):

                started_at = time.monotonic()

                try:

                    replace_database(
                        source,
                        destination,
                    )

                except DatabaseReplacementError as exc:

                    replacement_error = exc

                except Exception as exc:

                    unexpected_error = exc

                finally:

                    elapsed = (
                        time.monotonic() - started_at
                    )

        finally:

            # Always release the SQLite lock, including
            # when a test fails.

            lock_conn.rollback()

    # --------------------------------------------------------------
    # Evaluate the actual lock test results.
    # --------------------------------------------------------------

    contention_observed = any(
        status in (
            sqlite_busy,
            sqlite_locked,
        )
        for status in observed_statuses
    )

    print(
        "    SQLite lock acquired:",
        lock_acquired,
    )

    print(
        "    Destination sidecars absent:",
        sidecars_absent,
    )

    print(
        "    SQLite progress status codes:",
        observed_statuses,
    )

    if elapsed is not None:

        print(
            f"    Replacement elapsed time: "
            f"{elapsed:.3f} seconds"
        )

    if replacement_error is not None:

        print(f"    {replacement_error}")

        print(
            "    Replacement started:",
            replacement_error.replacement_started,
        )

    if unexpected_error is not None:

        print(
            "    Unexpected exception:",
            type(unexpected_error).__name__,
            str(unexpected_error),
        )

    # --------------------------------------------------------------
    # R3C-C12 - Actual destination contention observed.
    # --------------------------------------------------------------

    report(
        "R3C-C12 - Actual destination database lock encountered",
        (
            lock_acquired
            and sidecars_absent
            and contention_observed
        ),
    )

    # --------------------------------------------------------------
    # R3C-C13 - Replacement terminates within timeout.
    # --------------------------------------------------------------

    report(
        "R3C-C13 - Replacement terminates within reasonable time",
        (
            replacement_error is not None
            and elapsed is not None
            and test_lock_timeout <= elapsed
            and elapsed <= maximum_elapsed
            and "timed out"
                in str(replacement_error).lower()
        ),
    )

    # --------------------------------------------------------------
    # R3C-C14 - Correct replacement exception.
    # --------------------------------------------------------------

    report(
        "R3C-C14 - Correct replacement exception raised",
        (
            type(replacement_error)
                is DatabaseReplacementError
            and isinstance(
                replacement_error.__cause__,
                RestoreError,
            )
            and "timed out"
                in str(replacement_error).lower()
            and unexpected_error is None
        ),
    )

    # --------------------------------------------------------------
    # R3C-C15 - Replacement-started status.
    # --------------------------------------------------------------

    report(
        "R3C-C15 - Replacement-started status correctly reported",
        (
            replacement_error is not None
            and replacement_error.replacement_started
                is True
            and contention_observed
        ),
    )

    # --------------------------------------------------------------
    # R3C-C16 - Destination database protection.
    # --------------------------------------------------------------

    report(
        "R3C-C16 - Locked destination database remains unchanged",
        (
            file_hash(destination) == destination_hash
            and database_content_hash(destination)
                == destination_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-C17 - Replacement source protection.
    # --------------------------------------------------------------

    report(
        "R3C-C17 - Replacement source remains unchanged",
        (
            file_hash(source) == source_hash
            and database_content_hash(source)
                == source_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-C18 - Successful replacement after lock release.
    # --------------------------------------------------------------

    replace_database(
        source,
        destination,
    )

    report(
        "R3C-C18 - Replacement succeeds after lock release",
        database_content_hash(destination)
            == source_content,
    )

    # --------------------------------------------------------------
    # R3C-C19 - Replacement database compatibility.
    # --------------------------------------------------------------

    expect_valid(
        "R3C-C19 - Replacement result is compatible",
        destination,
    )

    # --------------------------------------------------------------
    # R3C-C20 - Reference database protection.
    # --------------------------------------------------------------

    report(
        "R3C-C20 - Reference database remains protected",
        (
            file_hash(reference) == reference_hash
            and database_content_hash(reference)
                == reference_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-C21 - Original destination backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-C21 - Original destination backup remains protected",
        (
            file_hash(original_destination)
                == original_destination_hash
            and database_content_hash(original_destination)
                == destination_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-C22 - Production timeout configuration restored.
    # --------------------------------------------------------------

    final_settings = (
        restore_service._REPLACEMENT_BUSY_TIMEOUT,
        restore_service._REPLACEMENT_LOCK_TIMEOUT,
        restore_service._REPLACEMENT_RETRY_INTERVAL,
        restore_service._REPLACEMENT_PAGES_PER_STEP,
    )

    report(
        "R3C-C22 - Production timeout configuration unchanged",
        final_settings == original_settings,
    )

# ----------------------------------------------------------------------
# R3C-6D - Automatic rollback and successful recovery
# ----------------------------------------------------------------------

def run_successful_recovery_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify automatic rollback and successful recovery when
    restoration of an existing operational database fails.

    Failure conditions are simulated, but safety backup
    creation, database replacement, rollback, and database
    validation use the actual production implementations.

    All destructive operations use disposable databases.
    """

    print()
    print("=" * 70)
    print("R3C-6D - Automatic rollback and successful recovery")
    print("=" * 70)

    work_dir = test_dir / "successful_recovery_tests"
    work_dir.mkdir()

    backup_dir = work_dir / "backup"
    restore_dir = work_dir / "restore"

    backup_dir.mkdir()
    restore_dir.mkdir()

    # --------------------------------------------------------------
    # Prepare independent test databases.
    # --------------------------------------------------------------

    reference_hash = file_hash(reference)
    reference_content = database_content_hash(reference)

    source = make_test_copy(
        reference,
        work_dir,
        "selected_backup.db",
    )

    operational = make_test_copy(
        reference,
        work_dir,
        "operational.db",
    )

    modify_database(
        source,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C RECOVERY SOURCE TEST', NULL);
        """,
    )

    modify_database(
        operational,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C RECOVERY OPERATIONAL TEST', NULL);
        """,
    )

    source_hash = file_hash(source)
    source_content = database_content_hash(source)

    operational_content = database_content_hash(operational)

    original_operational = (
        work_dir / "original_operational.db"
    )

    backup_database(
        operational,
        original_operational,
    )

    original_operational_hash = file_hash(
        original_operational
    )

    staged = restore_dir / "pending_restore.db"
    manifest = restore_dir / "pending_restore.json"

    # Preserve references to the real production functions.

    real_replace = restore_service._replace_database_contents
    real_rollback = restore_service._rollback_database

    real_validate = (
        restore_service.validate_restore_compatibility
    )

    real_create_safety = (
        restore_service.create_pre_restore_backup
    )

    # --------------------------------------------------------------
    # Internal test helpers.
    # --------------------------------------------------------------

    def attempt_restore():

        return restore_existing_database(
            operational_db_path=operational,
            restore_dir=restore_dir,
            backup_dir=backup_dir,
        )

    def backup_inventory():

        return {
            path: file_hash(path)
            for path in backup_dir.glob(
                "OutpostX-PreRestore-*.db"
            )
        }

    def reset_test():

        cancel_pending_restore(restore_dir)

        real_replace(
            original_operational,
            operational,
        )

        stage_restore(
            source,
            operational,
            restore_dir,
        )

    def original_contents_recovered():

        return (
            database_content_hash(operational)
                == operational_content
            and database_content_hash(operational)
                != source_content
        )

    def capture_staging():

        return {
            "database_hash": file_hash(staged),
            "database_content": database_content_hash(staged),
            "manifest_hash": file_hash(manifest),
        }

    def staging_database_unchanged(snapshot):

        return (
            staged.is_file()
            and file_hash(staged)
                == snapshot["database_hash"]
            and database_content_hash(staged)
                == snapshot["database_content"]
        )

    def staging_manifest_unchanged(snapshot):

        return (
            manifest.is_file()
            and file_hash(manifest)
                == snapshot["manifest_hash"]
        )

    # --------------------------------------------------------------
    # Accumulate recovery observations across all scenarios.
    # --------------------------------------------------------------

    recovery_results = []

    # --------------------------------------------------------------
    # R3C-D01 - Normal restoration does not invoke rollback.
    # --------------------------------------------------------------

    reset_test()

    with patch.object(
        restore_service,
        "_rollback_database",
        wraps=real_rollback,
    ) as rollback_mock:

        safety = attempt_restore()

        report(
            "R3C-D01 - Normal restoration does not invoke rollback",
            (
                rollback_mock.call_count == 0
                and safety.is_file()
                and database_content_hash(safety)
                    == operational_content
                and database_content_hash(operational)
                    == source_content
            ),
        )

    # --------------------------------------------------------------
    # R3C-D02 - Replacement prerequisite failure.
    #
    # The replacement function reports that replacement
    # has not started. Automatic rollback is not required.
    # --------------------------------------------------------------

    reset_test()

    operational_hash = file_hash(operational)

    prerequisite_error = DatabaseReplacementError(
        "Simulated replacement prerequisite failure.",
        replacement_started=False,
    )

    caught_error = None

    with patch.object(
        restore_service,
        "_replace_database_contents",
        side_effect=prerequisite_error,
    ) as replacement_mock, patch.object(
        restore_service,
        "_rollback_database",
        wraps=real_rollback,
    ) as rollback_mock:

        try:

            attempt_restore()

        except RestoreError as exc:

            caught_error = exc

            print(f"    {exc}")

        report(
            "R3C-D02 - Replacement prerequisite failure does not invoke rollback",
            (
                type(caught_error) is RestoreError
                and caught_error.__cause__
                    is prerequisite_error
                and replacement_mock.call_count == 1
                and rollback_mock.call_count == 0
                and file_hash(operational)
                    == operational_hash
                and original_contents_recovered()
            ),
        )

    # --------------------------------------------------------------
    # Shared recovery scenario helper.
    #
    # Execute a restoration with an injected failure while
    # allowing the real rollback implementation to recover
    # the original operational database.
    # --------------------------------------------------------------

    def run_recovery_scenario(
        scenario_name,
        failure_mode,
    ):

        print()
        print(f"Recovery scenario: {scenario_name}")
        print("-" * 70)

        reset_test()

        staging_snapshot = capture_staging()

        previous_backups = backup_inventory()

        captured_safety = {}
        observations = {}

        if failure_mode == "before_change":

            injected_error = DatabaseReplacementError(
                "Simulated failure before database modification.",
                replacement_started=True,
            )

        elif failure_mode == "after_change":

            injected_error = DatabaseReplacementError(
                "Simulated failure after database replacement.",
                replacement_started=True,
            )

        elif failure_mode == "validation":

            injected_error = RestoreError(
                "Simulated post-replacement validation failure."
            )

        else:

            raise ValueError(
                f"Unknown recovery failure mode: {failure_mode}"
            )

        # ----------------------------------------------------------
        # Capture the real safety backup and its fingerprint.
        # ----------------------------------------------------------

        def capture_safety_backup(
            operational_db_path,
            backup_dir,
        ):

            path = real_create_safety(
                operational_db_path,
                backup_dir,
            )

            captured_safety["path"] = path
            captured_safety["hash"] = file_hash(path)

            return path

        # ----------------------------------------------------------
        # Inject a failure only during the requested restore.
        #
        # Replacement during rollback must remain functional.
        # ----------------------------------------------------------

        def replacement_with_failure(
            source_path,
            destination_path,
        ):

            if Path(source_path) != staged:

                return real_replace(
                    source_path,
                    destination_path,
                )

            observations["restore_replacement_called"] = True

            if failure_mode == "before_change":

                observations["original_before_failure"] = (
                    original_contents_recovered()
                )

                raise injected_error

            real_replace(
                source_path,
                destination_path,
            )

            observations["replacement_completed"] = (
                database_content_hash(operational)
                    == source_content
            )

            if failure_mode == "after_change":

                raise injected_error

        # ----------------------------------------------------------
        # Inject a validation failure only when the operational
        # database contains the selected backup contents.
        #
        # Validation of the original database, safety backup,
        # staged database, and recovered database remains real.
        # ----------------------------------------------------------

        def validation_with_failure(db_path):

            if (
                failure_mode == "validation"
                and Path(db_path) == operational
                and database_content_hash(operational)
                    == source_content
            ):

                observations["validation_failure_injected"] = True

                raise injected_error

            return real_validate(db_path)

        # ----------------------------------------------------------
        # Observe the actual rollback operation.
        # ----------------------------------------------------------

        def capture_rollback(
            operational_db_path,
            safety_backup_path,
        ):

            observations["rollback_destination"] = Path(
                operational_db_path
            )

            observations["rollback_source"] = Path(
                safety_backup_path
            )

            observations["contents_before_rollback"] = (
                database_content_hash(operational)
            )

            real_rollback(
                operational_db_path,
                safety_backup_path,
            )

            observations["rollback_completed"] = True

        # ----------------------------------------------------------
        # Execute the scenario.
        # ----------------------------------------------------------

        caught_error = None
        unexpected_error = None

        with patch.object(
            restore_service,
            "create_pre_restore_backup",
            side_effect=capture_safety_backup,
        ) as safety_mock, patch.object(
            restore_service,
            "_replace_database_contents",
            side_effect=replacement_with_failure,
        ) as replacement_mock, patch.object(
            restore_service,
            "validate_restore_compatibility",
            side_effect=validation_with_failure,
        ), patch.object(
            restore_service,
            "_rollback_database",
            side_effect=capture_rollback,
        ) as rollback_mock:

            try:

                attempt_restore()

            except RestoreError as exc:

                caught_error = exc

                print(f"    {exc}")

                print(
                    "    Exception type:",
                    type(exc).__name__,
                )

            except Exception as exc:

                unexpected_error = exc

                print(
                    "    Unexpected exception:",
                    type(exc).__name__,
                    str(exc),
                )

            safety_calls = safety_mock.call_count
            replacement_calls = replacement_mock.call_count
            rollback_calls = rollback_mock.call_count

        print(
            "    Safety backup calls:",
            safety_calls,
        )

        print(
            "    Replacement calls:",
            replacement_calls,
        )

        print(
            "    Rollback calls:",
            rollback_calls,
        )

        # ----------------------------------------------------------
        # Evaluate the recovery outside the mock contexts.
        # ----------------------------------------------------------

        safety_path = captured_safety.get("path")

        final_backups = backup_inventory()

        safety_protected = (
            safety_path is not None
            and safety_path.is_file()
            and file_hash(safety_path)
                == captured_safety["hash"]
            and database_content_hash(safety_path)
                == operational_content
        )

        previous_backups_protected = all(
            path.is_file()
            and file_hash(path) == digest
            for path, digest in previous_backups.items()
        )

        exactly_one_new_backup = (
            safety_path is not None
            and set(final_backups) - set(previous_backups)
                == {safety_path}
            and len(final_backups)
                == len(previous_backups) + 1
        )

        operational_valid = False
        safety_valid = False
        pending_valid = False

        try:

            real_validate(operational)

            operational_valid = True

        except RestoreError as exc:

            print(
                "    Recovered database validation failed:",
                exc,
            )

        if safety_path is not None:

            try:

                real_validate(safety_path)

                safety_valid = True

            except RestoreError as exc:

                print(
                    "    Safety backup validation failed:",
                    exc,
                )

        try:

            pending_valid = (
                validate_pending_restore(restore_dir)
                    == staged
            )

        except RestoreError as exc:

            print(
                "    Pending restore validation failed:",
                exc,
            )

        result = {
            "scenario": scenario_name,
            "error": caught_error,
            "unexpected_error": unexpected_error,
            "injected_error": injected_error,
            "safety_path": safety_path,
            "safety_calls": safety_calls,
            "replacement_calls": replacement_calls,
            "rollback_calls": rollback_calls,
            "observations": observations,
            "original_recovered": original_contents_recovered(),
            "operational_valid": operational_valid,
            "safety_valid": safety_valid,
            "safety_protected": safety_protected,
            "previous_backups_protected":
                previous_backups_protected,
            "exactly_one_new_backup":
                exactly_one_new_backup,
            "source_protected": (
                file_hash(source) == source_hash
                and database_content_hash(source)
                    == source_content
            ),
            "staged_protected":
                staging_database_unchanged(staging_snapshot),
            "manifest_protected":
                staging_manifest_unchanged(staging_snapshot),
            "pending_valid": pending_valid,
        }

        recovery_results.append(result)

        return result

    # ==============================================================
    # SCENARIO 1 - Failure before actual modification.
    #
    # Replacement reports that modification may have occurred.
    # Rollback must therefore be attempted as a precaution.
    # ==============================================================

    before = run_recovery_scenario(
        "Failure before actual database modification",
        "before_change",
    )

    # --------------------------------------------------------------
    # R3C-D03 - Automatic rollback invoked.
    # --------------------------------------------------------------

    report(
        "R3C-D03 - Possible modification failure invokes rollback",
        (
            before["observations"].get(
                "original_before_failure",
                False,
            )
            and before["rollback_calls"] == 1
            and before["observations"].get(
                "rollback_completed",
                False,
            )
        ),
    )

    # --------------------------------------------------------------
    # R3C-D04 - Successful recovery exception.
    # --------------------------------------------------------------

    report(
        "R3C-D04 - Successful rollback raises RestoreRecoveredError",
        (
            type(before["error"]) is RestoreRecoveredError
            and before["unexpected_error"] is None
        ),
    )

    # --------------------------------------------------------------
    # R3C-D05 - Original database contents recovered.
    # --------------------------------------------------------------

    report(
        "R3C-D05 - Original operational contents recovered",
        before["original_recovered"],
    )

    # --------------------------------------------------------------
    # R3C-D06 - Recovered database compatibility.
    # --------------------------------------------------------------

    report(
        "R3C-D06 - Recovered database is compatible",
        before["operational_valid"],
    )

    # ==============================================================
    # SCENARIO 2 - Failure after actual database replacement.
    # ==============================================================

    after = run_recovery_scenario(
        "Failure after actual database replacement",
        "after_change",
    )

    # --------------------------------------------------------------
    # R3C-D07 - Actual replacement followed by rollback.
    # --------------------------------------------------------------

    report(
        "R3C-D07 - Failure after actual replacement invokes rollback",
        (
            after["observations"].get(
                "replacement_completed",
                False,
            )
            and after["rollback_calls"] == 1
            and after["observations"].get(
                "rollback_completed",
                False,
            )
            and type(after["error"])
                is RestoreRecoveredError
        ),
    )

    # --------------------------------------------------------------
    # R3C-D08 - Replacement contents removed.
    # --------------------------------------------------------------

    report(
        "R3C-D08 - Replacement contents removed by rollback",
        (
            after["observations"].get(
                "contents_before_rollback"
            ) == source_content
            and after["original_recovered"]
        ),
    )

    # --------------------------------------------------------------
    # R3C-D09 - Original contents fully recovered.
    # --------------------------------------------------------------

    report(
        "R3C-D09 - Original operational contents fully recovered",
        (
            after["original_recovered"]
            and after["operational_valid"]
        ),
    )

    # ==============================================================
    # SCENARIO 3 - Failure during post-replacement validation.
    # ==============================================================

    validation = run_recovery_scenario(
        "Failure during post-replacement validation",
        "validation",
    )

    # --------------------------------------------------------------
    # R3C-D10 - Validation failure invokes rollback.
    # --------------------------------------------------------------

    report(
        "R3C-D10 - Post-replacement validation failure invokes rollback",
        (
            validation["observations"].get(
                "replacement_completed",
                False,
            )
            and validation["observations"].get(
                "validation_failure_injected",
                False,
            )
            and validation["rollback_calls"] == 1
            and validation["observations"].get(
                "rollback_completed",
                False,
            )
            and type(validation["error"])
                is RestoreRecoveredError
        ),
    )

    # --------------------------------------------------------------
    # R3C-D11 - Recovery after validation failure.
    # --------------------------------------------------------------

    report(
        "R3C-D11 - Original contents recovered after validation failure",
        (
            validation["original_recovered"]
            and validation["operational_valid"]
        ),
    )

    # ==============================================================
    # GROUP 4 - Recovery and file protection across all scenarios.
    # ==============================================================

    print()
    print("Combined recovery and file protection checks")
    print("-" * 70)

    # --------------------------------------------------------------
    # R3C-D12 - Correct safety backup used for rollback.
    # --------------------------------------------------------------

    report(
        "R3C-D12 - Correct safety backup used for rollback",
        all(
            result["safety_path"] is not None
            and result["observations"].get(
                "rollback_source"
            ) == result["safety_path"]
            and result["observations"].get(
                "rollback_destination"
            ) == operational
            and result["safety_protected"]
            and result["safety_valid"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D13 - Rollback invoked exactly once.
    #
    # Two replacement calls are expected:
    #   1. Requested restoration.
    #   2. Recovery from the safety backup.
    # --------------------------------------------------------------

    report(
        "R3C-D13 - Rollback invoked exactly once per recovery",
        all(
            result["rollback_calls"] == 1
            and result["replacement_calls"] == 2
            and result["safety_calls"] == 1
            and result["unexpected_error"] is None
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D14 - Recovery exception identifies safety backup.
    # --------------------------------------------------------------

    report(
        "R3C-D14 - Recovery exception identifies safety backup",
        all(
            type(result["error"]) is RestoreRecoveredError
            and result["error"].safety_backup_path
                == result["safety_path"]
            and result["safety_path"].is_file()
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D15 - Original error preserved.
    # --------------------------------------------------------------

    report(
        "R3C-D15 - Recovery exception preserves original error",
        all(
            type(result["error"]) is RestoreRecoveredError
            and result["error"].restore_error
                is result["injected_error"]
            and result["error"].__cause__
                is result["injected_error"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D16 - Selected backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-D16 - Selected backup remains protected",
        (
            all(
                result["source_protected"]
                for result in recovery_results
            )
            and file_hash(source) == source_hash
            and database_content_hash(source)
                == source_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-D17 - Safety backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-D17 - Pre-restore safety backups remain protected",
        all(
            result["safety_protected"]
            and result["safety_valid"]
            and result["previous_backups_protected"]
            and result["exactly_one_new_backup"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D18 - Staged database protection.
    # --------------------------------------------------------------

    report(
        "R3C-D18 - Staged database remains protected",
        all(
            result["staged_protected"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D19 - Pending restore manifest protection.
    # --------------------------------------------------------------

    report(
        "R3C-D19 - Pending restore manifest remains protected",
        all(
            result["manifest_protected"]
            and result["pending_valid"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-D20 - Reference database protection.
    # --------------------------------------------------------------

    report(
        "R3C-D20 - Reference database remains protected",
        (
            file_hash(reference) == reference_hash
            and database_content_hash(reference)
                == reference_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-D21 - Original operational reference protection.
    # --------------------------------------------------------------

    report(
        "R3C-D21 - Original operational backup remains protected",
        (
            file_hash(original_operational)
                == original_operational_hash
            and database_content_hash(original_operational)
                == operational_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-D22 - Final recovered database compatibility.
    # --------------------------------------------------------------

    expect_valid(
        "R3C-D22 - Final recovered operational database is compatible",
        operational,
    )

    # --------------------------------------------------------------
    # R3C-D23 - All recovery scenarios completed successfully.
    # --------------------------------------------------------------

    report(
        "R3C-D23 - All recovery scenarios recovered original contents",
        (
            len(recovery_results) == 3
            and all(
                type(result["error"]) is RestoreRecoveredError
                and result["original_recovered"]
                and result["operational_valid"]
                and result["observations"].get(
                    "rollback_completed",
                    False,
                )
                for result in recovery_results
            )
        ),
    )


# ----------------------------------------------------------------------
# R3C-6E - Unsuccessful recovery and critical failure handling
# ----------------------------------------------------------------------

def run_failed_recovery_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify critical failure handling when both restoration
    and automatic recovery fail.

    Verify that unsuccessful recovery is correctly reported,
    original exceptions are preserved, and available recovery
    resources remain protected.

    All destructive operations use disposable databases.
    """

    print()
    print("=" * 70)
    print("R3C-6E - Unsuccessful recovery and critical failure handling")
    print("=" * 70)

    work_dir = test_dir / "failed_recovery_tests"
    work_dir.mkdir()

    backup_dir = work_dir / "backup"
    restore_dir = work_dir / "restore"

    backup_dir.mkdir()
    restore_dir.mkdir()

    # --------------------------------------------------------------
    # Prepare independent test databases.
    # --------------------------------------------------------------

    reference_hash = file_hash(reference)
    reference_content = database_content_hash(reference)

    source = make_test_copy(
        reference,
        work_dir,
        "selected_backup.db",
    )

    operational = make_test_copy(
        reference,
        work_dir,
        "operational.db",
    )

    modify_database(
        source,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C FAILED RECOVERY SOURCE TEST', NULL);
        """,
    )

    modify_database(
        operational,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C FAILED RECOVERY OPERATIONAL TEST', NULL);
        """,
    )

    source_hash = file_hash(source)
    source_content = database_content_hash(source)

    operational_content = database_content_hash(operational)

    original_operational = (
        work_dir / "original_operational.db"
    )

    backup_database(
        operational,
        original_operational,
    )

    original_operational_hash = file_hash(
        original_operational
    )

    staged = restore_dir / "pending_restore.db"
    manifest = restore_dir / "pending_restore.json"

    # --------------------------------------------------------------
    # Prepare unavailable and unacceptable recovery sources.
    #
    # These are separate test fixtures. We do not damage or
    # remove the actual verified pre-restore safety backups.
    # --------------------------------------------------------------

    missing_safety = (
        work_dir / "missing_safety_backup.db"
    )

    invalid_safety = (
        work_dir / "invalid_safety_backup.db"
    )

    invalid_safety.write_bytes(
        b"This is not a SQLite database."
    )

    invalid_safety_hash = file_hash(invalid_safety)

    incompatible_safety = make_test_copy(
        reference,
        work_dir,
        "incompatible_safety_backup.db",
    )

    modify_database(
        incompatible_safety,
        "DROP TABLE interface_profiles;",
    )

    incompatible_safety_hash = file_hash(
        incompatible_safety
    )

    # --------------------------------------------------------------
    # Preserve references to production functions.
    # --------------------------------------------------------------

    real_replace = restore_service._replace_database_contents
    real_rollback = restore_service._rollback_database

    real_validate = (
        restore_service.validate_restore_compatibility
    )

    real_create_safety = (
        restore_service.create_pre_restore_backup
    )

    # --------------------------------------------------------------
    # Internal test helpers.
    # --------------------------------------------------------------

    def attempt_restore():

        return restore_existing_database(
            operational_db_path=operational,
            restore_dir=restore_dir,
            backup_dir=backup_dir,
        )

    def backup_inventory():

        return {
            path: file_hash(path)
            for path in backup_dir.glob(
                "OutpostX-PreRestore-*.db"
            )
        }

    def reset_test():

        cancel_pending_restore(restore_dir)

        real_replace(
            original_operational,
            operational,
        )

        stage_restore(
            source,
            operational,
            restore_dir,
        )

    recovery_results = []

    # --------------------------------------------------------------
    # Shared critical recovery scenario helper.
    # --------------------------------------------------------------

    def run_failed_recovery_scenario(
        scenario_name,
        failure_mode,
    ):

        print()
        print(f"Recovery scenario: {scenario_name}")
        print("-" * 70)

        reset_test()

        staged_hash = file_hash(staged)
        staged_content = database_content_hash(staged)
        manifest_hash = file_hash(manifest)

        previous_backups = backup_inventory()

        captured_safety = {}
        observations = {}

        original_error = DatabaseReplacementError(
            "Simulated restoration failure after replacement.",
            replacement_started=True,
        )

        rollback_replacement_error = DatabaseReplacementError(
            "Simulated rollback replacement failure.",
            replacement_started=True,
        )

        rollback_validation_error = RestoreError(
            "Simulated post-rollback validation failure."
        )

        # ----------------------------------------------------------
        # Capture the actual verified safety backup.
        # ----------------------------------------------------------

        def capture_safety_backup(
            operational_db_path,
            backup_dir,
        ):

            path = real_create_safety(
                operational_db_path,
                backup_dir,
            )

            captured_safety["path"] = path
            captured_safety["hash"] = file_hash(path)

            return path

        # ----------------------------------------------------------
        # Perform actual restoration, then inject a failure.
        #
        # During rollback, optionally inject a second failure.
        # ----------------------------------------------------------

        def replacement_with_failure(
            source_path,
            destination_path,
        ):

            source_path = Path(source_path)

            if source_path == staged:

                real_replace(
                    source_path,
                    destination_path,
                )

                observations["restore_replacement_completed"] = (
                    database_content_hash(operational)
                        == source_content
                )

                raise original_error

            observations["rollback_replacement_called"] = True

            if failure_mode == "replacement":

                observations["rollback_replacement_failed"] = True

                raise rollback_replacement_error

            real_replace(
                source_path,
                destination_path,
            )

            observations["rollback_replacement_completed"] = (
                database_content_hash(operational)
                    == operational_content
            )

        # ----------------------------------------------------------
        # Inject a validation failure only after rollback has
        # actually restored the original operational contents.
        # ----------------------------------------------------------

        def validation_with_failure(db_path):

            if (
                failure_mode == "validation"
                and Path(db_path) == operational
                and observations.get(
                    "rollback_replacement_completed",
                    False,
                )
            ):

                observations["rollback_validation_failed"] = True

                raise rollback_validation_error

            return real_validate(db_path)

        # ----------------------------------------------------------
        # Observe rollback and optionally substitute an
        # unavailable or unacceptable recovery source.
        #
        # The real safety backup remains protected.
        # ----------------------------------------------------------

        def rollback_with_failure(
            operational_db_path,
            safety_backup_path,
        ):

            observations["requested_safety_backup"] = Path(
                safety_backup_path
            )

            observations["rollback_destination"] = Path(
                operational_db_path
            )

            observations["contents_before_rollback"] = (
                database_content_hash(operational)
            )

            if failure_mode == "missing":

                recovery_source = missing_safety

            elif failure_mode == "invalid":

                recovery_source = invalid_safety

            elif failure_mode == "incompatible":

                recovery_source = incompatible_safety

            else:

                recovery_source = Path(safety_backup_path)

            observations["actual_recovery_source"] = (
                recovery_source
            )

            try:

                real_rollback(
                    operational_db_path,
                    recovery_source,
                )

            except Exception as exc:

                observations["actual_recovery_error"] = exc

                raise

            observations["rollback_completed"] = True

        # ----------------------------------------------------------
        # Execute the scenario.
        # ----------------------------------------------------------

        caught_error = None
        unexpected_error = None

        with patch.object(
            restore_service,
            "create_pre_restore_backup",
            side_effect=capture_safety_backup,
        ) as safety_mock, patch.object(
            restore_service,
            "_replace_database_contents",
            side_effect=replacement_with_failure,
        ) as replacement_mock, patch.object(
            restore_service,
            "validate_restore_compatibility",
            side_effect=validation_with_failure,
        ), patch.object(
            restore_service,
            "_rollback_database",
            side_effect=rollback_with_failure,
        ) as rollback_mock:

            try:

                attempt_restore()

            except RestoreError as exc:

                caught_error = exc

                print(f"    {exc}")

                print(
                    "    Exception type:",
                    type(exc).__name__,
                )

            except Exception as exc:

                unexpected_error = exc

                print(
                    "    Unexpected exception:",
                    type(exc).__name__,
                    str(exc),
                )

            safety_calls = safety_mock.call_count
            replacement_calls = replacement_mock.call_count
            rollback_calls = rollback_mock.call_count

        print(
            "    Safety backup calls:",
            safety_calls,
        )

        print(
            "    Replacement calls:",
            replacement_calls,
        )

        print(
            "    Rollback calls:",
            rollback_calls,
        )

        # ----------------------------------------------------------
        # Evaluate recovery and file protection.
        # ----------------------------------------------------------

        safety_path = captured_safety.get("path")

        final_backups = backup_inventory()

        safety_protected = (
            safety_path is not None
            and safety_path.is_file()
            and file_hash(safety_path)
                == captured_safety["hash"]
            and database_content_hash(safety_path)
                == operational_content
        )

        previous_backups_protected = all(
            path.is_file()
            and file_hash(path) == digest
            for path, digest in previous_backups.items()
        )

        exactly_one_new_backup = (
            safety_path is not None
            and set(final_backups) - set(previous_backups)
                == {safety_path}
            and len(final_backups)
                == len(previous_backups) + 1
        )

        safety_valid = False
        pending_valid = False
        operational_valid_after_test = False

        if safety_path is not None:

            try:

                real_validate(safety_path)

                safety_valid = True

            except RestoreError as exc:

                print(
                    "    Safety backup validation failed:",
                    exc,
                )

        try:

            pending_valid = (
                validate_pending_restore(restore_dir)
                    == staged
            )

        except RestoreError as exc:

            print(
                "    Pending restore validation failed:",
                exc,
            )

        # This validation occurs after removing the injected
        # failure. It does not change the recovery outcome
        # previously reported by restore_existing_database().

        try:

            real_validate(operational)

            operational_valid_after_test = True

        except RestoreError as exc:

            print(
                "    Operational database validation failed:",
                exc,
            )

        final_operational_content = (
            database_content_hash(operational)
        )

        result = {
            "scenario": scenario_name,
            "failure_mode": failure_mode,
            "error": caught_error,
            "unexpected_error": unexpected_error,
            "original_error": original_error,
            "rollback_replacement_error":
                rollback_replacement_error,
            "rollback_validation_error":
                rollback_validation_error,
            "safety_path": safety_path,
            "safety_calls": safety_calls,
            "replacement_calls": replacement_calls,
            "rollback_calls": rollback_calls,
            "observations": observations,
            "safety_protected": safety_protected,
            "safety_valid": safety_valid,
            "previous_backups_protected":
                previous_backups_protected,
            "exactly_one_new_backup":
                exactly_one_new_backup,
            "operational_contains_source": (
                final_operational_content == source_content
            ),
            "operational_contains_original": (
                final_operational_content
                    == operational_content
            ),
            "operational_valid_after_test":
                operational_valid_after_test,
            "source_protected": (
                file_hash(source) == source_hash
                and database_content_hash(source)
                    == source_content
            ),
            "staged_protected": (
                staged.is_file()
                and file_hash(staged) == staged_hash
                and database_content_hash(staged)
                    == staged_content
            ),
            "manifest_protected": (
                manifest.is_file()
                and file_hash(manifest) == manifest_hash
            ),
            "pending_valid": pending_valid,
        }

        recovery_results.append(result)

        return result

    # ==============================================================
    # SCENARIO 1 - Missing recovery source.
    # ==============================================================

    missing = run_failed_recovery_scenario(
        "Safety backup cannot be located",
        "missing",
    )

    report(
        "R3C-E01 - Missing safety backup prevents rollback",
        (
            missing["observations"].get(
                "actual_recovery_source"
            ) == missing_safety
            and missing["replacement_calls"] == 1
            and missing["rollback_calls"] == 1
            and not missing["observations"].get(
                "rollback_replacement_called",
                False,
            )
            and not missing_safety.exists()
            and missing["operational_contains_source"]
        ),
    )

    report(
        "R3C-E02 - Missing safety backup produces critical recovery exception",
        (
            type(missing["error"])
                is RestoreRecoveryFailedError
            and isinstance(
                missing["error"].recovery_error,
                RestoreError,
            )
            and "does not exist"
                in str(
                    missing["error"].recovery_error
                ).lower()
        ),
    )

    # ==============================================================
    # SCENARIO 2 - Invalid recovery source.
    # ==============================================================

    invalid = run_failed_recovery_scenario(
        "Safety backup is not a valid SQLite database",
        "invalid",
    )

    report(
        "R3C-E03 - Invalid safety backup prevents rollback",
        (
            type(invalid["error"])
                is RestoreRecoveryFailedError
            and invalid["observations"].get(
                "actual_recovery_source"
            ) == invalid_safety
            and invalid["replacement_calls"] == 1
            and not invalid["observations"].get(
                "rollback_replacement_called",
                False,
            )
            and "database"
                in str(
                    invalid["error"].recovery_error
                ).lower()
            and invalid["operational_contains_source"]
        ),
    )

    report(
        "R3C-E04 - Invalid safety backup remains unchanged",
        (
            invalid_safety.is_file()
            and file_hash(invalid_safety)
                == invalid_safety_hash
        ),
    )

    # ==============================================================
    # SCENARIO 3 - Incompatible recovery source.
    # ==============================================================

    incompatible = run_failed_recovery_scenario(
        "Safety backup is incompatible with OutpostX",
        "incompatible",
    )

    report(
        "R3C-E05 - Incompatible safety backup prevents rollback",
        (
            type(incompatible["error"])
                is RestoreRecoveryFailedError
            and incompatible["observations"].get(
                "actual_recovery_source"
            ) == incompatible_safety
            and incompatible["replacement_calls"] == 1
            and not incompatible["observations"].get(
                "rollback_replacement_called",
                False,
            )
            and "interface_profiles"
                in str(
                    incompatible["error"].recovery_error
                ).lower()
            and incompatible["operational_contains_source"]
        ),
    )

    report(
        "R3C-E06 - Incompatible safety backup remains unchanged",
        (
            incompatible_safety.is_file()
            and file_hash(incompatible_safety)
                == incompatible_safety_hash
        ),
    )

    # ==============================================================
    # SCENARIO 4 - Rollback replacement failure.
    # ==============================================================

    replacement = run_failed_recovery_scenario(
        "Failure during rollback database replacement",
        "replacement",
    )

    report(
        "R3C-E07 - Failure during rollback replacement detected",
        (
            replacement["observations"].get(
                "restore_replacement_completed",
                False,
            )
            and replacement["observations"].get(
                "rollback_replacement_called",
                False,
            )
            and replacement["observations"].get(
                "rollback_replacement_failed",
                False,
            )
            and replacement["replacement_calls"] == 2
            and replacement["operational_contains_source"]
        ),
    )

    report(
        "R3C-E08 - Rollback replacement failure produces critical exception",
        (
            type(replacement["error"])
                is RestoreRecoveryFailedError
            and replacement["error"].recovery_error.__cause__
                is replacement["rollback_replacement_error"]
        ),
    )

    # ==============================================================
    # SCENARIO 5 - Post-rollback validation failure.
    # ==============================================================

    validation = run_failed_recovery_scenario(
        "Failure during post-rollback validation",
        "validation",
    )

    report(
        "R3C-E09 - Failure during post-rollback validation detected",
        (
            validation["observations"].get(
                "rollback_replacement_completed",
                False,
            )
            and validation["observations"].get(
                "rollback_validation_failed",
                False,
            )
            and validation["replacement_calls"] == 2
            and validation["operational_contains_original"]
        ),
    )

    report(
        "R3C-E10 - Unvalidated recovery is not reported as successful",
        (
            type(validation["error"])
                is RestoreRecoveryFailedError
            and not isinstance(
                validation["error"],
                RestoreRecoveredError,
            )
            and not validation["observations"].get(
                "rollback_completed",
                False,
            )
            and validation["error"].recovery_error.__cause__
                is validation["rollback_validation_error"]
        ),
    )

    # ==============================================================
    # Combined critical recovery and file protection checks.
    # ==============================================================

    print()
    print("Combined critical recovery and file protection checks")
    print("-" * 70)

    # --------------------------------------------------------------
    # R3C-E11 - Correct critical exception type.
    # --------------------------------------------------------------

    report(
        "R3C-E11 - RestoreRecoveryFailedError correctly raised",
        (
            len(recovery_results) == 5
            and all(
                type(result["error"])
                    is RestoreRecoveryFailedError
                and result["unexpected_error"] is None
                for result in recovery_results
            )
        ),
    )

    # --------------------------------------------------------------
    # R3C-E12 - Original restoration exception preserved.
    # --------------------------------------------------------------

    report(
        "R3C-E12 - Original restoration exception preserved",
        all(
            type(result["error"])
                is RestoreRecoveryFailedError
            and result["error"].restore_error
                is result["original_error"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E13 - Actual recovery exception preserved.
    # --------------------------------------------------------------

    report(
        "R3C-E13 - Recovery exception preserved",
        all(
            type(result["error"])
                is RestoreRecoveryFailedError
            and isinstance(
                result["error"].recovery_error,
                RestoreError,
            )
            and result["error"].recovery_error
                is result["observations"].get(
                    "actual_recovery_error"
                )
            and result["error"].__cause__
                is result["error"].recovery_error
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E14 - Correct safety backup path reported.
    # --------------------------------------------------------------

    report(
        "R3C-E14 - Correct safety backup path reported",
        all(
            type(result["error"])
                is RestoreRecoveryFailedError
            and result["safety_path"] is not None
            and result["error"].safety_backup_path
                == result["safety_path"]
            and result["observations"].get(
                "requested_safety_backup"
            ) == result["safety_path"]
            and result["safety_path"].is_file()
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E15 - Critical failure message.
    # --------------------------------------------------------------

    report(
        "R3C-E15 - Critical failure message correctly generated",
        all(
            type(result["error"])
                is RestoreRecoveryFailedError
            and "critical"
                in str(result["error"]).lower()
            and str(result["original_error"])
                in str(result["error"])
            and str(result["error"].recovery_error)
                in str(result["error"])
            and str(result["safety_path"])
                in str(result["error"])
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E16 - No repeated automatic rollback attempts.
    # --------------------------------------------------------------

    report(
        "R3C-E16 - No repeated automatic rollback attempts",
        all(
            result["safety_calls"] == 1
            and result["rollback_calls"] == 1
            and not result["observations"].get(
                "rollback_completed",
                False,
            )
            and result["replacement_calls"] == (
                1 if result["failure_mode"] in (
                    "missing",
                    "invalid",
                    "incompatible",
                ) else 2
            )
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E17 - Original selected backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-E17 - Original selected backup remains protected",
        (
            all(
                result["source_protected"]
                for result in recovery_results
            )
            and file_hash(source) == source_hash
            and database_content_hash(source)
                == source_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-E18 - Available safety backup protection.
    # --------------------------------------------------------------

    report(
        "R3C-E18 - Available safety backups remain protected",
        all(
            result["safety_protected"]
            and result["safety_valid"]
            and result["previous_backups_protected"]
            and result["exactly_one_new_backup"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E19 - Staged database protection.
    # --------------------------------------------------------------

    report(
        "R3C-E19 - Staged database remains protected",
        all(
            result["staged_protected"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E20 - Pending restore manifest protection.
    # --------------------------------------------------------------

    report(
        "R3C-E20 - Pending restore manifest remains protected",
        all(
            result["manifest_protected"]
            and result["pending_valid"]
            for result in recovery_results
        ),
    )

    # --------------------------------------------------------------
    # R3C-E21 - Reference database protection.
    # --------------------------------------------------------------

    report(
        "R3C-E21 - Reference database remains protected",
        (
            file_hash(reference) == reference_hash
            and database_content_hash(reference)
                == reference_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-E22 - Original operational reference protection.
    # --------------------------------------------------------------

    report(
        "R3C-E22 - Original operational backup remains protected",
        (
            file_hash(original_operational)
                == original_operational_hash
            and database_content_hash(original_operational)
                == operational_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-E23 - Verify final operational contents.
    #
    # The first four scenarios fail before rollback can
    # restore the original operational contents.
    #
    # The fifth scenario restores those contents but fails
    # the required post-rollback validation.
    # --------------------------------------------------------------

    report(
        "R3C-E23 - Final operational contents match failure scenarios",
        (
            all(
                result["operational_contains_source"]
                and not result["operational_contains_original"]
                for result in (
                    missing,
                    invalid,
                    incompatible,
                    replacement,
                )
            )
            and validation["operational_contains_original"]
            and not validation["operational_contains_source"]
        ),
    )

    # --------------------------------------------------------------
    # R3C-E24 - All failures preserve recovery resources.
    # --------------------------------------------------------------

    report(
        "R3C-E24 - All critical failures preserve recovery resources",
        (
            len(recovery_results) == 5
            and all(
                type(result["error"])
                    is RestoreRecoveryFailedError
                and result["observations"].get(
                    "restore_replacement_completed",
                    False,
                )
                and result["safety_protected"]
                and result["safety_valid"]
                and result["source_protected"]
                and result["staged_protected"]
                and result["manifest_protected"]
                and result["pending_valid"]
                for result in recovery_results
            )
        ),
    )


# ----------------------------------------------------------------------
# R3C-6F - Exception reporting and file preservation regression
# ----------------------------------------------------------------------

def run_exception_regression_tests(
    reference: Path,
    test_dir: Path,
) -> None:
    """
    Verify restore exception contracts and defensive recovery
    following an unexpected replacement exception.

    Verify that exception attributes, exception inheritance,
    and recovery resources remain protected.

    All database replacement operations use disposable copies.
    """

    print()
    print("=" * 70)
    print("R3C-6F - Exception reporting and file preservation regression")
    print("=" * 70)

    work_dir = test_dir / "exception_regression_tests"
    work_dir.mkdir()

    backup_dir = work_dir / "backup"
    restore_dir = work_dir / "restore"

    backup_dir.mkdir()
    restore_dir.mkdir()

    # ==============================================================
    # GROUP 1 - Exception class contracts
    # ==============================================================

    print()
    print("Exception class contracts")
    print("-" * 70)

    # These exception objects are used only to verify the
    # exception class interfaces. No database access occurs.

    example_safety = work_dir / "example_safety_backup.db"

    original_error = RuntimeError(
        "Example original restoration error."
    )

    recovery_error = RuntimeError(
        "Example automatic recovery error."
    )

    replacement_exception = DatabaseReplacementError(
        "Example replacement error.",
        replacement_started=True,
    )

    prerequisite_exception = DatabaseReplacementError(
        "Example replacement prerequisite error.",
        replacement_started=False,
    )

    recovered_exception = RestoreRecoveredError(
        "Example successful recovery.",
        safety_backup_path=example_safety,
        restore_error=original_error,
    )

    critical_exception = RestoreRecoveryFailedError(
        "Example critical recovery failure.",
        safety_backup_path=example_safety,
        restore_error=original_error,
        recovery_error=recovery_error,
    )

    # --------------------------------------------------------------
    # R3C-F01 - Exception class inheritance.
    # --------------------------------------------------------------

    report(
        "R3C-F01 - Restore exception class inheritance",
        (
            issubclass(RestoreError, RuntimeError)
            and issubclass(
                DatabaseReplacementError,
                RestoreError,
            )
            and issubclass(
                RestoreRecoveredError,
                RestoreError,
            )
            and issubclass(
                RestoreRecoveryFailedError,
                RestoreError,
            )
            and not issubclass(
                RestoreRecoveredError,
                RestoreRecoveryFailedError,
            )
            and not issubclass(
                RestoreRecoveryFailedError,
                RestoreRecoveredError,
            )
        ),
    )

    # --------------------------------------------------------------
    # R3C-F02 - DatabaseReplacementError constructor.
    # --------------------------------------------------------------

    report(
        "R3C-F02 - DatabaseReplacementError constructor and attributes",
        (
            str(replacement_exception)
                == "Example replacement error."
            and replacement_exception.replacement_started
                is True
            and str(prerequisite_exception)
                == "Example replacement prerequisite error."
            and prerequisite_exception.replacement_started
                is False
        ),
    )

    # --------------------------------------------------------------
    # R3C-F03 - RestoreRecoveredError constructor.
    # --------------------------------------------------------------

    report(
        "R3C-F03 - RestoreRecoveredError constructor and attributes",
        (
            str(recovered_exception)
                == "Example successful recovery."
            and recovered_exception.safety_backup_path
                == example_safety
            and recovered_exception.restore_error
                is original_error
        ),
    )

    # --------------------------------------------------------------
    # R3C-F04 - RestoreRecoveryFailedError constructor.
    # --------------------------------------------------------------

    report(
        "R3C-F04 - RestoreRecoveryFailedError constructor and attributes",
        (
            str(critical_exception)
                == "Example critical recovery failure."
            and critical_exception.safety_backup_path
                == example_safety
            and critical_exception.restore_error
                is original_error
            and critical_exception.recovery_error
                is recovery_error
        ),
    )

    # --------------------------------------------------------------
    # R3C-F05 - Unavailable safety backup path.
    # --------------------------------------------------------------

    no_safety_exception = RestoreRecoveryFailedError(
        "Example recovery failure without safety backup.",
        safety_backup_path=None,
        restore_error=original_error,
        recovery_error=recovery_error,
    )

    report(
        "R3C-F05 - Critical exception supports unavailable safety backup path",
        (
            no_safety_exception.safety_backup_path is None
            and no_safety_exception.restore_error
                is original_error
            and no_safety_exception.recovery_error
                is recovery_error
            and isinstance(
                no_safety_exception,
                RestoreError,
            )
        ),
    )

    # --------------------------------------------------------------
    # Internal helper for general exception handling.
    # --------------------------------------------------------------

    def caught_by_general_handler(exception):

        try:

            raise exception

        except RestoreError as exc:

            return (
                exc is exception
                and type(exc) is type(exception)
            )

        except Exception:

            return False

    # --------------------------------------------------------------
    # R3C-F06 - General handler catches replacement exception.
    # --------------------------------------------------------------

    report(
        "R3C-F06 - General handler catches replacement exception",
        caught_by_general_handler(
            replacement_exception
        ),
    )

    # --------------------------------------------------------------
    # R3C-F07 - General handler catches recovered exception.
    # --------------------------------------------------------------

    report(
        "R3C-F07 - General handler catches recovered exception",
        caught_by_general_handler(
            recovered_exception
        ),
    )

    # --------------------------------------------------------------
    # R3C-F08 - General handler catches critical exception.
    # --------------------------------------------------------------

    report(
        "R3C-F08 - General handler catches critical recovery exception",
        caught_by_general_handler(
            critical_exception
        ),
    )

    # --------------------------------------------------------------
    # R3C-F09 - Specialized exception handler ordering.
    #
    # This demonstrates how future startup integration
    # can distinguish restoration outcomes.
    # --------------------------------------------------------------

    def classify_restore_exception(exception):

        try:

            raise exception

        except RestoreRecoveryFailedError:

            return "CRITICAL"

        except RestoreRecoveredError:

            return "RECOVERED"

        except RestoreError:

            return "FAILED"

        except Exception:

            return "UNEXPECTED"

    report(
        "R3C-F09 - Specialized handlers correctly distinguish outcomes",
        (
            classify_restore_exception(
                critical_exception
            ) == "CRITICAL"
            and classify_restore_exception(
                no_safety_exception
            ) == "CRITICAL"
            and classify_restore_exception(
                recovered_exception
            ) == "RECOVERED"
            and classify_restore_exception(
                replacement_exception
            ) == "FAILED"
            and classify_restore_exception(
                RestoreError("Example restore failure.")
            ) == "FAILED"
            and classify_restore_exception(
                RuntimeError("Example unexpected failure.")
            ) == "UNEXPECTED"
        ),
    )

    # ==============================================================
    # GROUP 2 - Unexpected replacement exception
    # ==============================================================

    print()
    print("Unexpected replacement exception recovery")
    print("-" * 70)

    # --------------------------------------------------------------
    # Prepare independent test databases.
    # --------------------------------------------------------------

    reference_hash = file_hash(reference)
    reference_content = database_content_hash(reference)

    source = make_test_copy(
        reference,
        work_dir,
        "selected_backup.db",
    )

    operational = make_test_copy(
        reference,
        work_dir,
        "operational.db",
    )

    modify_database(
        source,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C EXCEPTION SOURCE TEST', NULL);
        """,
    )

    modify_database(
        operational,
        """
        INSERT INTO folders (name, parentidx)
        VALUES ('R3C EXCEPTION OPERATIONAL TEST', NULL);
        """,
    )

    source_hash = file_hash(source)
    source_content = database_content_hash(source)

    operational_content = database_content_hash(operational)

    # --------------------------------------------------------------
    # Create an existing safety backup to verify that a
    # subsequent recovery does not overwrite it.
    # --------------------------------------------------------------

    previous_safety = create_pre_restore_backup(
        operational,
        backup_dir,
    )

    previous_safety_hash = file_hash(previous_safety)

    previous_safety_content = (
        database_content_hash(previous_safety)
    )

    # --------------------------------------------------------------
    # Stage the selected backup.
    # --------------------------------------------------------------

    stage_restore(
        source,
        operational,
        restore_dir,
    )

    staged = restore_dir / "pending_restore.db"
    manifest = restore_dir / "pending_restore.json"

    staged_hash = file_hash(staged)
    staged_content = database_content_hash(staged)

    manifest_hash = file_hash(manifest)

    # --------------------------------------------------------------
    # Preserve references to real production functions.
    # --------------------------------------------------------------

    real_replace = restore_service._replace_database_contents
    real_rollback = restore_service._rollback_database

    real_create_safety = (
        restore_service.create_pre_restore_backup
    )

    real_validate = (
        restore_service.validate_restore_compatibility
    )

    captured_safety = {}
    observations = {}

    # This is deliberately NOT a RestoreError or a
    # DatabaseReplacementError.

    unexpected_replacement_error = RuntimeError(
        "Simulated unexpected Python exception after replacement."
    )

    # --------------------------------------------------------------
    # Capture the actual newly created safety backup.
    # --------------------------------------------------------------

    def capture_safety_backup(
        operational_db_path,
        backup_dir,
    ):

        path = real_create_safety(
            operational_db_path,
            backup_dir,
        )

        captured_safety["path"] = path
        captured_safety["hash"] = file_hash(path)

        return path

    # --------------------------------------------------------------
    # Perform actual database replacement, then inject
    # an unexpected Python exception.
    #
    # Allow the subsequent rollback replacement to execute
    # normally using the production implementation.
    # --------------------------------------------------------------

    def replacement_with_unexpected_failure(
        source_path,
        destination_path,
    ):

        real_replace(
            source_path,
            destination_path,
        )

        if Path(source_path) == staged:

            observations["replacement_completed"] = (
                database_content_hash(operational)
                    == source_content
            )

            raise unexpected_replacement_error

        observations["rollback_replacement_completed"] = (
            database_content_hash(operational)
                == operational_content
        )

    # --------------------------------------------------------------
    # Observe the actual rollback operation.
    # --------------------------------------------------------------

    def capture_rollback(
        operational_db_path,
        safety_backup_path,
    ):

        observations["rollback_source"] = Path(
            safety_backup_path
        )

        observations["rollback_destination"] = Path(
            operational_db_path
        )

        real_rollback(
            operational_db_path,
            safety_backup_path,
        )

        observations["rollback_completed"] = True

    # --------------------------------------------------------------
    # Execute restoration with the unexpected exception.
    # --------------------------------------------------------------

    caught_error = None
    other_error = None

    with patch.object(
        restore_service,
        "create_pre_restore_backup",
        side_effect=capture_safety_backup,
    ) as safety_mock, patch.object(
        restore_service,
        "_replace_database_contents",
        side_effect=replacement_with_unexpected_failure,
    ) as replacement_mock, patch.object(
        restore_service,
        "_rollback_database",
        side_effect=capture_rollback,
    ) as rollback_mock:

        try:

            restore_existing_database(
                operational_db_path=operational,
                restore_dir=restore_dir,
                backup_dir=backup_dir,
            )

        except RestoreError as exc:

            caught_error = exc

            print(f"    {exc}")

            print(
                "    Exception type:",
                type(exc).__name__,
            )

        except Exception as exc:

            other_error = exc

            print(
                "    Unexpected exception:",
                type(exc).__name__,
                str(exc),
            )

        safety_calls = safety_mock.call_count
        replacement_calls = replacement_mock.call_count
        rollback_calls = rollback_mock.call_count

    print(
        "    Safety backup calls:",
        safety_calls,
    )

    print(
        "    Replacement calls:",
        replacement_calls,
    )

    print(
        "    Rollback calls:",
        rollback_calls,
    )

    safety_path = captured_safety.get("path")

    # --------------------------------------------------------------
    # R3C-F10 - Unexpected exception triggers conservative rollback.
    # --------------------------------------------------------------

    report(
        "R3C-F10 - Unexpected replacement exception triggers rollback",
        (
            type(caught_error) is RestoreRecoveredError
            and other_error is None
            and observations.get(
                "replacement_completed",
                False,
            )
            and observations.get(
                "rollback_replacement_completed",
                False,
            )
            and observations.get(
                "rollback_completed",
                False,
            )
            and safety_calls == 1
            and replacement_calls == 2
            and rollback_calls == 1
            and safety_path is not None
            and observations.get(
                "rollback_source"
            ) == safety_path
            and observations.get(
                "rollback_destination"
            ) == operational
        ),
    )

    # --------------------------------------------------------------
    # R3C-F11 - Original contents recovered and validated.
    # --------------------------------------------------------------

    operational_valid = False

    try:

        real_validate(operational)

        operational_valid = True

    except RestoreError as exc:

        print(
            "    Recovered database validation failed:",
            exc,
        )

    report(
        "R3C-F11 - Original contents recovered following unexpected exception",
        (
            operational_valid
            and source_content != operational_content
            and database_content_hash(operational)
                == operational_content
        ),
    )

    # --------------------------------------------------------------
    # R3C-F12 - Original unexpected exception preserved.
    # --------------------------------------------------------------

    report(
        "R3C-F12 - Unexpected exception preserved in recovery exception",
        (
            type(caught_error) is RestoreRecoveredError
            and type(caught_error.restore_error)
                is RuntimeError
            and caught_error.restore_error
                is unexpected_replacement_error
            and caught_error.__cause__
                is unexpected_replacement_error
            and caught_error.safety_backup_path
                == safety_path
            and str(unexpected_replacement_error)
                in str(caught_error)
        ),
    )

    # ==============================================================
    # GROUP 3 - Final recovery resource protection
    # ==============================================================

    print()
    print("Final recovery resource protection")
    print("-" * 70)

    # --------------------------------------------------------------
    # Validate the newly created safety backup.
    # --------------------------------------------------------------

    safety_valid = False

    if safety_path is not None:

        try:

            real_validate(safety_path)

            safety_valid = True

        except RestoreError as exc:

            print(
                "    Safety backup validation failed:",
                exc,
            )

    pending_valid = False

    try:

        pending_valid = (
            validate_pending_restore(restore_dir)
                == staged
        )

    except RestoreError as exc:

        print(
            "    Pending restore validation failed:",
            exc,
        )

    # --------------------------------------------------------------
    # R3C-F13 - Recovery resources preserved.
    # --------------------------------------------------------------

    final_backups = set(
        backup_dir.glob("OutpostX-PreRestore-*.db")
    )

    report(
        "R3C-F13 - Recovery resources preserved following unexpected exception",
        (
            source.is_file()
            and file_hash(source) == source_hash
            and database_content_hash(source)
                == source_content
            and safety_path is not None
            and safety_path.is_file()
            and safety_valid
            and file_hash(safety_path)
                == captured_safety["hash"]
            and database_content_hash(safety_path)
                == operational_content
            and previous_safety.is_file()
            and file_hash(previous_safety)
                == previous_safety_hash
            and database_content_hash(previous_safety)
                == previous_safety_content
            and previous_safety_content
                == operational_content
            and safety_path != previous_safety
            and final_backups == {
                previous_safety,
                safety_path,
            }
            and staged.is_file()
            and file_hash(staged) == staged_hash
            and database_content_hash(staged)
                == staged_content
            and manifest.is_file()
            and file_hash(manifest) == manifest_hash
            and pending_valid
        ),
    )

    # --------------------------------------------------------------
    # R3C-F14 - Final reference database protection.
    # --------------------------------------------------------------

    report(
        "R3C-F14 - Reference database remains protected",
        (
            file_hash(reference) == reference_hash
            and database_content_hash(reference)
                == reference_content
        ),
    )


# ----------------------------------------------------------------------
# R3D - Missing operational database restoration tests
# ----------------------------------------------------------------------

def run_missing_database_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3D - MISSING OPERATIONAL DATABASE RESTORATION")
    print("=" * 70)

    # Create an isolated test environment.

    working_dir = test_dir / "missing_database_tests"
    working_dir.mkdir()

    restore_dir = working_dir / "restore"
    restore_dir.mkdir()

    backup_dir = working_dir / "backup"
    backup_dir.mkdir()

    operational = working_dir / "outpostx.db"

    source = make_test_copy(
        reference,
        working_dir,
        "selected_backup.db",
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    # Stage a valid database restore.

    stage_restore(
        source,
        operational,
        restore_dir,
    )

    # Capture original fingerprints.

    source_hash = file_hash(source)
    staged_hash = file_hash(staged_database)
    manifest_hash = file_hash(manifest_path)

    staged_content = database_content_hash(
        staged_database
    )

    def staging_unchanged() -> bool:
        return (
            source.is_file()
            and staged_database.is_file()
            and manifest_path.is_file()
            and file_hash(source) == source_hash
            and file_hash(staged_database) == staged_hash
            and file_hash(manifest_path) == manifest_hash
        )

    files_before = set(working_dir.rglob("*"))

    # --------------------------------------------------------------
    # R3D-01: Restore missing operational database
    # --------------------------------------------------------------

    restored = restore_missing_database(
        operational,
        restore_dir,
    )

    validate_restore_compatibility(restored)

    report(
        "R3D-01: Missing operational database restored",
        restored == operational.resolve()
        and operational.is_file(),
    )

    # --------------------------------------------------------------
    # R3D-02: Verify restored database contents
    # --------------------------------------------------------------

    report(
        "R3D-02: Restored database contents match staged database",
        database_content_hash(operational) == staged_content,
    )

    # --------------------------------------------------------------
    # R3D-03: Verify source and staging protection
    # --------------------------------------------------------------

    report(
        "R3D-03: Selected backup and staged files unchanged",
        staging_unchanged(),
    )

    # --------------------------------------------------------------
    # R3D-04: No unnecessary safety backup
    # --------------------------------------------------------------

    files_after = set(working_dir.rglob("*"))

    report(
        "R3D-04: No unnecessary pre-restore safety backup",
        not any(backup_dir.iterdir())
        and files_after == files_before | {operational},
    )

    # --------------------------------------------------------------
    # R3D-05: Reject existing operational database
    # --------------------------------------------------------------

    operational_hash = file_hash(operational)

    expect_operation_error(
        "R3D-05: Reject existing operational database",
        lambda: restore_missing_database(
            operational,
            restore_dir,
        ),
        "Operational database already exists",
    )

    if (
        not operational.is_file()
        or file_hash(operational) != operational_hash
    ):
        raise RuntimeError(
            "R3D-05: Existing operational database was modified."
        )

    # Remove only the disposable test database.

    operational.unlink()

    # --------------------------------------------------------------
    # R3D-06: Reject missing pending restore
    # --------------------------------------------------------------

    empty_restore_dir = working_dir / "empty_restore"
    empty_restore_dir.mkdir()

    expect_operation_error(
        "R3D-06: Reject missing pending restore",
        lambda: restore_missing_database(
            operational,
            empty_restore_dir,
        ),
        "No pending database restore",
    )

    if operational.exists():
        raise RuntimeError(
            "R3D-06: Unexpected operational database created."
        )

    # --------------------------------------------------------------
    # R3D-07: Reject residual SQLite sidecar files
    # --------------------------------------------------------------

    for suffix in ("-wal", "-shm", "-journal"):

        sidecar = operational.with_name(
            operational.name + suffix
        )

        sidecar.write_bytes(
            b"Simulated residual SQLite data"
        )

        sidecar_hash = file_hash(sidecar)

        expect_operation_error(
            f"R3D-07: Reject residual SQLite file {suffix}",
            lambda: restore_missing_database(
                operational,
                restore_dir,
            ),
            "Residual SQLite database file exists",
        )

        if (
            operational.exists()
            or not sidecar.is_file()
            or file_hash(sidecar) != sidecar_hash
        ):
            raise RuntimeError(
                f"R3D-07: Residual file protection failed: {suffix}"
            )

        sidecar.unlink()

    # --------------------------------------------------------------
    # R3D-08: Simulated database recreation failure
    # --------------------------------------------------------------

    with patch.object(
        restore_service,
        "backup_database",
        side_effect=BackupError(
            "Simulated database recreation failure"
        ),
    ):

        expect_operation_error(
            "R3D-08: Simulated database recreation failure",
            lambda: restore_missing_database(
                operational,
                restore_dir,
            ),
            "Simulated database recreation failure",
        )

    if operational.exists() or not staging_unchanged():
        raise RuntimeError(
            "R3D-08: Database or staging protection failed."
        )

# ----------------------------------------------------------------------
# R3E - Damaged operational database restoration tests
# ----------------------------------------------------------------------

def run_damaged_database_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3E - DAMAGED OPERATIONAL DATABASE RESTORATION")
    print("=" * 70)

    # Create an isolated test environment.

    working_dir = test_dir / "damaged_database_tests"
    working_dir.mkdir()

    restore_dir = working_dir / "restore"
    restore_dir.mkdir()

    backup_dir = working_dir / "backup"
    backup_dir.mkdir()

    operational = working_dir / "outpostx.db"

    source = make_test_copy(
        reference,
        working_dir,
        "selected_backup.db",
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    stage_restore(
        source,
        operational,
        restore_dir,
    )

    # Capture original fingerprints.

    source_hash = file_hash(source)
    staged_hash = file_hash(staged_database)
    manifest_hash = file_hash(manifest_path)

    staged_content = database_content_hash(
        staged_database
    )

    def staging_unchanged() -> bool:
        return (
            source.is_file()
            and staged_database.is_file()
            and manifest_path.is_file()
            and file_hash(source) == source_hash
            and file_hash(staged_database) == staged_hash
            and file_hash(manifest_path) == manifest_hash
        )

    damaged_data = b"Simulated damaged SQLite database"

    # Create a damaged database and simulated sidecar files.

    operational.write_bytes(damaged_data)

    sidecars = {}

    for suffix in ("-wal", "-shm", "-journal"):

        sidecar = operational.with_name(
            operational.name + suffix
        )

        sidecar.write_bytes(
            f"Simulated SQLite {suffix} data".encode()
        )

        sidecars[sidecar.name] = file_hash(sidecar)

    damaged_hash = file_hash(operational)

    # --------------------------------------------------------------
    # R3E-01: Restore damaged operational database
    # --------------------------------------------------------------

    restored, preserved = restore_damaged_database(
        operational,
        restore_dir,
        backup_dir,
    )

    validate_restore_compatibility(restored)

    report(
        "R3E-01: Damaged operational database restored",
        restored == operational.resolve()
        and operational.is_file()
        and preserved.is_dir(),
    )

    # --------------------------------------------------------------
    # R3E-02: Verify original damaged database preserved
    # --------------------------------------------------------------

    preserved_database = preserved / operational.name

    report(
        "R3E-02: Original damaged database preserved unchanged",
        preserved_database.is_file()
        and file_hash(preserved_database) == damaged_hash,
    )

    # --------------------------------------------------------------
    # R3E-03: Verify SQLite sidecar preservation
    # --------------------------------------------------------------

    for name, original_hash in sidecars.items():

        preserved_sidecar = preserved / name

        report(
            f"R3E-03: SQLite sidecar preserved: {name}",
            preserved_sidecar.is_file()
            and file_hash(preserved_sidecar) == original_hash
            and not (working_dir / name).exists(),
        )

    # --------------------------------------------------------------
    # R3E-04: Verify restored database contents
    # --------------------------------------------------------------

    report(
        "R3E-04: Restored database contents match staged database",
        database_content_hash(operational) == staged_content,
    )

    # --------------------------------------------------------------
    # R3E-05: Verify source and staging protection
    # --------------------------------------------------------------

    report(
        "R3E-05: Selected backup and staged files unchanged",
        staging_unchanged(),
    )

    # --------------------------------------------------------------
    # R3E-06: Reject healthy operational database
    # --------------------------------------------------------------

    healthy_hash = file_hash(operational)
    directories_before = set(backup_dir.iterdir())

    expect_operation_error(
        "R3E-06: Reject healthy operational database",
        lambda: restore_damaged_database(
            operational,
            restore_dir,
            backup_dir,
        ),
        "Operational database damage was not detected",
    )

    if (
        file_hash(operational) != healthy_hash
        or set(backup_dir.iterdir()) != directories_before
    ):
        raise RuntimeError(
            "R3E-06: Healthy database protection failed."
        )

    # --------------------------------------------------------------
    # R3E-07: Reject invalid pending restore
    # --------------------------------------------------------------

    operational.write_bytes(damaged_data)

    empty_restore_dir = working_dir / "empty_restore"
    empty_restore_dir.mkdir()

    expect_operation_error(
        "R3E-07: Reject missing pending restore",
        lambda: restore_damaged_database(
            operational,
            empty_restore_dir,
            backup_dir,
        ),
        "No pending database restore",
    )

    if (
        file_hash(operational) != damaged_hash
        or set(backup_dir.iterdir()) != directories_before
    ):
        raise RuntimeError(
            "R3E-07: Original database protection failed."
        )

    # --------------------------------------------------------------
    # R3E-08: Preservation directory name collision
    # --------------------------------------------------------------

    fixed_time = datetime(2026, 12, 26, 12, 0, 0)

    existing_dir = (
        backup_dir / "OutpostX-Damaged-20261226-120000"
    )

    existing_dir.mkdir()

    marker = existing_dir / "outpostx.db"
    marker.write_bytes(b"Previously preserved database")

    marker_hash = file_hash(marker)

    with patch.object(
        restore_service,
        "datetime",
    ) as mock_datetime:

        mock_datetime.now.return_value = fixed_time

        # Preserve timestamp parsing used by manifest validation.
        mock_datetime.fromisoformat.side_effect = (
            datetime.fromisoformat
        )

        restored, preserved = restore_damaged_database(
            operational,
            restore_dir,
            backup_dir,
        )

    report(
        "R3E-08: Preservation directory collision handled",
        preserved == backup_dir / (
            "OutpostX-Damaged-20261226-120000-001"
        )
        and marker.is_file()
        and file_hash(marker) == marker_hash
        and file_hash(
            preserved / operational.name
        ) == damaged_hash,
    )

    # --------------------------------------------------------------
    # R3E-09: Simulated partial preservation failure
    # --------------------------------------------------------------

    operational.write_bytes(damaged_data)

    sidecar = operational.with_name(
        operational.name + "-wal"
    )

    sidecar.write_bytes(b"Simulated residual WAL data")
    sidecar_hash = file_hash(sidecar)

    directories_before = set(backup_dir.iterdir())

    original_rename = Path.rename

    def fail_sidecar_rename(path, destination):

        if path == sidecar:
            raise OSError(
                "Simulated sidecar preservation failure"
            )

        return original_rename(path, destination)

    with patch.object(
        Path,
        "rename",
        new=fail_sidecar_rename,
    ):

        expect_operation_error(
            "R3E-09: Simulated partial preservation failure",
            lambda: restore_damaged_database(
                operational,
                restore_dir,
                backup_dir,
            ),
            "Simulated sidecar preservation failure",
        )

    new_directories = (
        set(backup_dir.iterdir()) - directories_before
    )

    if len(new_directories) != 1:
        raise RuntimeError(
            "R3E-09: Unexpected preservation directories."
        )

    partial_dir = new_directories.pop()

    if (
        operational.exists()
        or not sidecar.is_file()
        or file_hash(sidecar) != sidecar_hash
        or not (partial_dir / operational.name).is_file()
        or file_hash(
            partial_dir / operational.name
        ) != damaged_hash
        or not staging_unchanged()
    ):
        raise RuntimeError(
            "R3E-09: Partial preservation protection failed."
        )

    # Clean up the disposable residual sidecar before
    # preparing the next test.

    sidecar.unlink()

    # --------------------------------------------------------------
    # R3E-10: Simulated database recreation failure
    # --------------------------------------------------------------

    operational.write_bytes(damaged_data)

    directories_before = set(backup_dir.iterdir())

    with patch.object(
        restore_service,
        "backup_database",
        side_effect=BackupError(
            "Simulated database recreation failure"
        ),
    ):

        expect_operation_error(
            "R3E-10: Simulated database recreation failure",
            lambda: restore_damaged_database(
                operational,
                restore_dir,
                backup_dir,
            ),
            "Simulated database recreation failure",
        )

    new_directories = (
        set(backup_dir.iterdir()) - directories_before
    )

    if len(new_directories) != 1:
        raise RuntimeError(
            "R3E-10: Unexpected preservation directories."
        )

    failure_dir = new_directories.pop()

    if (
        operational.exists()
        or not (failure_dir / operational.name).is_file()
        or file_hash(
            failure_dir / operational.name
        ) != damaged_hash
        or not staging_unchanged()
    ):
        raise RuntimeError(
            "R3E-10: Preserved database protection failed."
        )

    # --------------------------------------------------------------
    # R3E-11: Damage cannot safely be established
    # --------------------------------------------------------------

    # Recreate a healthy disposable operational database.

    restore_missing_database(
        operational,
        restore_dir,
    )

    healthy_hash = file_hash(operational)

    directories_before = set(backup_dir.iterdir())

    original_connect = sqlite3.connect

    def fail_operational_connect(*args, **kwargs):

        if args and str(args[0]) == (
            operational.resolve().as_uri() + "?mode=ro"
        ):
            raise sqlite3.OperationalError(
                "database is locked"
            )

        return original_connect(*args, **kwargs)

    original_connect = sqlite3.connect

    def fail_operational_connect(*args, **kwargs):

        if args and str(args[0]) == (
            operational.resolve().as_uri() + "?mode=ro"
        ):
            raise sqlite3.OperationalError(
                "database is locked"
            )

        return original_connect(*args, **kwargs)

    with patch.object(
        restore_service.sqlite3,
        "connect",
        new=fail_operational_connect,
    ):

        expect_operation_error(
            "R3E-11: Reject inaccessible operational database",
            lambda: restore_damaged_database(
                operational,
                restore_dir,
                backup_dir,
            ),
            "Unable to establish operational database condition",
        )

    if (
        not operational.is_file()
        or file_hash(operational) != healthy_hash
        or set(backup_dir.iterdir()) != directories_before
        or not staging_unchanged()
    ):
        raise RuntimeError(
            "R3E-11: Inaccessible database protection failed."
        )

# ----------------------------------------------------------------------
# R3F - Post-restore database processing tests
# ----------------------------------------------------------------------

def run_post_restore_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3F - POST-RESTORE DATABASE PROCESSING")
    print("=" * 70)

    working_dir = test_dir / "post_restore_tests"
    working_dir.mkdir()

    restore_dir = working_dir / "restore"
    restore_dir.mkdir()

    operational = working_dir / "outpostx.db"

    source = make_test_copy(
        reference,
        working_dir,
        "selected_backup.db",
    )

    # Establish the expected database contents with no locks.

    with closing(sqlite3.connect(source)) as connection:
        with connection:
            connection.execute(
                "UPDATE messages SET is_locked = 0"
            )

    expected_content = database_content_hash(source)

    # Introduce simulated stale message locks.

    with closing(sqlite3.connect(source)) as connection:
        with connection:
            cursor = connection.execute(
                "UPDATE messages SET is_locked = 1"
            )

            if cursor.rowcount == 0:
                raise RuntimeError(
                    "R3F requires a reference database "
                    "containing messages."
                )

    # Stage and restore the database using existing services.

    stage_restore(source, operational, restore_dir)

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    source_hash = file_hash(source)
    staged_hash = file_hash(staged_database)
    manifest_hash = file_hash(manifest_path)

    restore_missing_database(operational, restore_dir)

    # R3F-01: Clear stale message locks.

    finalize_restored_database(operational)

    with closing(open_readonly(operational)) as connection:
        locked_count = connection.execute(
            "SELECT COUNT(*) FROM messages "
            "WHERE is_locked = 1"
        ).fetchone()[0]

    report(
        "R3F-01: All stale message locks cleared",
        locked_count == 0,
    )

    # R3F-02: Verify all other database contents.

    report(
        "R3F-02: All other database contents unchanged",
        database_content_hash(operational) == expected_content,
    )

    # R3F-03: Repeat processing with no remaining locks.

    content_before = database_content_hash(operational)

    finalize_restored_database(operational)

    report(
        "R3F-03: Finalization with no locks changes no contents",
        database_content_hash(operational) == content_before,
    )

    # R3F-04: Verify backup and staging protection.

    report(
        "R3F-04: Selected backup and staged files unchanged",
        file_hash(source) == source_hash
        and file_hash(staged_database) == staged_hash
        and file_hash(manifest_path) == manifest_hash,
    )

    # R3F-05: Simulate failure opening the database
    # for message lock cleanup.

    with patch.object(
        restore_service.sqlite3,
        "connect",
        side_effect=sqlite3.OperationalError(
            "Simulated message lock cleanup failure"
        ),
    ):
        expect_operation_error(
            "R3F-05: Message lock cleanup failure rejected",
            lambda: finalize_restored_database(operational),
            "Simulated message lock cleanup failure",
        )

    # R3F-06: Simulate final compatibility validation failure.

    with patch.object(
        restore_service,
        "validate_restore_compatibility",
        side_effect=RestoreError(
            "Simulated final validation failure"
        ),
    ):
        expect_operation_error(
            "R3F-06: Final validation failure rejected",
            lambda: finalize_restored_database(operational),
            "Simulated final validation failure",
        )


# ----------------------------------------------------------------------
# R3G-2C - Persistent restore state management tests
# ----------------------------------------------------------------------

def run_restore_state_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3G-2C - PERSISTENT RESTORE STATE MANAGEMENT")
    print("=" * 70)

    # Establish an isolated test environment.

    working_dir = test_dir / "restore_state_tests"
    working_dir.mkdir()

    restore_dir = working_dir / "restore"
    restore_dir.mkdir()

    operational = make_test_copy(
        reference,
        working_dir,
        "operational.db",
    )

    source = make_test_copy(
        reference,
        working_dir,
        "selected_backup.db",
    )

    stage_restore(source, operational, restore_dir)

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    source_hash = file_hash(source)
    operational_hash = file_hash(operational)
    staged_hash = file_hash(staged_database)
    reference_hash = file_hash(reference)

    original_manifest_bytes = manifest_path.read_bytes()

    # --------------------------------------------------------------
    # Local test helpers
    # --------------------------------------------------------------

    def read_manifest() -> dict:

        return json.loads(
            manifest_path.read_text(encoding="utf-8")
        )

    def write_manifest(manifest: dict) -> None:

        manifest_path.write_text(
            json.dumps(manifest, indent=4) + "\n",
            encoding="utf-8",
        )

    def transition(new_state: str) -> None:

        restore_service._transition_restore_state(
            restore_dir,
            new_state,
        )

    def rejected_without_change(
        new_state: str,
        expected_text: str,
    ) -> bool:

        before = manifest_path.read_bytes()

        try:
            transition(new_state)

        except RestoreError as exc:

            print(f"      {exc}")

            return (
                expected_text.lower() in str(exc).lower()
                and manifest_path.read_bytes() == before
            )

        except Exception as exc:

            print(f"      Unexpected exception: {exc}")
            return False

        else:

            print("      Transition unexpectedly succeeded.")
            return False

    original_manifest = read_manifest()

    # --------------------------------------------------------------
    # R3G-01: Missing manifest state
    # --------------------------------------------------------------

    manifest = original_manifest.copy()
    del manifest["state"]

    write_manifest(manifest)

    expect_operation_error(
        "R3G-01: Missing manifest state rejected",
        lambda: validate_pending_restore(restore_dir),
        "Missing fields: state",
    )

    manifest_path.write_bytes(original_manifest_bytes)

    # --------------------------------------------------------------
    # R3G-02: Invalid manifest state
    # --------------------------------------------------------------

    manifest = original_manifest.copy()
    manifest["state"] = "UNKNOWN"

    write_manifest(manifest)

    expect_operation_error(
        "R3G-02: Invalid manifest state rejected",
        lambda: validate_pending_restore(restore_dir),
        "Invalid pending restore state",
    )

    manifest_path.write_bytes(original_manifest_bytes)

    # --------------------------------------------------------------
    # R3G-05: Prohibited transitions from STAGED
    # --------------------------------------------------------------

    rejected_results = []

    for new_state in (
        "STAGED",
        "COMPLETED",
        "UNKNOWN",
    ):

        expected_text = (
            "Invalid requested restore state"
            if new_state == "UNKNOWN"
            else "Invalid pending restore state transition"
        )

        rejected_results.append(
            rejected_without_change(
                new_state,
                expected_text,
            )
        )

    rejected_results.append(
        rejected_without_change(
            "ACCEPTED",
            "Only an interrupted database restoration",
        )
    )

    # --------------------------------------------------------------
    # R3G-06: Simulated manifest synchronization failure
    # --------------------------------------------------------------

    before = manifest_path.read_bytes()
    files_before = set(restore_dir.iterdir())

    with patch.object(
        restore_service.os,
        "fsync",
        side_effect=OSError(
            "Simulated state synchronization failure"
        ),
    ):

        sync_rejected = rejected_without_change(
            "RESTORING",
            "Simulated state synchronization failure",
        )

    report(
        "R3G-06: Synchronization failure preserves manifest",
        sync_rejected
        and manifest_path.read_bytes() == before
        and set(restore_dir.iterdir()) == files_before
        and read_manifest()["state"] == "STAGED",
    )

    # --------------------------------------------------------------
    # R3G-07: Simulated manifest replacement failure
    # --------------------------------------------------------------

    before = manifest_path.read_bytes()
    files_before = set(restore_dir.iterdir())

    with patch.object(
        restore_service.os,
        "replace",
        side_effect=OSError(
            "Simulated state replacement failure"
        ),
    ):

        replace_rejected = rejected_without_change(
            "RESTORING",
            "Simulated state replacement failure",
        )

    report(
        "R3G-07: Replacement failure preserves manifest",
        replace_rejected
        and manifest_path.read_bytes() == before
        and set(restore_dir.iterdir()) == files_before
        and read_manifest()["state"] == "STAGED",
    )

    # --------------------------------------------------------------
    # R3G-03: STAGED -> RESTORING
    # --------------------------------------------------------------

    transition("RESTORING")

    restoring_manifest = read_manifest()

    report(
        "R3G-03: STAGED -> RESTORING successful",
        restoring_manifest["state"] == "RESTORING"
        and validate_pending_restore(restore_dir)
            == staged_database,
    )

    # --------------------------------------------------------------
    # R3G-05: Prohibited transitions from RESTORING
    # --------------------------------------------------------------

    for new_state in (
        "STAGED",
        "RESTORING",
    ):

        rejected_results.append(
            rejected_without_change(
                new_state,
                "Invalid pending restore state transition",
            )
        )

    # --------------------------------------------------------------
    # R3G-04: RESTORING -> COMPLETED
    # --------------------------------------------------------------

    transition("COMPLETED")

    completed_manifest = read_manifest()

    report(
        "R3G-04: RESTORING -> COMPLETED successful",
        completed_manifest["state"] == "COMPLETED"
        and validate_pending_restore(restore_dir)
            == staged_database,
    )

    # --------------------------------------------------------------
    # R3G-05: Prohibited transitions from COMPLETED
    # --------------------------------------------------------------

    for new_state in (
        "STAGED",
        "RESTORING",
        "COMPLETED",
    ):

        rejected_results.append(
            rejected_without_change(
                new_state,
                "Invalid pending restore state transition",
            )
        )

    rejected_results.append(
        rejected_without_change(
            "ACCEPTED",
            "Only an interrupted database restoration",
        )
    )

    report(
        "R3G-05: All prohibited state transitions rejected",
        len(rejected_results) == 10
        and all(rejected_results),
    )

    # --------------------------------------------------------------
    # R3G-08: Manifest metadata and database protection
    # --------------------------------------------------------------

    expected_restoring = original_manifest.copy()
    expected_restoring["state"] = "RESTORING"

    expected_completed = original_manifest.copy()
    expected_completed["state"] = "COMPLETED"

    report(
        "R3G-08: Manifest metadata and databases protected",
        restoring_manifest == expected_restoring
        and completed_manifest == expected_completed
        and read_manifest() == expected_completed
        and file_hash(source) == source_hash
        and file_hash(operational) == operational_hash
        and file_hash(staged_database) == staged_hash
        and file_hash(reference) == reference_hash
        and set(restore_dir.iterdir()) == {
            staged_database,
            manifest_path,
        },
    )

# ----------------------------------------------------------------------
# R3G-3C - Restore coordinator tests
# ----------------------------------------------------------------------

def run_restore_coordinator_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3G-3C - RESTORE COORDINATOR")
    print("=" * 70)

    working_dir = test_dir / "restore_coordinator_tests"
    working_dir.mkdir()

    # --------------------------------------------------------------
    # Common test helpers.
    # --------------------------------------------------------------

    def prepare_case(name: str):

        case_dir = working_dir / name
        case_dir.mkdir()

        restore_dir = case_dir / "restore"
        restore_dir.mkdir()

        backup_dir = case_dir / "backup"
        backup_dir.mkdir()

        operational = make_test_copy(
            reference,
            case_dir,
            "operational.db",
        )

        source = make_test_copy(
            reference,
            case_dir,
            "selected_backup.db",
        )

        # Establish distinguishable operational and backup
        # database contents.

        with closing(sqlite3.connect(source)) as conn:
            with conn:
                conn.execute(
                    "UPDATE messages SET is_locked = 0"
                )

        expected_hash = database_content_hash(source)

        with closing(sqlite3.connect(source)) as conn:
            with conn:
                conn.execute(
                    "UPDATE messages SET is_locked = 1"
                )

        with closing(sqlite3.connect(operational)) as conn:
            with conn:
                conn.execute(
                    "UPDATE messages SET is_locked = 0"
                )
                conn.execute(
                    """
                    UPDATE messages
                    SET subject = 'Original operational message'
                    """
                )

        stage_restore(
            source,
            operational,
            restore_dir,
        )

        return (
            operational,
            source,
            restore_dir,
            backup_dir,
            expected_hash,
        )

    def read_state(restore_dir: Path) -> str:

        manifest_path = (
            restore_dir / "pending_restore.json"
        )

        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8")
        )

        return manifest["state"]

    def execute(case):

        operational, _, restore_dir, backup_dir, _ = case

        return execute_pending_restore(
            operational_db_path=operational,
            restore_dir=restore_dir,
            backup_dir=backup_dir,
        )

    def staging_retained(restore_dir: Path) -> bool:

        return (
            (restore_dir / "pending_restore.db").is_file()
            and
            (restore_dir / "pending_restore.json").is_file()
        )

    # --------------------------------------------------------------
    # R3G-09 through R3G-11:
    # Successful restoration through all three paths.
    # --------------------------------------------------------------

    success_cases = (
        (
            "R3G-09",
            "HEALTHY",
            "restore_existing_database",
        ),
        (
            "R3G-10",
            "MISSING",
            "restore_missing_database",
        ),
        (
            "R3G-11",
            "DAMAGED",
            "restore_damaged_database",
        ),
    )

    for test_id, condition, function_name in success_cases:

        case = prepare_case(test_id)

        (
            operational,
            source,
            restore_dir,
            backup_dir,
            expected_hash,
        ) = case

        original_hash = database_content_hash(operational)

        damaged_bytes = b"Simulated damaged database"

        if condition == "MISSING":
            operational.unlink()

        elif condition == "DAMAGED":
            operational.write_bytes(damaged_bytes)

        source_hash = file_hash(source)

        staged_hash = file_hash(
            restore_dir / "pending_restore.db"
        )

        observed_states = []

        original_restore = getattr(
            restore_service,
            function_name,
        )

        original_finalize = (
            restore_service.finalize_restored_database
        )

        def observed_restore(*args, **kwargs):

            observed_states.append(
                read_state(restore_dir)
            )

            return original_restore(*args, **kwargs)

        def observed_finalize(*args, **kwargs):

            observed_states.append(
                read_state(restore_dir)
            )

            return original_finalize(*args, **kwargs)

        with patch.object(
            restore_service,
            function_name,
            side_effect=observed_restore,
        ) as restore_mock:

            with patch.object(
                restore_service,
                "finalize_restored_database",
                side_effect=observed_finalize,
            ) as finalize_mock:

                result = execute(case)

        recovery_ok = False

        if condition == "HEALTHY":

            recovery_ok = (
                result.safety_backup_path is not None
                and result.safety_backup_path.is_file()
                and database_content_hash(
                    result.safety_backup_path
                ) == original_hash
                and result.damaged_database_dir is None
            )

        elif condition == "MISSING":

            recovery_ok = (
                result.safety_backup_path is None
                and result.damaged_database_dir is None
                and not any(backup_dir.iterdir())
            )

        elif condition == "DAMAGED":

            recovery_ok = (
                result.safety_backup_path is None
                and result.damaged_database_dir is not None
                and (
                    result.damaged_database_dir
                    / operational.name
                ).read_bytes() == damaged_bytes
            )

        report(
            f"{test_id}: Successful {condition} database restore",
            isinstance(result, RestoreResult)
            and result.operational_db_path == operational.resolve()
            and restore_mock.call_count == 1
            and finalize_mock.call_count == 1
            and observed_states == [
                "RESTORING",
                "RESTORING",
            ]
            and read_state(restore_dir) == "COMPLETED"
            and database_content_hash(
                operational
            ) == expected_hash
            and staging_retained(restore_dir)
            and file_hash(source) == source_hash
            and file_hash(
                restore_dir / "pending_restore.db"
            ) == staged_hash
            and recovery_ok,
        )

    # --------------------------------------------------------------
    # R3G-12: Invalid pending restore.
    # --------------------------------------------------------------

    case = prepare_case("R3G-12")

    operational, _, restore_dir, backup_dir, _ = case

    original_hash = file_hash(operational)

    (restore_dir / "pending_restore.db").unlink()

    expect_operation_error(
        "R3G-12: Invalid pending restore rejected",
        lambda: execute(case),
        "pending restore database is missing",
    )

    assert file_hash(operational) == original_hash
    assert read_state(restore_dir) == "STAGED"
    assert not any(backup_dir.iterdir())

    # --------------------------------------------------------------
    # R3G-13: Healthy but incompatible operational database.
    # --------------------------------------------------------------

    case = prepare_case("R3G-13")

    operational, _, restore_dir, backup_dir, _ = case

    operational.unlink()

    with closing(sqlite3.connect(operational)) as conn:
        with conn:
            conn.execute(
                "CREATE TABLE unrelated (id INTEGER)"
            )

    original_hash = file_hash(operational)

    expect_operation_error(
        "R3G-13: Incompatible operational database rejected",
        lambda: execute(case),
        "File is not a recognized OutpostX database",
    )

    assert file_hash(operational) == original_hash
    assert read_state(restore_dir) == "STAGED"
    assert not any(backup_dir.iterdir())

    # --------------------------------------------------------------
    # R3G-14: Failure to persist RESTORING.
    # --------------------------------------------------------------

    case = prepare_case("R3G-14")

    operational, _, restore_dir, backup_dir, _ = case

    original_hash = file_hash(operational)

    with patch.object(
        restore_service.os,
        "replace",
        side_effect=OSError(
            "Simulated RESTORING publication failure"
        ),
    ):

        expect_operation_error(
            "R3G-14: RESTORING publication failure stops restore",
            lambda: execute(case),
            "Simulated RESTORING publication failure",
        )

    assert file_hash(operational) == original_hash
    assert read_state(restore_dir) == "STAGED"
    assert not any(backup_dir.iterdir())

    # --------------------------------------------------------------
    # R3G-15 and R3G-16:
    # Verify propagation of existing recovery exceptions.
    # --------------------------------------------------------------

    for recovery_succeeds in (True, False):

        test_id = (
            "R3G-15"
            if recovery_succeeds
            else "R3G-16"
        )

        case = prepare_case(test_id)

        (
            operational,
            _,
            restore_dir,
            backup_dir,
            _,
        ) = case

        original_hash = database_content_hash(operational)

        original_replace = (
            restore_service._replace_database_contents
        )

        replacement_calls = 0

        def simulated_replace(*args, **kwargs):

            nonlocal replacement_calls

            replacement_calls += 1

            if replacement_calls == 1:

                # Perform the replacement, then simulate
                # a failure requiring automatic recovery.

                original_replace(*args, **kwargs)

                raise DatabaseReplacementError(
                    "Simulated restoration failure",
                    replacement_started=True,
                )

            if not recovery_succeeds:

                raise DatabaseReplacementError(
                    "Simulated automatic recovery failure",
                    replacement_started=True,
                )

            return original_replace(*args, **kwargs)

        expected_exception = (
            RestoreRecoveredError
            if recovery_succeeds
            else RestoreRecoveryFailedError
        )

        correct_exception = False
        recovery_files_ok = False

        with patch.object(
            restore_service,
            "_replace_database_contents",
            side_effect=simulated_replace,
        ):

            with patch.object(
                restore_service,
                "finalize_restored_database",
            ) as finalize_mock:

                try:
                    execute(case)

                except expected_exception as exc:

                    print(f"      {exc}")

                    correct_exception = True

                    recovery_files_ok = (
                        exc.safety_backup_path is not None
                        and exc.safety_backup_path.is_file()
                        and database_content_hash(
                            exc.safety_backup_path
                        ) == original_hash
                    )

                except Exception as exc:

                    print(
                        f"      Unexpected exception: {exc}"
                    )

        original_recovered = (
            not recovery_succeeds
            or database_content_hash(
                operational
            ) == original_hash
        )

        report(
            f"{test_id}: Recovery exception propagated",
            correct_exception
            and recovery_files_ok
            and original_recovered
            and replacement_calls == 2
            and finalize_mock.call_count == 0
            and read_state(restore_dir) == "RESTORING"
            and staging_retained(restore_dir),
        )

    # --------------------------------------------------------------
    # R3G-17: Post-restore processing failure.
    # --------------------------------------------------------------

    case = prepare_case("R3G-17")

    operational, _, restore_dir, backup_dir, _ = case

    with patch.object(
        restore_service,
        "finalize_restored_database",
        side_effect=RestoreError(
            "Simulated post-restore processing failure"
        ),
    ):

        expect_operation_error(
            "R3G-17: Post-restore failure stops coordinator",
            lambda: execute(case),
            "Simulated post-restore processing failure",
        )

    assert read_state(restore_dir) == "RESTORING"
    assert staging_retained(restore_dir)
    assert len(list(backup_dir.glob("*.db"))) == 1

    # --------------------------------------------------------------
    # R3G-18: Failure to persist COMPLETED.
    # --------------------------------------------------------------

    case = prepare_case("R3G-18")

    (
        operational,
        _,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = case

    original_write_manifest = (
        restore_service._write_pending_manifest
    )

    def simulated_write_manifest(
        manifest_path,
        manifest,
        **kwargs,
    ):

        if manifest["state"] == "COMPLETED":

            raise OSError(
                "Simulated COMPLETED publication failure"
            )

        return original_write_manifest(
            manifest_path,
            manifest,
            **kwargs,
        )

    with patch.object(
        restore_service,
        "_write_pending_manifest",
        side_effect=simulated_write_manifest,
    ):

        expect_operation_error(
            "R3G-18: COMPLETED publication failure stops coordinator",
            lambda: execute(case),
            "Simulated COMPLETED publication failure",
        )

    assert read_state(restore_dir) == "RESTORING"
    assert staging_retained(restore_dir)
    assert len(list(backup_dir.glob("*.db"))) == 1
    assert database_content_hash(operational) == expected_hash

    # --------------------------------------------------------------
    # R3G-19: Prevent unintended repeated restoration.
    # --------------------------------------------------------------

    repeated_restore_results = []

    for state in ("RESTORING", "COMPLETED"):

        case = prepare_case(
            f"R3G-19-{state}"
        )

        operational, _, restore_dir, backup_dir, _ = case

        restore_service._transition_restore_state(
            restore_dir,
            "RESTORING",
        )

        if state == "COMPLETED":

            restore_service._transition_restore_state(
                restore_dir,
                "COMPLETED",
            )

        original_hash = file_hash(operational)

        rejected = False

        with patch.object(
            restore_service,
            "restore_existing_database",
        ) as restore_mock:

            with patch.object(
                restore_service,
                "finalize_restored_database",
            ) as finalize_mock:

                try:
                    execute(case)

                except RestoreError as exc:

                    print(f"      {exc}")

                    if state == "RESTORING":

                        rejected = (
                            "was not confirmed complete"
                            in str(exc)
                        )

                    else:

                        rejected = (
                            "already completed"
                            in str(exc)
                        )

        repeated_restore_results.append(
            rejected
            and restore_mock.call_count == 0
            and finalize_mock.call_count == 0
            and read_state(restore_dir) == state
            and file_hash(operational) == original_hash
            and not any(backup_dir.iterdir())
            and staging_retained(restore_dir)
        )

    report(
        "R3G-19: Repeated restoration prevented",
        len(repeated_restore_results) == 2
        and all(repeated_restore_results),
    )


# ----------------------------------------------------------------------
# R3G-4E - Interruption detection and controlled acceptance tests
# ----------------------------------------------------------------------

def run_restore_acceptance_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3G-4E - INTERRUPTION AND CONTROLLED ACCEPTANCE")
    print("=" * 70)

    working_dir = test_dir / "restore_acceptance_tests"
    working_dir.mkdir()

    reference_hash = file_hash(reference)

    # --------------------------------------------------------------
    # Common test helpers
    # --------------------------------------------------------------

    def prepare_case(
        name: str,
        interrupted: bool = False,
    ):

        case_dir = working_dir / name
        case_dir.mkdir()

        restore_dir = case_dir / "restore"
        restore_dir.mkdir()

        backup_dir = case_dir / "backup"
        backup_dir.mkdir()

        operational = make_test_copy(
            reference,
            case_dir,
            "operational.db",
        )

        source = make_test_copy(
            reference,
            case_dir,
            "selected_backup.db",
        )

        # Establish operational contents that are distinguishable
        # from the selected restoration database.

        with closing(sqlite3.connect(operational)) as conn:
            with conn:
                conn.execute(
                    """
                    UPDATE messages
                    SET subject = 'Current operational message',
                        is_locked = 0
                    """
                )

        expected_hash = database_content_hash(operational)

        with closing(sqlite3.connect(operational)) as conn:
            with conn:
                conn.execute(
                    "UPDATE messages SET is_locked = 1"
                )

        stage_restore(
            source,
            operational,
            restore_dir,
        )

        if interrupted:

            restore_service._transition_restore_state(
                restore_dir,
                "RESTORING",
            )

        return (
            operational,
            source,
            restore_dir,
            backup_dir,
            expected_hash,
        )

    def read_manifest(restore_dir: Path) -> dict:

        return json.loads(
            (restore_dir / "pending_restore.json").read_text(
                encoding="utf-8"
            )
        )

    def rejected(operation, expected_text: str) -> bool:

        try:

            operation()

        except RestoreError as exc:

            print(f"      {exc}")

            return expected_text.lower() in str(exc).lower()

        except Exception as exc:

            print(f"      Unexpected exception: {exc}")
            return False

        else:

            print("      Operation unexpectedly succeeded.")
            return False

    def acceptance_successful(
        name: str,
        staged_condition: str,
    ) -> bool:

        (
            operational,
            source,
            restore_dir,
            backup_dir,
            expected_hash,
        ) = prepare_case(name, interrupted=True)

        staged_database = restore_dir / "pending_restore.db"
        manifest_path = restore_dir / "pending_restore.json"

        source_hash = file_hash(source)

        # Simulate the requested staged database condition.

        if staged_condition == "MISSING":

            staged_database.unlink()

        elif staged_condition == "DAMAGED":

            staged_database.write_bytes(
                b"Simulated damaged staged database"
            )

        staged_exists = staged_database.exists()

        staged_hash = (
            file_hash(staged_database)
            if staged_exists
            else None
        )

        expected_manifest = read_manifest(restore_dir)
        expected_manifest["state"] = "ACCEPTED"

        accepted_path = accept_current_database(
            operational,
            restore_dir,
        )

        return (
            accepted_path == operational.resolve()
            and inspect_pending_restore(restore_dir)
                == "ACCEPTED"
            and read_manifest(restore_dir)
                == expected_manifest
            and database_content_hash(operational)
                == expected_hash
            and file_hash(source) == source_hash
            and file_hash(reference) == reference_hash
            and staged_database.exists() == staged_exists
            and (
                not staged_exists
                or file_hash(staged_database) == staged_hash
            )
            and manifest_path.is_file()
            and not any(backup_dir.iterdir())
        )

    # --------------------------------------------------------------
    # R3G-20: No pending restoration
    # --------------------------------------------------------------

    empty_dir = working_dir / "empty_restore"
    empty_dir.mkdir()

    missing_dir = working_dir / "nonexistent_restore"

    report(
        "R3G-20: No pending restoration detected",
        inspect_pending_restore(empty_dir) is None
        and inspect_pending_restore(missing_dir) is None
        and not any(empty_dir.iterdir())
        and not missing_dir.exists(),
    )

    # --------------------------------------------------------------
    # R3G-21: Valid STAGED restoration
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = prepare_case("staged_inspection")

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    manifest_before = manifest_path.read_bytes()
    staged_hash = file_hash(staged_database)
    operational_hash = file_hash(operational)

    report(
        "R3G-21: STAGED inspection is nondestructive",
        inspect_pending_restore(restore_dir) == "STAGED"
        and manifest_path.read_bytes() == manifest_before
        and file_hash(staged_database) == staged_hash
        and file_hash(operational) == operational_hash,
    )

    # --------------------------------------------------------------
    # R3G-22: Incomplete or invalid staging
    # --------------------------------------------------------------

    invalid_results = []

    # Missing control record.

    manifest_path.unlink()

    invalid_results.append(
        rejected(
            lambda: inspect_pending_restore(restore_dir),
            "control record is missing",
        )
        and file_hash(staged_database) == staged_hash
        and not manifest_path.exists()
    )

    manifest_path.write_bytes(manifest_before)

    # Unexpected SQLite staging sidecar.

    sidecar = restore_dir / "pending_restore.db-wal"
    sidecar.write_bytes(b"Unexpected sidecar")

    invalid_results.append(
        rejected(
            lambda: inspect_pending_restore(restore_dir),
            "unexpected SQLite staging file",
        )
        and sidecar.exists()
        and manifest_path.read_bytes() == manifest_before
        and file_hash(staged_database) == staged_hash
    )

    sidecar.unlink()

    # Invalid manifest.

    manifest_path.write_text(
        "Invalid manifest",
        encoding="utf-8",
    )

    invalid_results.append(
        rejected(
            lambda: inspect_pending_restore(restore_dir),
            "inspection failed",
        )
        and manifest_path.read_text(encoding="utf-8")
            == "Invalid manifest"
        and file_hash(staged_database) == staged_hash
    )

    manifest_path.write_bytes(manifest_before)

    # STAGED restoration with missing database.

    staged_database.unlink()

    invalid_results.append(
        rejected(
            lambda: inspect_pending_restore(restore_dir),
            "",
        )
        and manifest_path.read_bytes() == manifest_before
        and not staged_database.exists()
    )

    report(
        "R3G-22: Incomplete and invalid staging rejected",
        len(invalid_results) == 4
        and all(invalid_results)
        and file_hash(operational) == operational_hash,
    )

    # --------------------------------------------------------------
    # R3G-23: Interrupted restoration detection
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = prepare_case(
        "interrupted_inspection",
        interrupted=True,
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    manifest_before = manifest_path.read_bytes()
    operational_hash = file_hash(operational)

    valid_detected = (
        inspect_pending_restore(restore_dir) == "RESTORING"
    )

    staged_database.write_bytes(
        b"Damaged staged database"
    )

    damaged_detected = (
        inspect_pending_restore(restore_dir) == "RESTORING"
    )

    staged_database.unlink()

    missing_detected = (
        inspect_pending_restore(restore_dir) == "RESTORING"
    )

    report(
        "R3G-23: Interrupted restoration detected",
        valid_detected
        and damaged_detected
        and missing_detected
        and manifest_path.read_bytes() == manifest_before
        and file_hash(operational) == operational_hash,
    )

    # --------------------------------------------------------------
    # R3G-24: Completed restoration detection
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = prepare_case(
        "completed_inspection",
        interrupted=True,
    )

    restore_service._transition_restore_state(
        restore_dir,
        "COMPLETED",
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    manifest_before = manifest_path.read_bytes()
    operational_hash = file_hash(operational)

    complete_detected = (
        inspect_pending_restore(restore_dir) == "COMPLETED"
    )

    # Simulate interruption during terminal-state cleanup.

    staged_database.unlink()

    manifest_only_detected = (
        inspect_pending_restore(restore_dir) == "COMPLETED"
    )

    report(
        "R3G-24: Completed restoration detected",
        complete_detected
        and manifest_only_detected
        and manifest_path.read_bytes() == manifest_before
        and file_hash(operational) == operational_hash,
    )

    # --------------------------------------------------------------
    # R3G-25 through R3G-27: Successful acceptance
    # --------------------------------------------------------------

    report(
        "R3G-25: Current operational database accepted",
        acceptance_successful(
            "accept_valid_staging",
            "VALID",
        ),
    )

    report(
        "R3G-26: Acceptance with missing staged database",
        acceptance_successful(
            "accept_missing_staging",
            "MISSING",
        ),
    )

    report(
        "R3G-27: Acceptance with damaged staged database",
        acceptance_successful(
            "accept_damaged_staging",
            "DAMAGED",
        ),
    )

    # --------------------------------------------------------------
    # R3G-28: Invalid operational database
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = prepare_case(
        "invalid_operational",
        interrupted=True,
    )

    staged_database = restore_dir / "pending_restore.db"
    manifest_path = restore_dir / "pending_restore.json"

    manifest_before = manifest_path.read_bytes()
    staged_hash = file_hash(staged_database)
    source_hash = file_hash(source)

    operational.write_bytes(
        b"Invalid operational database"
    )

    operational_hash = file_hash(operational)

    with patch.object(
        restore_service,
        "finalize_restored_database",
    ) as finalize_mock:

        invalid_rejected = rejected(
            lambda: accept_current_database(
                operational,
                restore_dir,
            ),
            "Current database acceptance failed",
        )

    report(
        "R3G-28: Invalid operational database rejected",
        invalid_rejected
        and finalize_mock.call_count == 0
        and manifest_path.read_bytes() == manifest_before
        and inspect_pending_restore(restore_dir)
            == "RESTORING"
        and file_hash(operational) == operational_hash
        and file_hash(staged_database) == staged_hash
        and file_hash(source) == source_hash,
    )

    # --------------------------------------------------------------
    # R3G-29: Post-restore processing failure
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = prepare_case(
        "accept_finalize_failure",
        interrupted=True,
    )

    manifest_path = restore_dir / "pending_restore.json"
    staged_database = restore_dir / "pending_restore.db"

    manifest_before = manifest_path.read_bytes()
    operational_hash = file_hash(operational)
    staged_hash = file_hash(staged_database)

    with patch.object(
        restore_service,
        "finalize_restored_database",
        side_effect=RestoreError(
            "Simulated post-restore processing failure"
        ),
    ):

        finalize_rejected = rejected(
            lambda: accept_current_database(
                operational,
                restore_dir,
            ),
            "Simulated post-restore processing failure",
        )

    report(
        "R3G-29: Acceptance processing failure protected",
        finalize_rejected
        and manifest_path.read_bytes() == manifest_before
        and inspect_pending_restore(restore_dir)
            == "RESTORING"
        and file_hash(operational) == operational_hash
        and file_hash(staged_database) == staged_hash,
    )

    # --------------------------------------------------------------
    # R3G-30: ACCEPTED manifest publication failure and retry
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
        expected_hash,
    ) = prepare_case(
        "accept_publication_failure",
        interrupted=True,
    )

    manifest_path = restore_dir / "pending_restore.json"
    staged_database = restore_dir / "pending_restore.db"

    manifest_before = manifest_path.read_bytes()
    staged_hash = file_hash(staged_database)
    files_before = set(restore_dir.iterdir())

    with patch.object(
        restore_service.os,
        "replace",
        side_effect=OSError(
            "Simulated ACCEPTED publication failure"
        ),
    ):

        publication_rejected = rejected(
            lambda: accept_current_database(
                operational,
                restore_dir,
            ),
            "Simulated ACCEPTED publication failure",
        )

    interrupted_state_ok = (
        publication_rejected
        and manifest_path.read_bytes() == manifest_before
        and inspect_pending_restore(restore_dir)
            == "RESTORING"
        and database_content_hash(operational)
            == expected_hash
        and file_hash(staged_database) == staged_hash
        and set(restore_dir.iterdir()) == files_before
    )

    # Retry after the simulated publication failure.
    # R3F processing must be safe to repeat.

    accepted_path = accept_current_database(
        operational,
        restore_dir,
    )

    report(
        "R3G-30: Acceptance publication failure and retry",
        interrupted_state_ok
        and accepted_path == operational.resolve()
        and inspect_pending_restore(restore_dir)
            == "ACCEPTED"
        and database_content_hash(operational)
            == expected_hash
        and file_hash(staged_database) == staged_hash,
    )

    # --------------------------------------------------------------
    # R3G-31: State and cancellation protection
    # --------------------------------------------------------------

    protection_results = []

    for state in (
        "STAGED",
        "RESTORING",
        "COMPLETED",
        "ACCEPTED",
    ):

        (
            operational,
            source,
            restore_dir,
            backup_dir,
            expected_hash,
        ) = prepare_case(
            f"protection_{state.lower()}"
        )

        if state != "STAGED":

            restore_service._transition_restore_state(
                restore_dir,
                "RESTORING",
            )

        if state == "COMPLETED":

            restore_service._transition_restore_state(
                restore_dir,
                "COMPLETED",
            )

        elif state == "ACCEPTED":

            accept_current_database(
                operational,
                restore_dir,
            )

        manifest_path = restore_dir / "pending_restore.json"
        staged_database = restore_dir / "pending_restore.db"

        manifest_before = manifest_path.read_bytes()
        staged_hash = file_hash(staged_database)
        operational_hash = file_hash(operational)

        # Acceptance is permitted only from RESTORING.

        if state != "RESTORING":

            protection_results.append(
                rejected(
                    lambda: accept_current_database(
                        operational,
                        restore_dir,
                    ),
                    "Only an interrupted database restoration",
                )
            )

        # Cancellation is permitted only from STAGED.

        if state != "STAGED":

            protection_results.append(
                rejected(
                    lambda: cancel_pending_restore(
                        restore_dir
                    ),
                    "Cannot cancel",
                )
            )

        # An accepted restoration must never execute again.

        if state == "ACCEPTED":

            protection_results.append(
                rejected(
                    lambda: execute_pending_restore(
                        operational,
                        restore_dir,
                        backup_dir,
                    ),
                    "already been accepted",
                )
            )

            # ACCEPTED is a terminal state.

            for new_state in (
                "STAGED",
                "RESTORING",
                "COMPLETED",
                "ACCEPTED",
            ):

                protection_results.append(
                    rejected(
                        lambda: (
                            restore_service._transition_restore_state(
                                restore_dir,
                                new_state,
                            )
                        ),
                        "",
                    )
                )

        protection_results.append(
            manifest_path.read_bytes() == manifest_before
            and file_hash(staged_database) == staged_hash
            and file_hash(operational) == operational_hash
            and not any(backup_dir.iterdir())
            and inspect_pending_restore(restore_dir) == state
        )

    report(
        "R3G-31: Acceptance and terminal state protection",
        len(protection_results) == 15
        and all(protection_results)
        and file_hash(reference) == reference_hash,
    )


# ----------------------------------------------------------------------
# R3G-6 - Restoration cleanup tests
# ----------------------------------------------------------------------

def run_restore_cleanup_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R3G-6 - RESTORATION CLEANUP")
    print("=" * 70)

    working_dir = test_dir / "restore_cleanup_tests"
    working_dir.mkdir()

    reference_hash = file_hash(reference)

    # --------------------------------------------------------------
    # Common test helpers
    # --------------------------------------------------------------

    def prepare_case(
        name: str,
        state: str,
    ):

        case_dir = working_dir / name
        case_dir.mkdir()

        restore_dir = case_dir / "restore"
        restore_dir.mkdir()

        backup_dir = case_dir / "backup"
        backup_dir.mkdir()

        operational = make_test_copy(
            reference,
            case_dir,
            "operational.db",
        )

        source = make_test_copy(
            reference,
            case_dir,
            "selected_backup.db",
        )

        stage_restore(
            source,
            operational,
            restore_dir,
        )

        if state == "RESTORING":

            restore_service._transition_restore_state(
                restore_dir,
                "RESTORING",
            )

        elif state == "COMPLETED":

            execute_pending_restore(
                operational,
                restore_dir,
                backup_dir,
            )

        elif state == "ACCEPTED":

            restore_service._transition_restore_state(
                restore_dir,
                "RESTORING",
            )

            accept_current_database(
                operational,
                restore_dir,
            )

        return (
            operational,
            source,
            restore_dir,
            backup_dir,
        )

    def rejected(
        restore_dir: Path,
        expected_text: str,
    ) -> bool:

        try:

            cleanup_pending_restore(restore_dir)

        except RestoreError as exc:

            print(f"      {exc}")

            return expected_text.lower() in str(exc).lower()

        except Exception as exc:

            print(f"      Unexpected exception: {exc}")
            return False

        else:

            print("      Cleanup unexpectedly succeeded.")
            return False

    def protected_files(
        operational: Path,
        source: Path,
        backup_dir: Path,
    ) -> dict:

        paths = [operational, source]

        paths.extend(
            path
            for path in backup_dir.rglob("*")
            if path.is_file()
        )

        return {
            path: file_hash(path)
            for path in paths
        }

    def files_unchanged(snapshot: dict) -> bool:

        return all(
            path.is_file()
            and file_hash(path) == original_hash
            for path, original_hash in snapshot.items()
        )

    # --------------------------------------------------------------
    # R3G-32: No pending restoration
    # --------------------------------------------------------------

    empty_dir = working_dir / "empty_restore"
    empty_dir.mkdir()

    missing_dir = working_dir / "nonexistent_restore"

    cleanup_pending_restore(empty_dir)
    cleanup_pending_restore(missing_dir)

    report(
        "R3G-32: Cleanup with no pending restoration",
        empty_dir.is_dir()
        and not any(empty_dir.iterdir())
        and not missing_dir.exists(),
    )

    # --------------------------------------------------------------
    # R3G-33: Successful COMPLETED cleanup
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
    ) = prepare_case(
        "completed_cleanup",
        "COMPLETED",
    )

    snapshot = protected_files(
        operational,
        source,
        backup_dir,
    )

    completed_before = (
        inspect_pending_restore(restore_dir)
        == "COMPLETED"
    )

    cleanup_pending_restore(restore_dir)

    report(
        "R3G-33: COMPLETED restoration cleanup",
        completed_before
        and restore_dir.is_dir()
        and not any(restore_dir.iterdir())
        and inspect_pending_restore(restore_dir) is None
        and files_unchanged(snapshot),
    )

    # --------------------------------------------------------------
    # R3G-34: Successful ACCEPTED cleanup
    # --------------------------------------------------------------

    accepted_results = []

    for condition in (
        "VALID",
        "MISSING",
        "DAMAGED",
    ):

        (
            operational,
            source,
            restore_dir,
            backup_dir,
        ) = prepare_case(
            f"accepted_{condition.lower()}",
            "ACCEPTED",
        )

        staged_database = (
            restore_dir / "pending_restore.db"
        )

        if condition == "MISSING":

            staged_database.unlink()

        elif condition == "DAMAGED":

            staged_database.write_bytes(
                b"Simulated damaged staged database"
            )

        snapshot = protected_files(
            operational,
            source,
            backup_dir,
        )

        accepted_before = (
            inspect_pending_restore(restore_dir)
            == "ACCEPTED"
        )

        cleanup_pending_restore(restore_dir)

        accepted_results.append(
            accepted_before
            and restore_dir.is_dir()
            and not any(restore_dir.iterdir())
            and inspect_pending_restore(restore_dir) is None
            and files_unchanged(snapshot)
        )

    report(
        "R3G-34: ACCEPTED restoration cleanup",
        len(accepted_results) == 3
        and all(accepted_results),
    )

    # --------------------------------------------------------------
    # R3G-35: Nonterminal state protection
    # --------------------------------------------------------------

    nonterminal_results = []

    for state in (
        "STAGED",
        "RESTORING",
    ):

        (
            operational,
            source,
            restore_dir,
            backup_dir,
        ) = prepare_case(
            f"reject_{state.lower()}",
            state,
        )

        staged_database = (
            restore_dir / "pending_restore.db"
        )

        manifest_path = (
            restore_dir / "pending_restore.json"
        )

        staged_hash = file_hash(staged_database)
        manifest_before = manifest_path.read_bytes()

        snapshot = protected_files(
            operational,
            source,
            backup_dir,
        )

        nonterminal_results.append(
            rejected(
                restore_dir,
                "Cannot clean up",
            )
            and inspect_pending_restore(restore_dir) == state
            and file_hash(staged_database) == staged_hash
            and manifest_path.read_bytes() == manifest_before
            and files_unchanged(snapshot)
        )

    report(
        "R3G-35: Nonterminal cleanup rejected",
        len(nonterminal_results) == 2
        and all(nonterminal_results),
    )

    # --------------------------------------------------------------
    # R3G-36: Invalid staging protection
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
    ) = prepare_case(
        "invalid_cleanup",
        "ACCEPTED",
    )

    staged_database = (
        restore_dir / "pending_restore.db"
    )

    manifest_path = (
        restore_dir / "pending_restore.json"
    )

    manifest_before = manifest_path.read_bytes()
    staged_hash = file_hash(staged_database)

    snapshot = protected_files(
        operational,
        source,
        backup_dir,
    )

    invalid_results = []

    # Invalid control record.

    manifest_path.write_text(
        "Invalid manifest",
        encoding="utf-8",
    )

    invalid_results.append(
        rejected(
            restore_dir,
            "inspection failed",
        )
        and manifest_path.read_text(encoding="utf-8")
            == "Invalid manifest"
        and file_hash(staged_database) == staged_hash
    )

    manifest_path.write_bytes(manifest_before)

    # Missing control record.

    manifest_path.unlink()

    invalid_results.append(
        rejected(
            restore_dir,
            "control record is missing",
        )
        and not manifest_path.exists()
        and file_hash(staged_database) == staged_hash
    )

    manifest_path.write_bytes(manifest_before)

    # Unexpected SQLite staging sidecar.

    sidecar = restore_dir / "pending_restore.db-wal"
    sidecar.write_bytes(b"Unexpected sidecar")

    invalid_results.append(
        rejected(
            restore_dir,
            "unexpected SQLite staging file",
        )
        and sidecar.is_file()
        and manifest_path.read_bytes() == manifest_before
        and file_hash(staged_database) == staged_hash
    )

    sidecar.unlink()

    # Staged database path is a directory rather than a file.

    staged_database.unlink()
    staged_database.mkdir()

    protected_entry = staged_database / "protected.txt"
    protected_entry.write_text(
        "Do not remove",
        encoding="utf-8",
    )

    invalid_results.append(
        rejected(
            restore_dir,
            "Unexpected restore staging entry",
        )
        and staged_database.is_dir()
        and protected_entry.read_text(encoding="utf-8")
            == "Do not remove"
        and manifest_path.read_bytes() == manifest_before
    )

    report(
        "R3G-36: Invalid cleanup conditions rejected",
        len(invalid_results) == 4
        and all(invalid_results)
        and files_unchanged(snapshot),
    )

    # --------------------------------------------------------------
    # R3G-37 and R3G-38:
    # Simulated cleanup failures and successful retry
    # --------------------------------------------------------------

    original_unlink = Path.unlink

    for test_id, filename in (
        ("R3G-37", "pending_restore.db"),
        ("R3G-38", "pending_restore.json"),
    ):

        (
            operational,
            source,
            restore_dir,
            backup_dir,
        ) = prepare_case(
            f"failure_{test_id.lower()}",
            "COMPLETED",
        )

        staged_database = (
            restore_dir / "pending_restore.db"
        )

        manifest_path = (
            restore_dir / "pending_restore.json"
        )

        manifest_before = manifest_path.read_bytes()
        staged_hash = file_hash(staged_database)

        snapshot = protected_files(
            operational,
            source,
            backup_dir,
        )

        failure_path = restore_dir / filename

        def simulated_unlink(
            path,
            *args,
            **kwargs,
        ):

            if path == failure_path:

                raise OSError(
                    "Simulated cleanup removal failure"
                )

            return original_unlink(
                path,
                *args,
                **kwargs,
            )

        with patch.object(
            Path,
            "unlink",
            simulated_unlink,
        ):

            failure_rejected = rejected(
                restore_dir,
                "Simulated cleanup removal failure",
            )

        # The manifest must remain unchanged regardless
        # of which removal operation failed.

        manifest_retained = (
            manifest_path.is_file()
            and manifest_path.read_bytes() == manifest_before
        )

        if filename == "pending_restore.db":

            staging_condition_ok = (
                staged_database.is_file()
                and file_hash(staged_database) == staged_hash
            )

        else:

            staging_condition_ok = (
                not staged_database.exists()
            )

        interrupted_cleanup_ok = (
            failure_rejected
            and manifest_retained
            and staging_condition_ok
            and inspect_pending_restore(restore_dir)
                == "COMPLETED"
            and files_unchanged(snapshot)
        )

        # Retry after removing the simulated failure.

        cleanup_pending_restore(restore_dir)

        report(
            f"{test_id}: Cleanup removal failure and retry "
            f"({filename})",
            interrupted_cleanup_ok
            and restore_dir.is_dir()
            and not any(restore_dir.iterdir())
            and inspect_pending_restore(restore_dir) is None
            and files_unchanged(snapshot),
        )

    # --------------------------------------------------------------
    # R3G-39: Repeated cleanup and unrelated file protection
    # --------------------------------------------------------------

    (
        operational,
        source,
        restore_dir,
        backup_dir,
    ) = prepare_case(
        "repeated_cleanup",
        "COMPLETED",
    )

    # Represent recovery files that must never be removed
    # by ordinary restoration cleanup.

    damaged_dir = (
        backup_dir / "OutpostX-Damaged-Test"
    )

    damaged_dir.mkdir()

    preserved_database = damaged_dir / "outpostx.db"

    preserved_database.write_bytes(
        b"Simulated preserved damaged database"
    )

    preserved_sidecar = damaged_dir / "outpostx.db-wal"

    preserved_sidecar.write_bytes(
        b"Simulated preserved SQLite sidecar"
    )

    unrelated_file = restore_dir / "unrelated.txt"

    unrelated_file.write_text(
        "Unrelated restoration directory file",
        encoding="utf-8",
    )

    snapshot = protected_files(
        operational,
        source,
        backup_dir,
    )

    snapshot[unrelated_file] = file_hash(unrelated_file)

    cleanup_pending_restore(restore_dir)

    first_cleanup_ok = (
        inspect_pending_restore(restore_dir) is None
        and set(restore_dir.iterdir()) == {unrelated_file}
        and files_unchanged(snapshot)
    )

    # Repeated cleanup must be harmless.

    cleanup_pending_restore(restore_dir)
    cleanup_pending_restore(restore_dir)

    report(
        "R3G-39: Repeated cleanup and file protection",
        first_cleanup_ok
        and restore_dir.is_dir()
        and inspect_pending_restore(restore_dir) is None
        and set(restore_dir.iterdir()) == {unrelated_file}
        and files_unchanged(snapshot)
        and file_hash(reference) == reference_hash,
    )


# ----------------------------------------------------------------------
# R5B-H3 - Manifest filename validation across restoration states
# ----------------------------------------------------------------------

def run_manifest_filename_tests(
    reference: Path,
    test_dir: Path,
) -> None:

    print()
    print("=" * 70)
    print("R5B-H3 - Manifest Filename Validation")
    print("=" * 70)

    working_dir = test_dir / "manifest_filename_tests"
    working_dir.mkdir()

    reference_hash = file_hash(reference)

    cases = (
        ("R5B-H3-01", "STAGED", False),
        ("R5B-H3-02", "RESTORING", False),
        ("R5B-H3-03", "COMPLETED", False),
        ("R5B-H3-04", "ACCEPTED", False),
        ("R5B-H3-05", "COMPLETED", True),
    )

    for test_id, state, remove_staged in cases:

        case_dir = working_dir / test_id
        case_dir.mkdir()

        restore_dir = case_dir / "restore"
        restore_dir.mkdir()

        operational = make_test_copy(
            reference,
            case_dir,
            "operational.db",
        )

        source = make_test_copy(
            reference,
            case_dir,
            "selected_backup.db",
        )

        stage_restore(
            source,
            operational,
            restore_dir,
        )

        # Establish the required persistent restoration state.

        if state != "STAGED":

            _transition_restore_state(
                restore_dir,
                "RESTORING",
            )

        if state in ("COMPLETED", "ACCEPTED"):

            _transition_restore_state(
                restore_dir,
                state,
            )

        staged_database = (
            restore_dir / "pending_restore.db"
        )

        manifest_path = (
            restore_dir / "pending_restore.json"
        )

        if remove_staged:

            staged_database.unlink()

        original_manifest = manifest_path.read_bytes()

        manifest = json.loads(original_manifest)

        operational_hash = file_hash(operational)
        source_hash = file_hash(source)

        staged_hash = (
            file_hash(staged_database)
            if staged_database.exists()
            else None
        )

        passed = (
            inspect_pending_restore(restore_dir) == state
        )

        # Test incorrect, empty, null and missing filenames.

        for invalid_filename in (
            "outpostx.db",
            "another_backup.db",
            "",
            None,
            "MISSING_FIELD",
        ):

            modified = manifest.copy()

            if invalid_filename == "MISSING_FIELD":

                modified.pop("database_file")

            else:

                modified["database_file"] = invalid_filename

            manifest_path.write_text(
                json.dumps(modified, indent=4),
                encoding="utf-8",
            )

            invalid_manifest = manifest_path.read_bytes()

            try:

                inspect_pending_restore(restore_dir)

            except RestoreError as exc:

                rejected = (
                    "Invalid pending restore database filename."
                    in str(exc)
                )

            else:

                rejected = False

            # Inspection must not modify the manifest.

            rejected = (
                rejected
                and manifest_path.read_bytes()
                == invalid_manifest
            )

            passed = passed and rejected

            print(
                f"    {state}: {invalid_filename!r}: "
                f"{'PASS' if rejected else 'FAIL'}"
            )

        # Restore the original valid manifest.

        manifest_path.write_bytes(original_manifest)

        passed = (
            passed
            and inspect_pending_restore(restore_dir) == state
            and file_hash(operational) == operational_hash
            and file_hash(source) == source_hash
            and file_hash(reference) == reference_hash
        )

        # Verify the staged database was not modified
        # or unexpectedly recreated.

        if staged_hash is None:

            passed = (
                passed
                and not staged_database.exists()
            )

        else:

            passed = (
                passed
                and staged_database.is_file()
                and file_hash(staged_database) == staged_hash
            )

        description = state

        if remove_staged:

            description += " (staged database removed)"

        report(
            f"{test_id} Manifest filename validation: "
            f"{description}",
            passed,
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