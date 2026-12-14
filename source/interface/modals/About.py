import logging
from typing import Optional

from PyQt5.QtCore import QThread, Qt, pyqtSignal
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QApplication, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from source.comms.events import ClosingEvent
from source.comms.handlers import EventRegister
from source.filesystem import find_path
from source.interface import createLayout
from source.interface.modals.UpdaterDialog import openUpdateDialog
from source.interface.modals.Window import add_title_controls
from source.interface.templates import Title, create_toast
from source.platform import Desktop, isMac
from source.platform.AppInfo import AppInfo, collect_runtime_app_info

# Each row of a card is (field key, label, monospace).
APPLICATION_ROWS = (
    ("app_version", "Version", False),
    ("app_commit", "Commit", True),
    ("app_build", "Build", False),
    ("app_sha256", "Executable SHA-256", True),
)
INTERPRETER_ROWS = (
    ("interp_version", "Version", False),
    ("interp_sha256", "JAR SHA-256", True),
    ("interp_verify", "Integrity", False),
)
RUNTIME_ROWS = (
    ("runtime", "Environment", False),
    ("system", "System", False),
)


def openAboutDialog(parent):
    """Open the modal About dialog."""
    dialog = AboutDialog(parent)
    dialog.exec_()
    dialog.deleteLater()


class InfoLoader(QThread):
    """
    Collects the versions and hashes outside the GUI thread.
    The running loaders keep a reference to themselves, so the thread outlives a dialog closed in the meantime.
    """
    loaded = pyqtSignal(object)  # AppInfo
    failed = pyqtSignal(str)

    ___RUNNING: set = set()

    def __init__(self):
        super().__init__()
        self.finished.connect(self.___release)

    def start(self, *args):
        InfoLoader.___RUNNING.add(self)
        super().start(*args)

    def ___release(self):
        InfoLoader.___RUNNING.discard(self)

    def run(self):
        try:
            self.loaded.emit(collect_runtime_app_info())
        except Exception as error:
            # PyQt aborts the application if an exception leaves QThread.run.
            logging.getLogger(__name__).warning("Reading the build information failed: %s", error)
            self.failed.emit(str(error))


class AboutDialogGraphics(QDialog):
    def __init__(self, parent):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self._fields: dict[str, QLabel] = {}
        self._centered = False
        self.configurations()

    def configurations(self):
        self.setObjectName("About")
        self.setWindowTitle("About Assembly Stdio")
        # Cocoa turns window-modal children into sheets.
        self.setWindowModality(Qt.ApplicationModal if isMac() else Qt.WindowModal)
        self.setMinimumWidth(560)

        layout: QVBoxLayout = createLayout(QVBoxLayout, self)
        tlayout: QHBoxLayout = createLayout(QHBoxLayout)
        blayout: QVBoxLayout = createLayout(QVBoxLayout)
        banner: QHBoxLayout = createLayout(QHBoxLayout)
        brand: QVBoxLayout = createLayout(QVBoxLayout)
        buttons: QHBoxLayout = createLayout(QHBoxLayout)

        title = Title(self)
        title.setText("About Assembly Stdio")
        add_title_controls(self, tlayout, title, "About")

        logo = QLabel(self)
        logo.setPixmap(QIcon(find_path("Logo.svg")).pixmap(48, 48))
        logo.setFixedSize(48, 48)

        name = QLabel("Assembly Stdio", self)
        name.setObjectName("AppName")
        self._subtitle = QLabel("Loading build information...", self)
        self._subtitle.setObjectName("AppSubtitle")

        self._update = self.createButton("Update", 104)
        self._update.setProperty("variant", "primary")
        self._copy = self.createButton("Copy Info", 96)
        self._copy.setEnabled(False)
        self._close = self.createButton("Close", 88)

        brand.setSpacing(2)
        brand.addWidget(name)
        brand.addWidget(self._subtitle)

        banner.setSpacing(12)
        banner.addWidget(logo, alignment=Qt.AlignVCenter)
        banner.addLayout(brand, 1)

        buttons.setSpacing(8)
        buttons.addWidget(self._update)
        buttons.addWidget(self._copy)
        buttons.addStretch()
        buttons.addWidget(self._close)

        blayout.setContentsMargins(18, 12, 18, 16)
        blayout.setSpacing(12)
        blayout.addLayout(banner)
        blayout.addWidget(self.createCard("Application", APPLICATION_ROWS))
        blayout.addWidget(self.createCard("Interpreter (antlr-impl)", INTERPRETER_ROWS))
        blayout.addWidget(self.createCard("Runtime", RUNTIME_ROWS))
        blayout.addLayout(buttons)

        layout.addLayout(tlayout)
        layout.addLayout(blayout)
        self.setLayout(layout)

    def createButton(self, text: str, width: int) -> QPushButton:
        button = QPushButton(text, self)
        button.setObjectName("DialogButton")
        button.setMinimumSize(width, 30)
        return button

    def createCard(self, heading: str, rows) -> QFrame:
        card = QFrame(self)
        card.setObjectName("InfoCard")

        layout: QVBoxLayout = createLayout(QVBoxLayout, card)
        grid: QGridLayout = createLayout(QGridLayout)

        header = QLabel(heading, card)
        header.setObjectName("InfoHeader")

        for row, (key, text, monospace) in enumerate(rows):
            label = QLabel(text, card)
            label.setObjectName("InfoKey")
            label.setAlignment(Qt.AlignTop | Qt.AlignLeft)

            value = QLabel("Loading...", card)
            value.setObjectName("InfoHash" if monospace else "InfoValue")
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            value.setWordWrap(True)
            value.setAlignment(Qt.AlignTop | Qt.AlignLeft)

            grid.addWidget(label, row, 0)
            grid.addWidget(value, row, 1)
            self._fields[key] = value

        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(1, 1)

        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(6)
        layout.addWidget(header)
        layout.addLayout(grid)
        return card

    def showEvent(self, event):
        super().showEvent(event)
        if not self._centered:
            self._centered = True
            self.centerOnScreen()

    def centerOnScreen(self):
        self.adjustSize()
        Desktop.centerWidget(self, self.parentWidget())


