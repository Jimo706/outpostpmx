# test_database_maintenance_log.py
#
# ER #212 - Database Backup and Restore
# R5B-4 - Integrated database maintenance logging tests

from __future__ import annotations

import hashlib
import re
import sys

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from services.backup_service import backup_database

from services import restore_service as rs


# ----------------------------------------------------------------------
# Test configuration
# ----------------------------------------------------------------------

LOG_FILENAME = "database_maintenance.log"

PASS_COUNT = 0
FAIL_COUNT = 0


# ----------------------------------------------------------------------
# Test helpers
# ----------------------------------------------------------------------

def require(condition: bool, message: str) -> None:

    if not condition:
        raise AssertionError(message)


def file_hash(path: Path) -> str:

    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_log(logs_dir: Path) -> str:

    return (logs_dir / LOG_FILENAME).read_text(
        encoding="utf-8"
    )


def require_entries(log: str, *entries: str) -> None:
    """
    Verify that expected log entries exist in the
    specified sequence.
    """

    position = 0

    for entry in entries:

        found = log.find(entry, position)

        require(
            found >= 0,
            f"Missing or out-of-order log entry: {entry}",
        )

        position = found + len(entry)


def require_level(
    log: str,
    level: str,
    message: str,
) -> None:
    """
    Verify that a message has the expected severity
    and timestamp.
    """

    pattern = (
        r"^\d{4}-\d{2}-\d{2} "
        r"\d{2}:\d{2}:\d{2} "
        + re.escape(level)
        + r"\s+"
        + re.escape(message)
    )

    require(
        re.search(pattern, log, re.MULTILINE) is not None,
        f"Expected {level} log entry: {message}",
    )


def prepare_case(
    reference: Path,
    case_dir: Path,
    condition: str = "HEALTHY",
):
    """
    Create an independent restoration test environment.

    Never modify the reference database.
    """

    case_dir.mkdir(parents=True)

    operational = case_dir / "outpostx.db"
    source = case_dir / "selected_backup.db"

    restore_dir = case_dir / "restore"
    backup_dir = case_dir / "backup"
    logs_dir = case_dir / "logs"

    restore_dir.mkdir()
    backup_dir.mkdir()

    backup_database(
        source_path=reference,
        backup_path=source,
    )

    if condition == "HEALTHY":

        backup_database(
            source_path=reference,
            backup_path=operational,
        )

    elif condition == "DAMAGED":

        operational.write_bytes(
            b"Simulated damaged OutpostX database."
        )

    elif condition != "MISSING":

        raise ValueError(
            f"Unknown test database condition: {condition}"
        )

    rs.stage_restore(
        source_path=source,
        operational_db_path=operational,
        restore_dir=restore_dir,
    )

    return (
        operational,
        restore_dir,
        backup_dir,
        logs_dir,
    )


def run_test(label: str, test_function) -> None:

    global PASS_COUNT
    global FAIL_COUNT

    try:

        test_function()

        PASS_COUNT += 1
        print(f"PASS: {label}")

    except Exception as exc:

        FAIL_COUNT += 1
        print(f"FAIL: {label}")
        print(f"      {type(exc).__name__}: {exc}")


# ----------------------------------------------------------------------
# R5B-09 - Healthy database restoration
# ----------------------------------------------------------------------

def test_healthy_restore(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "healthy")
    )

    result = rs.execute_pending_restore(
        operational,
        restore_dir,
        backup_dir,
        logs_dir=logs_dir,
    )

    log = read_log(logs_dir)

    require(
        result.safety_backup_path is not None,
        "Safety backup path was not returned.",
    )

    require(
        result.safety_backup_path.is_file(),
        "Safety backup does not exist.",
    )

    require_entries(
        log,
        "Database restoration execution started.",
        f"Operational database: {operational}",
        "Operational database condition: HEALTHY",
        "Restoration state recorded: RESTORING",
        "Verified pre-restore safety backup created: "
        f"{result.safety_backup_path}",
        "Replacing operational database contents.",
        "Database replacement and compatibility "
        "validation completed successfully.",
        "Post-restore processing and final validation completed.",
        "Restoration state recorded: COMPLETED",
        "Database restoration successfully completed.",
    )

    require_level(
        log,
        "INFO",
        "Database restoration successfully completed.",
    )

    require(
        rs.inspect_pending_restore(restore_dir) == "COMPLETED",
        "Unexpected final restoration state.",
    )

    rs.validate_restore_compatibility(operational)


