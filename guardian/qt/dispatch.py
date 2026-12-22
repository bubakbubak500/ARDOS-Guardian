"""Dispatch workspace. All commands go through the existing shell and radio controls."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from time import monotonic

import numpy as np
from PySide6.QtCore import QRectF, QSize, QTimer, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QComboBox, QFrame, QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy,
    QToolButton, QVBoxLayout, QWidget,
)

from ..i18n import dual, tr
from .spectrum_window import SpectrumAnalyzer, WaterfallScope
from .theme import ThemePreference


_PATHS = {
    "home": "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
    "mail": "M2 5h20v14H2z M2 5l10 8L22 5",
    "network": "M9 2h6v6H9z M2 16h6v6H2z M16 16h6v6h-6z M5 16v-4h14v4 M12 8v4",
    "log": "M4 3h16v18H4z M8 8h8 M8 12h8 M8 16h4",
    "station_lab": "M5 3v10m0 4v4 M12 3v4m0 4v10 M19 3v8m0 4v6 "
                   "M3 13h4v4H3z M10 7h4v4h-4z M17 11h4v4h-4z",
    "compose": "M12 4H3v17h17v-9 M9 15l1-4L19 2l3 3-9 9z M17 4l3 3",
    "sun": "M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0 M12 2v2 M12 20v2 "
           "M2 12h2 M20 12h2 M5 5l1.5 1.5 M17.5 17.5L19 19 M5 19l1.5-1.5 M17.5 6.5L19 5",
    "moon": "M20.7 14a9 9 0 0 1-11-11 9.2 9.2 0 1 0 11 11z",
    "menu": "M3 5h18 M3 12h18 M3 19h18",
    "map": "M2 5l7-3 6 3 7-3v17l-7 3-6-3-7 3z M9 2v17 M15 5v17",
    "radio": "M12 12v10 M8 8a6 6 0 0 0 0 8 M16 8a6 6 0 0 1 0 8 "
             "M5 5a10 10 0 0 0 0 14 M19 5a10 10 0 0 1 0 14 M11 12h2",
}


def _icon(name, color, *, square=False):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{_PATHS[name]}" stroke="{color}" stroke-width="1.8" '
           'stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>')
    pixmap = QPixmap(48 if square else 60, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        QSvgRenderer(svg.encode()).render(painter, QRectF(0, 0, 48, 48))
    return QIcon(pixmap)


def _label(name, text=""):
    label = QLabel(text)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _button(text, slot, name=""):
    button = QPushButton(text)
    button.setObjectName(name)
    button.clicked.connect(slot)
    return button


def _row(widget, margins=(10, 6, 10, 6)):
    row = QHBoxLayout(widget)
    row.setContentsMargins(*margins)
    row.setSpacing(6)
    return row


class RadioCard(QFrame):
    def __init__(self, number, shell):
        super().__init__()
        self.number = number
        self.shell = shell
        self.setObjectName("RadioCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = _row(self, (12, 9, 12, 9))
        layout.setSpacing(10)
        self.state = _label("RxBadge")
        layout.addWidget(self.state)
        column = QVBoxLayout()
        column.setSpacing(1)
        self.frequency = _label("Dial")
        self.device = _label("Device")
        for label in (self.frequency, self.device):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            column.addWidget(label)
        layout.addLayout(column, 1)
        self.action = _button("", self.invoke, "RadioAction")
        layout.addWidget(self.action)

    def target(self):
        return self.shell if self.number == 1 else self.shell.second_radio_panel

    def next_button(self):
        panel = self.target()
        ops = self.shell.runtime.operations if self.number == 1 else panel.operations()
        if ops is None:
            return None
        snapshot = ops.snapshots.read()
        if ops.audio_transport is not None or snapshot.network.control_channel_active:
            return panel.control_button
        if ops.config.radio_backend != "none" and not snapshot.radio.connected:
            return panel.radio_button
        if ops.config.payload_backend == "vara_p2p" and not snapshot.vara.command_connected:
            return panel.vara_button
        return panel.control_button

    def invoke(self):
        # If hardware changed since paint, never execute a different command.
        target = self.next_button()
        if target is not None and self.action.text() == target.text():
            target.click()
            self.shell._refresh()

    def refresh(self, ops):
        self.setVisible(ops is not None)
        if ops is None:
            return
        snap = ops.snapshots.read()
        cfg = ops.config
        badge = ("TX" if snap.radio.ptt else "RX" if snap.network.control_channel_active
                 else dual("Idle", "Klid") if snap.radio.connected else "—")
        self.state.setText(f"R{self.number} · {badge}")
        role = "tx" if snap.radio.ptt else "rx" if badge == "RX" else "idle"
        if self.state.property("signal") != role:
            self.state.setProperty("signal", role)
            self.state.style().unpolish(self.state)
            self.state.style().polish(self.state)
        hz = ops.current_frequency()
        mode = snap.radio.mode or ""
        if hz:
            frequency = f"{hz / 1e6:.6f}".rstrip("0") if hz % 1000 else f"{hz / 1e6:.3f}"
            self.frequency.setText(f"{frequency} MHz  {mode}")
        else:
            self.frequency.setText(dual("No frequency", "Bez kmitočtu"))
        modem = {"ofdm_vhf": f"SC-FTN {cfg.g2_bandwidth}", "ardop": "ARDOP 500 Hz"}.get(
            cfg.payload_backend, f"VARA {cfg.vara_mode}"
        )
        description = f"{cfg.radio or cfg.radio_backend}   ·   {modem}"
        if cfg.payload_backend == "ofdm_vhf" and cfg.uses_aioc_audio():
            drive = ops.sc_ftn_drive()
            if drive is not None:
                description += f"   ·   AIOC TX {drive:.1%}"
        self.device.setText(self.device.fontMetrics().elidedText(
            description, Qt.TextElideMode.ElideRight, max(80, self.device.width())
        ))
        self.device.setToolTip(description)
        self.frequency.setToolTip(self.frequency.text())
        button = self.next_button()
        self.action.setText(button.text())
        self.action.setEnabled(button.isEnabled())


class DispatchBar(QWidget):
    """Navigation, radio commands and the original menus in one responsive bar."""

    def __init__(self, shell):
        super().__init__()
        self.shell = shell
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(9)
        navigation = QFrame()
        navigation.setObjectName("DispatchNav")
        row = _row(navigation)
        self.logo = QLabel()
        self.logo.setPixmap(shell.windowIcon().pixmap(32, 32))
        self.logo.setAccessibleName("Guardian")
        row.addWidget(self.logo)
        self.brand = _label("Brand", "Guardian")
        row.addWidget(self.brand)
        self.links = {}
        for key, title in (
            ("home", dual("Station", "Provoz")),
            ("mail", tr("menu.mail")),
            ("network", tr("menu.network")),
            ("log", dual("Log", "Deník")),
            ("station_lab", "Auto Tune"),
        ):
            action = shell.workspace_actions[key]
            button = _button(title, action.trigger, "Nav")
            button.setCheckable(True)
            action.toggled.connect(button.setChecked)
            button.setChecked(action.isChecked())
            # Re-clicking the current destination must keep it selected.
            button.clicked.connect(lambda _checked, b=button: b.setChecked(True))
            self.links[key] = button
            row.addWidget(button)
        self.tools = QToolButton()
        self.tools.setText(dual("Tools ▾", "Nástroje ▾"))
        self.tools.setMenu(shell.tools_menu)
        self.tools.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        row.addWidget(self.tools)
        row.addStretch()
        self.identity = _label("Identity")
        row.addWidget(self.identity)
        self.theme = _button("", self.toggle_theme, "Nav")
        self.theme.setAccessibleName(tr("menu.theme"))
        self.theme.setToolTip(tr("menu.theme"))
        row.addWidget(self.theme)
        row.addWidget(_button(tr("menu.settings").replace("&", ""), shell._show_settings, "Nav"))
        self.menu_button = QToolButton()
        self.menu_button.setAccessibleName(dual("All menus", "Všechny nabídky"))
        self.menu_button.setToolTip(self.menu_button.accessibleName())
        menu = QMenu(self.menu_button)
        for action in shell.menuBar().actions():
            menu.addAction(action)
        self.menu_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu_button.setMenu(menu)
        row.addWidget(self.menu_button)
        outer.addWidget(navigation)

        actions = _row(None, (2, 0, 2, 0))
        self.title = _label("DispatchTitle")
        actions.addWidget(self.title)
        actions.addStretch()
        self.clock = _label("Clock")
        actions.addWidget(self.clock)
        self.details = _button(dual("Radio controls", "Ovládání rádií"), self.expand)
        self.details.setCheckable(True)
        actions.addWidget(self.details)
        self.map_button = _button(tr("map.menu").replace("&", ""), shell.show_map)
        actions.addWidget(self.map_button)
        actions.setSpacing(9)
        self.compose = _button(tr("mail.compose"), shell.workspace_names["mail"].compose,
                               "primaryAction")
        actions.addWidget(self.compose)
        outer.addLayout(actions)
        self.cards = _row(None, (0, 0, 0, 0))
        self.cards.setSpacing(12)
        self.first = RadioCard(1, shell)
        self.second = RadioCard(2, shell)
        self.cards.addWidget(self.first, 1)
        self.cards.addWidget(self.second, 1)
        outer.addLayout(self.cards)
        self.set_theme(shell.theme_controller.tokens)
        shell.theme_controller.theme_changed.connect(self.set_theme)

    def expand(self, checked):
        self.shell.radio_details.setVisible(checked)

    def set_theme(self, tokens):
        dark = self.shell.theme_controller.effective_theme == ThemePreference.DARK
        self.theme.setIcon(_icon("sun" if dark else "moon", tokens.text_primary, square=True))
        self.theme.setToolTip(dual("Light theme", "Světlý motiv") if dark
                              else dual("Dark theme", "Tmavý motiv"))
        self.menu_button.setIcon(_icon("menu", tokens.text_primary, square=True))
        self.icons = {key: _icon(key, tokens.text_primary) for key in (*self.links, "map", "radio")}
        for key in self.links:
            self.icons[key].addPixmap(_icon(key, tokens.accent).pixmap(60, 48),
                                      QIcon.Mode.Normal, QIcon.State.On)
        self.compose.setIconSize(QSize(20, 16))
        self.compose.setIcon(_icon("compose", tokens.text_inverse))
        self.wide = None
        self.fit(self.shell.width())

    def toggle_theme(self):
        choice = (ThemePreference.LIGHT if self.shell.theme_controller.effective_theme == ThemePreference.DARK
                  else ThemePreference.DARK)
        self.shell.theme_actions[choice].trigger()

    def fit(self, width):
        # Use the outer width so the previous row's size hint cannot prevent
        # a compact layout from being reached when shrinking the window.
        wide = width >= 1010
        if self.wide != wide:
            self.wide = wide
            for key, button in self.links.items():
                button.setIconSize(QSize(20, 16))
                button.setIcon(self.icons[key] if wide else QIcon())
            for key, button in (("radio", self.details), ("map", self.map_button)):
                button.setIconSize(QSize(20, 16))
                button.setIcon(self.icons[key] if wide else QIcon())
        self.brand.setVisible(width >= 860)
        self.tools.setVisible(width >= 1024)
        self.identity.setVisible(width >= 1150)
        self.clock.setVisible(width >= 890)
        for card in (self.first, self.second):
            card.action.setVisible(width >= 920 or self.second.isHidden())

    def refresh(self):
        window = self.shell
        self.identity.setText(window.runtime.config.callsign or "NOCALL")
        self.clock.setText(datetime.now(timezone.utc).strftime("%H:%M UTC  "))
        self.first.refresh(window.runtime.operations)
        self.second.refresh(window.second_radio_panel.operations())
        self.fit(window.width())
        count = window.runtime.snapshots.read().mailbox.unread
        self.links["mail"].setText(tr("menu.mail") + (f"  {count}" if count else ""))

    def show_workspace(self, name):
        titles = {"home": dual("Station", "Provoz stanice"),
                  "network": dual("Radio network", "Rádiová síť")}
        self.title.setText(titles.get(name, self.shell.workspace_actions[name].text()))


class DispatchScope(QFrame):
    """Observe the selected radio's existing audio buffers without opening devices."""

    def __init__(self, shell):
        super().__init__()
        self.shell = shell
        self.setObjectName("DispatchScope")
        self.source = None
        self.blocks = deque(maxlen=64)
        self.last_audio = self.clip_until = 0.0
        self.analyzer = SpectrumAnalyzer()
        self.timer = QTimer(self)
        self.timer.setInterval(80)
        self.timer.timeout.connect(self.tick)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 12)
        outer.setSpacing(9)
        top = _row(None, (0, 0, 0, 0))
        self.selector = QComboBox()
        self.selector.addItem("R1")
        top.addWidget(self.selector)
        self.status = _label("Device")
        self.status.setWordWrap(True)
        top.addWidget(self.status, 1)
        self.pause = _button(dual("Pause", "Pozastavit"), self.pause_changed)
        self.pause.setCheckable(True)
        top.addWidget(self.pause)
        self.scope = WaterfallScope()
        self.scope.setProperty("dispatchScope", True)
        self.scope.setMinimumHeight(145)
        top.addWidget(_button(dual("Clear", "Vymazat"), self.scope.clear))
        outer.addLayout(top)
        outer.addWidget(self.scope, 1)

    def pause_changed(self, paused):
        self.pause.setText(dual("Resume", "Pokračovat") if paused else dual("Pause", "Pozastavit"))

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()
        self.tick()

    def hideEvent(self, event):
        self.detach()
        super().hideEvent(event)

    def detach(self):
        self.timer.stop()
        if self.source is not None and self.source.spectrum_sink is self.blocks:
            self.source.spectrum_sink = None
        self.source = None
        # A callback already in flight must not deliver R1 samples to R2.
        self.blocks = deque(maxlen=64)
        self.last_audio = self.clip_until = 0.0
        self.analyzer.shutdown()
        self.scope.clear()

    def tick(self):
        second = self.shell.second_radio_panel.operations()
        if second and self.selector.count() == 1:
            self.selector.addItem("R2")
        if not second and self.selector.count() > 1:
            self.selector.removeItem(1)
        ops = second if self.selector.currentIndex() == 1 else self.shell.runtime.operations
        source = ops.audio_transport
        if not hasattr(source, "spectrum_sink"):
            source = None
        if self.source is not source:
            self.detach()
            self.timer.start()
            self.source = source
            self.analyzer = SpectrumAnalyzer()
            if source is not None:
                source.spectrum_sink = self.blocks
        if source is None:
            self.status.setText(dual("No control audio · RX monitor idle",
                                     "Bez zvuku řízení · monitor RX čeká"))
            return
        self.scope.set_mode(ops.config.vara_mode)
        if self.pause.isChecked():
            return
        ready = self.analyzer.take_ready()
        if ready is not None:
            self.scope.push_db(*ready)
        now = monotonic()
        if not self.blocks:
            if now > max(self.last_audio + 1, self.clip_until):
                self.status.setText(dual("Waiting for RX audio", "Čekám na zvuk RX"))
            return
        blocks = [self.blocks.popleft() for _ in range(len(self.blocks))]
        samples = np.concatenate(blocks)
        if not samples.size:
            return
        peak = float(np.max(np.abs(samples)))
        self.last_audio = now
        db = 20 * np.log10(max(peak, 1e-6))
        if peak >= 0.995:
            self.clip_until = now + 2
        if now < self.clip_until:
            self.status.setText(dual("RX near clipping · lower the input gain",
                                     "RX na hranici přebuzení · snižte vstupní úroveň"))
        else:
            self.status.setText(f"RX · {db:.1f} dBFS · {source.actual_input_device_name}")
        self.analyzer.submit(samples, source.fs, self.scope.max_frequency,
                             min(512, max(200, self.scope.width() - 58)))
