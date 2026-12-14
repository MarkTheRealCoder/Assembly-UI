"""
Modal dialog that checks for Assembly Stdio / antlr-impl updates and installs them with
a live progress bar and scrollable log viewer.
"""
from __future__ import annotations

import os
import tempfile
import threading
from typing import Optional

from PyQt5.QtCore import QSize, QStandardPaths, QThread, QUrl, Qt, pyqtSignal
from PyQt5.QtGui import QDesktopServices, QIcon, QTextCursor
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from source.comms.events import ClosingEvent
from source.comms.handlers import EventRegister
from source.filesystem import find_path
from source.interface import createLayout
from source.interface.shared import Settings
from source.interface.templates import GenericButton, Title, create_toast
from source.platform import Desktop, isMac
from source.platform.AppInfo import AppInfo, collect_runtime_app_info
from source.platform.Updater import (
    InstallResult,
    UpdateCancelled,
    UpdateCheckResult,
    check_for_updates,
    install_update,
    launch_restart_action,
)


def _writable_data_dir() -> str:
    location = QStandardPaths.writableLocation(QStandardPaths.AppDataLocation)
    if location:
        try:
            os.makedirs(location, exist_ok=True)
            return location
        except OSError:
            pass
    fallback = os.path.join(tempfile.gettempdir(), "Assembly Stdio")
    os.makedirs(fallback, exist_ok=True)
    return fallback


class _CheckWorker(QThread):
    log_line = pyqtSignal(str)
    progress_update = pyqtSignal(int, int, str)
    finished_check = pyqtSignal(object, object)
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, cancel_event: threading.Event, parent=None):
        super().__init__(parent)
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            info = collect_runtime_app_info()
            result = check_for_updates(
                info,
                log=self.log_line.emit,
                progress=self.progress_update.emit,
                cancel_event=self._cancel_event,
            )
            self.finished_check.emit(info, result)
        except UpdateCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


class _InstallWorker(QThread):
    log_line = pyqtSignal(str)
    progress_update = pyqtSignal(int, int, str)
    finished_install = pyqtSignal(object)
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(
        self,
        check_result: UpdateCheckResult,
        info: AppInfo,
        data_dir: str,
        cancel_event: threading.Event,
        parent=None,
    ):
        super().__init__(parent)
        self._check_result = check_result
        self._info = info
        self._data_dir = data_dir
        self._cancel_event = cancel_event

    def run(self) -> None:
        try:
            install_result = install_update(
                self._check_result,
                self._info,
                self._data_dir,
                log=self.log_line.emit,
                progress=self.progress_update.emit,
                cancel_event=self._cancel_event,
            )
            self.finished_install.emit(install_result)
        except UpdateCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))


