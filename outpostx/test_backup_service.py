# test_backup_service.py
"""
OutpostX Database Backup Service Test Program.

ER #212 - Database Backup and Restore

Usage:
    python test_backup_service.py <database_path>

Tests:
    - Default backup filename generation
    - Source database validation
    - Database backup creation
    - Backup database validation
    - Database object comparison
    - Table record count comparison
    - Database content comparison
    - Source database unchanged
    - Invalid source and destination handling
    - Existing backup protection
    - Invalid database rejection
    - Temporary file cleanup
    - Atomic hard-link publication
    - Unsupported hard-link fallback
    - Fallback database content verification
    - Simulated partial copy failure
    - Simulated file synchronization failures
    - Simulated final validation failure
    - Publication-time destination collision
    - Unexpected filesystem errors
    - Failure recovery and cleanup
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import re
import sqlite3
import tempfile


from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import services.backup_service as backup_service

from services.backup_service import (
    BackupError,
    default_backup_filename,
    validate_database,
    backup_database,
)


# ------------------------------------------------------------------
# Test result tracking
# ------------------------------------------------------------------

passed = 0
failed = 0


def report(description: str, success: bool) -> None:
    """Display and count a test result."""

    global passed, failed

    if success:
        passed += 1
        status = "PASS"
    else:
        failed += 1
        status = "FAIL"

    print(f"{status:4}  {description}")


def expect_backup_error(description: str, operation) -> None:
    """Verify that an operation raises BackupError."""

    try:
        operation()

    except BackupError:
        report(description, True)

    except Exception as exc:
        report(description, False)
        print(f"      Unexpected exception: {exc}")

    else:
        report(description, False)
        print("      Expected BackupError was not raised.")


# ------------------------------------------------------------------
# Database inspection helpers
# ------------------------------------------------------------------

def open_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite database in read-only mode."""

    uri = db_path.resolve().as_uri() + "?mode=ro"

    return sqlite3.connect(uri, uri=True)


def file_hash(path: Path) -> str:
    """Calculate the SHA-256 hash of a file."""

    digest = hashlib.sha256()

    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)

    return digest.hexdigest()


def database_objects(db_path: Path) -> list:
    """Return the database schema object inventory."""

    with closing(open_readonly(db_path)) as conn:

        return conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_master
            ORDER BY type, name
            """
        ).fetchall()


def table_counts(db_path: Path) -> dict:
    """Return the record count for every database table."""

    counts = {}

    with closing(open_readonly(db_path)) as conn:

        tables = conn.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
            ORDER BY name
            """
        ).fetchall()

        for (table_name,) in tables:

            # Safely quote the SQLite table name.
            quoted = '"' + table_name.replace('"', '""') + '"'

            count = conn.execute(
                f"SELECT COUNT(*) FROM {quoted}"
            ).fetchone()[0]

            counts[table_name] = count

    return counts


def database_content_hash(db_path: Path) -> str:
    """Calculate a hash of the logical database content."""

    digest = hashlib.sha256()

    with closing(open_readonly(db_path)) as conn:

        for line in conn.iterdump():
            digest.update(line.encode("utf-8"))
            digest.update(b"\n")

    return digest.hexdigest()


# ------------------------------------------------------------------
# Main test program
# ------------------------------------------------------------------

# ------------------------------------------------------------------
# Backup publication and failure-handling tests
# ------------------------------------------------------------------