# ----------------------------------------------------------------------
# R5B-10 - Missing database restoration
# ----------------------------------------------------------------------

def test_missing_restore(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(
            reference,
            root / "missing",
            condition="MISSING",
        )
    )

    result = rs.execute_pending_restore(
        operational,
        restore_dir,
        backup_dir,
        logs_dir=logs_dir,
    )

    log = read_log(logs_dir)

    require_entries(
        log,
        "Operational database condition: MISSING",
        "Restoration state recorded: RESTORING",
        "Recreating missing operational database.",
        "Database restoration method completed.",
        "Restoration state recorded: COMPLETED",
        "Database restoration successfully completed.",
    )

    require(
        result.safety_backup_path is None,
        "Unexpected safety backup.",
    )

    require(
        "Verified pre-restore safety backup created:" not in log,
        "Unexpected safety backup log entry.",
    )

    rs.validate_restore_compatibility(operational)


# ----------------------------------------------------------------------
# R5B-11 - Damaged database restoration
# ----------------------------------------------------------------------

def test_damaged_restore(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(
            reference,
            root / "damaged",
            condition="DAMAGED",
        )
    )

    damaged_hash = file_hash(operational)

    result = rs.execute_pending_restore(
        operational,
        restore_dir,
        backup_dir,
        logs_dir=logs_dir,
    )

    log = read_log(logs_dir)

    require(
        result.damaged_database_dir is not None,
        "Preservation directory was not returned.",
    )

    preserved = (
        result.damaged_database_dir / operational.name
    )

    require(
        preserved.is_file(),
        "Damaged database was not preserved.",
    )

    require(
        file_hash(preserved) == damaged_hash,
        "Preserved damaged database was modified.",
    )

    require_entries(
        log,
        "Operational database condition: DAMAGED",
        "Restoration state recorded: RESTORING",
        "Preserving damaged database files in: "
        f"{result.damaged_database_dir}",
        "Damaged database files successfully preserved.",
        f"Operational database successfully recreated: {operational}",
        "Restoration state recorded: COMPLETED",
        "Database restoration successfully completed.",
    )

    require_level(
        log,
        "WARNING",
        "Preserving damaged database files in:",
    )

    rs.validate_restore_compatibility(operational)


# ----------------------------------------------------------------------
# R5B-12 - Restoration failure logging
# ----------------------------------------------------------------------

def test_restore_failure(reference, root):

    original_replace = rs._replace_database_contents

    # --------------------------------------------------------------
    # A. Restoration fails, automatic recovery succeeds.
    # B. Restoration fails, automatic recovery also fails.
    # --------------------------------------------------------------

    for recovery_fails in (False, True):

        name = (
            "recovery_failed"
            if recovery_fails
            else "recovery_succeeded"
        )

        operational, restore_dir, backup_dir, logs_dir = (
            prepare_case(reference, root / name)
        )

        calls = 0

        def simulated_replace(*args, **kwargs):

            nonlocal calls

            calls += 1

            if calls == 1:

                original_replace(*args, **kwargs)

                raise rs.DatabaseReplacementError(
                    "Simulated replacement failure.",
                    replacement_started=True,
                )

            if recovery_fails:

                raise rs.DatabaseReplacementError(
                    "Simulated automatic recovery failure.",
                    replacement_started=True,
                )

            return original_replace(*args, **kwargs)

        expected_error = (
            rs.RestoreRecoveryFailedError
            if recovery_fails
            else rs.RestoreRecoveredError
        )

        with patch.object(
            rs,
            "_replace_database_contents",
            side_effect=simulated_replace,
        ):

            try:

                rs.execute_pending_restore(
                    operational,
                    restore_dir,
                    backup_dir,
                    logs_dir=logs_dir,
                )

            except expected_error as exc:

                safety_backup = exc.safety_backup_path

            else:

                raise AssertionError(
                    "Expected restoration exception was not raised."
                )

        log = read_log(logs_dir)

        require_level(
            log,
            "ERROR",
            "Existing database restoration failed:",
        )

        require(
            safety_backup is not None
            and safety_backup.is_file(),
            "Safety backup was not retained.",
        )

        require(
            str(safety_backup) in log,
            "Safety backup location missing from log.",
        )

        if recovery_fails:

            require_level(
                log,
                "ERROR",
                "Database restoration and automatic recovery failed.",
            )

            require(
                "Simulated automatic recovery failure." in log,
                "Recovery failure details missing.",
            )

        else:

            require_level(
                log,
                "WARNING",
                "Database restoration failed, but the original "
                "operational database was successfully recovered "
                "and validated.",
            )

            rs.validate_restore_compatibility(operational)

        require(
            rs.inspect_pending_restore(restore_dir) == "RESTORING",
            "Interrupted restoration state was not retained.",
        )

        require(
            "Database restoration successfully completed." not in log,
            "Incorrect restoration success entry.",
        )

        print(f"      {name}: verified")

    # --------------------------------------------------------------
    # C. Post-restore processing fails.
    # --------------------------------------------------------------

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "finalization_failed")
    )

    with patch.object(
        rs,
        "finalize_restored_database",
        side_effect=rs.RestoreError(
            "Simulated post-restore processing failure."
        ),
    ):

        try:

            rs.execute_pending_restore(
                operational,
                restore_dir,
                backup_dir,
                logs_dir=logs_dir,
            )

        except rs.RestoreError as exc:

            require(
                "Simulated post-restore processing failure."
                in str(exc),
                "Unexpected restoration exception.",
            )

        else:

            raise AssertionError(
                "Expected finalization failure was not raised."
            )

    log = read_log(logs_dir)

    require_level(
        log,
        "ERROR",
        "Database restoration could not be completed:",
    )

    require(
        "Simulated post-restore processing failure." in log,
        "Finalization failure details missing.",
    )

    require(
        rs.inspect_pending_restore(restore_dir) == "RESTORING",
        "Interrupted restoration state was not retained.",
    )

    require(
        "Database restoration successfully completed." not in log,
        "Incorrect restoration success entry.",
    )

    print("      finalization_failed: verified")


