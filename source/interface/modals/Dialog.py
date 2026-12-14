from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QColor, QKeyEvent, QPalette
from PyQt5.QtWidgets import QLabel, QVBoxLayout, QSizePolicy, QLineEdit

from source.interface import createLayout

DIALOG_WIDTH = 320
DIALOG_HEIGHT = 96


class BoxGraphics(QLineEdit):
    def __init__(self, parent, prompt: str):
        super().__init__(parent)
        # The macOS style otherwise removes its layout margins, as for the TextBox of the file dialogs.
        self.setAttribute(Qt.WA_LayoutUsesWidgetRect)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(30)
        self.setReadOnly(False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setPlaceholderText(prompt)
        # The stylesheet cannot color the placeholder in Qt 5.
        palette = self.palette()
        palette.setColor(QPalette.PlaceholderText, QColor("#858585"))
        self.setPalette(palette)


class BoxLogic(BoxGraphics):
    def __init__(self, parent, prompt: str, action: callable):
        super().__init__(parent, prompt)
        if not callable(action):
            raise TypeError("The action must be a callable function")
        self._action: callable = action


class Box(BoxLogic):
    """Line edit that runs the action on Enter, shows the dialog error when it fails, and closes the dialog on Escape or focus loss."""
    def __init__(self, parent, prompt: str, action: callable):
        super().__init__(parent, prompt, action)

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() == Qt.Key.Key_Return:
            if not self._action(self.text()):
                self.selectAll()
                self.parent().showError()
            else:
                self.clearFocus()
        elif event.key() == Qt.Key.Key_Escape:
            # Release focus first: a focus-out during the parent's deletion cannot reach the signal.
            self.clearFocus()
            self.parent().focus.emit("close")
        else:
            super().keyPressEvent(event)

    def focusOutEvent(self, event):
        self.parent().focus.emit("close")


class TitleGraphics(QLabel):
    def __init__(self, parent, title: str):
        super().__init__(parent)
        self.setObjectName("Title")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setText(title)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(30)


class TitleLogic(TitleGraphics):
    def __init__(self, parent, title: str):
        super().__init__(parent, title)


class Title(TitleLogic):
    def __init__(self, parent, title: str):
        super().__init__(parent, title)


class DialogGraphics(QLabel):
    focus = pyqtSignal(str)

    def __init__(self, parent, title: str, prompt: str, action: callable, error: str):
        super().__init__(parent)
        self._error_message = error
        self.configurations(title, prompt, action)

    def configurations(self, title: str, prompt: str, action: callable):
        self.setObjectName("Dialog")
        self.setWindowModality(Qt.WindowModality.NonModal)
        # A popup never takes the activation from its window: a Tool window did, and once it was gone,
        # closing the modal window under it handed the foreground to another application.
        self.setWindowFlags(Qt.Popup | Qt.FramelessWindowHint)
        self.setFixedSize(DIALOG_WIDTH, DIALOG_HEIGHT)

        layout: QVBoxLayout = createLayout(QVBoxLayout, self)
        layout.setContentsMargins(16, 10, 16, 16)
        layout.setSpacing(10)

        title_widget = Title(self, title)
        box = Box(self, prompt, action)
        self.setFocusProxy(box)
        title_widget.setFocusProxy(box)

        self._error = QLabel(self)
        self._error.setObjectName("DialogError")
        self._error.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._error.setWordWrap(True)
        self._error.hide()
        self._box = box

        layout.addWidget(title_widget)
        layout.addWidget(box)
        layout.addWidget(self._error)

        self.setLayout(layout)

    def centerOnParent(self):
        # Qt centers a Tool window on its parent, but places a popup at the origin of the screen.
        frame = self.frameGeometry()
        frame.moveCenter(self.parentWidget().window().frameGeometry().center())
        self.move(frame.topLeft())


class DialogLogic(DialogGraphics):
    def __init__(self, parent, title: str, prompt: str, action: callable, error: str):
        super().__init__(parent, title, prompt, action, error)

    def showError(self):
        self._error.setText(self._error_message)
        self._error.ensurePolished()
        self._error.show()
        layout = self.layout()
        margins = layout.contentsMargins()
        width = self.width() - margins.left() - margins.right()
        # The modal grows so that the error does not cover the name field.
        self.setFixedHeight(DIALOG_HEIGHT + layout.spacing() + self._error.heightForWidth(width))

    def hideError(self):
        self._error.hide()
        self.setFixedHeight(DIALOG_HEIGHT)


class Dialog(DialogLogic):
    """Frameless popup that asks for a text and passes it to the action, which returns True on success."""
    def __init__(self, parent, title: str, prompt: str, action: callable,
                 error: str = "Action failed, try again."):
        super().__init__(parent, title, prompt, action, error)
        self._box.textEdited.connect(self.hideError)
        self.focus.connect(self.onFocusLose)
        self.centerOnParent()
        self.show()
        self.setFocus()

    def onFocusLose(self):
        self.deleteLater()