def run_hardening_tests(
    source: Path,
    test_dir: Path,
) -> None:
    """
    Exercise backup publication and failure-handling paths.

    All destination files are located in the temporary
    test directory.

    Simulated failures do not modify the source database.
    """

    print()
    print("=" * 65)
    print("BACKUP HARDENING TESTS")
    print("=" * 65)
    print()

    original_hash = file_hash(source)
    original_content = database_content_hash(source)

    # Save the real validation function before mocking it.
    real_validate = backup_service.validate_database

    # --------------------------------------------------------------
    # Simulated failure helpers
    # --------------------------------------------------------------

    def unsupported_link(*args, **kwargs):
        raise OSError(
            errno.ENOTSUP,
            "Simulated unsupported hard links",
        )

    def partial_copy(input_file, output_file, *args, **kwargs):
        """Write an incomplete file and simulate a failure."""

        output_file.write(input_file.read(128))

        raise OSError(
            errno.EIO,
            "Simulated partial copy failure",
        )

    # --------------------------------------------------------------
    # H7 - Preferred hard-link publication
    # --------------------------------------------------------------

    destination = test_dir / "H7-hardlink.db"

    try:
        with patch.object(
            backup_service.os,
            "link",
            wraps=backup_service.os.link,
        ) as link_mock:

            with patch.object(
                backup_service.shutil,
                "copyfileobj",
                side_effect=AssertionError(
                    "Unexpected fallback copy"
                ),
            ) as copy_mock:

                backup_database(source, destination)

                validate_database(destination)

                report(
                    "H7: Atomic hard-link publication",
                    destination.is_file()
                    and link_mock.call_count == 1
                    and copy_mock.call_count == 0
                    and original_content
                    == database_content_hash(destination),
                )

    except Exception as exc:
        report("H7: Atomic hard-link publication", False)
        print(f"      {exc}")

    # --------------------------------------------------------------
    # H8 - Force fallback publication
    # --------------------------------------------------------------

    destination = test_dir / "H8-fallback.db"

    try:
        with patch.object(
            backup_service.os,
            "link",
            side_effect=unsupported_link,
        ):

            with patch.object(
                backup_service.shutil,
                "copyfileobj",
                wraps=backup_service.shutil.copyfileobj,
            ) as copy_mock:

                backup_database(source, destination)

                report(
                    "H8: Unsupported hard-link fallback",
                    destination.is_file()
                    and copy_mock.call_count == 1,
                )

    except Exception as exc:
        report("H8: Unsupported hard-link fallback", False)
        print(f"      {exc}")

    # --------------------------------------------------------------
    # H9 - Verify fallback database content
    # --------------------------------------------------------------

    try:
        validate_database(destination)

        report(
            "H9: Fallback database content verified",
            original_content
            == database_content_hash(destination),
        )

    except Exception as exc:
        report("H9: Fallback database content verified", False)
        print(f"      {exc}")

    # --------------------------------------------------------------
    # H10 - Simulate partial copy failure
    # --------------------------------------------------------------

    destination = test_dir / "H10-partial-copy.db"

    with patch.object(
        backup_service.os,
        "link",
        side_effect=unsupported_link,
    ):

        with patch.object(
            backup_service.shutil,
            "copyfileobj",
            side_effect=partial_copy,
        ):

            expect_backup_error(
                "H10: Reject partial copy failure",
                lambda: backup_database(source, destination),
            )

    report(
        "H10: Incomplete backup removed",
        not destination.exists(),
    )

    # --------------------------------------------------------------
    # H11 - Simulate temporary file synchronization failure
    # --------------------------------------------------------------

    destination = test_dir / "H11-temp-sync.db"

    with patch.object(
        backup_service.os,
        "fsync",
        side_effect=OSError(
            errno.EIO,
            "Simulated temporary file synchronization failure",
        ),
    ):

        expect_backup_error(
            "H11: Reject temporary file synchronization failure",
            lambda: backup_database(source, destination),
        )

    report(
        "H11: Backup was not published",
        not destination.exists(),
    )

    # --------------------------------------------------------------
    # H12 - Simulate fallback synchronization failure
    # --------------------------------------------------------------

    destination = test_dir / "H12-fallback-sync.db"

    with patch.object(
        backup_service.os,
        "link",
        side_effect=unsupported_link,
    ):

        with patch.object(
            backup_service.os,
            "fsync",
            side_effect=[
                None,
                OSError(
                    errno.EIO,
                    "Simulated fallback synchronization failure",
                ),
            ],
        ):

            expect_backup_error(
                "H12: Reject fallback synchronization failure",
                lambda: backup_database(source, destination),
            )

    report(
        "H12: Incomplete backup removed",
        not destination.exists(),
    )

    # --------------------------------------------------------------
    # H13 - Simulate final backup validation failure
    # --------------------------------------------------------------

    destination = test_dir / "H13-validation.db"

    def simulated_validation(path):

        if Path(path).resolve() == destination.resolve():
            raise BackupError(
                "Simulated final backup validation failure"
            )

        # Perform normal validation of the temporary database.
        real_validate(path)

    with patch.object(
        backup_service.os,
        "link",
        side_effect=unsupported_link,
    ):

        with patch.object(
            backup_service,
            "validate_database",
            side_effect=simulated_validation,
        ):

            expect_backup_error(
                "H13: Reject final backup validation failure",
                lambda: backup_database(source, destination),
            )

    report(
        "H13: Invalid backup removed",
        not destination.exists(),
    )

    # --------------------------------------------------------------
    # H14 - Destination collision during publication
    # --------------------------------------------------------------

    destination = test_dir / "H14-collision.db"

    collision_content = b"Existing file must not be overwritten."

    def simulated_collision(temp_path, final_path):

        # Simulate another process creating the destination
        # after our initial destination existence check.
        Path(final_path).write_bytes(collision_content)

        raise FileExistsError(
            errno.EEXIST,
            "Simulated destination collision",
            str(final_path),
        )

    with patch.object(
        backup_service.os,
        "link",
        side_effect=simulated_collision,
    ):

        expect_backup_error(
            "H14: Reject publication-time destination collision",
            lambda: backup_database(source, destination),
        )

    report(
        "H14: Existing destination preserved",
        destination.is_file()
        and destination.read_bytes() == collision_content,
    )

    # --------------------------------------------------------------
    # H15 - Unexpected hard-link error
    # --------------------------------------------------------------

    destination = test_dir / "H15-unexpected-error.db"

    with patch.object(
        backup_service.os,
        "link",
        side_effect=OSError(
            errno.EIO,
            "Simulated unexpected hard-link error",
        ),
    ):

        with patch.object(
            backup_service.shutil,
            "copyfileobj",
        ) as copy_mock:

            expect_backup_error(
                "H15: Reject unexpected hard-link error",
                lambda: backup_database(source, destination),
            )

            report(
                "H15: Fallback copy was not attempted",
                copy_mock.call_count == 0,
            )

    report(
        "H15: Backup was not published",
        not destination.exists(),
    )

    # --------------------------------------------------------------
    # H16 - Temporary file cleanup
    # --------------------------------------------------------------

    leftovers = list(
        test_dir.glob(".outpostx-backup-*")
    )

    report(
        "H16: No leftover temporary backup files",
        not leftovers,
    )

    # --------------------------------------------------------------
    # H17 - Verify source database unchanged
    # --------------------------------------------------------------

    report(
        "H17: Source database file remains unchanged",
        original_hash == file_hash(source),
    )

    report(
        "H17: Source database content remains unchanged",
        original_content == database_content_hash(source),
    )

