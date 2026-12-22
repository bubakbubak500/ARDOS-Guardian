"""Searchable application event log."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .runtime import ShellRuntime
from ..i18n import tr
from .log_format import render_events


class LogWorkspace(QWidget):
    def __init__(self, runtime: ShellRuntime, parent=None, *, dispatch=False) -> None:
        super().__init__(parent)
        self.runtime = runtime
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        top = QHBoxLayout()
        title = QLabel(tr("log.title"))
        title.setObjectName("PanelHeader")
        self.level = QComboBox()
        self.level.addItem(tr("log.all"), "all")
        self.level.addItem(tr("log.info"), "info")
        self.level.addItem(tr("log.warning"), "warning")
        self.level.addItem(tr("log.error"), "error")
        self.level.currentTextChanged.connect(self.refresh)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("log.filter"))
        self.search.textChanged.connect(self.refresh)
        copy = QPushButton(tr("log.copy"))
        copy.clicked.connect(lambda: self.viewer.selectAll())
        copy.clicked.connect(self._copy)
        top.addWidget(title)
        if dispatch:
            self.setObjectName("DispatchLog")
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
            outer.setContentsMargins(14, 14, 14, 14)
            outer.setSpacing(12)
            top.setSpacing(9)
        else:
            top.addStretch()
        top.addWidget(self.level)
        top.addWidget(self.search, int(dispatch))
        top.addWidget(copy)
        outer.addLayout(top)
        self.viewer = QPlainTextEdit()
        self.viewer.setReadOnly(True)
        self._rendered_events = None
        outer.addWidget(self.viewer, 1)
        self.refresh()

    def invalidate_format(self) -> None:
        """Force a repaint after the application palette/theme changes."""
        self._rendered_events = None
        self.refresh()

    def _copy(self) -> None:
        self.viewer.copy()
        self.viewer.moveCursor(QTextCursor.MoveOperation.End)

    def refresh(self) -> None:
        level = str(self.level.currentData())
        needle = self.search.text().strip().lower()
        events = []
        for event in self.runtime.events.history():
            if level != "all" and event.level.value != level:
                continue
            text = event.display_text
            if needle and needle not in text.lower():
                continue
            events.append(event)
        filtered = tuple(events)
        if filtered != self._rendered_events:
            render_events(self.viewer, filtered)
            self._rendered_events = filtered
