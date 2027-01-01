# Created 12/28/2026
# ER #212 - Database Backup and Restore
# R5C/R5D/R5E/R5F - Application Startup Integration Verification

from __future__ import annotations

import hashlib
import inspect
import sys
from contextlib import nullcontext

from PySide6 import QtCore
from app_config import AppConfig

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from services.backup_service import backup_database

from services.restore_service import (
    RestoreError,
    RestoreRecoveredError,
    RestoreRecoveryFailedError,
    inspect_pending_restore,
    stage_restore,
    validate_restore_compatibility,
    execute_pending_restore,
    accept_current_database,
    _transition_restore_state,    
)

from ui import database_maintenance as dm


PASS_COUNT = 0
FAIL_COUNT = 0


# ----------------------------------------------------------------------
# Common test helpers
# ----------------------------------------------------------------------

def require(condition, message):

    if not condition:

        raise AssertionError(message)


def file_hash(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def run_test(label, test_function):

    global PASS_COUNT, FAIL_COUNT

    try:

        # Suppress actual Qt progress dialogs during
        # automated application integration testing.
        with patch.object(
            dm,
            "_maintenance_progress",
            side_effect=lambda message: nullcontext(),
        ):

            test_function()

        PASS_COUNT += 1

        print(f"PASS: {label}")

    except Exception as exc:

        FAIL_COUNT += 1

        print(f"FAIL: {label}")
        print(f"      {type(exc).__name__}: {exc}")


def make_test_paths(case_dir):

    case_dir.mkdir()

    paths = SimpleNamespace(
        data_dir=case_dir,
        restore_dir=case_dir / "restore",
        backup_dir=case_dir / "backup",
        logs_dir=case_dir / "logs",
    )

    paths.restore_dir.mkdir()
    paths.backup_dir.mkdir()

    return paths


def make_test_config(paths):

    config = Mock(spec=AppConfig)

    settings = QtCore.QSettings(
        str(paths.data_dir / "test_settings.ini"),
        QtCore.QSettings.Format.IniFormat,
    )

    config.settings = settings
    config.get.side_effect = settings.value
    config.set.side_effect = settings.setValue

    config.set(
        "SendReceive/mode",
        "every_n_minutes",
    )

    config.set(
        "SendReceive/intervalMinutes",
        10,
    )

    config.set(
        "SendReceive/playSoundOnReceive",
        True,
    )

    settings.sync()

    require(
        settings.status()
        == QtCore.QSettings.Status.NoError,
        "Could not initialize test configuration.",
    )

    config.reset_mock()

    return config


def verify_manual_configuration(paths):

    settings = QtCore.QSettings(
        str(paths.data_dir / "test_settings.ini"),
        QtCore.QSettings.Format.IniFormat,
    )

    settings.sync()

    require(
        settings.status()
        == QtCore.QSettings.Status.NoError,
        "Could not read persisted test configuration.",
    )

    require(
        settings.value("SendReceive/mode")
        == "manual",
        "Manual Send/Receive mode was not persisted.",
    )

    require(
        settings.value(
            "SendReceive/intervalMinutes",
            type=int,
        ) == 10,
        "Send/Receive interval was unexpectedly changed.",
    )

    require(
        settings.value(
            "SendReceive/playSoundOnReceive",
            type=bool,
        ) is True,
        "Receive sound preference was unexpectedly changed.",
    )


def read_log(paths):

    log_path = (
        paths.logs_dir / "database_maintenance.log"
    )

    require(
        log_path.is_file(),
        "Maintenance log was not created.",
    )

    return log_path.read_text(encoding="utf-8")


def dialog_text(dialog):

    dialog.assert_called_once()

    return dialog.call_args.args[2]


def verify_failure_notification(text, paths):

    require(
        text.count("OutpostX Data Directory:") == 1,
        "Data Directory heading missing or duplicated.",
    )

    require(
        str(paths.data_dir) in text,
        "Data Directory location was not reported.",
    )

    require(
        "backup - Backup and recovery files" in text,
        "Backup folder information was not reported.",
    )

    require(
        "restore - Pending restoration files" in text,
        "Restoration folder information was not reported.",
    )

    require(
        "logs - Database maintenance diagnostic log "
        "(if available)" in text,
        "Diagnostic log information was not reported.",
    )

    require(
        text.endswith("OutpostX will now exit."),
        "Startup termination was not reported.",
    )


def verify_success_notification(text, paths):

    require(
        text.count("OutpostX Data Directory:") == 1,
        "Data Directory heading missing or duplicated.",
    )

    require(
        str(paths.data_dir) in text,
        "Data Directory location was not reported.",
    )

    require(
        "Send/Receive mode has been set to Manual." in text,
        "Manual Send/Receive mode was not reported.",
    )

    require(
        "Before resuming automatic Send/Receive operation, "
        "review your messages, queued outbound messages, "
        "and active Station, Tactical, BBS and Interface "
        "settings." in text,
        "Operator review instructions were not reported.",
    )

    require(
        text.endswith(
            "OutpostX will now continue normal startup."
        ),
        "Normal startup continuation was not reported.",
    )


def make_completed_restore(reference, case_dir):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"
    source = paths.data_dir / "selected_backup.db"

    backup_database(
        source_path=reference,
        backup_path=db_path,
    )

    backup_database(
        source_path=reference,
        backup_path=source,
    )

    stage_restore(
        source_path=source,
        operational_db_path=db_path,
        restore_dir=paths.restore_dir,
    )

    execute_pending_restore(
        operational_db_path=db_path,
        restore_dir=paths.restore_dir,
        backup_dir=paths.backup_dir,
        logs_dir=paths.logs_dir,
    )

    require(
        inspect_pending_restore(paths.restore_dir)
        == "COMPLETED",
        "Could not establish COMPLETED restoration state.",
    )

    return paths, db_path


# ----------------------------------------------------------------------
# Establish an interrupted restoration
# ----------------------------------------------------------------------
def make_interrupted_restore(reference, case_dir):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"
    source = paths.data_dir / "selected_backup.db"

    backup_database(
        source_path=reference,
        backup_path=db_path,
    )

    backup_database(
        source_path=reference,
        backup_path=source,
    )

    stage_restore(
        source_path=source,
        operational_db_path=db_path,
        restore_dir=paths.restore_dir,
    )

    _transition_restore_state(
        paths.restore_dir,
        "RESTORING",
    )

    # Establish a representative safety backup that
    # must survive interrupted restoration processing.

    backup_database(
        source_path=db_path,
        backup_path=(
            paths.backup_dir
            / "OutpostX-PreRestore-test.db"
        ),
    )

    require(
        inspect_pending_restore(paths.restore_dir)
        == "RESTORING",
        "Could not establish RESTORING state.",
    )

    return paths, db_path

# ----------------------------------------------------------------------
# Simulate operator button selections
# ----------------------------------------------------------------------

def make_decision_dialog(action):

    dialog = Mock()

    authorize_button = Mock()
    exit_button = Mock()

    dialog.addButton.side_effect = [
        authorize_button,
        exit_button,
    ]

    if action == "AUTHORIZE":

        dialog.clickedButton.return_value = (
            authorize_button
        )

    elif action == "EXIT":

        dialog.clickedButton.return_value = (
            exit_button
        )

    elif action == "DISMISS":

        dialog.clickedButton.return_value = None

    else:

        raise AssertionError(
            f"Unsupported dialog action: {action}"
        )

    return dialog, authorize_button, exit_button


# ----------------------------------------------------------------------
# R5C-08 - Normal startup
# ----------------------------------------------------------------------

def test_normal_startup(case_dir):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"

    config = Mock()

    with (
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
        patch.object(dm, "execute_pending_restore") as execute,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is True,
            "Normal startup was not permitted.",
        )

        execute.assert_not_called()
        dm._maintenance_progress.assert_not_called()

        dialogs.critical.assert_not_called()
        dialogs.warning.assert_not_called()
        dialogs.information.assert_not_called()

    require(
        not paths.logs_dir.exists(),
        "Unexpected maintenance logging.",
    )

    require(
        not db_path.exists(),
        "Operational database was unexpectedly created.",
    )

    require(
        not config.mock_calls,
        "Application configuration was unexpectedly accessed.",
    )


# ----------------------------------------------------------------------
# R5C-09 - Actual staged restoration
# ----------------------------------------------------------------------

def test_successful_restoration(reference, case_dir):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"

    source = paths.data_dir / "selected_backup.db"

    backup_database(
        source_path=reference,
        backup_path=db_path,
    )

    backup_database(
        source_path=reference,
        backup_path=source,
    )

    source_hash = file_hash(source)

    stage_restore(
        source_path=source,
        operational_db_path=db_path,
        restore_dir=paths.restore_dir,
    )

    config = make_test_config(paths)

    with (
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
        patch.object(
            dm,
            "execute_pending_restore",
            wraps=dm.execute_pending_restore,
        ) as execute,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is True,
            "Startup was not permitted after restoration.",
        )

        execute.assert_called_once_with(
            operational_db_path=db_path,
            restore_dir=paths.restore_dir,
            backup_dir=paths.backup_dir,
            logs_dir=paths.logs_dir,
        )

        dm._maintenance_progress.assert_called_once_with(
            "Restoring the OutpostX database..."
        )

        text = dialog_text(dialogs.information)

        require(
            "Database restoration completed successfully."
            in text,
            "Success notification was incorrect.",
        )

        verify_success_notification(text, paths)

        require(
            "A safety backup of your previous database "
            "has been retained." in text,
            "Safety backup retention was not reported.",
        )

        require(
            "Refer to the backup folder for:" in text,
            "Safety backup folder was not reported.",
        )        

        dialogs.critical.assert_not_called()
        dialogs.warning.assert_not_called()

    require(
        inspect_pending_restore(paths.restore_dir)
        is None,
        "Restoration staging was not cleaned up.",
    )

    require(
        not (
            paths.restore_dir / "pending_restore.db"
        ).exists(),
        "Staged database was not removed.",
    )

    require(
        not (
            paths.restore_dir / "pending_restore.json"
        ).exists(),
        "Restoration manifest was not removed.",
    )

    verify_manual_configuration(paths)

    validate_restore_compatibility(db_path)

    safety_backups = list(
        paths.backup_dir.glob(
            "OutpostX-PreRestore-*.db"
        )
    )

    require(
        len(safety_backups) == 1,
        "Expected safety backup was not found.",
    )

    require(
        safety_backups[0].name in text,
        "Actual safety backup filename was not reported.",
    )

    require(
        file_hash(source) == source_hash,
        "Selected backup was modified.",
    )

    require(
        "Restoration state recorded: COMPLETED"
        in read_log(paths),
        "Restoration completion was not logged.",
    )

    config.set.assert_called_once_with(
        "SendReceive/mode",
        "manual",
    )

    log_text = read_log(paths)

    persistence_position = log_text.find(
        "Manual Send/Receive mode successfully persisted."
    )

    cleanup_position = log_text.find(
        "Restoration staging cleanup completed successfully."
    )

    require(
        persistence_position >= 0,
        "Manual Send/Receive persistence was not logged.",
    )

    require(
        cleanup_position > persistence_position,
        "Cleanup did not follow configuration persistence.",
    )


# ----------------------------------------------------------------------
# R5F-01 and R5F-02 - Missing and damaged database notifications
# 
# Both scenarios perform an actual restoration against temporary test files. 
# We are not mocking the restoration result.
# 
# This allows us to verify that the operator notification accurately describes 
# what happened, including the actual directory name created when a damaged 
# database is retained.
# ----------------------------------------------------------------------

def test_restore_recovery_notification(
    reference,
    case_dir,
    scenario,
):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"
    source = paths.data_dir / "selected_backup.db"

    # Establish a valid selected backup.

    backup_database(
        source_path=reference,
        backup_path=source,
    )

    source_hash = file_hash(source)

    # Establish the operational database condition.

    if scenario == "MISSING":

        require(
            not db_path.exists(),
            "Operational database unexpectedly exists.",
        )

    elif scenario == "DAMAGED":

        damaged_content = (
            b"Simulated damaged OutpostX database."
        )

        db_path.write_bytes(damaged_content)

        damaged_hash = file_hash(db_path)

    else:

        raise AssertionError(
            f"Unsupported restoration scenario: {scenario}"
        )

    # Stage the requested restoration.

    stage_restore(
        source_path=source,
        operational_db_path=db_path,
        restore_dir=paths.restore_dir,
    )

    config = make_test_config(paths)

    # Exercise actual application startup restoration.

    with (
        patch.object(
            dm.QtWidgets,
            "QMessageBox",
        ) as dialogs,
        patch.object(
            dm,
            "execute_pending_restore",
            wraps=dm.execute_pending_restore,
        ) as execute,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is True,
            f"Startup was not permitted for {scenario}.",
        )

        execute.assert_called_once_with(
            operational_db_path=db_path,
            restore_dir=paths.restore_dir,
            backup_dir=paths.backup_dir,
            logs_dir=paths.logs_dir,
        )

        dm._maintenance_progress.assert_called_once_with(
            "Restoring the OutpostX database..."
        )

        text = dialog_text(dialogs.information)

        require(
            "Database restoration completed successfully."
            in text,
            "Success notification was incorrect.",
        )

        verify_success_notification(text, paths)

        dialogs.critical.assert_not_called()
        dialogs.warning.assert_not_called()

    # Verify scenario-specific recovery information.

    if scenario == "MISSING":

        require(
            "No previous operational database was "
            "available to back up." in text,
            "Missing database notification was incorrect.",
        )

        require(
            not list(paths.backup_dir.iterdir()),
            "Unexpected recovery files were created.",
        )

        require(
            "The previous damaged database files"
            not in text,
            "Damaged database was incorrectly reported.",
        )

    elif scenario == "DAMAGED":

        require(
            "The previous damaged database files "
            "have been retained." in text,
            "Damaged database retention was not reported.",
        )

        require(
            "Refer to the backup folder for:" in text,
            "Recovery folder was not reported.",
        )

        damaged_dirs = [
            path
            for path in paths.backup_dir.glob(
                "OutpostX-Damaged-*"
            )
            if path.is_dir()
        ]

        require(
            len(damaged_dirs) == 1,
            "Expected damaged database directory was not found.",
        )

        require(
            damaged_dirs[0].name in text,
            "Actual damaged database directory was not reported.",
        )

        retained_db = damaged_dirs[0] / db_path.name

        require(
            retained_db.is_file(),
            "Damaged database was not retained.",
        )

        require(
            file_hash(retained_db) == damaged_hash,
            "Retained damaged database was modified.",
        )

        require(
            "No previous operational database was "
            "available to back up." not in text,
            "Missing database was incorrectly reported.",
        )

    # Neither scenario should report a healthy safety backup.

    require(
        "A safety backup of your previous database "
        "has been retained." not in text,
        "Safety backup was incorrectly reported.",
    )

    require(
        not list(
            paths.backup_dir.glob(
                "OutpostX-PreRestore-*.db"
            )
        ),
        "Unexpected healthy database safety backup.",
    )

    # Verify successful application completion.

    validate_restore_compatibility(db_path)

    verify_manual_configuration(paths)

    config.set.assert_called_once_with(
        "SendReceive/mode",
        "manual",
    )

    require(
        inspect_pending_restore(paths.restore_dir)
        is None,
        "Restoration staging was not cleaned up.",
    )

    require(
        file_hash(source) == source_hash,
        "Selected backup was unexpectedly modified.",
    )

# ----------------------------------------------------------------------
# R5C-10 - Invalid pending manifest
# ----------------------------------------------------------------------

def test_invalid_manifest(case_dir):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"

    manifest = (
        paths.restore_dir / "pending_restore.json"
    )

    manifest.write_text(
        "Invalid JSON manifest",
        encoding="utf-8",
    )

    original_manifest = manifest.read_bytes()

    config = Mock()

    with (
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
        patch.object(dm, "execute_pending_restore") as execute,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is False,
            "Startup was incorrectly permitted.",
        )

        execute.assert_not_called()

        text = dialog_text(dialogs.critical)

        require(
            "could not inspect" in text,
            "Inspection failure notification was incorrect.",
        )
        verify_failure_notification(text, paths)

        dialogs.warning.assert_not_called()
        dialogs.information.assert_not_called()

    require(
        manifest.read_bytes() == original_manifest,
        "Invalid manifest was modified.",
    )

    require(
        not db_path.exists(),
        "Operational database was unexpectedly created.",
    )

    require(
        "Startup restoration inspection failed:"
        in read_log(paths),
        "Inspection failure was not logged.",
    )

    require(
        not config.mock_calls,
        "Application configuration was unexpectedly accessed.",
    )


# ----------------------------------------------------------------------
# R5C-12 and R5C-13 - Resume terminal-state restoration processing
# ----------------------------------------------------------------------

def test_terminal_state(reference, case_dir, state):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"
    source = paths.data_dir / "selected_backup.db"

    backup_database(
        source_path=reference,
        backup_path=db_path,
    )

    backup_database(
        source_path=reference,
        backup_path=source,
    )

    source_hash = file_hash(source)

    stage_restore(
        source_path=source,
        operational_db_path=db_path,
        restore_dir=paths.restore_dir,
    )

    # --------------------------------------------------------------
    # Establish the requested terminal state.
    # --------------------------------------------------------------

    if state == "COMPLETED":

        execute_pending_restore(
            operational_db_path=db_path,
            restore_dir=paths.restore_dir,
            backup_dir=paths.backup_dir,
            logs_dir=paths.logs_dir,
        )

        expected_text = (
            "Database restoration completed successfully."
        )

    elif state == "ACCEPTED":

        _transition_restore_state(
            paths.restore_dir,
            "RESTORING",
        )

        accept_current_database(
            operational_db_path=db_path,
            restore_dir=paths.restore_dir,
            logs_dir=paths.logs_dir,
        )

        expected_text = (
            "Completion of the originally requested "
            "restoration was not confirmed."
        )

    else:

        raise AssertionError(
            f"Unsupported terminal test state: {state}"
        )

    require(
        inspect_pending_restore(paths.restore_dir)
        == state,
        f"Could not establish {state} restoration state.",
    )

    # --------------------------------------------------------------
    # Record database and backup contents before startup.
    # --------------------------------------------------------------

    operational_hash = file_hash(db_path)

    backup_hashes = {
        path: file_hash(path)
        for path in paths.backup_dir.glob("*.db")
    }

    expected_backup_count = (
        1 if state == "COMPLETED" else 0
    )

    require(
        len(backup_hashes) == expected_backup_count,
        "Unexpected number of safety backups.",
    )

    config = make_test_config(paths)

    # --------------------------------------------------------------
    # Resume application-level restoration processing.
    # --------------------------------------------------------------

    with (
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
        patch.object(dm, "execute_pending_restore") as execute,
        patch.object(
            dm,
            "validate_restore_compatibility",
            wraps=dm.validate_restore_compatibility,
        ) as validation,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is True,
            f"Startup was not permitted for {state}.",
        )

        execute.assert_not_called()

        validation.assert_called_once_with(db_path)
        dm._maintenance_progress.assert_called_once_with(
            "Validating the current OutpostX database..."
        )

        text = dialog_text(dialogs.information)

        require(
            expected_text in text,
            f"Incorrect {state} completion notification.",
        )

        require(
            "No additional database replacement was performed."
            in text,
            "Database replacement status was not reported.",
        )

        verify_success_notification(text, paths)

        require(
            "Refer to the backup folder for any available "
            "backup and recovery files." in text,
            "Recovery folder information was not reported.",
        )

        if state == "ACCEPTED":

            require(
                "Database restoration completed successfully."
                not in text,
                "ACCEPTED incorrectly reported restoration success.",
            )

        dialogs.critical.assert_not_called()
        dialogs.warning.assert_not_called()


    # --------------------------------------------------------------
    # Verify application completion.
    # --------------------------------------------------------------

    verify_manual_configuration(paths)

    config.set.assert_called_once_with(
        "SendReceive/mode",
        "manual",
    )

    require(
        inspect_pending_restore(paths.restore_dir)
        is None,
        "Restoration staging was not cleaned up.",
    )

    require(
        not (
            paths.restore_dir / "pending_restore.db"
        ).exists(),
        "Staged database was not removed.",
    )

    require(
        not (
            paths.restore_dir / "pending_restore.json"
        ).exists(),
        "Restoration manifest was not removed.",
    )

    # --------------------------------------------------------------
    # Verify database and backup protection.
    # --------------------------------------------------------------

    require(
        file_hash(db_path) == operational_hash,
        "Operational database was unexpectedly modified.",
    )

    require(
        file_hash(source) == source_hash,
        "Selected backup was unexpectedly modified.",
    )

    current_backup_hashes = {
        path: file_hash(path)
        for path in paths.backup_dir.glob("*.db")
    }

    require(
        current_backup_hashes == backup_hashes,
        "Backup files were unexpectedly changed.",
    )

    # --------------------------------------------------------------
    # Verify maintenance logging.
    # --------------------------------------------------------------

    log_text = read_log(paths)

    resume_position = log_text.find(
        f"Resuming restoration completion: {state}"
    )

    validation_position = log_text.find(
        "Current operational database successfully validated.",
        resume_position,
    )

    persistence_position = log_text.find(
        "Manual Send/Receive mode successfully persisted.",
        validation_position,
    )

    cleanup_position = log_text.find(
        "Restoration staging cleanup completed successfully.",
        persistence_position,
    )

    require(
        0 <= resume_position
        < validation_position
        < persistence_position
        < cleanup_position,
        "Incorrect restoration completion log sequence.",
    )


# ----------------------------------------------------------------------
# R5C-14 through R5C-16 - Restoration failure handling
# ----------------------------------------------------------------------

def test_restoration_failure(
    case_dir,
    failure_type,
):

    paths = make_test_paths(case_dir)

    db_path = paths.data_dir / "outpostx.db"

    safety_backup = (
        paths.backup_dir / "simulated_safety_backup.db"
    )

    restore_error = RestoreError(
        "Simulated restoration failure."
    )

    if failure_type == "RECOVERED":

        error = RestoreRecoveredError(
            "Simulated successful recovery.",
            safety_backup,
            restore_error,
        )

        expected_text = (
            "successfully recovered and validated"
        )

    elif failure_type == "RECOVERY_FAILED":

        error = RestoreRecoveryFailedError(
            "Simulated unsuccessful recovery.",
            safety_backup,
            restore_error,
            RestoreError(
                "Simulated recovery failure."
            ),
        )

        expected_text = (
            "automatic recovery could not be confirmed"
        )

    else:

        error = restore_error

        expected_text = (
            "could not complete the requested"
        )

    config = Mock()

    with (
        patch.object(
            dm,
            "inspect_pending_restore",
            return_value="STAGED",
        ),
        patch.object(
            dm,
            "execute_pending_restore",
            side_effect=error,
        ) as execute,
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is False,
            "Startup was incorrectly permitted after failure.",
        )

        execute.assert_called_once_with(
            operational_db_path=db_path,
            restore_dir=paths.restore_dir,
            backup_dir=paths.backup_dir,
            logs_dir=paths.logs_dir,
        )

        text = dialog_text(dialogs.critical)

        require(
            expected_text in text,
            "Incorrect restoration failure notification.",
        )

        require(
            str(error) in text,
            "Exception details were not reported.",
        )

        verify_failure_notification(text, paths)

        dialogs.warning.assert_not_called()
        dialogs.information.assert_not_called()

    # The generic failure handler performs its own
    # application-level logging.
    #
    # Specialized recovery exceptions are normally logged
    # by the restoration service, which is mocked here.

    if failure_type == "GENERAL":

        require(
            "Startup restoration failed:"
            in read_log(paths),
            "Application restoration failure was not logged.",
        )

    require(
        not db_path.exists(),
        "Operational database was unexpectedly created.",
    )

    require(
        not config.mock_calls,
        "Application configuration was unexpectedly accessed.",
    )


# ----------------------------------------------------------------------
# R5C-17 - Application startup sequencing
# ----------------------------------------------------------------------

def test_startup_sequence():

    import outpostx

    source = inspect.getsource(outpostx.main)

    maintenance_position = source.find(
        "if not process_startup_restore("
    )

    dao_position = source.find(
        "dao = MessageDAO("
    )

    folders_position = source.find(
        "ensure_folders_table_and_roots(dao)"
    )

    window_position = source.find(
        "win = MainWindow("
    )

    require(
        maintenance_position >= 0,
        "Startup maintenance call was not found.",
    )

    require(
        dao_position >= 0,
        "MessageDAO initialization was not found.",
    )

    require(
        folders_position >= 0,
        "Folder initialization was not found.",
    )

    require(
        window_position >= 0,
        "MainWindow initialization was not found.",
    )

    require(
        maintenance_position
        < dao_position
        < folders_position
        < window_position,
        "Incorrect application startup sequence.",
    )

    maintenance_block = source[
        maintenance_position:dao_position
    ]

    require(
        "sys.exit(1)" in maintenance_block,
        "Startup termination safeguard was not found.",
    )


# ----------------------------------------------------------------------
# R5D-08 - Configuration preservation
# ----------------------------------------------------------------------

def test_configuration_preservation(case_dir):

    paths = make_test_paths(case_dir)
    config = make_test_config(paths)

    additional_settings = {
        "SendReceive/slotMinutes": "00,15,30,45",
        "SendReceive/soundFilePath": "test_sound.wav",
        "SendReceive/printReceived": True,
        "SendReceive/printReceivedCopies": 2,
        "SendReceive/printSent": True,
        "SendReceive/printSentCopies": 3,
        "SendReceive/printReceipts": True,
        "SendReceive/printPlainHeaders": True,
        "Backup/last_directory": "test_backup_directory",
        "Test/unrelated_setting": "preserve this value",
    }

    for key, value in additional_settings.items():

        config.settings.setValue(key, value)

    config.settings.sync()

    before = {
        key: config.settings.value(key)
        for key in config.settings.allKeys()
    }

    # Persist Manual Send/Receive mode.

    dm._persist_manual_send_receive(config)

    # Read the resulting configuration.

    settings = QtCore.QSettings(
        str(paths.data_dir / "test_settings.ini"),
        QtCore.QSettings.Format.IniFormat,
    )

    settings.sync()

    require(
        settings.status()
        == QtCore.QSettings.Status.NoError,
        "Could not read persisted configuration.",
    )

    after = {
        key: settings.value(key)
        for key in settings.allKeys()
    }

    # Only Send/Receive mode should have changed.

    expected = dict(before)
    expected["SendReceive/mode"] = "manual"

    require(
        after == expected,
        "Unexpected configuration changes were detected.",
    )

    config.set.assert_called_once_with(
        "SendReceive/mode",
        "manual",
    )

    verify_manual_configuration(paths)


# ----------------------------------------------------------------------
# R5D-09 through R5D-12 - Application completion failures
# ----------------------------------------------------------------------

def test_completion_failure(
    reference,
    case_dir,
    failure_type,
):

    paths, db_path = make_completed_restore(
        reference,
        case_dir,
    )

    config = make_test_config(paths)

    # --------------------------------------------------------------
    # Record protected files before startup processing.
    # --------------------------------------------------------------

    protected_files = [
        db_path,
        paths.data_dir / "selected_backup.db",
        paths.restore_dir / "pending_restore.db",
        paths.restore_dir / "pending_restore.json",
    ]

    protected_files.extend(
        paths.backup_dir.glob("*.db")
    )

    original_hashes = {
        path: file_hash(path)
        for path in protected_files
    }

    # --------------------------------------------------------------
    # Configure the requested failure condition.
    # --------------------------------------------------------------

    validation_error = None
    cleanup_error = None

    if failure_type == "PERSISTENCE":

        # Simulate QSettings reporting an unsuccessful sync.

        config.settings = Mock()
        config.settings.status.return_value = (
            QtCore.QSettings.Status.AccessError
        )

        config.set.side_effect = None
        config.get.side_effect = None

        expected_text = (
            "could not confirm that Manual "
            "Send/Receive mode was saved"
        )

        expected_log = (
            "Manual Send/Receive persistence failed:"
        )

    elif failure_type == "READBACK":

        # Simulate a successful write followed by an
        # unexpected configuration readback value.

        config.get.side_effect = None
        config.get.return_value = "every_n_minutes"

        expected_text = (
            "Manual Send/Receive mode could not be confirmed."
        )

        expected_log = (
            "Manual Send/Receive persistence failed:"
        )

    elif failure_type == "CLEANUP":

        cleanup_error = RestoreError(
            "Simulated staging cleanup failure."
        )

        expected_text = (
            "could not complete restoration staging cleanup"
        )

        expected_log = (
            "Startup restoration cleanup failed:"
        )

    elif failure_type == "VALIDATION":

        validation_error = RestoreError(
            "Simulated operational database validation failure."
        )

        expected_text = (
            "could not validate the current operational database"
        )

        expected_log = (
            "Operational database validation failed:"
        )

    else:

        raise AssertionError(
            f"Unsupported completion failure: {failure_type}"
        )

    # --------------------------------------------------------------
    # Exercise application startup processing.
    # --------------------------------------------------------------

    with (
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
        patch.object(dm, "execute_pending_restore") as execute,
        patch.object(
            dm,
            "validate_restore_compatibility",
            wraps=dm.validate_restore_compatibility,
            side_effect=validation_error,
        ) as validation,
        patch.object(
            dm,
            "cleanup_pending_restore",
            wraps=dm.cleanup_pending_restore,
            side_effect=cleanup_error,
        ) as cleanup,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is False,
            "Startup was incorrectly permitted after failure.",
        )

        execute.assert_not_called()

        validation.assert_called_once_with(db_path)

        text = dialog_text(dialogs.critical)

        require(
            expected_text in text,
            "Incorrect completion failure notification.",
        )

        verify_failure_notification(text, paths)

        dialogs.warning.assert_not_called()
        dialogs.information.assert_not_called()

        if failure_type == "CLEANUP":

            cleanup.assert_called_once_with(
                restore_dir=paths.restore_dir,
                logs_dir=paths.logs_dir,
            )

        else:

            cleanup.assert_not_called()

    # --------------------------------------------------------------
    # Verify configuration behavior.
    # --------------------------------------------------------------

    if failure_type == "VALIDATION":

        require(
            not config.mock_calls,
            "Configuration was accessed after validation failure.",
        )

        require(
            config.settings.value("SendReceive/mode")
            == "every_n_minutes",
            "Send/Receive mode was unexpectedly changed.",
        )

    else:

        config.set.assert_called_once_with(
            "SendReceive/mode",
            "manual",
        )

    if failure_type == "PERSISTENCE":

        config.settings.sync.assert_called_once()
        config.get.assert_not_called()

    elif failure_type == "READBACK":

        config.get.assert_called_once_with(
            "SendReceive/mode"
        )

    elif failure_type == "CLEANUP":

        verify_manual_configuration(paths)

    # --------------------------------------------------------------
    # Verify restoration and database protection.
    # --------------------------------------------------------------

    require(
        inspect_pending_restore(paths.restore_dir)
        == "COMPLETED",
        "COMPLETED restoration state was not retained.",
    )

    for path, original_hash in original_hashes.items():

        require(
            path.is_file(),
            f"Protected file was removed: {path.name}",
        )

        require(
            file_hash(path) == original_hash,
            f"Protected file was modified: {path.name}",
        )

    # --------------------------------------------------------------
    # Verify maintenance logging.
    # --------------------------------------------------------------

    log_text = read_log(paths)

    require(
        expected_log in log_text,
        "Completion failure was not logged.",
    )

    require(
        "Restoration staging cleanup completed successfully."
        not in log_text,
        "Cleanup was incorrectly reported as successful.",
    )

    persistence_message = (
        "Manual Send/Receive mode successfully persisted."
    )

    if failure_type == "CLEANUP":

        require(
            persistence_message in log_text,
            "Successful configuration persistence was not logged.",
        )

        require(
            log_text.find(persistence_message)
            < log_text.find(expected_log),
            "Cleanup failure occurred before persistence.",
        )

    else:

        require(
            persistence_message not in log_text,
            "Configuration persistence was incorrectly confirmed.",
        )

# ----------------------------------------------------------------------
# R5D-13 - Restart following successful restoration completion
# ----------------------------------------------------------------------

def test_restart_after_completion(reference, case_dir):

    paths, db_path = make_completed_restore(
        reference,
        case_dir,
    )

    config = make_test_config(paths)

    # --------------------------------------------------------------
    # Complete the pending restoration.
    # --------------------------------------------------------------

    with patch.object(
        dm.QtWidgets,
        "QMessageBox",
    ) as dialogs:

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is True,
            "Initial restoration completion failed.",
        )

        dialogs.information.assert_called_once()
        dialogs.critical.assert_not_called()
        dialogs.warning.assert_not_called()

    require(
        inspect_pending_restore(paths.restore_dir)
        is None,
        "Restoration staging was not cleaned up.",
    )

    verify_manual_configuration(paths)

    # --------------------------------------------------------------
    # Record the completed application state.
    # --------------------------------------------------------------

    protected_files = [
        db_path,
        paths.data_dir / "selected_backup.db",
        paths.data_dir / "test_settings.ini",
        paths.logs_dir / "database_maintenance.log",
    ]

    protected_files.extend(
        paths.backup_dir.glob("*.db")
    )

    original_hashes = {
        path: file_hash(path)
        for path in protected_files
    }

    # --------------------------------------------------------------
    # Simulate the next application startup.
    # --------------------------------------------------------------

    restart_config = Mock()

    with (
        patch.object(dm.QtWidgets, "QMessageBox") as dialogs,
        patch.object(dm, "execute_pending_restore") as execute,
        patch.object(
            dm,
            "validate_restore_compatibility",
        ) as validation,
        patch.object(
            dm,
            "cleanup_pending_restore",
        ) as cleanup,
    ):

        result = dm.process_startup_restore(
            db_path,
            paths,
            restart_config,
        )

        require(
            result is True,
            "Normal startup was not permitted after restoration.",
        )

        execute.assert_not_called()
        validation.assert_not_called()
        cleanup.assert_not_called()

        dialogs.information.assert_not_called()
        dialogs.warning.assert_not_called()
        dialogs.critical.assert_not_called()

    require(
        not restart_config.mock_calls,
        "Configuration was accessed during normal startup.",
    )

    require(
        inspect_pending_restore(paths.restore_dir)
        is None,
        "Restoration staging was unexpectedly recreated.",
    )

    # --------------------------------------------------------------
    # Verify that normal startup changed nothing.
    # --------------------------------------------------------------

    for path, original_hash in original_hashes.items():

        require(
            path.is_file(),
            f"Protected file was removed: {path.name}",
        )

        require(
            file_hash(path) == original_hash,
            f"Protected file was modified: {path.name}",
        )

    verify_manual_configuration(paths)