# ----------------------------------------------------------------------
# R5B-13 - Current database acceptance
# ----------------------------------------------------------------------

def test_acceptance(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "acceptance")
    )

    rs._transition_restore_state(
        restore_dir,
        "RESTORING",
    )

    rs.accept_current_database(
        operational,
        restore_dir,
        logs_dir=logs_dir,
    )

    log = read_log(logs_dir)

    require_entries(
        log,
        "Current database acceptance requested:",
        "Current operational database passed "
        "compatibility validation.",
        "Post-restore processing and final validation completed.",
        "Restoration state recorded: ACCEPTED",
        "Current operational database successfully accepted.",
        "No additional database replacement performed.",
    )

    require(
        rs.inspect_pending_restore(restore_dir) == "ACCEPTED",
        "Unexpected acceptance state.",
    )

    require(
        "Database restoration successfully completed." not in log,
        "Acceptance incorrectly reported as restoration.",
    )


# ----------------------------------------------------------------------
# R5B-14 - Successful restoration cleanup
# ----------------------------------------------------------------------

def test_cleanup(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "cleanup")
    )

    result = rs.execute_pending_restore(
        operational,
        restore_dir,
        backup_dir,
        logs_dir=logs_dir,
    )

    rs.cleanup_pending_restore(
        restore_dir,
        logs_dir=logs_dir,
    )

    log = read_log(logs_dir)

    require_entries(
        log,
        "Restoration state recorded: COMPLETED",
        "Restoration cleanup requested. Current state: COMPLETED",
        "Restoration staging cleanup completed successfully.",
        "Backup and recovery files retained.",
    )

    require(
        rs.inspect_pending_restore(restore_dir) is None,
        "Pending restoration was not removed.",
    )

    require(
        result.safety_backup_path.is_file(),
        "Safety backup was removed.",
    )

    # Repeated cleanup must not add unnecessary log entries.

    rs.cleanup_pending_restore(
        restore_dir,
        logs_dir=logs_dir,
    )

    require(
        read_log(logs_dir) == log,
        "No-op cleanup generated additional log entries.",
    )


# ----------------------------------------------------------------------
# R5B-15 - Cleanup failure logging
# ----------------------------------------------------------------------

