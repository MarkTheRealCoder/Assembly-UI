"""
About dialog displaying application version, commit hash, executable SHA-256,
bundled/active antlr-impl interpreter version & SHA-256, runtime details, and an Update trigger.
"""
from __future__ import annotations

from typing import Optional

from PyQt5.QtCore import QSize, QThread, Qt, pyqtSignal
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)

from source.filesystem import find_path
from source.interface import createLayout
from source.interface.modals.UpdaterDialog import openUpdateDialog
from source.interface.templates import GenericButton, Title, create_toast
from source.platform import Desktop, isMac
from source.platform.AppInfo import AppInfo, collect_runtime_app_info


class _InfoLoader(QThread):
    loaded = pyqtSignal(object)

    def run(self) -> None:
        self.loaded.emit(collect_runtime_app_info())


class AboutDialog(QDialog):
    """Frameless modal About dialog showing versions, hashes, and an Update button."""

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Dialog | Qt.FramelessWindowHint)
        self.setObjectName("AboutDialog")
        self.setWindowTitle("About Assembly Stdio")
        # Cocoa turns window-modal children into sheets.
        self.setWindowModality(Qt.ApplicationModal if isMac() else Qt.WindowModal)
        self.setMinimumWidth(560)

        self._info: Optional[AppInfo] = None
        self._loader: Optional[_InfoLoader] = None
        self._centered = False
        self._fields: dict[str, QLabel] = {}

        self._build_ui()
        self._reload_info()

    def _make_card(self, heading: str, rows: list[tuple[str, str, bool]]) -> QFrame:
        card = QFrame(self)
        card.setObjectName("AboutCard")
        card_layout = createLayout(QVBoxLayout, card)
        card_layout.setContentsMargins(14, 10, 14, 12)
        card_layout.setSpacing(6)

        section = QLabel(heading, card)
        section.setObjectName("AboutSectionTitle")
        card_layout.addWidget(section)

        grid = createLayout(QGridLayout)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(5)
        grid.setColumnStretch(1, 1)

        for idx, (key, label_text, monospace) in enumerate(rows):
            key_label = QLabel(label_text, card)
            key_label.setObjectName("AboutKey")
            key_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)

            val_label = QLabel("Loading...", card)
            val_label.setObjectName("AboutHashValue" if monospace else "AboutValue")
            val_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            val_label.setWordWrap(True)
            val_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)

            grid.addWidget(key_label, idx, 0)
            grid.addWidget(val_label, idx, 1)
            self._fields[key] = val_label

        card_layout.addLayout(grid)
        return card

    def _build_ui(self) -> None:
        root = createLayout(QVBoxLayout, self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Header bar
        header_layout = createLayout(QHBoxLayout)
        header_layout.setContentsMargins(14, 4, 4, 4)

        title = Title(self)
        title.setText("About Assembly Stdio")
        title.setFixedHeight(32)

        close_x = GenericButton(self)
        close_x.setObjectName("DialogCloseButton")
        close_x.setFixedSize(32, 32)
        close_x.setIcon(GenericButton.rerenderIcon(QIcon(find_path("close.svg")), "#569CD6"))
        close_x.setIconSize(QSize(16, 16))
        close_x.clicked.connect(self.close)

        header_layout.addWidget(title, 1)
        header_layout.addWidget(close_x)
        root.addLayout(header_layout)

        # Body
        body = createLayout(QVBoxLayout)
        body.setContentsMargins(18, 12, 18, 16)
        body.setSpacing(12)

        # Brand banner
        banner = createLayout(QHBoxLayout)
        banner.setSpacing(12)

        logo = QLabel(self)
        logo.setPixmap(QIcon(find_path("Logo.svg")).pixmap(48, 48))
        logo.setFixedSize(48, 48)

        brand_text = createLayout(QVBoxLayout)
        brand_text.setSpacing(2)

        app_name = QLabel("Assembly Stdio", self)
        app_name.setObjectName("AboutAppName")
        self._subtitle = QLabel("Loading build information...", self)
        self._subtitle.setObjectName("AboutSubtitle")

        brand_text.addWidget(app_name)
        brand_text.addWidget(self._subtitle)

        banner.addWidget(logo, alignment=Qt.AlignVCenter)
        banner.addLayout(brand_text, 1)
        body.addLayout(banner)

        # Application section
        body.addWidget(self._make_card(
            "Application",
            [
                ("app_version", "Version", False),
                ("app_commit", "Commit", True),
                ("app_build", "Build", False),
                ("app_sha256", "Executable SHA-256", True),
            ],
        ))

        # Interpreter section
        body.addWidget(self._make_card(
            "Interpreter (antlr-impl)",
            [
                ("interp_version", "Version", False),
                ("interp_sha256", "JAR SHA-256", True),
                ("interp_verify", "Integrity", False),
            ],
        ))

        # Runtime section
        body.addWidget(self._make_card(
            "Runtime",
            [
                ("runtime", "Environment", False),
                ("system", "System", False),
            ],
        ))

        # Footer buttons
        buttons = createLayout(QHBoxLayout)
        buttons.setSpacing(8)

        self._update_btn = QPushButton("Update", self)
        self._update_btn.setObjectName("ModalPrimaryButton")
        self._update_btn.setProperty("variant", "primary")
        self._update_btn.setMinimumSize(104, 30)
        self._update_btn.clicked.connect(self._open_updater)

        self._copy_btn = QPushButton("Copy Info", self)
        self._copy_btn.setObjectName("ModalSecondaryButton")
        self._copy_btn.setMinimumSize(96, 30)
        self._copy_btn.setEnabled(False)
        self._copy_btn.clicked.connect(self._copy_info)

        close_btn = QPushButton("Close", self)
        close_btn.setObjectName("ModalSecondaryButton")
        close_btn.setMinimumSize(88, 30)
        close_btn.clicked.connect(self.close)

        buttons.addWidget(self._update_btn)
        buttons.addWidget(self._copy_btn)
        buttons.addStretch()
        buttons.addWidget(close_btn)

        body.addLayout(buttons)
        root.addLayout(body)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._centered:
            self._centered = True
            self.adjustSize()
            Desktop.centerWidget(self, self.parentWidget())

    def _reload_info(self) -> None:
        if self._loader is not None and self._loader.isRunning():
            return
        loader = _InfoLoader(self)
        loader.loaded.connect(self._populate)
        loader.finished.connect(loader.deleteLater)
        self._loader = loader
        loader.start()

    def _populate(self, info: AppInfo) -> None:
        self._loader = None
        self._info = info
        self._copy_btn.setEnabled(True)

        self._subtitle.setText(f"Version {info.app_version}  ·  IJVM & Intel 8088 IDE")
        self._fields["app_version"].setText(info.app_version)

        commit_full = info.app_commit or "unknown"
        commit_display = commit_full[:12] if len(commit_full) > 12 else commit_full
        self._fields["app_commit"].setText(commit_display)
        self._fields["app_commit"].setToolTip(commit_full)

        build_text = info.build_target
        if info.built_at:
            build_text = f"{build_text}  ({info.built_at})"
        self._fields["app_build"].setText(build_text)

        self._fields["app_sha256"].setText(info.app_sha256 or "N/A (running from source)")
        self._fields["interp_version"].setText(f"{info.interpreter_version}  [{info.interpreter_source}]")
        self._fields["interp_sha256"].setText(info.interpreter_sha256 or "unavailable")
        self._fields["interp_sha256"].setToolTip(info.interpreter_path)

        verify_label = self._fields["interp_verify"]
        if info.interpreter_hash_verified is True:
            verify_label.setText("Verified (matches build manifest)")
            verify_label.setProperty("status", "ok")
        elif info.interpreter_hash_verified is False:
            verify_label.setText("Mismatch against build manifest")
            verify_label.setProperty("status", "warn")
        elif info.interpreter_source == "Updated":
            verify_label.setText("Verified on download (user-updated JAR)")
            verify_label.setProperty("status", "ok")
        elif info.interpreter_source == "Custom (settings.ini)":
            verify_label.setText("Custom override from settings.ini")
            verify_label.setProperty("status", "neutral")
        else:
            verify_label.setText("Live hash computed (source checkout)")
            verify_label.setProperty("status", "neutral")
        verify_label.style().unpolish(verify_label)
        verify_label.style().polish(verify_label)

        self._fields["runtime"].setText(
            f"Python {info.python_version}  ·  PyQt {info.pyqt_version}  ·  Java {info.java_version}"
        )
        self._fields["system"].setText(info.os_info)
        self.adjustSize()
        Desktop.centerWidget(self, self.parentWidget())

    def _open_updater(self) -> None:
        openUpdateDialog(self, on_interpreter_updated=self._reload_info)

    def _copy_info(self) -> None:
        if self._info is None:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self._info.format_clipboard_text())
            create_toast(self.parentWidget() or self, "Version and hash info copied to clipboard.", "success")

    def closeEvent(self, event) -> None:
        if self._loader is not None and self._loader.isRunning():
            self._loader.wait(1000)
        super().closeEvent(event)


def openAboutDialog(parent) -> None:
    """Open the modal About dialog."""
    dialog = AboutDialog(parent)
    dialog.exec_()
    dialog.deleteLater()
