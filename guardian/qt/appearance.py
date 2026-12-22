"""One-time workspace choice, deliberately independent of the station profile."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ..assets import get_ico_path
from ..i18n import dual

LAYOUT_KEY = "ui/workspace_layout"
CLASSIC = "classic"
DISPATCH = "dispatch"


def layouts():
    return (
        (CLASSIC, dual("Classic", "Klasické")),
        (DISPATCH, dual("Dispatch", "Dispečink")),
    )


def current_layout(settings):
    return DISPATCH if settings.value(LAYOUT_KEY) == DISPATCH else CLASSIC


class LayoutChooser(QDialog):
    def __init__(self):
        super().__init__()
        self.choice = None
        self.setWindowTitle("Guardian")
        self.setWindowIcon(QIcon(str(get_ico_path())))
        self.setStyleSheet("""
            QDialog { background: #101c2a; }
            QLabel { color: #b6c8d9; font-size: 13px; background: transparent; }
            QPushButton { background: #1a2c3d; border: 1px solid #395269;
                border-radius: 12px; min-height: 72px; padding: 0; }
            QPushButton:focus, QPushButton:hover { border: 1px solid #5ae3ce; background: #173c43; }
            QPushButton:pressed { background: #24535a; }
            QLabel#ChoiceHeading { font-size: 16px; font-weight: 600; color: #f0f7ff; }
            QLabel#ChoiceArrow { font-size: 21px; color: #5ae3ce; }
        """)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 22, 24, 22)
        outer.setSpacing(16)
        title = QHBoxLayout()
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(42, 42))
        title.addWidget(logo)
        heading = QLabel(dual("Choose your workspace", "Vyberte si pracovní prostředí"))
        heading.setStyleSheet("font-size: 20px; font-weight: 600; color: #f0f7ff")
        title.addWidget(heading, 1)
        outer.addLayout(title)
        for key, name in reversed(layouts()):
            description = (
                dual("Mail, radio controls and live spectrum",
                     "Pošta, ovládání rádií a živé spektrum")
                if key == DISPATCH else
                dual("Original layout with the station checklist",
                     "Původní rozhraní s kontrolou stanice")
            )
            button = QPushButton()
            button.setObjectName(key)
            button.setAccessibleName(name)
            button.setAccessibleDescription(description)
            line = QHBoxLayout(button)
            line.setContentsMargins(18, 12, 18, 12)
            labels = QVBoxLayout()
            labels.setSpacing(4)
            caption = QLabel(name)
            caption.setObjectName("ChoiceHeading")
            labels.addWidget(caption)
            labels.addWidget(QLabel(description))
            line.addLayout(labels, 1)
            arrow = QLabel("→")
            arrow.setObjectName("ChoiceArrow")
            line.addWidget(arrow)
            for label in button.findChildren(QLabel):
                label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            button.setMinimumSize(max(362, line.sizeHint().width() + 40),
                                  max(74, line.sizeHint().height() + 4))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.clicked.connect(lambda _checked=False, value=key: self.select(value))
            outer.addWidget(button)
        note = QLabel(dual(
            "You can switch later in Station settings → Appearance.",
            "Rozhraní můžete změnit v Nastavení stanice → Vzhled.",
        ))
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(note)

    def select(self, value):
        self.choice = value
        self.accept()


def choose_once(settings):
    if settings.value(LAYOUT_KEY) in (CLASSIC, DISPATCH):
        return True
    dialog = LayoutChooser()
    if not dialog.exec():
        return False
    settings.setValue(LAYOUT_KEY, dialog.choice)
    settings.sync()
    return True