def test_cleanup_failure(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "cleanup_failure")
    )

    # Cleanup is not permitted in STAGED state.

    try:

        rs.cleanup_pending_restore(
            restore_dir,
            logs_dir=logs_dir,
        )

    except rs.RestoreError:

        pass

    else:

        raise AssertionError(
            "Unsafe cleanup was not rejected."
        )

    log = read_log(logs_dir)

    require_level(
        log,
        "ERROR",
        "Restoration cleanup failed:",
    )

    require(
        rs.inspect_pending_restore(restore_dir) == "STAGED",
        "Pending restoration state was modified.",
    )

    require(
        "Restoration staging cleanup completed successfully."
        not in log,
        "Incorrect cleanup success entry.",
    )


# ----------------------------------------------------------------------
# R5B-16 - Logging unavailable
# ----------------------------------------------------------------------

def test_logging_unavailable(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "logging_unavailable")
    )

    # A regular file cannot be used as a log directory.

    logs_dir.write_text(
        "Simulated unavailable log directory.",
        encoding="utf-8",
    )

    original_hash = file_hash(logs_dir)

    rs.execute_pending_restore(
        operational,
        restore_dir,
        backup_dir,
        logs_dir=logs_dir,
    )

    require(
        rs.inspect_pending_restore(restore_dir) == "COMPLETED",
        "Logging failure prevented restoration.",
    )

    rs.validate_restore_compatibility(operational)

    rs.cleanup_pending_restore(
        restore_dir,
        logs_dir=logs_dir,
    )

    require(
        rs.inspect_pending_restore(restore_dir) is None,
        "Logging failure prevented cleanup.",
    )

    require(
        file_hash(logs_dir) == original_hash,
        "Existing file was modified by logging.",
    )


# ----------------------------------------------------------------------
# R5B-17 - Logging disabled
# ----------------------------------------------------------------------

def test_logging_disabled(reference, root):

    operational, restore_dir, backup_dir, logs_dir = (
        prepare_case(reference, root / "logging_disabled")
    )

    rs.execute_pending_restore(
        operational,
        restore_dir,
        backup_dir,
    )

    require(
        rs.inspect_pending_restore(restore_dir) == "COMPLETED",
        "Restoration without logging failed.",
    )

    rs.cleanup_pending_restore(restore_dir)

    require(
        rs.inspect_pending_restore(restore_dir) is None,
        "Cleanup without logging failed.",
    )

    require(
        not logs_dir.exists(),
        "Unexpected log directory created.",
    )

    rs.validate_restore_compatibility(operational)


# ----------------------------------------------------------------------
# Program entry point
# ----------------------------------------------------------------------

def main() -> int:

    if len(sys.argv) != 2:

        print(
            "Usage: python test_database_maintenance_log.py "
            "<reference_database>"
        )

        return 1

    reference = Path(sys.argv[1]).expanduser().resolve()

    print()
    print("=" * 65)
    print("OutpostX Database Maintenance Logging Tests")
    print("ER #212 - R5B-4")
    print("=" * 65)
    print(f"Reference database: {reference}")
    print()

    try:

        rs.validate_restore_compatibility(reference)

        original_hash = file_hash(reference)

        with TemporaryDirectory(
            prefix="outpostx-maintenance-log-"
        ) as temp:

            root = Path(temp)

            tests = (
                ("R5B-09 Healthy database restoration",
                 test_healthy_restore),

                ("R5B-10 Missing database restoration",
                 test_missing_restore),

                ("R5B-11 Damaged database restoration",
                 test_damaged_restore),

                ("R5B-12 Restoration failure logging",
                 test_restore_failure),

                ("R5B-13 Current database acceptance",
                 test_acceptance),

                ("R5B-14 Successful restoration cleanup",
                 test_cleanup),

                ("R5B-15 Cleanup failure logging",
                 test_cleanup_failure),

                ("R5B-16 Logging unavailable",
                 test_logging_unavailable),

                ("R5B-17 Logging disabled",
                 test_logging_disabled),
            )

            for label, test_function in tests:

                run_test(
                    label,
                    lambda fn=test_function: fn(reference, root),
                )

        require(
            file_hash(reference) == original_hash,
            "Reference database was modified.",
        )

        print()
        print("Reference database unchanged.")

    except Exception as exc:

        print(f"Test setup or protection check failed: {exc}")

        return 1

    print()
    print("=" * 65)
    print(f"PASS: {PASS_COUNT}")
    print(f"FAIL: {FAIL_COUNT}")
    print("=" * 65)

    return 0 if FAIL_COUNT == 0 else 1


if __name__ == "__main__":

    sys.exit(main())