# ----------------------------------------------------------------------
# R5E-01 through R5E-06 - Interrupted restoration processing
# ----------------------------------------------------------------------

def test_interrupted_restoration(
    reference,
    case_dir,
    scenario,
):

    paths, db_path = make_interrupted_restore(
        reference,
        case_dir,
    )

    config = make_test_config(paths)

    # --------------------------------------------------------------
    # Record protected files.
    # --------------------------------------------------------------

    protected_files = [
        paths.data_dir / "selected_backup.db",
    ]

    protected_files.extend(
        paths.backup_dir.glob("*.db")
    )

    protected_hashes = {
        path: file_hash(path)
        for path in protected_files
    }

    operational_hash = file_hash(db_path)

    staged_db = (
        paths.restore_dir / "pending_restore.db"
    )

    manifest = (
        paths.restore_dir / "pending_restore.json"
    )

    staged_hash = file_hash(staged_db)
    manifest_hash = file_hash(manifest)

    # --------------------------------------------------------------
    # Configure operator decisions and failure conditions.
    # --------------------------------------------------------------

    first_action = "AUTHORIZE"
    second_action = "AUTHORIZE"

    validation_error = None
    acceptance_error = None

    expected_result = False
    expected_state = "RESTORING"
    expected_text = None

    if scenario == "DECLINE_VALIDATION":

        first_action = "EXIT"

        expected_log = (
            "Operator declined current database validation."
        )

    elif scenario == "VALIDATION_FAILURE":

        validation_error = RestoreError(
            "Simulated interrupted restoration validation failure."
        )

        expected_text = (
            "could not validate the current operational database"
        )

        expected_log = (
            "Interrupted restoration validation failed:"
        )

    elif scenario == "DECLINE_ACCEPTANCE":

        second_action = "EXIT"

        expected_log = (
            "Operator declined current database acceptance."
        )

    elif scenario == "SUCCESS":

        expected_result = True
        expected_state = None

        expected_log = (
            "Restoration staging cleanup completed successfully."
        )

    elif scenario == "ACCEPTANCE_FAILURE":

        acceptance_error = RestoreError(
            "Simulated database acceptance failure."
        )

        expected_text = (
            "could not complete acceptance of "
            "the current operational database"
        )

        expected_log = (
            "Startup database acceptance failed:"
        )

    elif scenario == "COMPLETION_FAILURE":

        # Simulate a configuration persistence failure
        # after successful database acceptance.

        config.set.side_effect = OSError(
            "Simulated configuration write failure."
        )

        expected_state = "ACCEPTED"

        expected_text = (
            "could not confirm that Manual "
            "Send/Receive mode was saved"
        )

        expected_log = (
            "Manual Send/Receive persistence failed:"
        )

    else:

        raise AssertionError(
            f"Unsupported interrupted restoration scenario: "
            f"{scenario}"
        )

    first_dialog, first_authorize, first_exit = (
        make_decision_dialog(first_action)
    )

    second_dialog, second_authorize, second_exit = (
        make_decision_dialog(second_action)
    )

    # --------------------------------------------------------------
    # Exercise the actual application startup coordinator.
    # --------------------------------------------------------------

    with (
        patch.object(
            dm.QtWidgets,
            "QMessageBox",
        ) as dialogs,
        patch.object(
            dm,
            "execute_pending_restore",
        ) as execute,
        patch.object(
            dm,
            "validate_restore_compatibility",
            wraps=dm.validate_restore_compatibility,
            side_effect=validation_error,
        ) as validation,
        patch.object(
            dm,
            "accept_current_database",
            wraps=dm.accept_current_database,
            side_effect=acceptance_error,
        ) as acceptance,
        patch.object(
            dm,
            "cleanup_pending_restore",
            wraps=dm.cleanup_pending_restore,
        ) as cleanup,
    ):

        dialogs.side_effect = [
            first_dialog,
            second_dialog,
        ]

        result = dm.process_startup_restore(
            db_path,
            paths,
            config,
        )

        require(
            result is expected_result,
            f"Incorrect startup result for {scenario}.",
        )

        # Interrupted restoration processing must
        # never execute another database replacement.

        execute.assert_not_called()

        # Verify the first operator decision dialog.

        first_dialog.setDefaultButton.assert_called_once_with(
            first_exit
        )

        first_dialog.setEscapeButton.assert_called_once_with(
            first_exit
        )

        first_dialog.exec.assert_called_once()

        if scenario == "DECLINE_VALIDATION":

            validation.assert_not_called()

        else:

            validation.assert_called_once_with(db_path)

        # Determine whether the second dialog was expected.

        second_dialog_expected = scenario not in (
            "DECLINE_VALIDATION",
            "VALIDATION_FAILURE",
        )

        if second_dialog_expected:

            require(
                dialogs.call_count == 2,
                "Expected two operator decision dialogs.",
            )

            second_dialog.setDefaultButton.assert_called_once_with(
                second_exit
            )

            second_dialog.setEscapeButton.assert_called_once_with(
                second_exit
            )

            second_dialog.exec.assert_called_once()

        else:

            require(
                dialogs.call_count == 1,
                "Unexpected second operator decision dialog.",
            )

            second_dialog.exec.assert_not_called()

        # Verify database acceptance authorization.

        acceptance_expected = scenario in (
            "SUCCESS",
            "ACCEPTANCE_FAILURE",
            "COMPLETION_FAILURE",
        )

        if acceptance_expected:

            acceptance.assert_called_once_with(
                operational_db_path=db_path,
                restore_dir=paths.restore_dir,
                logs_dir=paths.logs_dir,
            )

        else:

            acceptance.assert_not_called()

        # Verify progress notification sequence.

        expected_progress = []

        if scenario != "DECLINE_VALIDATION":

            expected_progress.append(
                "Validating the current OutpostX database..."
            )

        if acceptance_expected:

            expected_progress.append(
                "Accepting the current OutpostX database..."
            )

        actual_progress = [
            call.args[0]
            for call in dm._maintenance_progress.call_args_list
        ]

        require(
            actual_progress == expected_progress,
            f"Incorrect progress notifications for {scenario}.",
        )

        # Verify application completion.

        if scenario == "SUCCESS":

            cleanup.assert_called_once_with(
                restore_dir=paths.restore_dir,
                logs_dir=paths.logs_dir,
            )

            text = dialog_text(dialogs.information)

            require(
                "successfully accepted for continued use"
                in text,
                "Database acceptance was not reported.",
            )

            require(
                "Completion of the originally requested "
                "restoration was not confirmed."
                in text,
                "Unconfirmed restoration status was not reported.",
            )

            require(
                "No additional database replacement was performed."
                in text,
                "Database replacement status was not reported.",
            )

            verify_success_notification(text, paths)

            require(
                "Refer to the backup folder for any available "
                "backup and recovery files." in text,
                "Recovery folder information was not reported.",
            )

            require(
                "Database restoration completed successfully."
                not in text,
                "Acceptance incorrectly reported restoration success.",
            )

            dialogs.critical.assert_not_called()

        else:

            cleanup.assert_not_called()
            dialogs.information.assert_not_called()

            if expected_text is not None:

                text = dialog_text(dialogs.critical)

                require(
                    expected_text in text,
                    "Incorrect failure notification.",
                )

                verify_failure_notification(text, paths)

            else:

                dialogs.critical.assert_not_called()

        dialogs.warning.assert_not_called()

    # --------------------------------------------------------------
    # Verify persistent restoration state.
    # --------------------------------------------------------------

    require(
        inspect_pending_restore(paths.restore_dir)
        == expected_state,
        f"Incorrect restoration state for {scenario}.",
    )

    if scenario == "SUCCESS":

        require(
            not staged_db.exists(),
            "Staged database was not removed.",
        )

        require(
            not manifest.exists(),
            "Restoration manifest was not removed.",
        )

        verify_manual_configuration(paths)

        config.set.assert_called_once_with(
            "SendReceive/mode",
            "manual",
        )

    else:

        require(
            staged_db.is_file(),
            "Staged database was not retained.",
        )

        require(
            file_hash(staged_db) == staged_hash,
            "Staged database was unexpectedly modified.",
        )

        require(
            manifest.is_file(),
            "Restoration manifest was not retained.",
        )

        if expected_state == "RESTORING":

            require(
                file_hash(manifest) == manifest_hash,
                "RESTORING manifest was unexpectedly modified.",
            )

        if scenario == "COMPLETION_FAILURE":

            config.set.assert_called_once_with(
                "SendReceive/mode",
                "manual",
            )

        else:

            require(
                not config.mock_calls,
                "Configuration was unexpectedly accessed.",
            )

        require(
            config.settings.value("SendReceive/mode")
            == "every_n_minutes",
            "Send/Receive mode was unexpectedly changed.",
        )

    # --------------------------------------------------------------
    # Verify database and backup protection.
    # --------------------------------------------------------------

    for path, original_hash in protected_hashes.items():

        require(
            path.is_file(),
            f"Protected file was removed: {path.name}",
        )

        require(
            file_hash(path) == original_hash,
            f"Protected file was modified: {path.name}",
        )

    require(
        set(paths.backup_dir.glob("*.db"))
        == set(protected_hashes) - {
            paths.data_dir / "selected_backup.db"
        },
        "Unexpected backup files were created or removed.",
    )

    if scenario in (
        "SUCCESS",
        "COMPLETION_FAILURE",
    ):

        # Acceptance may legitimately clear stale
        # message locks in the operational database.

        validate_restore_compatibility(db_path)

    else:

        require(
            file_hash(db_path) == operational_hash,
            "Operational database was unexpectedly modified.",
        )

    # --------------------------------------------------------------
    # Verify maintenance logging.
    # --------------------------------------------------------------

    log_text = read_log(paths)

    require(
        expected_log in log_text,
        "Expected restoration outcome was not logged.",
    )

    if scenario in (
        "SUCCESS",
        "COMPLETION_FAILURE",
    ):

        require(
            "Restoration state recorded: ACCEPTED"
            in log_text,
            "Database acceptance was not logged.",
        )

    if scenario == "SUCCESS":

        messages = (
            "Operator authorized current database validation.",
            "Current operational database successfully validated.",
            "Operator authorized current database acceptance.",
            "Restoration state recorded: ACCEPTED",
            "Manual Send/Receive mode successfully persisted.",
            "Restoration staging cleanup completed successfully.",
        )

        position = -1

        for message in messages:

            next_position = log_text.find(
                message,
                position + 1,
            )

            require(
                next_position > position,
                f"Missing or out-of-order log entry: {message}",
            )

            position = next_position

    else:

        require(
            "Restoration staging cleanup completed successfully."
            not in log_text,
            "Cleanup was incorrectly reported as successful.",
        )


