"""Compact, read-only views of real routes and local mailbox metadata."""
from __future__ import annotations

import time

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton,
    QSplitter, QStackedWidget, QVBoxLayout, QWidget,
)

from ..i18n import dual, tr
from ..message import Folder
from .mail_workspace import ComposeDialog


def _link(title, slot):
    button = QPushButton(title)
    button.setObjectName("Nav")
    button.clicked.connect(slot)
    return button


def _card(title, action):
    panel = QFrame()
    panel.setObjectName("WorkspacePanel")
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(14, 8, 14, 10)
    layout.setSpacing(5)
    header = QHBoxLayout()
    label = QLabel(title)
    label.setObjectName("PanelHeader")
    header.addWidget(label, 1)
    header.addWidget(action)
    layout.addLayout(header)
    return panel, layout


class RouteDiagram(QWidget):
    """Show a small neighbourhood, always including the selected route's next hop."""
    picked = Signal(str)

    def __init__(self):
        super().__init__()
        self.setMinimumSize(250, 112)
        self.own = ""
        self.links = {}
        self.focus = ""
        self.nodes = {}
        self.setToolTip(dual("Schematic only. Dashed lines show relayed routes.",
                             "Schéma bez měřítka. Přerušovaná čára označuje trasu přes další stanici."))

    def set_routes(self, own, rows, focus=""):
        links = {}
        for row in rows:
            dest = row.destination
            if dest and dest != own:
                links.setdefault(dest, row.preferred if row.preferred not in (dest, own) else "")
        if (self.own, self.links, self.focus) != (own, links, focus):
            self.own, self.links, self.focus = own, links, focus
            self.arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange()

    def arrange(self):
        # Positions are schematic, never estimates of physical distance.
        count = 6 if self.height() >= 180 and self.width() >= 480 else 4
        calls = []
        order = ([self.focus] if self.focus in self.links else []) + list(self.links)
        for dest in order:
            pair = [s for s in (self.links[dest], dest) if s and s not in calls]
            if len(calls) + len(pair) <= count:
                calls.extend(pair)
            if len(calls) == count:
                break
        for key in list(self.nodes):
            if key not in calls + [self.own]:
                button = self.nodes.pop(key)
                button.hide()
                button.deleteLater()
        for key in calls + [self.own]:
            if key not in self.nodes:
                node = QPushButton(self)
                node.setToolTip(key)
                node.setAccessibleName(key)
                node.setObjectName("RouteNode")
                node.setCheckable(True)
                node.clicked.connect(lambda _checked=False, call=key: self.picked.emit(call))
                self.nodes[key] = node
                node.show()
            node = self.nodes[key]
            node.setChecked(key in (self.focus, self.own))
            node.setEnabled(key in self.links)
            width = min(max(68, node.fontMetrics().horizontalAdvance(key) + 22), self.width() // 3 - 6)
            node.setText(node.fontMetrics().elidedText(key, Qt.TextElideMode.ElideRight, width - 10))
            if key == self.own:
                x, y = self.width() // 2, self.height() // 2
            else:
                index = calls.index(key)
                x = (self.width() - width // 2 - 12) if index % 2 else width // 2 + 12
                y = int(self.height() * ((0.22, 0.78, 0.5)[index // 2]))
            node.setGeometry(x - width // 2, y - 14, width, 28)
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            middle = self.rect().center()
            painter.setPen(QColor(77, 161, 164, 75))
            for x in range(6, self.width(), 14):
                for y in range(6, self.height(), 14):
                    painter.drawPoint(x, y)
            for radius in (self.height() // 3, 2 * self.height() // 3):
                painter.drawEllipse(middle, radius, radius)
            for call, button in self.nodes.items():
                if call == self.own:
                    continue
                via = self.links.get(call)
                indirect = via in self.nodes
                source = self.nodes[via].geometry().center() if indirect else middle
                pen = QPen(QColor("#608ec4" if indirect else "#23ac9d"), 2)
                if indirect:
                    pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawLine(source, button.geometry().center())


class RoutesView(QWidget):
    def __init__(self, network):
        super().__init__()
        self.dispatch = True
        self.network = network
        outer = QVBoxLayout(self)
        self.diagram = RouteDiagram()
        self.diagram.picked.connect(self.select)
        outer.addWidget(self.diagram, 1)
        self.stations = QComboBox()
        self.stations.currentTextChanged.connect(self.render)
        actions = QHBoxLayout()
        actions.addWidget(self.stations, 1)
        self.write = QPushButton(dual("Write to station", "Napsat stanici"))
        self.write.setObjectName("primaryAction")
        self.write.clicked.connect(self.compose)
        actions.addWidget(self.write)
        self.table = _link(dual("Route table →", "Tabulka tras →"), self.open_table)
        actions.addWidget(self.table)
        outer.addLayout(actions)
        self.path = QLabel()
        self.path.setTextFormat(Qt.TextFormat.PlainText)
        self.path.setWordWrap(True)
        outer.addWidget(self.path)
        note = QLabel(dual(
            "Schematic only · solid lines show the first hop, dashed lines show relayed destinations.",
            "Schéma bez měřítka · plná čára značí první skok, přerušovaná cíl přes další stanici.",
        ))
        note.setWordWrap(True)
        note.setObjectName("Metadata")
        outer.addWidget(note)
        self.rows = {}

    def refresh(self):
        self.rows = {}
        for row in self.network._route_rows:
            if row.destination != self.network.runtime.config.callsign:
                self.rows.setdefault(row.destination, row)
        stations = self.stations
        if list(self.rows) != [stations.itemText(i) for i in range(stations.count())]:
            old = stations.currentText()
            stations.blockSignals(True)
            stations.clear()
            stations.addItems(list(self.rows))
            if old in self.rows:
                stations.setCurrentText(old)
            stations.blockSignals(False)
        self.render()

    def render(self):
        own = self.network.runtime.config.callsign or "NOCALL"
        dest = self.stations.currentText()
        row = self.rows.get(dest)
        self.diagram.set_routes(own, self.rows.values(), dest)
        self.write.setEnabled(bool(row))
        self.stations.setEnabled(bool(row))
        if row:
            via = row.preferred if row.preferred not in (own, dest) else ""
            path = "  →  ".join(filter(None, (own, via, dest)))
            self.path.setText(f"{path}    ·    {row.source_label}    ·    {row.expires}")
        else:
            self.path.setText(dual("No routes yet. Add a route or listen for stations.",
                                   "Zatím žádné trasy. Přidejte trasu nebo zapněte poslech stanic."))

    def select(self, destination):
        self.stations.setCurrentText(destination)
        self.diagram.arrange()

    def open_table(self):
        self.network.tabs.setCurrentIndex(0)
        for index, row in enumerate(self.network._route_rows):
            if row.destination == self.stations.currentText():
                self.network.routes_table.selectRow(index)
                break

    def compose(self):
        dest = self.stations.currentText()
        if dest in self.rows:
            ComposeDialog(self.network.runtime, self, destination=dest).exec()


class StationOverview(QSplitter):
    def __init__(self, shell, readiness):
        super().__init__(Qt.Orientation.Vertical)
        self.shell = shell
        self.setChildrenCollapsible(False)
        self.addWidget(shell.dispatch_scope)
        bottom = QWidget()
        layout = QVBoxLayout(bottom)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        self.pages = QStackedWidget()
        summary = QWidget()
        row = QHBoxLayout(summary)
        row.setSpacing(12)
        row.setContentsMargins(0, 0, 0, 0)
        inbox, left = _card(tr("mail.inbox"), _link(tr("menu.mail") + " →", self.inbox))
        self.letters = QListWidget()
        self.letters.setObjectName("Recent")
        self.letters.setMinimumHeight(72)
        self.letters.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.letters.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.letters.itemClicked.connect(self.read)
        self.letters.itemActivated.connect(self.read)
        self.signature = None
        left.addWidget(self.letters, 1)
        row.addWidget(inbox, 1)
        routes, right = _card(dual("Network routes", "Trasy v síti"),
                              _link(dual("Detail →", "Detail →"), self.routes))
        self.diagram = RouteDiagram()
        self.diagram.picked.connect(self.routes)
        right.addWidget(self.diagram, 1)
        row.addWidget(routes, 1)
        self.pages.addWidget(summary)
        self.pages.addWidget(readiness)
        layout.addWidget(self.pages, 1)
        footer = QHBoxLayout()
        footer.setSpacing(4)
        self.outbox = _link("", lambda: shell.open_folder(Folder.OUTBOX))
        self.transit = _link("", lambda: shell.open_folder(Folder.TRANSIT))
        self.heard = _link("", self.show_heard)
        for link in (self.outbox, self.transit, self.heard):
            footer.addWidget(link)
        footer.addStretch()
        self.check = _link(dual("Readiness", "Připravenost"),
                           lambda checked: self.pages.setCurrentIndex(int(checked)))
        self.check.setCheckable(True)
        footer.addWidget(self.check)
        layout.addLayout(footer)
        self.addWidget(bottom)
        self.setSizes([320, 220])

    def inbox(self):
        self.shell.open_folder(Folder.INBOX)

    def read(self, item):
        message_id = item.data(Qt.ItemDataRole.UserRole)
        if message_id is not None:
            self.shell.open_folder(Folder.INBOX, message_id)

    def routes(self, destination=""):
        network = self.shell.workspace_names["network"]
        network.tabs.setCurrentWidget(network.diagram_page)
        self.shell._show_workspace("network")
        if isinstance(destination, str) and destination:
            network.diagram_page.select(destination)

    def show_heard(self):
        self.shell.workspace_names["network"].tabs.setCurrentIndex(1)
        self.shell._show_workspace("network")

    def refresh(self):
        runtime = self.shell.runtime
        snap = runtime.snapshots.read()
        self.outbox.setText(f"{tr('mail.outbox')}  {snap.mailbox.outbox}")
        self.transit.setText(f"{tr('mail.transit')}  {snap.mailbox.transit}")
        self.heard.setText(dual("Heard", "Slyšené") + f"  {snap.network.heard_stations}")
        now = time.monotonic()
        network = self.shell.workspace_names["network"]
        rows = network._build_route_rows(now, runtime.heard.active(now), runtime.operations.net.discovery)
        self.diagram.set_routes(runtime.config.callsign or "NOCALL", rows)
        messages = sorted(runtime.mailstore.list(Folder.INBOX),
                          key=lambda m: m.get("received_at") or m.get("created") or 0,
                          reverse=True)[:3]
        if messages == self.signature:
            return
        self.signature = messages
        self.letters.clear()
        if not messages:
            self.letters.addItem(dual("No incoming mail", "Zatím žádné přijaté zprávy"))
        for message in messages:
            prefix = "" if message.get("read") else "●  "
            label = f"{prefix}{message['source']}    {message.get('subject') or tr('mail.no_subject')}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, message["msg_id"])
            item.setToolTip(label)
            self.letters.addItem(item)
