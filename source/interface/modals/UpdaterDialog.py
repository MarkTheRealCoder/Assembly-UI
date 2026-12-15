import os
import tempfile
import threading
from typing import Optional

from PyQt5.QtCore import QStandardPaths, QThread, QUrl, Qt, pyqtSignal
from PyQt5.QtGui import QDesktopServices, QTextCursor
from PyQt5.QtWidgets import (QApplication, QDialog, QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar, QPushButton,
                             QSizePolicy, QVBoxLayout)

from source.comms.events import ClosingEvent
from source.comms.handlers import EventRegister
from source.interface import createLayout
from source.interface.modals.Window import add_title_controls
from source.interface.shared import Settings
from source.interface.templates import CloseButton, Title, create_toast
from source.platform import Desktop, isMac
from source.platform.AppInfo import AppInfo, collect_runtime_app_info
from source.platform.Updater import (InstallResult, UpdateCancelled, UpdateCheckResult, check_for_updates,
                                     install_update, launch_restart_action)


def openUpdateDialog(parent, on_interpreter_updated=None):
    """Open the modal Update dialog."""
    dialog = UpdateDialog(parent)
    if callable(on_interpreter_updated):
        dialog.interpreter_updated.connect(on_interpreter_updated)
    dialog.exec_()
    dialog.deleteLater()


def _writable_data_dir() -> str:
    """Return the user data folder, or a folder in the temp folder if it cannot be created."""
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

    def run(self):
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
            # PyQt aborts the application if an exception leaves QThread.run.
            self.failed.emit(str(exc))


class _InstallWorker(QThread):
    log_line = pyqtSignal(str)
    progress_update = pyqtSignal(int, int, str)
    finished_install = pyqtSignal(object)
    cancelled = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, check_result: UpdateCheckResult, info: AppInfo, data_dir: str,
                 cancel_event: threading.Event, parent=None):
        super().__init__(parent)
        self._check_result = check_result
        self._info = info
        self._data_dir = data_dir
        self._cancel_event = cancel_event

    def run(self):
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
            # PyQt aborts the application if an exception leaves QThread.run.
            self.failed.emit(str(exc))


class UpdateDialogGraphics(QDialog):
    def __init__(self, parent):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self._centered = False
        self.configurations()

    def configurations(self):
        self.setObjectName("Updater")
        self.setWindowTitle("Updater")
        # Cocoa turns window-modal children into sheets.
        self.setWindowModality(Qt.ApplicationModal if isMac() else Qt.WindowModal)
        self.setMinimumSize(580, 420)
        self.resize(620, 450)

        layout: QVBoxLayout = createLayout(QVBoxLayout, self)
        tlayout: QHBoxLayout = createLayout(QHBoxLayout)
        blayout: QVBoxLayout = createLayout(QVBoxLayout)
        buttons: QHBoxLayout = createLayout(QHBoxLayout)

        title = Title(self)
        title.setText("Updater")
        add_title_controls(self, tlayout, title, "Updater")
        self._close_x = self.findChild(CloseButton)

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
        log_header.setObjectName("InfoHeader")

        self._log = QPlainTextEdit(self)
        self._log.setObjectName("UpdateLog")
        # Its scroll bars were polished before it had a name, so the UpdateLog rules need a new polish.
        scrollbar = self._log.horizontalScrollBar()
        scrollbar.style().unpolish(scrollbar)
        scrollbar.style().polish(scrollbar)
        self._log.setReadOnly(True)
        self._log.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        self._copy_log = self.createButton("Copy Log", 92)
        self._cancel = self.createButton("Cancel", 92)
        self._primary = self.createButton("Install Update", 130)
        self._primary.hide()
        self._close = self.createButton("Close", 88)

        buttons.setSpacing(8)
        buttons.addWidget(self._copy_log)
        buttons.addStretch()
        buttons.addWidget(self._cancel)
        buttons.addWidget(self._primary)
        buttons.addWidget(self._close)

        blayout.setContentsMargins(18, 10, 18, 16)
        blayout.setSpacing(10)
        blayout.addWidget(self._status)
        blayout.addWidget(self._phase)
        blayout.addWidget(self._progress)
        blayout.addWidget(log_header)
        blayout.addWidget(self._log, 1)
        blayout.addLayout(buttons)

        layout.addLayout(tlayout)
        layout.addLayout(blayout, 1)
        self.setLayout(layout)

    def createButton(self, text: str, width: int) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName("DialogButton")
        button.setMinimumSize(width, 30)
        return button

    def setProgressState(self, state: str):
        self._progress.setProperty("state", state)
        self._progress.style().unpolish(self._progress)
        self._progress.style().polish(self._progress)

    def setPrimaryStyle(self, variant: str):
        self._primary.setProperty("variant", variant)
        self._primary.style().unpolish(self._primary)
        self._primary.style().polish(self._primary)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered:
            self._centered = True
            self.centerOnScreen()

    def centerOnScreen(self):
        Desktop.centerWidget(self, self.parentWidget())