class AboutDialogLogic(AboutDialogGraphics):
    def __init__(self, parent):
        super().__init__(parent)
        self._info: Optional[AppInfo] = None
        self._loader: Optional[InfoLoader] = None

    def reloadInfo(self):
        if self._loader is not None and self._loader.isRunning():
            return
        self._loader = InfoLoader()
        self._loader.loaded.connect(self.populate)
        self._loader.failed.connect(self.showFailure)
        self._loader.start()

    def populate(self, info: AppInfo):
        self._loader = None
        self._info = info
        self._copy.setEnabled(True)

        self._subtitle.setText(f"Version {info.app_version}  ·  IJVM & Intel 8088 IDE")
        self._fields["app_version"].setText(info.app_version)

        commit = info.app_commit or "unknown"
        self._fields["app_commit"].setText(commit[:12])
        self._fields["app_commit"].setToolTip(commit)

        build = info.build_target
        if info.built_at:
            build = f"{build}  ({info.built_at})"
        self._fields["app_build"].setText(build)

        self._fields["app_sha256"].setText(info.app_sha256 or "N/A (running from source)")
        self._fields["interp_version"].setText(f"{info.interpreter_version}  [{info.interpreter_source}]")
        self._fields["interp_sha256"].setText(info.interpreter_sha256 or "unavailable")
        self._fields["interp_sha256"].setToolTip(info.interpreter_path)

        verify = self._fields["interp_verify"]
        if info.interpreter_hash_verified is True:
            verify.setText("Verified (matches build manifest)")
            verify.setProperty("status", "ok")
        elif info.interpreter_hash_verified is False:
            verify.setText("Mismatch against build manifest")
            verify.setProperty("status", "warn")
        elif info.interpreter_source == "Updated":
            verify.setText("Verified on download (user-updated JAR)")
            verify.setProperty("status", "ok")
        elif info.interpreter_source == "Custom (settings.ini)":
            verify.setText("Custom override from settings.ini")
            verify.setProperty("status", "neutral")
        else:
            verify.setText("Live hash computed (source checkout)")
            verify.setProperty("status", "neutral")
        verify.style().unpolish(verify)
        verify.style().polish(verify)

        self._fields["runtime"].setText(
            f"Python {info.python_version}  ·  PyQt {info.pyqt_version}  ·  Java {info.java_version}"
        )
        self._fields["system"].setText(info.os_info)
        self.centerOnScreen()

    def showFailure(self, error: str):
        self._loader = None
        self._subtitle.setText(f"Could not read the build information: {error}")

    def openUpdater(self):
        openUpdateDialog(self, on_interpreter_updated=self.reloadInfo)

    def copyInfo(self):
        if self._info is None:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._info.format_clipboard_text())
            create_toast(self.parentWidget() or self, "Version and hash info copied to clipboard.", "success")

    def done(self, result: int):
        # Escape, Close and the close button all end here: a loader still running must not reach a deleted dialog.
        if self._loader is not None:
            self._loader.loaded.disconnect()
            self._loader.failed.disconnect()
            self._loader = None
        super().done(result)


@EventRegister.register(ClosingEvent, "Main")
@EventRegister.register(ClosingEvent, "About", EventRegister.HIGH)
class AboutDialog(AboutDialogLogic):
    """Frameless modal dialog with the versions and hashes of the application and its interpreter, and an Update button."""
    def __init__(self, parent):
        super().__init__(parent)
        self._update.clicked.connect(self.openUpdater)
        self._copy.clicked.connect(self.copyInfo)
        self._close.clicked.connect(self.close)
        self.reloadInfo()

    def onClosingEvent(self, event):
        self.close()