# ----------------------------------------------------------------------
# R5E-07 - Dialog dismissal protection
# ----------------------------------------------------------------------

def test_interrupted_dialog_dismissal(
    reference,
    case_dir,
):

    case_dir.mkdir()

    # Test dismissal independently at both decision points.

    for dismiss_at in ("VALIDATION", "ACCEPTANCE"):

        paths, db_path = make_interrupted_restore(
            reference,
            case_dir / dismiss_at,
        )

        config = make_test_config(paths)

        protected_files = [
            db_path,
            paths.data_dir / "selected_backup.db",
            paths.restore_dir / "pending_restore.db",
            paths.restore_dir / "pending_restore.json",
        ]

        protected_files.extend(
            paths.backup_dir.glob("*.db")
        )

        original_hashes = {
            path: file_hash(path)
            for path in protected_files
        }

        first_action = (
            "DISMISS"
            if dismiss_at == "VALIDATION"
            else "AUTHORIZE"
        )

        first_dialog, _, _ = make_decision_dialog(
            first_action
        )

        second_dialog, _, _ = make_decision_dialog(
            "DISMISS"
        )

        with (
            patch.object(
                dm.QtWidgets,
                "QMessageBox",
            ) as dialogs,
            patch.object(
                dm,
                "execute_pending_restore",
            ) as execute,
            patch.object(
                dm,
                "validate_restore_compatibility",
                wraps=dm.validate_restore_compatibility,
            ) as validation,
            patch.object(
                dm,
                "accept_current_database",
            ) as acceptance,
            patch.object(
                dm,
                "cleanup_pending_restore",
            ) as cleanup,
        ):

            dialogs.side_effect = [
                first_dialog,
                second_dialog,
            ]

            result = dm.process_startup_restore(
                db_path,
                paths,
                config,
            )

            require(
                result is False,
                f"Startup permitted after {dismiss_at} dismissal.",
            )

            execute.assert_not_called()
            acceptance.assert_not_called()
            cleanup.assert_not_called()

            if dismiss_at == "VALIDATION":

                validation.assert_not_called()
                second_dialog.exec.assert_not_called()

                expected_log = (
                    "Operator declined current database validation."
                )

            else:

                validation.assert_called_once_with(db_path)
                second_dialog.exec.assert_called_once()

                expected_log = (
                    "Operator declined current database acceptance."
                )

            dialogs.critical.assert_not_called()
            dialogs.warning.assert_not_called()
            dialogs.information.assert_not_called()

        require(
            not config.mock_calls,
            "Configuration was unexpectedly accessed.",
        )

        require(
            inspect_pending_restore(paths.restore_dir)
            == "RESTORING",
            "RESTORING state was not retained.",
        )

        for path, original_hash in original_hashes.items():

            require(
                path.is_file(),
                f"Protected file was removed: {path.name}",
            )

            require(
                file_hash(path) == original_hash,
                f"Protected file was modified: {path.name}",
            )

        require(
            expected_log in read_log(paths),
            "Dialog dismissal was not logged.",
        )


