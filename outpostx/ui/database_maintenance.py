# CREATED: 12/27/2026
# ER #212 - Database Backup and Restore

"""
Application-level database maintenance coordination.

Processes pending database restoration activity before
normal OutpostX database initialization.

Database operations are delegated to the database
maintenance services.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path

from PySide6 import QtCore, QtWidgets

from app_config import AppConfig
from services.app_paths import AppPaths
from services.database_maintenance_log import write_maintenance_log
from services.restore_service import (
    RestoreError,
    RestoreRecoveredError,
    RestoreRecoveryFailedError,
    inspect_pending_restore,
    execute_pending_restore,
    cleanup_pending_restore,
    validate_restore_compatibility,
    accept_current_database,
)
from services.send_receive_settings import AutomationMode


# ----------------------------------------------------------------------
# Startup database restoration
# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
# R5F - Database maintenance progress notification
# ----------------------------------------------------------------------

class _MaintenanceProgressDialog(QtWidgets.QDialog):

    def __init__(self, message: str):

        super().__init__()

        self.setWindowTitle(
            "OutpostX - Database Restoration"
        )

        self.setWindowModality(
            QtCore.Qt.WindowModality.ApplicationModal
        )

        self.setWindowFlag(
            QtCore.Qt.WindowType.WindowCloseButtonHint,
            False,
        )

        self.setWindowFlag(
            QtCore.Qt.WindowType.WindowContextHelpButtonHint,
            False,
        )

        layout = QtWidgets.QVBoxLayout(self)

        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(15)

        message_label = QtWidgets.QLabel(message)
        message_label.setWordWrap(True)

        layout.addWidget(message_label)

        progress_bar = QtWidgets.QProgressBar()

        progress_bar.setRange(0, 0)
        progress_bar.setTextVisible(False)

        layout.addWidget(progress_bar)

        instruction_label = QtWidgets.QLabel(
            "Please wait.\n"
            "Do not close OutpostX or turn off your computer."
        )

        instruction_label.setWordWrap(True)

        layout.addWidget(instruction_label)

        self.setMinimumWidth(420)

    def reject(self):

        # Do not permit dismissal using Escape.

        pass

    def closeEvent(self, event):

        # Do not permit operator-initiated closure.

        event.ignore()


@contextmanager
def _maintenance_progress(message: str):
    """
    Display a non-cancellable database maintenance notification.

    Database processing remains synchronous.

    The notification is dismissed when processing finishes,
    including when an exception is raised.
    """

    dialog = _MaintenanceProgressDialog(message)

    dialog.show()

    try:

        # Allow Qt to display the notification before
        # beginning synchronous database processing.

        QtWidgets.QApplication.processEvents()

        yield

    finally:

        dialog.hide()
        dialog.deleteLater()


# ----------------------------------------------------------------------
# R5F - Database maintenance notification details
# ----------------------------------------------------------------------

def _maintenance_failure_details(app_paths: AppPaths) -> str:
    """
    Identify database maintenance and diagnostic file locations.
    """

    return (
        f"OutpostX Data Directory:\n"
        f"{app_paths.data_dir}\n\n"
        "Refer to the following folders, as applicable:\n"
        "  backup - Backup and recovery files\n"
        "  restore - Pending restoration files\n"
        "  logs - Database maintenance diagnostic log "
        "(if available)\n\n"
    )

# ----------------------------------------------------------------------
# Post-restoration configuration persistence
# ----------------------------------------------------------------------

def _persist_manual_send_receive(config: AppConfig) -> None:
    """
    Persist Manual Send/Receive mode following database restoration.

    All other Send/Receive preferences remain unchanged.

    Raises RestoreError if persistence cannot be confirmed.
    """

    key = "SendReceive/mode"
    value = AutomationMode.MANUAL.value

    config.set(key, value)

    config.settings.sync()

    if config.settings.status() != QtCore.QSettings.Status.NoError:

        raise RestoreError(
            "Could not persist Manual Send/Receive mode.\n\n"
            f"QSettings status: {config.settings.status()}"
        )

    if config.get(key) != value:

        raise RestoreError(
            "Manual Send/Receive mode could not be confirmed."
        )

# ----------------------------------------------------------------------
# Post-restoration application completion
# ----------------------------------------------------------------------

def _complete_startup_restore(
    app_paths: AppPaths,
    config: AppConfig,
) -> bool:
    """
    Complete application-level restoration processing.

    Manual Send/Receive mode must be persisted before
    restoration staging files are removed.

    Returns True if completion succeeds.
    Returns False if normal startup must stop.
    """

    # Persist Manual Send/Receive mode.

    try:

        _persist_manual_send_receive(config)

    except (RestoreError, OSError, RuntimeError) as exc:

        write_maintenance_log(
            app_paths.logs_dir,
            f"Manual Send/Receive persistence failed: {exc}",
            level=logging.ERROR,
        )

        QtWidgets.QMessageBox.critical(
            None,
            "OutpostX Database Maintenance",
            "Database restoration processing has completed, "
            "but OutpostX could not confirm that Manual "
            "Send/Receive mode was saved.\n\n"
            f"{exc}\n\n"
            "Restoration staging information has been "
            "retained.\n\n"
            f"{_maintenance_failure_details(app_paths)}"
            "OutpostX will now exit.",
        )

        return False

    write_maintenance_log(
        app_paths.logs_dir,
        "Manual Send/Receive mode successfully persisted.",
    )

    # Remove restoration staging files.

    try:

        cleanup_pending_restore(
            restore_dir=app_paths.restore_dir,
            logs_dir=app_paths.logs_dir,
        )

    except RestoreError as exc:

        write_maintenance_log(
            app_paths.logs_dir,
            f"Startup restoration cleanup failed: {exc}",
            level=logging.ERROR,
        )

        QtWidgets.QMessageBox.critical(
            None,
            "OutpostX Database Maintenance",
            "Database restoration processing has completed "
            "and Manual Send/Receive mode has been saved.\n\n"
            "However, OutpostX could not complete "
            "restoration staging cleanup.\n\n"
            f"{exc}\n\n"
            f"{_maintenance_failure_details(app_paths)}"
            "OutpostX will now exit.",
        )

        return False

    return True


# ----------------------------------------------------------------------
# R5E - Interrupted restoration processing
# ----------------------------------------------------------------------

def _process_interrupted_restore(
    db_path: Path,
    app_paths: AppPaths,
    config: AppConfig,
) -> bool:
    """
    Process an interrupted database restoration.

    Obtain explicit operator authorization before validating
    and accepting the current operational database.

    No additional database replacement is performed.

    Returns True if normal startup may continue.
    Returns False if startup must stop.
    """

    write_maintenance_log(
        app_paths.logs_dir,
        "Interrupted database restoration detected at startup.",
        level=logging.WARNING,
    )

    # --------------------------------------------------------------
    # Obtain authorization to validate the current database.
    # --------------------------------------------------------------

    dialog = QtWidgets.QMessageBox()

    dialog.setWindowTitle(
        "OutpostX - Interrupted Database Restoration"
    )

    dialog.setIcon(
        QtWidgets.QMessageBox.Icon.Warning
    )

    dialog.setText(
        "A previous database restoration was started "
        "but was not confirmed complete.\n\n"
        "Your current database may still be usable.\n\n"
        "OutpostX can validate the current database "
        "without performing another database replacement.\n\n"
        "Available backup and recovery files have been retained."
    )

    validate_button = dialog.addButton(
        "Validate Current Database",
        QtWidgets.QMessageBox.ButtonRole.AcceptRole,
    )

    exit_button = dialog.addButton(
        "Exit OutpostX",
        QtWidgets.QMessageBox.ButtonRole.RejectRole,
    )

    dialog.setDefaultButton(exit_button)
    dialog.setEscapeButton(exit_button)

    dialog.exec()

    if dialog.clickedButton() is not validate_button:

        write_maintenance_log(
            app_paths.logs_dir,
            "Operator declined current database validation.",
        )

        return False

    write_maintenance_log(
        app_paths.logs_dir,
        "Operator authorized current database validation.",
    )

    # --------------------------------------------------------------
    # Validate the current operational database.
    # --------------------------------------------------------------

    try:

        with _maintenance_progress(
            "Validating the current OutpostX database..."
        ):

            validate_restore_compatibility(db_path)

    except RestoreError as exc:

        write_maintenance_log(
            app_paths.logs_dir,
            f"Interrupted restoration validation failed: {exc}",
            level=logging.ERROR,
        )

        QtWidgets.QMessageBox.critical(
            None,
            "OutpostX - Database Restoration Requires Attention",
            "OutpostX could not validate the current "
            "operational database.\n\n"
            "This condition does not necessarily indicate "
            "that your messages or configuration settings "
            "have been lost.\n\n"
            "Available backup and recovery files have "
            "been retained.\n\n"
            "To protect your data, OutpostX will not attempt "
            "any further database replacement.\n\n"
            f"{exc}\n\n"
            f"{_maintenance_failure_details(app_paths)}"
            "OutpostX will now exit.",
        )

        return False

    write_maintenance_log(
        app_paths.logs_dir,
        "Current operational database successfully validated.",
    )

    # --------------------------------------------------------------
    # Obtain explicit authorization to accept the database.
    # --------------------------------------------------------------

    dialog = QtWidgets.QMessageBox()

    dialog.setWindowTitle(
        "OutpostX - Database Validation Successful"
    )

    dialog.setIcon(
        QtWidgets.QMessageBox.Icon.Information
    )

    dialog.setText(
        "The current operational database has passed "
        "validation and can be accepted for continued use.\n\n"
        "However, OutpostX cannot confirm that the "
        "originally requested restoration was "
        "successfully completed.\n\n"
        "Accepting the current database will allow "
        "OutpostX to resume normal operation with "
        "Send/Receive mode set to Manual.\n\n"
        "No additional database replacement will be performed."
    )

    accept_button = dialog.addButton(
        "Accept Current Database",
        QtWidgets.QMessageBox.ButtonRole.AcceptRole,
    )

    exit_button = dialog.addButton(
        "Exit OutpostX",
        QtWidgets.QMessageBox.ButtonRole.RejectRole,
    )

    dialog.setDefaultButton(exit_button)
    dialog.setEscapeButton(exit_button)

    dialog.exec()

    if dialog.clickedButton() is not accept_button:

        write_maintenance_log(
            app_paths.logs_dir,
            "Operator declined current database acceptance.",
        )

        return False

    write_maintenance_log(
        app_paths.logs_dir,
        "Operator authorized current database acceptance.",
    )

    # --------------------------------------------------------------
    # Accept the current operational database.
    # --------------------------------------------------------------

    try:

        with _maintenance_progress(
            "Accepting the current OutpostX database..."
        ):

            accept_current_database(
                operational_db_path=db_path,
                restore_dir=app_paths.restore_dir,
                logs_dir=app_paths.logs_dir,
            )

    except RestoreError as exc:

        write_maintenance_log(
            app_paths.logs_dir,
            f"Startup database acceptance failed: {exc}",
            level=logging.ERROR,
        )

        QtWidgets.QMessageBox.critical(
            None,
            "OutpostX - Database Restoration Requires Attention",
            "OutpostX could not complete acceptance of "
            "the current operational database.\n\n"
            "OutpostX cannot confirm that the database "
            "is ready for continued use.\n\n"
            "No additional database replacement has "
            "been attempted.\n\n"
            "Restoration staging information and available "
            "backup and recovery files have been retained.\n\n"
            f"{exc}\n\n"
            f"{_maintenance_failure_details(app_paths)}"
            "OutpostX will now exit.",
        )

        return False

    # --------------------------------------------------------------
    # Complete application-level restoration processing.
    # --------------------------------------------------------------

    if not _complete_startup_restore(
        app_paths,
        config,
    ):
        return False

    # --------------------------------------------------------------
    # Notify the operator and permit normal startup.
    # --------------------------------------------------------------

    QtWidgets.QMessageBox.information(
        None,
        "OutpostX - Database Accepted",
        "The current operational database has been "
        "successfully accepted for continued use.\n\n"
        "Completion of the originally requested "
        "restoration was not confirmed.\n\n"
        "No additional database replacement was performed.\n\n"
        f"OutpostX Data Directory:\n"
        f"{app_paths.data_dir}\n\n"
        "Refer to the backup folder for any available "
        "backup and recovery files.\n\n"
        "Send/Receive mode has been set to Manual.\n\n"
        "Before resuming automatic Send/Receive operation, "
        "review your messages, queued outbound messages, "
        "and active Station, Tactical, BBS and Interface "
        "settings.\n\n"
        "OutpostX will now continue normal startup.",
    )

    return True


def process_startup_restore(
    db_path: Path,
    app_paths: AppPaths,
    config: AppConfig,
) -> bool:
    """
    Process pending database restoration activity before
    normal application database initialization.

    Returns:
        True:  Normal OutpostX startup may continue.
        False: OutpostX startup must stop.
    """

    # --------------------------------------------------------------
    # Inspect for pending restoration activity.
    # --------------------------------------------------------------

    try:

        state = inspect_pending_restore(
            app_paths.restore_dir
        )

    except RestoreError as exc:

        write_maintenance_log(
            app_paths.logs_dir,
            f"Startup restoration inspection failed: {exc}",
            level=logging.ERROR,
        )

        QtWidgets.QMessageBox.critical(
            None,
            "OutpostX Database Maintenance",
            "OutpostX could not inspect the pending "
            "database restoration.\n\n"
            f"{exc}\n\n"
            "No database restoration has been attempted "
            "during this startup.\n\n"
            f"{_maintenance_failure_details(app_paths)}"
            "OutpostX will now exit.",
        )

        return False

    # --------------------------------------------------------------
    # Normal startup - no pending restoration.
    # --------------------------------------------------------------

    if state is None:

        return True

    # --------------------------------------------------------------
    # Execute a staged database restoration.
    # --------------------------------------------------------------

    if state == "STAGED":

        try:

            with _maintenance_progress(
                "Restoring the OutpostX database..."
            ):

                result = execute_pending_restore(
                    operational_db_path=db_path,
                    restore_dir=app_paths.restore_dir,
                    backup_dir=app_paths.backup_dir,
                    logs_dir=app_paths.logs_dir,
                )

        except RestoreRecoveredError as exc:

            QtWidgets.QMessageBox.critical(
                None,
                "OutpostX Database Restoration",
                "The requested database restoration failed.\n\n"
                "The original operational database was "
                "successfully recovered and validated.\n\n"
                f"{exc}\n\n"
                f"{_maintenance_failure_details(app_paths)}"
                "OutpostX will now exit.",
            )

            return False

        except RestoreRecoveryFailedError as exc:

            QtWidgets.QMessageBox.critical(
                None,
                "OutpostX Database Restoration",
                "The requested database restoration failed, "
                "and automatic recovery could not be confirmed.\n\n"
                "Available backup and recovery files have "
                "been retained.\n\n"
                f"{exc}\n\n"
                f"{_maintenance_failure_details(app_paths)}"
                "OutpostX will now exit.",
            )

            return False

        except RestoreError as exc:

            write_maintenance_log(
                app_paths.logs_dir,
                f"Startup restoration failed: {exc}",
                level=logging.ERROR,
            )

            QtWidgets.QMessageBox.critical(
                None,
                "OutpostX Database Restoration",
                "OutpostX could not complete the requested "
                "database restoration.\n\n"
                f"{exc}\n\n"
                "OutpostX cannot confirm that the operational "
                "database is ready for use.\n\n"
                f"{_maintenance_failure_details(app_paths)}"
                "OutpostX will now exit.",
            )

            return False

        # ----------------------------------------------------------
        # Complete application-level restoration processing.
        # ----------------------------------------------------------

        if not _complete_startup_restore(
            app_paths,
            config,
        ):
            return False

        if result.safety_backup_path is not None:

            recovery_text = (
                "A safety backup of your previous database "
                "has been retained.\n\n"
                f"Refer to the backup folder for:\n"
                f"{result.safety_backup_path.name}\n\n"
            )

        elif result.damaged_database_dir is not None:

            recovery_text = (
                "The previous damaged database files "
                "have been retained.\n\n"
                f"Refer to the backup folder for:\n"
                f"{result.damaged_database_dir.name}\n\n"
            )

        else:

            recovery_text = (
                "No previous operational database was "
                "available to back up.\n\n"
            )

        QtWidgets.QMessageBox.information(
            None,
            "OutpostX - Database Restoration",
            "Database restoration completed successfully.\n\n"
            f"OutpostX Data Directory:\n"
            f"{app_paths.data_dir}\n\n"
            f"{recovery_text}"
            "Send/Receive mode has been set to Manual.\n\n"
            "Before resuming automatic Send/Receive operation, "
            "review your messages, queued outbound messages, "
            "and active Station, Tactical, BBS and Interface "
            "settings.\n\n"
            "OutpostX will now continue normal startup.",
        )

        return True

    # --------------------------------------------------------------
    # Resume previously completed restoration processing.
    #
    # No additional database replacement is performed.
    # --------------------------------------------------------------

    if state in ("COMPLETED", "ACCEPTED"):

        write_maintenance_log(
            app_paths.logs_dir,
            f"Resuming restoration completion: {state}",
        )

        # Confirm that the operational database is still valid.

        try:

            with _maintenance_progress(
                "Validating the current OutpostX database..."
            ):

                validate_restore_compatibility(db_path)

        except RestoreError as exc:

            write_maintenance_log(
                app_paths.logs_dir,
                f"Operational database validation failed: {exc}",
                level=logging.ERROR,
            )

            QtWidgets.QMessageBox.critical(
                None,
                "OutpostX Database Maintenance",
                "A previous database restoration operation "
                "was detected.\n\n"
                "OutpostX could not validate the current "
                "operational database.\n\n"
                f"{exc}\n\n"
                "No additional database replacement has "
                "been attempted.\n\n"
                "Restoration staging information and available "
                "recovery files have been retained.\n\n"
                f"{_maintenance_failure_details(app_paths)}"
                "OutpostX will now exit.",
            )

            return False

        write_maintenance_log(
            app_paths.logs_dir,
            "Current operational database successfully validated.",
        )

        # Complete Manual S/R persistence and staging cleanup.

        if not _complete_startup_restore(
            app_paths,
            config,
        ):
            return False

        if state == "COMPLETED":

            completion_text = (
                "Database restoration completed successfully."
            )

        else:

            completion_text = (
                "The previously accepted operational database "
                "has been validated.\n\n"
                "Completion of the originally requested "
                "restoration was not confirmed."
            )

        QtWidgets.QMessageBox.information(
            None,
            "OutpostX Database Restoration",
            f"{completion_text}\n\n"
            "No additional database replacement was performed.\n\n"
            f"OutpostX Data Directory:\n"
            f"{app_paths.data_dir}\n\n"
            "Refer to the backup folder for any available "
            "backup and recovery files.\n\n"
            "Send/Receive mode has been set to Manual.\n\n"
            "Before resuming automatic Send/Receive operation, "
            "review your messages, queued outbound messages, "
            "and active Station, Tactical, BBS and Interface "
            "settings.\n\n"
            "OutpostX will now continue normal startup.",
        )

        return True


    # --------------------------------------------------------------
    # Process an interrupted database restoration.
    # --------------------------------------------------------------

    if state == "RESTORING":

        return _process_interrupted_restore(
            db_path,
            app_paths,
            config,
        )

    # --------------------------------------------------------------
    # Defensive safeguard for unexpected restoration states.
    # --------------------------------------------------------------

    write_maintenance_log(
        app_paths.logs_dir,
        f"Unexpected restoration state at startup: {state}",
        level=logging.ERROR,
    )

    QtWidgets.QMessageBox.critical(
        None,
        "OutpostX Database Maintenance",
        "An unexpected database restoration state "
        "was detected.\n\n"
        f"Restoration state: {state}\n\n"
        "No database restoration has been attempted "
        "during this startup.\n\n"
        f"{_maintenance_failure_details(app_paths)}"
        "OutpostX will now exit.",
    )

    return False