class UpdateDialogLogic(UpdateDialogGraphics):
    interpreter_updated = pyqtSignal()

    def __init__(self, parent):
        super().__init__(parent)
        self._worker: Optional[QThread] = None
        self._cancel_event = threading.Event()
        self._app_info: Optional[AppInfo] = None
        self._check_result: Optional[UpdateCheckResult] = None
        self._install_result: Optional[InstallResult] = None
        self._primary_action = ""

    def appendLog(self, line: str):
        self._log.appendPlainText(line)
        cursor = self._log.textCursor()
        cursor.movePosition(QTextCursor.End)
        self._log.setTextCursor(cursor)
        # The cursor at the end of a long line would scroll the log sideways.
        self._log.horizontalScrollBar().setValue(0)

    def onProgress(self, current: int, total: int, phase: str):
        self._phase.setText(phase)
        if total <= 0:
            if self._progress.maximum() != 0:
                self._progress.setRange(0, 0)
        else:
            if self._progress.maximum() != 100:
                self._progress.setRange(0, 100)
            self._progress.setValue(max(0, min(100, int((current * 100) / total))))

    def setBusy(self, busy: bool):
        self._cancel.setVisible(busy)
        self._cancel.setEnabled(busy)
        self._close.setEnabled(not busy)
        self._close_x.setEnabled(not busy)
        if busy:
            self._primary.hide()

    def showPrimary(self, action: str, text: str, variant: str = "primary", focus: bool = False):
        self._primary_action = action
        self._primary.setText(text)
        self.setPrimaryStyle(variant)
        self._primary.show()
        if focus:
            self._primary.setDefault(True)
            self._primary.setFocus()

    def startWorker(self, worker: QThread):
        worker.log_line.connect(self.appendLog)
        worker.progress_update.connect(self.onProgress)
        worker.cancelled.connect(self.onCancelled)
        worker.failed.connect(self.onFailed)
        worker.finished.connect(worker.deleteLater)
        self._worker = worker
        worker.start()

    def startCheck(self):
        if self._worker is not None and self._worker.isRunning():
            return
        self._check_result = None
        self._install_result = None
        self._primary_action = ""
        self._cancel_event = threading.Event()
        self._status.setText("Checking for updates...")
        self._phase.setText("Contacting GitHub Releases...")
        self.setProgressState("active")
        self._progress.setRange(0, 0)
        self.setBusy(True)

        worker = _CheckWorker(self._cancel_event, self)
        worker.finished_check.connect(self.onCheckFinished)
        self.startWorker(worker)

    def onCheckFinished(self, info: AppInfo, result: UpdateCheckResult):
        self._worker = None
        self._app_info = info
        self._check_result = result
        self.setBusy(False)
        self._status.setText(result.summary)
        self._progress.setRange(0, 100)

        if result.kind in ("app", "interpreter"):
            self.setProgressState("active")
            self._progress.setValue(0)
            if result.kind == "app":
                self._phase.setText(f"Ready to download and install Assembly Stdio v{result.latest_app_version}.")
            else:
                self._phase.setText(f"Ready to download and install antlr-impl {result.latest_interpreter_version}.")
            if result.kind == "app" and result.app_release_notes:
                self.appendLog("--- Release Notes ---")
                for line in result.app_release_notes.splitlines()[:12]:
                    self.appendLog(line)
                self.appendLog("---------------------")
            self.showPrimary("install", "Install Update", focus=True)
        elif result.kind == "app_manual":
            self.setProgressState("active")
            self._progress.setValue(100)
            self._phase.setText("Download the release package or pull the latest git commits.")
            self.showPrimary("open_release", "Open Release Page")
        else:
            self.setProgressState("success")
            self._progress.setValue(100)
            self._phase.setText(f"Assembly Stdio {info.app_version} · antlr-impl {info.interpreter_version}")
            self.showPrimary("recheck", "Check Again")

    def startInstall(self):
        if self._check_result is None or self._app_info is None:
            return
        if self._worker is not None and self._worker.isRunning():
            return
        self._cancel_event = threading.Event()
        self._status.setText("Installing update...")
        self._phase.setText("Preparing download...")
        self.setProgressState("active")
        self._progress.setRange(0, 0)
        self.setBusy(True)

        worker = _InstallWorker(self._check_result, self._app_info, _writable_data_dir(), self._cancel_event, self)
        worker.finished_install.connect(self.onInstallFinished)
        self.startWorker(worker)

    def onInstallFinished(self, result: InstallResult):
        self._worker = None
        self._install_result = result
        self.setBusy(False)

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
            self.setProgressState("active")
            self._phase.setText("Manual installation step required (see log).")
            if result.manual_artifact_path:
                pkg = result.manual_artifact_path.endswith(".pkg")
                self.showPrimary("open_artifact", "Open Installer" if pkg else "Open Package Folder")
            return

        self.setProgressState("success")
        if result.needs_restart:
            self._phase.setText("Save any open files, then click below to finish restarting.")
            self.showPrimary("restart", "Restart && Apply" if result.apply_command else "Restart Now",
                             variant="success", focus=True)
        else:
            self._phase.setText("Update completed.")
            self.showPrimary("recheck", "Check Again")

    def onCancelled(self):
        self._worker = None
        self.setBusy(False)
        self.setProgressState("active")
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._status.setText("Update cancelled.")
        self._phase.setText("No changes were applied.")
        self.appendLog("Operation cancelled by user.")
        self.showPrimary("recheck", "Check Again")

    def onFailed(self, error: str):
        self._worker = None
        self.setBusy(False)
        self.setProgressState("error")
        self._progress.setRange(0, 100)
        self._progress.setValue(100)
        self._status.setText("Update failed.")
        self._phase.setText(error)
        self.appendLog(f"ERROR: {error}")
        self.showPrimary("recheck", "Retry")

    def cancelOperation(self):
        self._cancel_event.set()
        self._cancel.setEnabled(False)
        self._phase.setText("Cancelling...")

    def onPrimaryClicked(self):
        if self._primary_action == "install":
            self.startInstall()
        elif self._primary_action == "recheck":
            self.startCheck()
        elif self._primary_action == "open_release" and self._check_result is not None:
            QDesktopServices.openUrl(QUrl(self._check_result.app_release_url))
        elif self._primary_action == "open_artifact" and self._install_result is not None:
            path = self._install_result.manual_artifact_path
            if path:
                target = path if path.endswith(".pkg") else os.path.dirname(path)
                QDesktopServices.openUrl(QUrl.fromLocalFile(target))
        elif self._primary_action == "restart" and self._install_result is not None:
            self.performRestart()

    def performRestart(self):
        if self._install_result is None:
            return
        Settings.sync()
        try:
            launched = launch_restart_action(self._install_result)
        except Exception as exc:
            self.appendLog(f"ERROR launching updater/restart: {exc}")
            self._status.setText("Could not launch restart helper.")
            self._phase.setText(str(exc))
            return
        if not launched:
            self.appendLog("Restart was cancelled or did not start (e.g. UAC prompt declined).")
            return
        self.appendLog("Closing Assembly Stdio to complete update...")
        self.accept()
        parent = self.parentWidget()
        if isinstance(parent, QDialog):
            parent.accept()
        EventRegister.send(ClosingEvent(), "Main")
        app = QApplication.instance()
        if app is not None:
            app.closeAllWindows()
            app.quit()

    def copyLog(self):
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._log.toPlainText())
            create_toast(self.parentWidget() or self, "Update log copied to clipboard.", "success")

    def done(self, result: int):
        # Escape, Close and the close button all end here: a running download is cancelled, not abandoned.
        if self._worker is not None and self._worker.isRunning():
            self.cancelOperation()
            return
        super().done(result)


@EventRegister.register(ClosingEvent, "Main")
@EventRegister.register(ClosingEvent, "Updater", EventRegister.HIGH)
class UpdateDialog(UpdateDialogLogic):
    """Frameless modal dialog that checks for updates and installs them, with a progress bar and a log."""
    def __init__(self, parent):
        super().__init__(parent)
        self._copy_log.clicked.connect(self.copyLog)
        self._cancel.clicked.connect(self.cancelOperation)
        self._primary.clicked.connect(self.onPrimaryClicked)
        self._close.clicked.connect(self.close)
        self.startCheck()

    def onClosingEvent(self, event):
        self.close()