class UpdateDialog(QDialog):
    """Frameless modal updater dialog with a progress bar, live log viewer, and safe install/restart controls."""

    interpreter_updated = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName("UpdateDialog")
        self.setWindowTitle("Update Assembly Stdio")
        # Cocoa turns window-modal children into sheets.
        self.setWindowModality(Qt.ApplicationModal if isMac() else Qt.WindowModal)
        self.setMinimumSize(580, 420)
        self.resize(620, 450)

        self._worker: Optional[QThread] = None
        self._cancel_event = threading.Event()
        self._app_info: Optional[AppInfo] = None
        self._check_result: Optional[UpdateCheckResult] = None
        self._install_result: Optional[InstallResult] = None
        self._primary_action_kind: str = ""
        self._centered = False

        self._build_ui()
        self._start_check()

    def _build_ui(self) -> None:
        root = createLayout(QVBoxLayout, self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header bar
        header_layout = createLayout(QHBoxLayout)
        header_layout.setContentsMargins(14, 4, 4, 4)

        title = Title(self)
        title.setText("Update Assembly Stdio")
        title.setFixedHeight(32)

        self._close_x = GenericButton(self)
        self._close_x.setObjectName("DialogCloseButton")
        self._close_x.setFixedSize(32, 32)
        self._close_x.setIcon(GenericButton.rerenderIcon(QIcon(find_path("close.svg")), "#569CD6"))
        self._close_x.setIconSize(QSize(16, 16))
        self._close_x.clicked.connect(self.close)

        header_layout.addWidget(title, 1)
        header_layout.addWidget(self._close_x)
        root.addLayout(header_layout)

        # Body
        body = createLayout(QVBoxLayout)
        body.setContentsMargins(18, 10, 18, 16)
        body.setSpacing(10)

        self._status = QLabel("Checking for updates...", self)
        self._status.setObjectName("UpdateStatus")
        self._status.setWordWrap(True)

        self._phase = QLabel("Contacting GitHub Releases...", self)
        self._phase.setObjectName("UpdatePhase")
        self._phase.setWordWrap(True)

        self._progress = QProgressBar(self)
        self._progress.setObjectName("UpdateProgress")
        self._progress.setTextVisible(True)
        self._progress.setFixedHeight(20)
        self._progress.setRange(0, 0)

        log_header = QLabel("Log", self)
        log_header.setObjectName("AboutSectionTitle")

        self._log = QPlainTextEdit(self)
        self._log.setObjectName("UpdateLog")
        self._log.setReadOnly(True)
        self._log.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        # Footer buttons
        buttons = createLayout(QHBoxLayout)
        buttons.setSpacing(8)

        self._copy_log_btn = QPushButton("Copy Log", self)
        self._copy_log_btn.setObjectName("ModalSecondaryButton")
        self._copy_log_btn.setMinimumSize(92, 30)
        self._copy_log_btn.clicked.connect(self._copy_log)

        self._cancel_btn = QPushButton("Cancel", self)
        self._cancel_btn.setObjectName("ModalSecondaryButton")
        self._cancel_btn.setMinimumSize(92, 30)
        self._cancel_btn.clicked.connect(self._cancel_operation)

        self._primary_btn = QPushButton("Install Update", self)
        self._primary_btn.setObjectName("ModalPrimaryButton")
        self._primary_btn.setMinimumSize(130, 30)
        self._primary_btn.clicked.connect(self._on_primary_clicked)
        self._primary_btn.hide()

        self._close_btn = QPushButton("Close", self)
        self._close_btn.setObjectName("ModalSecondaryButton")
        self._close_btn.setMinimumSize(88, 30)
        self._close_btn.clicked.connect(self.close)

        buttons.addWidget(self._copy_log_btn)
        buttons.addStretch()
        buttons.addWidget(self._cancel_btn)
        buttons.addWidget(self._primary_btn)
        buttons.addWidget(self._close_btn)

        body.addWidget(self._status)
        body.addWidget(self._phase)
        body.addWidget(self._progress)
        body.addWidget(log_header)
        body.addWidget(self._log, 1)
        body.addLayout(buttons)

        root.addLayout(body, 1)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._centered:
            self._centered = True
            Desktop.centerWidget(self, self.parentWidget())

    def _set_progress_state(self, state: str) -> None:
        self._progress.setProperty("state", state)
        self._progress.style().unpolish(self._progress)
        self._progress.style().polish(self._progress)

    def _set_primary_style(self, variant: str) -> None:
        self._primary_btn.setProperty("variant", variant)
        self._primary_btn.style().unpolish(self._primary_btn)
        self._primary_btn.style().polish(self._primary_btn)

    def _append_log(self, line: str) -> None:
        self._log.appendPlainText(line)
        cursor = self._log.textCursor()
        cursor.movePosition(QTextCursor.End)
        self._log.setTextCursor(cursor)

    def _on_progress(self, current: int, total: int, phase: str) -> None:
        self._phase.setText(phase)
        if total <= 0:
            if self._progress.maximum() != 0:
                self._progress.setRange(0, 0)
        else:
            if self._progress.maximum() != 100:
                self._progress.setRange(0, 100)
            pct = max(0, min(100, int((current * 100) / total)))
            self._progress.setValue(pct)

    def _set_busy(self, busy: bool) -> None:
        self._cancel_btn.setVisible(busy)
        self._cancel_btn.setEnabled(busy)
        self._close_btn.setEnabled(not busy)
        self._close_x.setEnabled(not busy)
        if busy:
            self._primary_btn.hide()

    def _start_check(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return
        self._check_result = None
        self._install_result = None
        self._primary_action_kind = ""
        self._cancel_event = threading.Event()
        self._status.setText("Checking for updates...")
        self._phase.setText("Contacting GitHub Releases...")
        self._set_progress_state("active")
        self._progress.setRange(0, 0)
        self._set_busy(True)

        worker = _CheckWorker(self._cancel_event, self)
        worker.log_line.connect(self._append_log)
        worker.progress_update.connect(self._on_progress)
        worker.finished_check.connect(self._on_check_finished)
        worker.cancelled.connect(self._on_cancelled)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_check_finished(self, info: AppInfo, result: UpdateCheckResult) -> None:
        self._worker = None
        self._app_info = info
        self._check_result = result
        self._set_busy(False)
        self._status.setText(result.summary)

        if result.kind in ("app", "interpreter"):
            self._set_progress_state("active")
            self._progress.setRange(0, 100)
            self._progress.setValue(0)
            if result.kind == "app":
                self._phase.setText(
                    f"Ready to download and install Assembly Stdio v{result.latest_app_version}."
                )
            else:
                self._phase.setText(
                    f"Ready to download and install antlr-impl {result.latest_interpreter_version}."
                )
            if result.kind == "app" and result.app_release_notes:
                self._append_log("--- Release Notes ---")
                for note_line in result.app_release_notes.splitlines()[:12]:
                    self._append_log(note_line)
                self._append_log("---------------------")
            self._primary_action_kind = "install"
            self._primary_btn.setText("Install Update")
            self._set_primary_style("primary")
            self._primary_btn.show()
            self._primary_btn.setDefault(True)
            self._primary_btn.setFocus()
        elif result.kind == "app_manual":
            self._set_progress_state("active")
            self._progress.setRange(0, 100)
            self._progress.setValue(100)
            self._phase.setText("Download the release package or pull the latest git commits.")
            self._primary_action_kind = "open_release"
            self._primary_btn.setText("Open Release Page")
            self._set_primary_style("primary")
            self._primary_btn.show()
        else:
            self._set_progress_state("success")
            self._progress.setRange(0, 100)
            self._progress.setValue(100)
            self._phase.setText(
                f"Assembly Stdio {info.app_version} · antlr-impl {info.interpreter_version}"
            )
            self._primary_action_kind = "recheck"
            self._primary_btn.setText("Check Again")
            self._set_primary_style("primary")
            self._primary_btn.show()

    def _start_install(self) -> None:
        if self._check_result is None or self._app_info is None:
            return
        if self._worker is not None and self._worker.isRunning():
            return

        self._cancel_event = threading.Event()
        self._status.setText("Installing update...")
        self._phase.setText("Preparing download...")
        self._set_progress_state("active")
        self._progress.setRange(0, 0)
        self._set_busy(True)

        worker = _InstallWorker(
            self._check_result,
            self._app_info,
            _writable_data_dir(),
            self._cancel_event,
            self,
        )
        worker.log_line.connect(self._append_log)
        worker.progress_update.connect(self._on_progress)
        worker.finished_install.connect(self._on_install_finished)
        worker.cancelled.connect(self._on_cancelled)
        worker.failed.connect(self._on_failed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def _on_install_finished(self, result: InstallResult) -> None:
        self._worker = None
        self._install_result = result
        self._set_busy(False)

        if result.updated_jar_path:
            Settings.silentSet("updater/interpreter", result.updated_jar_path)
            if result.updated_jar_version:
                Settings.silentSet("updater/interpreter_version", result.updated_jar_version)
            Settings.sync()

        if result.kind == "interpreter":
            self.interpreter_updated.emit()

        self._status.setText(result.summary)
        self._progress.setRange(0, 100)
        self._progress.setValue(100)

        if result.kind == "manual":
            self._set_progress_state("active")
            self._phase.setText("Manual installation step required (see log).")
            if result.manual_artifact_path:
                self._primary_action_kind = "open_artifact"
                label = "Open Installer" if result.manual_artifact_path.endswith(".pkg") else "Open Package Folder"
                self._primary_btn.setText(label)
                self._set_primary_style("primary")
                self._primary_btn.show()
            return

        self._set_progress_state("success")
        if result.needs_restart:
            self._phase.setText("Save any open files, then click below to finish restarting.")
            self._primary_action_kind = "restart"
            self._primary_btn.setText("Restart && Apply" if result.apply_command else "Restart Now")
            self._set_primary_style("success")
            self._primary_btn.show()
            self._primary_btn.setDefault(True)
            self._primary_btn.setFocus()
        else:
            self._phase.setText("Update completed.")
            self._primary_action_kind = "recheck"
            self._primary_btn.setText("Check Again")
            self._set_primary_style("primary")
            self._primary_btn.show()

    def _on_cancelled(self) -> None:
        self._worker = None
        self._set_busy(False)
        self._set_progress_state("active")
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._status.setText("Update cancelled.")
        self._phase.setText("No changes were applied.")
        self._append_log("Operation cancelled by user.")
        self._primary_action_kind = "recheck"
        self._primary_btn.setText("Check Again")
        self._set_primary_style("primary")
        self._primary_btn.show()

    def _on_failed(self, error_message: str) -> None:
        self._worker = None
        self._set_busy(False)
        self._set_progress_state("error")
        self._progress.setRange(0, 100)
        self._progress.setValue(100)
        self._status.setText("Update failed.")
        self._phase.setText(error_message)
        self._append_log(f"ERROR: {error_message}")
        self._primary_action_kind = "recheck"
        self._primary_btn.setText("Retry")
        self._set_primary_style("primary")
        self._primary_btn.show()

    def _cancel_operation(self) -> None:
        self._cancel_event.set()
        self._cancel_btn.setEnabled(False)
        self._phase.setText("Cancelling...")

    def _on_primary_clicked(self) -> None:
        if self._primary_action_kind == "install":
            self._start_install()
        elif self._primary_action_kind == "recheck":
            self._start_check()
        elif self._primary_action_kind == "open_release" and self._check_result is not None:
            QDesktopServices.openUrl(QUrl(self._check_result.app_release_url))
        elif self._primary_action_kind == "open_artifact" and self._install_result is not None:
            path = self._install_result.manual_artifact_path
            if path:
                target = path if path.endswith(".pkg") else os.path.dirname(path)
                QDesktopServices.openUrl(QUrl.fromLocalFile(target))
        elif self._primary_action_kind == "restart" and self._install_result is not None:
            self._perform_restart()

    def _perform_restart(self) -> None:
        if self._install_result is None:
            return
        Settings.sync()
        try:
            launched = launch_restart_action(self._install_result)
        except Exception as exc:
            self._append_log(f"ERROR launching updater/restart: {exc}")
            self._status.setText("Could not launch restart helper.")
            self._phase.setText(str(exc))
            return
        if not launched:
            self._append_log("Restart was cancelled or did not start (e.g. UAC prompt declined).")
            return
        self._append_log("Closing Assembly Stdio to complete update...")
        self.accept()
        parent = self.parentWidget()
        if isinstance(parent, QDialog):
            parent.accept()
        EventRegister.send(ClosingEvent(), "Main")
        app = QApplication.instance()
        if app is not None:
            app.closeAllWindows()
            app.quit()

    def _copy_log(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._log.toPlainText())
            create_toast(self.parentWidget() or self, "Update log copied to clipboard.", "success")

    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            self._cancel_operation()
            event.ignore()
            return
        super().closeEvent(event)


def openUpdateDialog(parent, on_interpreter_updated=None) -> None:
    """Open the modal Update dialog."""
    dialog = UpdateDialog(parent)
    if callable(on_interpreter_updated):
        dialog.interpreter_updated.connect(on_interpreter_updated)
    dialog.exec_()
    dialog.deleteLater()