def run_tests(source: Path) -> int:

    print()
    print("=" * 65)
    print("OutpostX Database Backup Service Test")
    print("ER #212")
    print("=" * 65)

    print(f"\nSource database: {source}")

    if not source.is_file():
        print("\nERROR: Source database does not exist.")
        return 1

    print(f"Database size:   {source.stat().st_size:,} bytes")

    # --------------------------------------------------------------
    # Test 1 - Default backup filename
    # --------------------------------------------------------------

    filename = default_backup_filename()

    report(
        "Generate default backup filename",
        bool(
            re.fullmatch(
                r"OutpostX-DB-\d{8}-\d{6}\.db",
                filename,
            )
        ),
    )

    print(f"      Filename: {filename}")

    # --------------------------------------------------------------
    # Test 2 - Validate source database
    # --------------------------------------------------------------

    try:
        validate_database(source)
        report("Validate source database", True)

    except BackupError as exc:
        report("Validate source database", False)
        print(f"      {exc}")
        return 1

    # Capture the original database state.
    original_hash = file_hash(source)
    original_objects = database_objects(source)
    original_counts = table_counts(source)
    original_content = database_content_hash(source)

    with tempfile.TemporaryDirectory(
        prefix="outpostx-backup-test-"
    ) as temp_dir:

        test_dir = Path(temp_dir)
        backup = test_dir / filename

        print(f"\nTest directory: {test_dir}\n")

        # ----------------------------------------------------------
        # Test 3 - Create database backup
        # ----------------------------------------------------------

        try:
            result = backup_database(source, backup)

            report(
                "Create database backup",
                result == backup.resolve() and backup.is_file(),
            )

        except BackupError as exc:
            report("Create database backup", False)
            print(f"      {exc}")
            return 1

        print(f"      Backup size: {backup.stat().st_size:,} bytes")

        # ----------------------------------------------------------
        # Test 4 - Validate backup
        # ----------------------------------------------------------

        try:
            validate_database(backup)
            report("Validate backup database", True)

        except BackupError as exc:
            report("Validate backup database", False)
            print(f"      {exc}")
            return 1

        # ----------------------------------------------------------
        # Test 5 - Compare database objects
        # ----------------------------------------------------------

        report(
            "Compare database schema objects",
            original_objects == database_objects(backup),
        )

        # ----------------------------------------------------------
        # Test 6 - Compare table record counts
        # ----------------------------------------------------------

        backup_counts = table_counts(backup)

        report(
            "Compare database table record counts",
            original_counts == backup_counts,
        )

        print()
        print("      Table                         Source     Backup")
        print("      " + "-" * 51)

        for name in sorted(original_counts.keys() | backup_counts.keys()):

            source_count = original_counts.get(name, 0)
            backup_count = backup_counts.get(name, 0)

            print(
                f"      {name:28}"
                f"{source_count:10,}"
                f"{backup_count:11,}"
            )

        print()

        # ----------------------------------------------------------
        # Test 7 - Compare logical database content
        # ----------------------------------------------------------

        report(
            "Compare logical database content",
            original_content == database_content_hash(backup),
        )

        # ----------------------------------------------------------
        # Test 8 - Missing source database
        # ----------------------------------------------------------

        missing_source = test_dir / "missing.db"

        expect_backup_error(
            "Reject nonexistent source database",
            lambda: backup_database(
                missing_source,
                test_dir / "missing-backup.db",
            ),
        )

        report(
            "Missing source database was not created",
            not missing_source.exists(),
        )

        # ----------------------------------------------------------
        # Test 9 - Invalid destination directory
        # ----------------------------------------------------------

        expect_backup_error(
            "Reject nonexistent destination directory",
            lambda: backup_database(
                source,
                test_dir / "missing-directory" / "backup.db",
            ),
        )

        # ----------------------------------------------------------
        # Test 10 - Existing backup protection
        # ----------------------------------------------------------

        existing_hash = file_hash(backup)

        expect_backup_error(
            "Reject overwriting existing backup",
            lambda: backup_database(source, backup),
        )

        report(
            "Existing backup remains unchanged",
            existing_hash == file_hash(backup),
        )

        # ----------------------------------------------------------
        # Test 11 - Protect operational database
        # ----------------------------------------------------------

        expect_backup_error(
            "Reject backup over source database",
            lambda: backup_database(source, source),
        )

        # ----------------------------------------------------------
        # Test 12 - Reject invalid SQLite file
        # ----------------------------------------------------------

        invalid_file = test_dir / "invalid.db"

        invalid_file.write_text(
            "This is not a SQLite database.",
            encoding="utf-8",
        )

        expect_backup_error(
            "Reject non-SQLite database file",
            lambda: validate_database(invalid_file),
        )

        # ----------------------------------------------------------
        # Test 13 - Reject unrelated SQLite database
        # ----------------------------------------------------------

        unrelated_db = test_dir / "unrelated.db"

        with closing(
            sqlite3.connect(str(unrelated_db))
        ) as conn:

            conn.execute(
                "CREATE TABLE unrelated (id INTEGER PRIMARY KEY)"
            )
            conn.commit()

        expect_backup_error(
            "Reject unrelated SQLite database",
            lambda: validate_database(unrelated_db),
        )

        # ----------------------------------------------------------
        # Test 14 - Reject backup of unrelated database
        # ----------------------------------------------------------

        unrelated_backup = test_dir / "unrelated-backup.db"

        expect_backup_error(
            "Reject backup of unrelated SQLite database",
            lambda: backup_database(
                unrelated_db,
                unrelated_backup,
            ),
        )

        report(
            "Invalid backup was not published",
            not unrelated_backup.exists(),
        )

        # ----------------------------------------------------------
        # Test 15 - Temporary file cleanup
        # ----------------------------------------------------------

        leftovers = list(
            test_dir.glob(".outpostx-backup-*")
        )

        report(
            "No leftover temporary backup files",
            not leftovers,
        )

        # ----------------------------------------------------------
        # Test 16 - Source database unchanged
        # ----------------------------------------------------------

        report(
            "Source database file remains unchanged",
            original_hash == file_hash(source),
        )

        report(
            "Source database content remains unchanged",
            original_content == database_content_hash(source),
        )

        # ----------------------------------------------------------
        # Additional backup hardening tests
        # ----------------------------------------------------------

        run_hardening_tests(source, test_dir)


    # --------------------------------------------------------------
    # Final results
    # --------------------------------------------------------------

    print()
    print("=" * 65)
    print("TEST RESULTS")
    print("=" * 65)
    print(f"Passed: {passed}")
    print(f"Failed: {failed}")
    print(f"Total:  {passed + failed}")

    if failed == 0:
        print("\nALL TESTS PASSED")
    else:
        print("\nONE OR MORE TESTS FAILED")

    print("=" * 65)

    return 0 if failed == 0 else 1


# ------------------------------------------------------------------
# Entry point
# ------------------------------------------------------------------

if __name__ == "__main__":

    parser = argparse.ArgumentParser(
        description="Test the OutpostX database backup service."
    )

    parser.add_argument(
        "database",
        type=Path,
        help="Path to an existing OutpostX database.",
    )

    args = parser.parse_args()

    raise SystemExit(
        run_tests(args.database.expanduser().resolve())
    )