# ----------------------------------------------------------------------
# Program entry point
# ----------------------------------------------------------------------

def main():

    print("=" * 70)
    print("OutpostX Database Maintenance Application Tests")
    print("ER #212 - R5F-4")
    print("=" * 70)

    if len(sys.argv) != 2:

        print(
            "Usage: python test_database_maintenance.py "
            "<reference_database>"
        )

        return 1

    reference = Path(
        sys.argv[1]
    ).expanduser().resolve()

    print(f"Reference database: {reference}")
    print()

    try:

        validate_restore_compatibility(reference)

        reference_hash = file_hash(reference)

        with TemporaryDirectory(
            prefix="outpostx-maintenance-ui-"
        ) as temp_dir:

            root = Path(temp_dir).resolve()

            run_test(
                "R5C-08 Normal startup",
                lambda: test_normal_startup(
                    root / "R5C-08"
                ),
            )

            run_test(
                "R5C-09 Successful staged restoration",
                lambda: test_successful_restoration(
                    reference,
                    root / "R5C-09",
                ),
            )

            run_test(
                "R5C-10 Invalid pending manifest",
                lambda: test_invalid_manifest(
                    root / "R5C-10"
                ),
            )

            for test_id, state in (
                ("R5C-12", "COMPLETED"),
                ("R5C-13", "ACCEPTED"),
            ):

                run_test(
                    f"{test_id} {state} startup completion",
                    lambda tid=test_id, s=state:
                        test_terminal_state(
                            reference,
                            root / tid,
                            s,
                        ),
                )

            for test_id, failure_type in (
                ("R5C-14", "RECOVERED"),
                ("R5C-15", "RECOVERY_FAILED"),
                ("R5C-16", "GENERAL"),
            ):

                run_test(
                    f"{test_id} Restoration failure: "
                    f"{failure_type}",
                    lambda tid=test_id, ft=failure_type:
                        test_restoration_failure(
                            root / tid,
                            ft,
                        ),
                )

            run_test(
                "R5C-17 Application startup sequencing",
                test_startup_sequence,
            )

            run_test(
                "R5D-08 Configuration preservation",
                lambda: test_configuration_preservation(
                    root / "R5D-08"
                ),
            )

            for test_id, failure_type, description in (
                (
                    "R5D-09",
                    "PERSISTENCE",
                    "QSettings persistence failure",
                ),
                (
                    "R5D-10",
                    "READBACK",
                    "Configuration readback mismatch",
                ),
                (
                    "R5D-11",
                    "CLEANUP",
                    "Staging cleanup failure",
                ),
                (
                    "R5D-12",
                    "VALIDATION",
                    "Operational database validation failure",
                ),
            ):

                run_test(
                    f"{test_id} {description}",
                    lambda tid=test_id, ft=failure_type:
                        test_completion_failure(
                            reference,
                            root / tid,
                            ft,
                        ),
                )

            run_test(
                "R5D-13 Restart following successful completion",
                lambda: test_restart_after_completion(
                    reference,
                    root / "R5D-13",
                ),
            )

            for test_id, scenario, description in (
                (
                    "R5E-01",
                    "DECLINE_VALIDATION",
                    "Operator declines validation",
                ),
                (
                    "R5E-02",
                    "VALIDATION_FAILURE",
                    "Interrupted restoration validation failure",
                ),
                (
                    "R5E-03",
                    "DECLINE_ACCEPTANCE",
                    "Operator declines acceptance",
                ),
                (
                    "R5E-04",
                    "SUCCESS",
                    "Successful current database acceptance",
                ),
                (
                    "R5E-05",
                    "ACCEPTANCE_FAILURE",
                    "Database acceptance failure",
                ),
                (
                    "R5E-06",
                    "COMPLETION_FAILURE",
                    "Application completion failure after acceptance",
                ),
            ):

                run_test(
                    f"{test_id} {description}",
                    lambda tid=test_id, s=scenario:
                        test_interrupted_restoration(
                            reference,
                            root / tid,
                            s,
                        ),
                )

            run_test(
                "R5E-07 Dialog dismissal protection",
                lambda: test_interrupted_dialog_dismissal(
                    reference,
                    root / "R5E-07",
                ),
            )

            for test_id, scenario, description in (
                (
                    "R5F-01",
                    "MISSING",
                    "Missing database restoration notification",
                ),
                (
                    "R5F-02",
                    "DAMAGED",
                    "Damaged database restoration notification",
                ),
            ):

                run_test(
                    f"{test_id} {description}",
                    lambda tid=test_id, s=scenario:
                        test_restore_recovery_notification(
                            reference,
                            root / tid,
                            s,
                        ),
                )

        require(
            file_hash(reference) == reference_hash,
            "Reference database was modified.",
        )

        print()
        print("Reference database unchanged.")

    except Exception as exc:

        print()
        print(f"TEST SETUP OR PROTECTION FAILURE: {exc}")

        return 1

    print()
    print("=" * 70)
    print(f"PASS: {PASS_COUNT}")
    print(f"FAIL: {FAIL_COUNT}")
    print("=" * 70)

    return 0 if FAIL_COUNT == 0 else 1


if __name__ == "__main__":

    sys.exit(main())
    