"""Task-oriented, bilingual Guardian settings dialog."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QSettings, Signal, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..callsigns import modem_address, normalize_address
from ..config import (
    SC_FTN_BANDWIDTHS,
    SC_FTN_WAVEFORM,
    StationConfig,
    radio_profile_name,
)
from ..ofdm.automatic import automatic_g2_policy
from ..waveforms.config import profile_for
from ..i18n import Language, dual, language, set_language, tr
from ..install.dependencies import find_vara_fm, find_vara_hf
from ..install.hamlib_installer import existing_rigctld
from ..modem.audio import match_device_name, scan_audio_devices
from ..protocol import MAX_PTT_DELAY_MS, PTT_DELAY_STEP_MS
from ..radio.digirig import AUDIO_PTT, SERIAL_PTT, list_gpio_devices
from ..radio.presets import CURATED, load_hamlib_models
from ..radio.usb_serial import list_serial_ports, port_device
from .theme import ThemePreference
from .appearance import DISPATCH, LAYOUT_KEY, current_layout, layouts
from .inputs import FrequencySpinBox, UppercaseLineEdit, callsign_list
from .window_geometry import fit_dialog_to_screen

def _spin(minimum: int, maximum: int, value: int) -> QSpinBox:
    widget = QSpinBox()
    widget.setRange(minimum, maximum)
    widget.setValue(value)
    return widget


class PathField(QWidget):
    """A path with a Browse button, and what detection found when it is empty.

    An empty field means "follow detection", not "nothing is installed" -- but
    it looked identical to a station whose VARA was genuinely missing. Showing
    the detected path keeps the field honest without pinning it: the value only
    becomes an override once the operator types or browses to one.
    """

    def __init__(
        self,
        value: str = "",
        executable: str = "*.exe",
        detected: str | None = None,
    ):
        super().__init__()
        self.executable = executable
        self.detected = detected
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.edit = QLineEdit(value)
        if detected:
            self.edit.setPlaceholderText(
                dual(
                    f"Detected automatically: {detected}",
                    f"Nalezeno automaticky: {detected}",
                )
            )
            self.edit.setToolTip(
                dual(
                    "Leave empty to keep following the detected installation. "
                    f"Guardian is using {detected}.",
                    "Ponechte prázdné, aby Guardian dál používal nalezenou "
                    f"instalaci. Nyní používá {detected}.",
                )
            )
        else:
            self.edit.setPlaceholderText(
                dual("Not detected", "Nenalezeno")
            )
        browse = QPushButton(dual("Browse…", "Procházet…"))
        browse.clicked.connect(self._browse)
        layout.addWidget(self.edit, 1)
        layout.addWidget(browse)

    def _browse(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            dual("Select executable", "Vyberte spustitelný soubor"),
            self.edit.text(),
            dual(
                f"Executable ({self.executable});;All files (*)",
                f"Spustitelný soubor ({self.executable});;Všechny soubory (*)",
            ),
        )
        if path:
            self.edit.setText(path)

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, value: str) -> None:  # noqa: N802 - mirrors QLineEdit
        self.edit.setText(str(value or ""))


class SettingsDialog(QDialog):
    saved = Signal()

    def __init__(
        self,
        config: StationConfig,
        theme: ThemePreference,
        parent=None,
        *,
        settings: QSettings | None = None,
        operations=None,
        radio_only: bool = False,
        guard_mesh_panel=None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.radio_only = radio_only
        self.second_editor = None
        self.settings = settings or QSettings()
        # Only the live station can key a radio. Without it (tests, previews)
        # the PTT test is offered but disabled rather than hidden, so the
        # dialog looks the same wherever it is opened.
        self.operations = operations
        self.setWindowTitle(tr("settings.title"))
        # The previous fixed floor put the Save/Cancel row below the work area
        # on a 1366x768 monitor at 125% scaling.  Each tab owns its vertical
        # scroll area and this readable floor is capped to the actual monitor.
        self._tab_scrolls: list[QScrollArea] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)
        intro = QLabel(tr("settings.intro"))
        intro.setObjectName("Metadata")
        intro.setWordWrap(True)
        outer.addWidget(intro)
        self.error = QLabel()
        self.error.setProperty("statusRole", "danger")
        self.error.setWordWrap(True)
        self.error.hide()
        outer.addWidget(self.error)

        self.tabs = QTabWidget()
        modern = current_layout(self.settings) == DISPATCH
        self.dispatch = not radio_only and modern
        if self.dispatch:
            intro.setText(tr("settings.title"))
            intro.setObjectName("SettingsHeading")
            outer.setContentsMargins(18, 16, 18, 16)
            outer.setSpacing(14)
            panes = QHBoxLayout()
            panes.setSpacing(14)
            self.sections = QListWidget()
            self.sections.setObjectName("Sections")
            self.sections.setWordWrap(True)
            panes.addWidget(self.sections)
            panes.addWidget(self.tabs, 1)
            outer.addLayout(panes, 1)
        else:
            outer.addWidget(self.tabs, 1)
        self._build_identity()
        self._build_radio()
        self._build_audio()
        self._build_vara()
        self._build_payload_options()
        self._build_network()
        self._build_appearance(theme)
        self._build_ardos_cz()
        if radio_only:
            if modern:
                outer.setContentsMargins(0, 0, 0, 0)
                self.setObjectName("EmbeddedRadio")
                self.tabs.setObjectName("EmbeddedTabs")
                self.tabs.tabBar().setDrawBase(False)
            for index in (0, 4, 5, 6, 7):
                self.tabs.setTabVisible(index, False)
            self.tabs.setCurrentIndex(1)
            intro.hide()
            self.setWindowFlags(Qt.WindowType.Widget)
        else:
            self._build_dual_radio(theme)
            from .guard_mesh_dialog import GuardMeshPanel
            self.guard_mesh_panel = guard_mesh_panel if guard_mesh_panel is not None else GuardMeshPanel(self)
            self.guard_mesh_scroll = QScrollArea()
            self.guard_mesh_scroll.setWidgetResizable(True)
            self.guard_mesh_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
            self.guard_mesh_scroll.setWidget(self.guard_mesh_panel)
            mesh_page = self.guard_mesh_scroll
            if self.dispatch:
                mesh_page = QWidget()
                mesh_layout = QVBoxLayout(mesh_page)
                mesh_layout.setContentsMargins(12, 16, 12, 8)
                heading = QLabel("Guard Mesh")
                heading.setObjectName("PanelHeader")
                mesh_layout.addWidget(heading)
                mesh_layout.addWidget(self.guard_mesh_scroll, 1)
            self._tab_scrolls.append(self.guard_mesh_scroll)
            self.tabs.addTab(mesh_page, "Guard Mesh")
        titles = [self.tabs.tabText(i) for i in range(self.tabs.count())]
        if modern:
            # Tab bars interpret ampersands as accelerators. Section lists
            # and headings are plain text and need the original captions.
            for index, title in enumerate(titles):
                self.tabs.setTabText(index, title.replace("&", "&&"))
        if self.dispatch:
            self.sections.addItems(titles)
            self.sections.ensurePolished()
            metrics = self.sections.fontMetrics()
            widest = max(metrics.horizontalAdvance(title) for title in titles)
            self.sections.setFixedWidth(max(202, widest + 56))
            self.sections.currentRowChanged.connect(self.tabs.setCurrentIndex)
            self.tabs.currentChanged.connect(self.sections.setCurrentRow)
            self.sections.setCurrentRow(self.tabs.currentIndex())
            self.tabs.tabBar().setDrawBase(False)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Apply
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setText(
            tr("common.save")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(
            tr("common.cancel")
        )
        self.buttons.button(QDialogButtonBox.StandardButton.Apply).setText(
            tr("common.apply")
        )
        self.buttons.accepted.connect(self._save_and_accept)
        self.buttons.rejected.connect(self.reject)
        self.buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(
            self.apply
        )
        outer.addWidget(self.buttons)
        if self.dispatch:
            save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
            save.setObjectName("primaryAction")
            save.style().polish(save)
        if radio_only:
            self.buttons.hide()
        if not radio_only:
            fit_dialog_to_screen(
                self,
                preferred_size=(960, 650),
                minimum_size=(680, 420),
            )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "sections"):
            sidebar = event.size().width() >= 638 + self.sections.width()
            self.sections.setVisible(sidebar)
            self.tabs.tabBar().setVisible(not sidebar)
            compact = event.size().height() < 540
            self._second_heading.setVisible(not compact)
            self._second_layout.setSpacing(7 if compact else 12)
            self._second_layout.setContentsMargins(16, 8 if compact else 16, 16, 12)

    def _build_dual_radio(self, theme) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        if self.dispatch:
            layout.setContentsMargins(18, 16, 18, 16)
            layout.setSpacing(12)
            heading = QLabel(dual("Two radios", "Dvě rádia"))
            self._second_heading = heading
            heading.setObjectName("PanelHeader")
            layout.addWidget(heading)
        self.dual_radio_enabled = QCheckBox(dual("Enable two radios", "Zapnout dvě rádia"))
        self.dual_radio_enabled.setChecked(self.config.dual_radio_enabled)
        layout.addWidget(self.dual_radio_enabled)
        note = QLabel(dual(
            "Radio 2 shares the mailbox and station callsign. Select its own audio devices, "
            "and CAT port. When using VARA, use separate instances with different TCP ports "
            "and configure those ports in VARA. For AIOC/no CAT, enter the actual dial frequency.",
            "Rádio 2 sdílí poštu a volací značku. Vyberte jeho vlastní zvuková zařízení, "
            "a CAT port. Při použití VARA používejte samostatné instance s odlišnými TCP porty "
            "a nastavte tyto porty i ve VARA. U AIOC / bez CAT zadejte skutečnou frekvenci rádia."))
        note.setWordWrap(True)
        if self.dispatch:
            note.setObjectName("Metadata")
        layout.addWidget(note)
        self._second_layout = layout
        self._second_theme = theme
        if self.dispatch:
            # The embedded pages already scroll. Keep their tabs stationary.
            self.tabs.addTab(page, heading.text())
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setWidget(page)
            self._tab_scrolls.append(scroll)
            self.tabs.addTab(scroll, dual("Two radios", "Dvě rádia"))
        self.dual_radio_enabled.toggled.connect(self._toggle_second_editor)
        self._toggle_second_editor(self.config.dual_radio_enabled)

    def _toggle_second_editor(self, enabled) -> None:
        if enabled and self.second_editor is None:
            config = self.config.second_radio_config()
            config._save_disabled = True
            coordinator = getattr(self.operations, "coordinator", None)
            second = (coordinator.radios[1] if coordinator and len(coordinator.radios) > 1 else None)
            self.second_editor = SettingsDialog(config, self._second_theme, self,
                settings=self.settings, operations=second, radio_only=True)
            if self.dispatch:
                self.second_editor.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored)
                self.second_editor.setMinimumHeight(115)
            self._second_layout.addWidget(self.second_editor, 1)
        if self.second_editor is not None:
            self.second_editor.setVisible(enabled)

    def _page(self, title: str, description: str) -> QFormLayout:
        page = QWidget()
        page.setSizePolicy(
            QSizePolicy.Policy.Preferred,
            QSizePolicy.Policy.Preferred,
        )
        layout = QFormLayout(page)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setHorizontalSpacing(16)
        layout.setVerticalSpacing(10)
        if self.dispatch:
            layout.setContentsMargins(20, 18, 20, 18)
            heading = QLabel(title)
            heading.setObjectName("PanelHeader")
            layout.addRow(heading)
        elif current_layout(self.settings) == DISPATCH:
            layout.setContentsMargins(0, 4, 8, 8)
        layout.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )
        label = QLabel(description)
        label.setObjectName("Metadata")
        label.setWordWrap(True)
        layout.addRow(label)
        scroll = QScrollArea()
        scroll.setObjectName("SettingsPageScroll")
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        scroll.setWidget(page)
        self._tab_scrolls.append(scroll)
        self.tabs.addTab(scroll, title)
        return layout

    def _build_identity(self) -> None:
        form = self._page(
            tr("settings.station"),
            dual(
                "Your station identity is used in every control frame and message.",
                "Identita stanice se používá v každém řídicím rámci a zprávě.",
            ),
        )
        self.callsign = UppercaseLineEdit(self.config.callsign)
        self.callsign.setPlaceholderText("OK1AAA")
        self.operator_name = QLineEdit(self.config.operator_name)
        form.addRow(dual("Callsign", "Volací značka"), self.callsign)
        form.addRow(dual("Operator name", "Jméno operátora"), self.operator_name)

        self.notify_incoming = QCheckBox(tr("settings.notify_incoming"))
        self.notify_incoming.setChecked(self.config.notify_incoming)
        self.notify_incoming.setToolTip(tr("settings.notify_incoming_hint"))
        self.notify_sound = QCheckBox(tr("settings.notify_sound"))
        self.notify_sound.setChecked(self.config.notify_sound)
        self.notify_sound.setToolTip(tr("settings.notify_sound_hint"))
        form.addRow(self.notify_incoming)
        form.addRow(self.notify_sound)

        # Recovery, not housekeeping: when the mailbox state itself is the
        # problem, the operator needs a way back to a clean slate.
        self.clear_mail_button = QPushButton(tr("settings.clear_mail"))
        self.clear_mail_button.setToolTip(tr("settings.clear_mail_hint"))
        self.clear_mail_button.clicked.connect(self._clear_mail)
        self.clear_mail_button.setEnabled(self.operations is not None)
        clear_row = QWidget()
        clear_layout = QHBoxLayout(clear_row)
        clear_layout.setContentsMargins(0, 12, 0, 0)
        clear_layout.setSpacing(6)
        clear_layout.addWidget(self.clear_mail_button)
        clear_layout.addStretch(1)
        form.addRow("", clear_row)

    def _clear_mail(self) -> None:
        if self.operations is None:
            return
        count = len(self.operations.mailstore.list())
        answer = QMessageBox.question(
            self,
            tr("settings.clear_mail"),
            tr("settings.clear_mail_confirm", count=count),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        removed = self.operations.clear_mailstore()
        if removed < 0:
            QMessageBox.warning(
                self,
                tr("settings.clear_mail"),
                tr("settings.clear_mail_busy"),
            )
            return
        QMessageBox.information(
            self,
            tr("settings.clear_mail"),
            tr("settings.clear_mail_done", count=removed),
        )

    def _build_radio(self) -> None:
        form = self._page(
            tr("settings.radio"),
            dual(
                "Choose how Guardian keys and tunes the radio. Hamlib uses "
                "rigctld. Digirig supports serial, USB GPIO and audio PTT.",
                "Zvolte způsob klíčování a ladění rádia. Hamlib používá rigctld; "
                "Digirig podporuje sériové, USB GPIO a zvukové PTT.",
            ),
        )
        self.manual_frequency = FrequencySpinBox()
        self.manual_frequency.setValue(int(self.config.manual_frequency_hz or 0))
        form.addRow(dual("Dial frequency (without CAT)", "Frekvence rádia (bez CAT)"), self.manual_frequency)
        self.radio_backend = QComboBox()
        self.radio_backend.addItem(
            dual("No radio control", "Bez řízení rádia"), "none"
        )
        self.radio_backend.addItem("Hamlib / rigctld", "hamlib")
        self.radio_backend.addItem("Digirig / FLRig", "digirig")
        self.radio_backend.addItem(
            dual("VOX / serial PTT", "VOX / sériové PTT"), "vox"
        )
        self.radio_backend.addItem(
            "Guardian K5FW / AIOC UART", "guardian_k5"
        )
        self.radio_backend.addItem(
            "Guardian K61FW / AIOC UART", "guardian_k61"
        )
        index = self.radio_backend.findData(self.config.radio_backend)
        self.radio_backend.setCurrentIndex(max(0, index))
        self.radio_model = QComboBox()
        self.radio_model.addItem(
            dual("Select a supported radio…", "Vyberte podporované rádio…"),
            0,
        )
        for preset in CURATED:
            if preset.backend == "hamlib" and preset.rig_model > 0:
                self.radio_model.addItem(preset.label, preset.rig_model)
        selected = self.radio_model.findData(self.config.rig_model)
        if self.config.rig_model > 0 and selected < 0:
            label = self.config.radio or dual("Saved radio", "Uložené rádio")
            self.radio_model.addItem(label, self.config.rig_model)
            selected = self.radio_model.count() - 1
        self.radio_model.setCurrentIndex(max(0, selected))
        self.guardian_radio_model = QLineEdit(self.config.radio)
        self.guardian_radio_model.setPlaceholderText(
            dual("K5 / K61 radio model", "Model rádia K5 / K61")
        )
        self.vox_radio_model = QLineEdit(self.config.radio)
        self.vox_radio_model.setPlaceholderText(
            dual("VOX radio model (optional)", "Model rádia VOX (volitelné)")
        )
        browse_radios = QPushButton(
            dual("Browse all supported radios…", "Všechna podporovaná rádia…")
        )
        browse_radios.clicked.connect(self._browse_radios)
        radio_picker = QWidget()
        radio_picker_layout = QHBoxLayout(radio_picker)
        radio_picker_layout.setContentsMargins(0, 0, 0, 0)
        radio_picker_layout.setSpacing(6)
        radio_picker_layout.addWidget(self.radio_model, 1)
        radio_picker_layout.addWidget(browse_radios)
        # Typing "COM7" from memory was the only way to set this. The ports are
        # enumerable, so offer them -- still editable, because a port that is
        # unplugged right now is a perfectly valid thing to configure.
        self.cat_port = QComboBox()
        self.cat_port.setEditable(True)
        self.cat_port.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.cat_port.lineEdit().setPlaceholderText("COM7")
        refresh_ports = QPushButton(tr("settings.refresh_ports"))
        refresh_ports.clicked.connect(self._refresh_serial_ports)
        cat_port_row = QWidget()
        cat_port_layout = QHBoxLayout(cat_port_row)
        cat_port_layout.setContentsMargins(0, 0, 0, 0)
        cat_port_layout.setSpacing(6)
        cat_port_layout.addWidget(self.cat_port, 1)
        cat_port_layout.addWidget(refresh_ports)
        self._refresh_serial_ports()
        self.cat_baud = _spin(0, 1_000_000, self.config.cat_baud)
        self.rigctld_host = QLineEdit(self.config.rigctld_host)
        self.rigctld_port = _spin(1, 65_535, self.config.rigctld_port)
        self.rigctld_path = PathField(
            self.config.rigctld_path,
            "rigctld.exe",
            detected=existing_rigctld(),
        )
        self.ptt_line = QComboBox()
        self.ptt_line.addItems(["RTS", "DTR", "AIOC"])
        self.ptt_line.setCurrentText(self.config.ptt_line)
        self.digirig_ptt = QComboBox()
        for label, method in (
            ("RTS — Digirig Mobile", "RTS"),
            (dual("DTR — compatible radio port", "DTR — kompatibilní port rádia"), "DTR"),
            ("GPIO3 (RA-Board) — Lite / DR-891", "GPIO3"),
            (dual("FLRig — CAT or FLRig PTT", "FLRig — CAT nebo PTT z FLRig"), "FLRIG"),
            (dual("Right-channel PTT tone", "Tón PTT v pravém kanálu"), "TONE"),
            (dual("VOX — audio on both channels", "VOX — zvuk v obou kanálech"), "VOX"),
        ):
            self.digirig_ptt.addItem(label, method)
        self.digirig_ptt.setCurrentIndex(max(0, self.digirig_ptt.findData(self.config.digirig_ptt)))
        self.digirig_hid = QComboBox()
        self.digirig_hid.addItem("", self.config.digirig_hid_path)
        gpio_row = QWidget()
        gpio_layout = QHBoxLayout(gpio_row)
        gpio_layout.setContentsMargins(0, 0, 0, 0)
        gpio_layout.addWidget(self.digirig_hid, 1)
        refresh_gpio = QPushButton(dual("Refresh USB", "Obnovit USB"))
        refresh_gpio.clicked.connect(lambda: self._refresh_gpio_devices())
        gpio_layout.addWidget(refresh_gpio)
        self.digirig_cat = QCheckBox(dual("Read and tune the radio using FLRig",
                                         "Číst a ladit rádio přes FLRig"))
        self.digirig_cat.setChecked(self.config.digirig_cat)
        self.digirig_flrig_host = QLineEdit(self.config.digirig_flrig_host)
        self.digirig_flrig_port = _spin(1, 65_535, self.config.digirig_flrig_port)
        self.guardian_ptt_mode = QComboBox()
        self.guardian_ptt_mode.addItems(["AIOC", "RTS", "DTR"])
        self.guardian_ptt_mode.setCurrentText(
            str(getattr(self.config, "guardian_ptt_mode", "AIOC") or "AIOC").upper()
        )
        self.guardian_ptt_mode.setToolTip(
            dual(
                "AIOC uses the safe DTR && !RTS sequence. RTS and DTR are "
                "available for interfaces wired as a single active-high line.",
                "AIOC používá bezpečnou sekvenci DTR && !RTS. RTS a DTR jsou "
                "pro rozhraní zapojená jako jediná aktivní linka.",
            )
        )
        # rigctld can key three ways; the default CAT command only exists on
        # radios that *have* CAT. A no-CAT handheld behind an AIOC or data
        # cable is keyed by a serial control line, paired with the Dummy model.
        self.ptt_type = QComboBox()
        self.ptt_type.addItem(
            dual("CAT command (rig with CAT)", "Povel CAT (rádio s CAT)"), "RIG"
        )
        self.ptt_type.addItem(
            dual("RTS line on the serial port", "Linka RTS na sériovém portu"),
            "RTS",
        )
        self.ptt_type.addItem(
            dual("DTR line on the serial port", "Linka DTR na sériovém portu"),
            "DTR",
        )
        ptt_index = self.ptt_type.findData(
            (self.config.ptt_type or "RIG").upper()
        )
        self.ptt_type.setCurrentIndex(max(0, ptt_index))
        self.ptt_type.setToolTip(
            dual(
                "How rigctld keys the transmitter. For a radio without CAT "
                "(Baofeng-class handheld on an AIOC cable), pick the Hamlib "
                "Dummy model and RTS or DTR here — with CAT command the COM "
                "port is never touched at all.",
                "Jak rigctld klíčuje vysílač. Pro rádio bez CAT (ruční stanice "
                "přes kabel AIOC) zvolte model Hamlib Dummy a zde RTS nebo "
                "DTR — s povelem CAT se COM portu nikdy nikdo nedotkne.",
            )
        )
        form.addRow(dual("Control method", "Způsob řízení"), self.radio_backend)
        form.addRow(dual("Radio model", "Model rádia"), radio_picker)
        self.guardian_radio_model_label = QLabel(
            dual("Guardian radio model", "Model rádia Guardian")
        )
        form.addRow(self.guardian_radio_model_label, self.guardian_radio_model)
        self.vox_radio_model_label = QLabel(
            dual("VOX radio model", "Model rádia VOX")
        )
        form.addRow(self.vox_radio_model_label, self.vox_radio_model)
        form.addRow(
            dual("CAT / PTT serial port", "Sériový port CAT / PTT"),
            cat_port_row,
        )
        form.addRow(dual("CAT baud (0 = automatic)", "Rychlost CAT (0 = automaticky)"), self.cat_baud)
        form.addRow(dual("rigctld host", "Adresa rigctld"), self.rigctld_host)
        form.addRow(dual("rigctld port", "Port rigctld"), self.rigctld_port)
        form.addRow(dual("rigctld executable", "Program rigctld"), self.rigctld_path)
        form.addRow(dual("Hamlib PTT via", "PTT přes (Hamlib)"), self.ptt_type)
        form.addRow(dual("VOX PTT line", "Linka PTT pro VOX"), self.ptt_line)
        form.addRow(dual("Digirig PTT", "PTT Digirig"), self.digirig_ptt)
        form.addRow(dual("C-Media USB device", "Zařízení USB C-Media"), gpio_row)
        form.addRow("CAT", self.digirig_cat)
        form.addRow(dual("FLRig host", "Adresa FLRig"), self.digirig_flrig_host)
        form.addRow(dual("FLRig port", "Port FLRig"), self.digirig_flrig_port)
        self._radio_form = form
        self._digirig_gpio_row = gpio_row
        self._serial_port_row = cat_port_row
        self._hamlib_rows = (radio_picker, self.cat_baud, self.rigctld_host,
                             self.rigctld_port, self.rigctld_path, self.ptt_type, self.ptt_line)
        self.guardian_ptt_mode_label = QLabel(
            dual("Guardian PTT wiring", "Zapojení PTT Guardian")
        )
        form.addRow(self.guardian_ptt_mode_label, self.guardian_ptt_mode)

        # Slow-keying gap for cheap handhelds (AIOC-class cables): negotiated
        # with the peer during the handshake, applied before each VARA key-up.
        self.vara_ptt_delay = QSpinBox()
        self.vara_ptt_delay.setRange(0, MAX_PTT_DELAY_MS)
        self.vara_ptt_delay.setSingleStep(PTT_DELAY_STEP_MS)
        self.vara_ptt_delay.setSuffix(" ms")
        self.vara_ptt_delay.setSpecialValueText(
            dual("Off (default)", "Vypnuto (výchozí)")
        )
        self.vara_ptt_delay.setValue(
            max(0, min(int(self.config.vara_ptt_delay_ms or 0), MAX_PTT_DELAY_MS))
        )
        self.vara_ptt_delay.setToolTip(
            dual(
                "VARA FM only. If this radio clips the end of its bursts "
                "(typical for cheap handhelds on an AIOC cable), both "
                "stations agree during the handshake to keep PTT keyed this "
                "long after every VARA burst, so the tail leaves the radio "
                "before the carrier drops and the peer stops answering too "
                "early. Needs 'Let Guardian key the radio for VARA'. VARA's "
                "speed is not affected; 0 keeps today's behaviour.",
                "Pouze VARA FM. Pokud toto rádio ustřihává konec vysílání "
                "(typické pro levné ruční stanice přes kabel AIOC), obě "
                "stanice si při handshaku dohodnou, že po každém vysílání "
                "VARA podrží PTT ještě tuto dobu, aby konec burstu stihl "
                "opustit rádio, než spadne nosná — a protistanice tak "
                "neodpovídala příliš brzy. Vyžaduje „Guardian klíčuje rádio "
                "pro VARA“. Rychlost VARA se nemění; 0 ponechá dnešní "
                "chování.",
            )
        )
        form.addRow(
            dual("VARA FM keying delay", "Zpoždění klíčování VARA FM"),
            self.vara_ptt_delay,
        )

        self.ofdm_tx_lead = _spin(
            0, 3_000, int(getattr(self.config, "ofdm_tx_lead_ms", 60) or 0)
        )
        self.ofdm_tx_tail = _spin(
            0, 3_000, int(getattr(self.config, "ofdm_tx_tail_ms", 60) or 0)
        )
        self.ofdm_min_burst_bytes = _spin(
            256,
            16_384,
            int(getattr(self.config, "ofdm_min_burst_bytes", 2_048) or 2_048),
        )
        self.ofdm_arq_block_bytes = _spin(
            128,
            8_192,
            int(getattr(self.config, "ofdm_arq_block_bytes", 2_048) or 2_048),
        )
        form.addRow(
            dual("SC-FTN TX lead (ms)", "Náběh TX SC-FTN (ms)"),
            self.ofdm_tx_lead,
        )
        form.addRow(
            dual("SC-FTN TX tail (ms)", "Doběh TX SC-FTN (ms)"),
            self.ofdm_tx_tail,
        )
        form.addRow(
            dual("SC-FTN minimum burst (B)", "Minimum dávky SC-FTN (B)"),
            self.ofdm_min_burst_bytes,
        )
        form.addRow(
            dual("SC-FTN ARQ block (B)", "Blok ARQ SC-FTN (B)"),
            self.ofdm_arq_block_bytes,
        )
        self.radio_backend.currentIndexChanged.connect(
            self._sync_radio_backend_rows
        )
        self.digirig_ptt.currentIndexChanged.connect(self._sync_radio_backend_rows)
        self.digirig_cat.toggled.connect(self._sync_radio_backend_rows)
        self._sync_radio_backend_rows(self.radio_backend.currentIndex())

        # Proving that keying works is the one thing this page cannot tell you
        # from its own fields: the wiring is only ever confirmed on air.
        self.ptt_test_button = QPushButton(tr("settings.ptt_test"))
        self.ptt_test_button.setToolTip(tr("settings.ptt_test_hint"))
        self.ptt_test_button.clicked.connect(self._run_ptt_test)
        self.ptt_test_button.setEnabled(self.operations is not None)
        self.ptt_status = QLabel(tr("settings.ptt_test_hint"))
        self.ptt_status.setObjectName("Metadata")
        self.ptt_status.setWordWrap(True)
        # A station used with more than one rig or cable re-entered nine fields
        # from memory every time it swapped. A profile is those fields under a
        # short name -- this page only, so picking one can never carry a
        # callsign, an audio device or a VARA port along with it.
        self.save_profile_button = QPushButton(
            dual("Save profile…", "Uložit profil…")
        )
        self.save_profile_button.setToolTip(
            dual(
                "Store the radio settings shown here under a short name.",
                "Uloží zde zobrazené nastavení rádia pod krátkým názvem.",
            )
        )
        self.save_profile_button.clicked.connect(self._save_radio_profile)
        self.radio_profile_picker = QComboBox()
        self.radio_profile_picker.setMinimumWidth(160)
        self.radio_profile_picker.setToolTip(
            dual(
                "Load a saved radio profile into the fields above. Nothing "
                "reaches the radio until Save or Apply.",
                "Načte uložený profil rádia do polí výše. Do rádia se nic "
                "nedostane, dokud nedáte Uložit nebo Použít.",
            )
        )
        self.radio_profile_picker.currentIndexChanged.connect(
            self._radio_profile_picked
        )
        self.delete_profile_button = QPushButton(tr("common.delete"))
        self.delete_profile_button.setToolTip(
            dual("Delete the selected profile.", "Odstraní vybraný profil.")
        )
        self.delete_profile_button.clicked.connect(self._delete_radio_profile)
        self._refresh_radio_profiles()

        test_row = QWidget()
        test_layout = QHBoxLayout(test_row)
        test_layout.setContentsMargins(0, 0, 0, 0)
        test_layout.setSpacing(6)
        test_layout.addWidget(self.ptt_test_button)
        test_layout.addWidget(self.save_profile_button)
        test_layout.addWidget(self.radio_profile_picker)
        test_layout.addWidget(self.delete_profile_button)
        test_layout.addStretch(1)
        form.addRow("", test_row)
        form.addRow("", self.ptt_status)

    def _sync_radio_backend_rows(self, _index: int = -1) -> None:
        """Show the model and PTT fields owned by the selected radio path."""
        backend = self.radio_backend.currentData()
        guardian = backend in {"guardian_k5", "guardian_k61"}
        vox = backend == "vox"
        digirig = backend == "digirig"
        method = self.digirig_ptt.currentData()
        flrig = digirig and (self.digirig_cat.isChecked() or method == "FLRIG")
        gpio = digirig and method == "GPIO3"
        self.guardian_radio_model.setVisible(guardian)
        self.guardian_radio_model_label.setVisible(guardian)
        self.vox_radio_model.setVisible(vox or digirig)
        self.vox_radio_model_label.setVisible(vox or digirig)
        self.vox_radio_model_label.setText(dual("Radio model", "Model rádia") if digirig
                                           else dual("VOX radio model", "Model rádia VOX"))
        self.vox_radio_model.setPlaceholderText(dual("Optional radio model", "Volitelný model rádia"))
        self.guardian_ptt_mode.setVisible(guardian)
        self.guardian_ptt_mode_label.setVisible(guardian)
        for widget in self._hamlib_rows:
            self._radio_form.setRowVisible(widget, not digirig)
        self._radio_form.setRowVisible(self._serial_port_row, not digirig or method in SERIAL_PTT)
        self._radio_form.setRowVisible(self.digirig_ptt, digirig)
        self._radio_form.setRowVisible(self._digirig_gpio_row, gpio)
        self._radio_form.setRowVisible(self.digirig_cat, digirig)
        self._radio_form.setRowVisible(self.digirig_flrig_host, flrig)
        self._radio_form.setRowVisible(self.digirig_flrig_port, flrig)
        if gpio:
            self._refresh_gpio_devices()

    def _refresh_gpio_devices(self, selected: str | None = None) -> None:
        if selected is None:
            selected = self.digirig_hid.currentData()
        self.digirig_hid.clear()
        self.digirig_hid.addItem(dual("Select C-Media device…", "Vyberte zařízení C-Media…"), "")
        try:
            devices = list_gpio_devices()
        except (RuntimeError, OSError) as exc:
            self.digirig_hid.setToolTip(str(exc))
        else:
            self.digirig_hid.setToolTip("")
            for label, path in devices:
                self.digirig_hid.addItem(label, path)
        if selected and self.digirig_hid.findData(selected) < 0:
            self.digirig_hid.addItem(dual("Saved USB device (unavailable)",
                                         "Uložené zařízení USB (nedostupné)"), selected)
        self.digirig_hid.setCurrentIndex(max(0, self.digirig_hid.findData(selected)))

    # --- radio profiles --------------------------------------------------- #
    def _refresh_radio_profiles(self, selected: str = "") -> None:
        """Rebuild the picker, keeping a name selected when there is one."""
        names = self.config.radio_profile_names()
        self.radio_profile_picker.blockSignals(True)
        self.radio_profile_picker.clear()
        self.radio_profile_picker.addItem(
            dual("Saved profiles…", "Uložené profily…"), ""
        )
        for name in names:
            self.radio_profile_picker.addItem(name, name)
        index = self.radio_profile_picker.findData(selected) if selected else 0
        self.radio_profile_picker.setCurrentIndex(max(0, index))
        self.radio_profile_picker.blockSignals(False)
        self.delete_profile_button.setEnabled(bool(names))
        self.radio_profile_picker.setEnabled(bool(names))

    def _radio_form_values(self) -> dict:
        """The radio settings as the fields currently read them."""
        backend = self.radio_backend.currentData()
        hamlib = backend == "hamlib"
        if hamlib:
            radio = self.radio_model.currentText().strip()
        elif backend in {"guardian_k5", "guardian_k61"}:
            radio = self.guardian_radio_model.text().strip()
        elif backend in {"vox", "digirig"}:
            radio = self.vox_radio_model.text().strip()
        else:
            radio = ""
        return {
            "radio_backend": backend,
            "radio": radio,
            "rig_model": int(self.radio_model.currentData() or 0) if hamlib else 0,
            "cat_port": self.selected_cat_port(),
            "cat_baud": self.cat_baud.value(),
            "rigctld_host": self.rigctld_host.text().strip(),
            "rigctld_port": self.rigctld_port.value(),
            "rigctld_path": self.rigctld_path.text() or "rigctld",
            "ptt_type": self.ptt_type.currentData(),
            "ptt_line": self.ptt_line.currentText(),
            "digirig_ptt": self.digirig_ptt.currentData(),
            "digirig_hid_path": self.digirig_hid.currentData() or "",
            "digirig_cat": self.digirig_cat.isChecked(),
            "digirig_flrig_host": self.digirig_flrig_host.text().strip(),
            "digirig_flrig_port": self.digirig_flrig_port.value(),
            "guardian_ptt_mode": self.guardian_ptt_mode.currentText(),
            "vara_ptt_delay_ms": self.vara_ptt_delay.value(),
            "ofdm_tx_lead_ms": self.ofdm_tx_lead.value(),
            "ofdm_tx_tail_ms": self.ofdm_tx_tail.value(),
            "ofdm_min_burst_bytes": self.ofdm_min_burst_bytes.value(),
            "ofdm_arq_block_bytes": self.ofdm_arq_block_bytes.value(),
        }

    def _load_radio_form(self, values: dict) -> None:
        """Show a stored profile in the fields, leaving every other page alone."""
        backend = str(values.get("radio_backend", "none"))
        self.radio_backend.setCurrentIndex(
            max(0, self.radio_backend.findData(backend))
        )
        model = int(values.get("rig_model", 0) or 0)
        if model:
            index = self.radio_model.findData(model)
            if index < 0:
                # A radio picked from the full Hamlib list is not in the
                # curated combo; the profile carries its label for exactly this.
                self.radio_model.addItem(
                    str(values.get("radio") or model), model
                )
                index = self.radio_model.count() - 1
            self.radio_model.setCurrentIndex(index)
        else:
            self.radio_model.setCurrentIndex(0)
        self.guardian_radio_model.setText(str(values.get("radio", "") or ""))
        self.vox_radio_model.setText(str(values.get("radio", "") or ""))
        port = port_device(str(values.get("cat_port", "")))
        labels = [
            self.cat_port.itemText(row) for row in range(self.cat_port.count())
        ]
        self.cat_port.setCurrentText(
            next((label for label in labels if port_device(label) == port), port)
        )
        self.cat_baud.setValue(int(values.get("cat_baud", 0) or 0))
        self.rigctld_host.setText(str(values.get("rigctld_host", "127.0.0.1")))
        self.rigctld_port.setValue(int(values.get("rigctld_port", 4532) or 4532))
        self.rigctld_path.setText(str(values.get("rigctld_path", "rigctld")))
        self.ptt_type.setCurrentIndex(
            max(0, self.ptt_type.findData(str(values.get("ptt_type", "RIG")).upper()))
        )
        self.ptt_line.setCurrentText(str(values.get("ptt_line", "RTS")))
        self.digirig_ptt.setCurrentIndex(max(0, self.digirig_ptt.findData(values.get("digirig_ptt", "RTS"))))
        self._refresh_gpio_devices(str(values.get("digirig_hid_path", "") or ""))
        self.digirig_cat.setChecked(bool(values.get("digirig_cat", False)))
        self.digirig_flrig_host.setText(str(values.get("digirig_flrig_host", "127.0.0.1")))
        self.digirig_flrig_port.setValue(int(values.get("digirig_flrig_port", 12345) or 12345))
        self.guardian_ptt_mode.setCurrentText(
            str(values.get("guardian_ptt_mode", "AIOC") or "AIOC").upper()
        )
        self.vara_ptt_delay.setValue(
            max(0, min(int(values.get("vara_ptt_delay_ms", 0) or 0), MAX_PTT_DELAY_MS))
        )
        self.ofdm_tx_lead.setValue(
            max(0, min(int(values.get("ofdm_tx_lead_ms", 60) or 0), 3_000))
        )
        self.ofdm_tx_tail.setValue(
            max(0, min(int(values.get("ofdm_tx_tail_ms", 60) or 0), 3_000))
        )
        self.ofdm_min_burst_bytes.setValue(
            max(256, min(int(values.get("ofdm_min_burst_bytes", 2_048) or 2_048), 16_384))
        )
        self.ofdm_arq_block_bytes.setValue(
            max(128, min(int(values.get("ofdm_arq_block_bytes", 2_048) or 2_048), 8_192))
        )
        self._sync_radio_backend_rows(self.radio_backend.currentIndex())

    def _save_radio_profile(self) -> None:
        locked = self._settings_locked_reason()
        if locked is not None:
            self.ptt_status.setText(locked)
            return
        suggestion = str(self.radio_profile_picker.currentData() or "")
        if not suggestion:
            values = self._radio_form_values()
            suggestion = str(values.get("radio") or self.radio_backend.currentData() or "")
        name, accepted = QInputDialog.getText(
            self,
            dual("Save radio profile", "Uložit profil rádia"),
            dual("Short name:", "Krátký název:"),
            text=radio_profile_name(str(suggestion)),
        )
        if not accepted:
            return
        key = radio_profile_name(name)
        if not key:
            self.ptt_status.setText(
                dual(
                    "A radio profile needs a name.",
                    "Profil rádia potřebuje název.",
                )
            )
            return
        known = key in self.config.radio_profiles
        self.config.radio_profiles[key] = dict(self._radio_form_values())
        # Saved on the spot: a profile the operator has just named must not
        # depend on them also pressing Save on the way out.
        self.config.save()
        self._refresh_radio_profiles(selected=key)
        self.ptt_status.setText(
            dual(
                f"Radio profile '{key}' {'replaced' if known else 'saved'}.",
                f"Profil rádia „{key}“ byl {'nahrazen' if known else 'uložen'}.",
            )
        )

    def _radio_profile_picked(self, _index: int) -> None:
        name = str(self.radio_profile_picker.currentData() or "")
        stored = self.config.radio_profiles.get(name)
        if not name or not isinstance(stored, dict):
            return
        self._load_radio_form(stored)
        self.ptt_status.setText(
            dual(
                f"Radio profile '{name}' loaded. Save or Apply to use it.",
                f"Profil rádia „{name}“ načten. Použijte Uložit nebo Použít.",
            )
        )

    def _delete_radio_profile(self) -> None:
        name = str(self.radio_profile_picker.currentData() or "")
        if not name or not self.config.delete_radio_profile(name):
            return
        self.config.save()
        self._refresh_radio_profiles()
        self.ptt_status.setText(
            dual(
                f"Radio profile '{name}' deleted.",
                f"Profil rádia „{name}“ byl odstraněn.",
            )
        )

    def _refresh_serial_ports(self) -> None:
        """List the COM ports that exist, keeping whatever is configured."""
        selected = self.cat_port.currentText().strip() or self.config.cat_port
        device = port_device(selected)
        labels = list_serial_ports()
        self.cat_port.blockSignals(True)
        self.cat_port.clear()
        self.cat_port.addItem("")
        self.cat_port.addItems(labels)
        match = next(
            (label for label in labels if port_device(label) == device), device
        )
        self.cat_port.setCurrentText(match)
        self.cat_port.blockSignals(False)

    def selected_cat_port(self) -> str:
        """The bare device from the picker, without its description."""
        return port_device(self.cat_port.currentText().strip())

    def _active_digirig_flrig(self) -> bool:
        return self.radio_backend.currentData() == "digirig" and (
            self.digirig_cat.isChecked() or self.digirig_ptt.currentData() == "FLRIG"
        )

    def _run_ptt_test(self) -> None:
        if self.operations is None:
            return
        # The test keys the radio the live station is using, so unapplied
        # fields would prove nothing about it. Said in the status line rather
        # than a dialog -- the operator asked for one click, not two.
        if self._radio_settings_changed():
            self.ptt_status.setText(tr("settings.ptt_test_unsaved"))
            return
        self.ptt_test_button.setEnabled(False)
        self.ptt_status.setText(tr("settings.ptt_test_running"))
        # A refusal is reported synchronously through the same callback.
        self.operations.run_ptt_test(on_result=self._ptt_test_finished)

    def _ptt_test_finished(self, _ok: bool, message: str) -> None:
        try:
            self.ptt_status.setText(message)
            self.ptt_test_button.setEnabled(True)
        except RuntimeError:
            # The operator closed the dialog while the radio was keyed; the
            # result is in the log either way.
            pass

    def _radio_settings_changed(self) -> bool:
        backend = self.radio_backend.currentData()
        current_radio = (
            self.radio_model.currentText().strip()
            if backend == "hamlib"
            else self.guardian_radio_model.text().strip()
            if backend in {"guardian_k5", "guardian_k61"}
            else self.vox_radio_model.text().strip()
            if backend in {"vox", "digirig"}
            else ""
        )
        return (
            backend != self.config.radio_backend
            or (
                backend != "hamlib"
                and current_radio != str(self.config.radio or "").strip()
            )
            or int(self.radio_model.currentData() or 0) != self.config.rig_model
            or self.selected_cat_port() != self.config.cat_port
            or self.cat_baud.value() != self.config.cat_baud
            or self.rigctld_host.text().strip() != self.config.rigctld_host
            or self.rigctld_port.value() != self.config.rigctld_port
            or self.rigctld_path.text() != self.config.rigctld_path
            or self.ptt_line.currentText() != self.config.ptt_line
            or self.digirig_ptt.currentData() != self.config.digirig_ptt
            or (self.digirig_hid.currentData() or "") != self.config.digirig_hid_path
            or self.digirig_cat.isChecked() != self.config.digirig_cat
            or self.digirig_flrig_host.text().strip() != self.config.digirig_flrig_host
            or self.digirig_flrig_port.value() != self.config.digirig_flrig_port
            or (backend == "digirig"
                and self.audio_output.currentText().strip() != self.config.audio_output)
            or self.guardian_ptt_mode.currentText()
            != (getattr(self.config, "guardian_ptt_mode", "AIOC") or "AIOC")
            or self.ptt_type.currentData() != (self.config.ptt_type or "RIG").upper()
            or self.vara_ptt_delay.value() != int(self.config.vara_ptt_delay_ms or 0)
            or self.ofdm_tx_lead.value() != int(self.config.ofdm_tx_lead_ms or 0)
            or self.ofdm_tx_tail.value() != int(self.config.ofdm_tx_tail_ms or 0)
            or self.ofdm_min_burst_bytes.value()
            != int(self.config.ofdm_min_burst_bytes or 0)
            or self.ofdm_arq_block_bytes.value()
            != int(self.config.ofdm_arq_block_bytes or 0)
        )

    def _browse_radios(self) -> None:
        models = load_hamlib_models(self.rigctld_path.text())
        if not models:
            QMessageBox.warning(
                self,
                dual("Supported radios", "Podporovaná rádia"),
                dual(
                    "The Hamlib radio list is unavailable. Install or locate "
                    "Hamlib, then try again.",
                    "Seznam rádií Hamlib není dostupný. Nainstalujte nebo "
                    "vyhledejte Hamlib a zkuste to znovu.",
                ),
            )
            return
        models.sort(key=lambda model: model.label.casefold())
        labels = [model.label for model in models]
        label, accepted = QInputDialog.getItem(
            self,
            dual("Select radio", "Vyberte rádio"),
            dual("Supported radio model:", "Podporovaný model rádia:"),
            labels,
            editable=False,
        )
        if not accepted:
            return
        model = models[labels.index(label)]
        index = self.radio_model.findData(model.model_id)
        if index < 0:
            self.radio_model.addItem(model.label, model.model_id)
            index = self.radio_model.count() - 1
        self.radio_model.setCurrentIndex(index)
        self.radio_backend.setCurrentIndex(
            self.radio_backend.findData("hamlib")
        )

    def _build_audio(self) -> None:
        form = self._page(
            dual("Audio", "Zvuk"),
            dual(
                "Select the radio interface used for received and transmitted "
                "audio. Guardian never substitutes the Windows default "
                "microphone when no RX input is selected.",
                "Vyberte rozhraní rádia pro přijímaný a vysílaný zvuk. Pokud "
                "není vybrán RX vstup, Guardian jej nenahrazuje výchozím "
                "mikrofonem Windows.",
            ),
        )
        self.audio_input = QComboBox()
        self.audio_output = QComboBox()
        for combo in (self.audio_input, self.audio_output):
            combo.setEditable(True)
            combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
            combo.setSizeAdjustPolicy(
                QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow
            )
            combo.setMinimumContentsLength(55)
        refresh = QPushButton(dual("Refresh devices", "Obnovit zařízení"))
        refresh.clicked.connect(self._rescan_audio_devices)
        self.audio_status = QLabel()
        self.audio_status.setObjectName("Metadata")
        self.audio_status.setWordWrap(True)
        form.addRow(dual("Radio RX input", "Vstup RX rádia"), self.audio_input)
        form.addRow(dual("Radio TX output", "Výstup TX rádia"), self.audio_output)
        self.audio_aioc = QCheckBox(dual("Use AIOC with a generic USB name",
                                         "Používám AIOC s obecným názvem USB"))
        self.audio_aioc.setChecked(self.config.audio_aioc is True)
        form.addRow("SC-FTN", self.audio_aioc)
        aioc_hint = QLabel(dual(
            "AIOC is detected by output name or AIOC PTT. Until Auto Tune verifies this path, "
            "SC-FTN data starts at up to 6.3% drive. Control audio is unchanged.",
            "AIOC se rozpozná podle názvu výstupu nebo PTT AIOC. Do ověření přes Auto Tune "
            "začínají data SC-FTN nejvýše na 6,3 %. Zvuk řízení se nemění.",
        ))
        aioc_hint.setObjectName("Metadata")
        aioc_hint.setWordWrap(True)
        form.addRow(aioc_hint)
        form.addRow(refresh, self.audio_status)
        self._refresh_audio_devices()

    @staticmethod
    def _populate_device_combo(
        combo: QComboBox,
        names: list[str],
        selected: str,
    ) -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItem("")
        for name in names:
            combo.addItem(name)
            combo.setItemData(
                combo.count() - 1,
                name,
                Qt.ItemDataRole.ToolTipRole,
            )
        combo.setCurrentText(selected)
        combo.setToolTip(selected)
        if combo.lineEdit() is not None:
            combo.lineEdit().setToolTip(selected)
        combo.view().setTextElideMode(Qt.TextElideMode.ElideNone)
        metrics = QFontMetrics(combo.font())
        content_width = max(
            (metrics.horizontalAdvance(name) for name in [""] + names),
            default=0,
        )
        screen = combo.screen()
        available = screen.availableGeometry().width() if screen else 1200
        combo.view().setMinimumWidth(min(content_width + 42, available - 80))
        combo.blockSignals(False)

    def _rescan_audio_devices(self) -> None:
        """Refresh button: make PortAudio look at the hardware again.

        Without this the button re-read a snapshot taken when Guardian
        started, so a codec plugged in afterwards could never appear. The
        rescan is skipped while the control channel owns a stream — pulling
        the device out from under it would kill the running channel.
        """
        live = (
            self.operations is not None
            and getattr(self.operations, "audio_transport", None) is not None
        )
        self._refresh_audio_devices(reinitialise=not live)
        if live:
            self.audio_status.setText(
                dual(
                    "Rescanned the existing list only — stop the control "
                    "channel to detect newly connected devices. "
                    + self.audio_status.text(),
                    "Obnoven pouze stávající seznam — pro rozpoznání nově "
                    "připojených zařízení zastavte řídicí kanál. "
                    + self.audio_status.text(),
                )
            )

    def _refresh_audio_devices(self, *, reinitialise: bool = False) -> None:
        selected_input = (
            self.audio_input.currentText().strip()
            if self.audio_input.count()
            else self.config.audio_input
        )
        selected_output = (
            self.audio_output.currentText().strip()
            if self.audio_output.count()
            else self.config.audio_output
        )
        scan = scan_audio_devices(reinitialise=reinitialise)
        inputs, outputs = scan.inputs, scan.outputs
        selected_input = (
            match_device_name(inputs, selected_input) or selected_input
        )
        selected_output = (
            match_device_name(outputs, selected_output) or selected_output
        )
        self._populate_device_combo(self.audio_input, inputs, selected_input)
        self._populate_device_combo(self.audio_output, outputs, selected_output)
        if inputs or outputs:
            unavailable: list[str] = []
            if selected_input and selected_input not in inputs:
                unavailable.append(
                    dual(
                        "saved RX input is unavailable",
                        "uložený RX vstup není dostupný",
                    )
                )
            if selected_output and selected_output not in outputs:
                unavailable.append(
                    dual(
                        "saved TX output is unavailable",
                        "uložený TX výstup není dostupný",
                    )
                )
            suffix = f" {'; '.join(unavailable)}." if unavailable else ""
            self.audio_status.setText(
                dual(
                    f"Found {len(inputs)} input(s) and {len(outputs)} output(s).{suffix}",
                    f"Nalezeno vstupů: {len(inputs)}, výstupů: {len(outputs)}.{suffix}",
                )
            )
        else:
            # Say which of the three very different failures this is; the
            # blanket "check your settings" sent operators hunting through
            # Windows privacy for a missing DLL.
            reason = scan.error or dual(
                "no device was reported", "nebylo hlášeno žádné zařízení"
            )
            self.audio_status.setText(
                dual(
                    f"No audio devices: {reason}. Plug the interface in, then "
                    "press Refresh devices — and if it stays empty, export "
                    "Help ▸ Diagnostics, which now lists what the audio "
                    "backend itself reports.",
                    f"Žádná zvuková zařízení: {reason}. Připojte rozhraní a "
                    "stiskněte Obnovit zařízení — pokud zůstane prázdno, "
                    "exportujte Nápověda ▸ Diagnostika, kde je nově vypsáno, "
                    "co hlásí samotná zvuková vrstva.",
                )
            )

    def _build_vara(self) -> None:
        form = self._page(
            tr("settings.vara"),
            dual(
                "Select the active VARA flavor and its ports. An empty "
                "executable field follows detection; the grey text is the path "
                "Guardian uses.",
                "Zvolte variantu VARA a její porty. Prázdné pole s programem "
                "se řídí detekcí; šedý text je cesta, kterou Guardian používá.",
            ),
        )
        self.vara_mode = QComboBox()
        self.vara_mode.addItems(["FM", "HF"])
        self.vara_mode.setCurrentText(self.config.vara_mode)
        # The manual Winlink hand-off was dropped in 0.6.26 once VARA P2P was
        # proven on air. The picker stays for the next transport rather than
        # being rebuilt from scratch.
        self.payload_backend = QComboBox()
        self.payload_backend.addItem("Guardian VARA P2P", "vara_p2p")
        self.payload_backend.addItem("Guardian SC-FTN", "ofdm_vhf")
        self.payload_backend.addItem("Guardian ARDOP 500 Hz (experimental)", "ardop")
        self.ardop_tx_percent = _spin(1, 100, self.config.ardop_tx_percent)
        self.ardop_tx_percent.setSuffix(" %")
        self.ardop_summary = QLabel(dual(
            "ARDOP: maximum 500 Hz, automatic speed, narrow control frames. "
            "Use SSB and select this mode on both stations. No external TNC is required.",
            "ARDOP: nejvýše 500 Hz, automatická rychlost, úzkopásmové řízení. "
            "Použijte SSB a tento režim na obou stanicích. Externí TNC není potřeba.",
        ))
        self.ardop_summary.setWordWrap(True)
        self.payload_backend.setCurrentIndex(
            max(0, self.payload_backend.findData(self.config.payload_backend))
        )
        self.g2_waveform = QComboBox()
        self.g2_waveform.addItem("SC-FTN", SC_FTN_WAVEFORM)
        self.g2_waveform.setCurrentIndex(0)
        self.g2_waveform.setEnabled(False)
        self.g2_bandwidth = QComboBox()
        for width in SC_FTN_BANDWIDTHS:
            self.g2_bandwidth.addItem(width, width)
        self.g2_bandwidth.setCurrentIndex(
            max(0, self.g2_bandwidth.findData(
                str(getattr(self.config, "g2_bandwidth", "2K7")).upper()
            ))
        )
        self.g2_summary = QLabel()
        self.g2_summary.setObjectName("Metadata")
        self.g2_summary.setWordWrap(True)
        # Short aliases keep the SC naming usable by the diagnostics and UI
        # tests without adding a second set of configuration controls.
        self.sc_bandwidth = self.g2_bandwidth
        self.sc_summary = self.g2_summary
        self.vara_host = QLineEdit(self.config.vara_host)
        self.vara_fm_cmd = _spin(1, 65_535, self.config.vara_fm_cmd_port)
        self.vara_fm_data = _spin(1, 65_535, self.config.vara_fm_data_port)
        self.vara_hf_cmd = _spin(1, 65_535, self.config.vara_hf_cmd_port)
        self.vara_hf_data = _spin(1, 65_535, self.config.vara_hf_data_port)
        self.vara_fm_path = PathField(
            self.config.vara_fm_path,
            "VARAFM.exe",
            detected=find_vara_fm(),
        )
        self.vara_hf_path = PathField(
            self.config.vara_hf_path,
            "VARA.exe",
            detected=find_vara_hf(),
        )
        self.control_modem = QComboBox()
        self.control_modem.addItem(
            dual("Automatic for FM/HF", "Automaticky podle FM/HF"), "auto"
        )
        self.control_modem.addItem("AFSK 1200", "afsk1200")
        self.control_modem.addItem("MFSK 16", "mfsk16")
        self.control_modem.setCurrentIndex(
            max(0, self.control_modem.findData(self.config.control_modem))
        )
        # VARA HF only; the reference lists no bandwidth command for FM, so the
        # row is hidden in FM mode rather than sending something VARA rejects.
        self.vara_hf_bandwidth = QComboBox()
        self.vara_hf_bandwidth.addItem(
            dual("2300 Hz — standard (default)", "2300 Hz — standardní (výchozí)"),
            "BW2300",
        )
        self.vara_hf_bandwidth.addItem(
            dual("500 Hz — narrow", "500 Hz — úzké"), "BW500"
        )
        self.vara_hf_bandwidth.addItem(
            dual("2750 Hz — tactical", "2750 Hz — taktické"), "BW2750"
        )
        self.vara_hf_bandwidth.setCurrentIndex(
            max(0, self.vara_hf_bandwidth.findData(self.config.vara_hf_bandwidth))
        )
        self.vara_hf_bandwidth.setToolTip(dual(
            "Both stations must agree. Narrower is slower but survives worse "
            "conditions and fits a crowded band.",
            "Obě stanice se musí shodnout. Užší je pomalejší, ale snese horší "
            "podmínky a vejde se do obsazeného pásma.",
        ))
        form.addRow(dual("Active VARA mode", "Aktivní režim VARA"), self.vara_mode)
        form.addRow(dual("Payload workflow", "Způsob přenosu"), self.payload_backend)
        form.addRow(dual("ARDOP audio level", "Hlasitost ARDOP"), self.ardop_tx_percent)
        form.addRow(self.ardop_summary)
        form.addRow(dual("Guardian waveform", "Vlna Guardian"), self.g2_waveform)
        form.addRow(dual("SC-FTN bandwidth", "Šířka pásma SC-FTN"), self.g2_bandwidth)
        form.addRow(dual("Resolved SC-FTN policy", "Výsledná politika SC-FTN"), self.g2_summary)
        self._modem_form = form
        form.addRow(dual("VARA host", "Adresa VARA"), self.vara_host)
        form.addRow(dual("VARA FM command port", "Příkazový port VARA FM"), self.vara_fm_cmd)
        form.addRow(dual("VARA FM data port", "Datový port VARA FM"), self.vara_fm_data)
        form.addRow(dual("VARA FM executable", "Program VARA FM"), self.vara_fm_path)
        form.addRow(dual("VARA HF command port", "Příkazový port VARA HF"), self.vara_hf_cmd)
        form.addRow(dual("VARA HF data port", "Datový port VARA HF"), self.vara_hf_data)
        form.addRow(dual("VARA HF executable", "Program VARA HF"), self.vara_hf_path)
        self.vara_hf_bandwidth_label = QLabel(
            dual("VARA HF bandwidth", "Šířka pásma VARA HF")
        )
        form.addRow(self.vara_hf_bandwidth_label, self.vara_hf_bandwidth)
        self.vara_mode.currentTextChanged.connect(self._sync_bandwidth_row)
        self.payload_backend.currentIndexChanged.connect(
            lambda _index: self._sync_bandwidth_row(self.vara_mode.currentText())
        )
        self.g2_bandwidth.currentIndexChanged.connect(self._sync_sc_summary)
        self.radio_backend.currentIndexChanged.connect(
            lambda _index: self._sync_sc_summary()
        )
        self.radio_model.currentIndexChanged.connect(
            lambda _index: self._sync_sc_summary()
        )
        self.guardian_radio_model.textChanged.connect(self._sync_sc_summary)
        self._sync_bandwidth_row(self.vara_mode.currentText())
        self._sync_sc_summary()
        form.addRow(dual("Control-burst modem", "Modem řídicích rámců"), self.control_modem)


    def _sync_bandwidth_row(self, mode: str) -> None:
        """Show only the selected transport's waveform and bandwidth rows."""
        sc_selected = self.payload_backend.currentData() == "ofdm_vhf"
        ardop_selected = self.payload_backend.currentData() == "ardop"
        self.vara_mode.setEnabled(not ardop_selected)
        self._modem_form.labelForField(self.vara_mode).setEnabled(not ardop_selected)
        self._modem_form.setRowVisible(self.ardop_tx_percent, ardop_selected)
        self._modem_form.setRowVisible(self.ardop_summary, ardop_selected)
        for widget in (self.vara_host, self.vara_fm_cmd, self.vara_fm_data,
                       self.vara_fm_path, self.vara_hf_cmd, self.vara_hf_data,
                       self.vara_hf_path):
            self._modem_form.setRowVisible(widget, not ardop_selected)
        self.control_modem.setEnabled(not ardop_selected)
        self.control_modem.setToolTip(dual(
            "ARDOP uses narrow control frames automatically. Both peers need Guardian 1.1.11 or newer.",
            "ARDOP automaticky používá úzkopásmové řízení. Obě stanice potřebují Guardian 1.1.11 nebo novější.",
        ) if ardop_selected else "")
        for widget in (self.g2_waveform, self.g2_bandwidth, self.g2_summary):
            self._modem_form.setRowVisible(widget, sc_selected)
        visible = (
            mode.upper() == "HF"
            and self.payload_backend.currentData() == "vara_p2p"
        )
        self.vara_hf_bandwidth.setVisible(visible)
        self.vara_hf_bandwidth_label.setVisible(visible)

    def _sync_sc_summary(self, _index: int = -1) -> None:
        """Show the exact policy selected by the current SC-FTN path."""
        width = str(self.g2_bandwidth.currentData() or "2K7").upper()
        values = self._radio_form_values()
        try:
            policy = automatic_g2_policy(
                SC_FTN_WAVEFORM,
                width,
                radio_backend=str(values.get("radio_backend") or ""),
                radio_model=str(values.get("radio") or ""),
            )
            profile = profile_for(SC_FTN_WAVEFORM, width)
            geometry = {
                name: value
                for name, value in (
                    ("center_hz", policy.center_hz),
                    ("nyquist_symbol_rate", policy.nyquist_symbol_rate),
                    ("symbol_rate", policy.symbol_rate),
                )
                if value is not None
            }
            from dataclasses import replace

            profile = replace(
                profile,
                bootstrap_modulation=policy.bootstrap_modulation,
                data_acquisition_lead_seconds=policy.acquisition_lead_seconds,
                reference_metric_blocks=policy.reference_metric_blocks,
                **geometry,
            )
            self.g2_summary.setText(
                f"AUTO · {policy.summary()}\n"
                f"{profile.name}: {profile.occupied_bandwidth:.0f} Hz, "
                f"center {profile.center_hz:.1f} Hz, "
                f"symbol {profile.symbol_rate:.1f} sym/s"
            )
        except ValueError as exc:
            self.g2_summary.setText(str(exc))

    def _build_payload_options(self) -> None:
        form = self._page(
            dual("Compression & identification", "Komprese a identifikace"),
            dual(
                "Guardian XZ compresses the payload and repacks images losslessly.",
                "Guardian XZ komprimuje obsah a bezeztrátově přebaluje obrázky.",
            ),
        )
        self.guardian_aggressive_compression = QCheckBox(dual(
            "Use aggressive Guardian compression (XZ)",
            "Použít agresivní kompresi Guardian (XZ)",
        ))
        self.guardian_aggressive_compression.setChecked(
            bool(getattr(self.config, "guardian_aggressive_compression", False))
        )
        self.guardian_aggressive_compression.setToolTip(dual(
            "Runs the optional XZ path for payloads where size matters more than "
            "CPU time. Images are repacked losslessly.",
            "Použije volitelnou cestu XZ tam, kde je důležitější velikost než čas "
            "CPU. Obrázky se přebalují bezeztrátově.",
        ))
        self.morse_id_after_ack = QCheckBox(dual(
            "After the final ACK, send both callsigns in Morse at 40 WPM",
            "Po posledním ACK odvysílat obě značky Morse rychlostí 40 WPM",
        ))
        self.morse_id_after_ack.setChecked(self.config.morse_id_after_ack)
        self.morse_id_after_ack.setToolTip(dual(
            "Only the final destination transmits once: SENDER DE RECEIVER.",
            "Pouze cílová stanice odvysílá jednou: ODESÍLATEL DE PŘÍJEMCE.",
        ))
        form.addRow(self.guardian_aggressive_compression)
        form.addRow(self.morse_id_after_ack)

    def _build_network(self) -> None:
        form = self._page(
            tr("settings.network"),
            dual(
                "Control automatic routing and delivery behavior. These "
                "options do not change payload encoding.",
                "Nastavte automatické směrování a doručování. Tyto volby "
                "nemění kódování přenášeného obsahu.",
            ),
        )
        self.default_ttl = _spin(1, 32, self.config.default_ttl)
        self.separate_working_channels = QCheckBox(
            tr("settings.separate_working_channels")
        )
        self.separate_working_channels.setChecked(
            self.config.separate_working_channels
        )
        self.separate_working_channels.setToolTip(
            tr("settings.separate_working_channels_hint")
        )
        self.beacon_enabled = QCheckBox(
            dual("Transmit presence beacons", "Vysílat majáky přítomnosti")
        )
        self.beacon_enabled.setChecked(self.config.beacon_enabled)
        self.beacon_interval = _spin(15, 86_400, int(self.config.beacon_interval))
        self.scan_dwell = _spin(1, 300, int(self.config.scan_dwell))
        # Bounds for the multi-hop discovery plane. They are set once for the
        # station and belong with the rest of its network behaviour; Network →
        # Route discovery keeps only what an operator touches while working.
        self.discovery_ttl = _spin(2, 8, self.config.discovery_ttl)
        self.discovery_lifetime = _spin(
            1, 1440, max(1, int(self.config.discovery_route_lifetime / 60))
        )
        self.discovery_lifetime.setSuffix(dual(" min", " min"))
        self.discovery_budget = _spin(1, 120, self.config.discovery_frame_budget)
        self.discovery_budget.setSuffix(tr("network.discovery_frames_minute_suffix"))
        self.discovery_allowlist = UppercaseLineEdit(
            ", ".join(self.config.discovery_allowlist)
        )
        self.discovery_denylist = UppercaseLineEdit(
            ", ".join(self.config.discovery_denylist)
        )
        form.addRow(dual("Default hop limit (TTL)", "Výchozí limit skoků (TTL)"), self.default_ttl)
        form.addRow(self.separate_working_channels)
        form.addRow(self.beacon_enabled)
        form.addRow(dual("Beacon interval (seconds)", "Interval majáku (sekundy)"), self.beacon_interval)
        form.addRow(dual("Channel scan dwell (seconds)", "Doba poslechu kanálu (sekundy)"), self.scan_dwell)
        form.addRow(tr("network.discovery_ttl"), self.discovery_ttl)
        form.addRow(tr("network.discovery_lifetime"), self.discovery_lifetime)
        form.addRow(tr("network.discovery_budget"), self.discovery_budget)
        form.addRow(tr("network.discovery_allowlist"), self.discovery_allowlist)
        form.addRow(tr("network.discovery_denylist"), self.discovery_denylist)

    def _build_appearance(self, theme: ThemePreference) -> None:
        form = self._page(
            tr("settings.appearance"),
            dual(
                "Workspace, theme and language change when you click Save or Apply.",
                "Rozhraní, motiv a jazyk se změní po volbě Uložit nebo Použít.",
            ),
        )
        self.workspace_layout = QComboBox()
        for key, label in layouts():
            self.workspace_layout.addItem(label, key)
        self.workspace_layout.setCurrentIndex(
            self.workspace_layout.findData(current_layout(self.settings))
        )
        form.addRow(dual("Workspace", "Rozhraní"), self.workspace_layout)
        self.theme = QComboBox()
        self.theme.addItem(tr("theme.system"), ThemePreference.SYSTEM.value)
        self.theme.addItem(tr("theme.light"), ThemePreference.LIGHT.value)
        self.theme.addItem(tr("theme.dark"), ThemePreference.DARK.value)
        self.theme.setCurrentIndex(max(0, self.theme.findData(theme.value)))
        self.language = QComboBox()
        self.language.addItem("English", Language.ENGLISH.value)
        self.language.addItem("Čeština", Language.CZECH.value)
        current = str(self.settings.value("ui/language", language().value))
        self.language.setCurrentIndex(max(0, self.language.findData(current)))
        form.addRow(tr("menu.theme"), self.theme)
        form.addRow(tr("settings.language"), self.language)

    def _build_ardos_cz(self) -> None:
        form = self._page(
            "ARDOS CZ",
            dual("Server transport and device registration.",
                 "Serverový přenos a registrace zařízení."),
        )
        self.ardos_cz_enabled = QCheckBox(dual("Enable ARDOS CZ", "Zapnout ARDOS CZ"))
        self.ardos_cz_enabled.setChecked(self.config.ardos_cz_enabled)
        self.ardos_cz_url = QLineEdit(self.config.ardos_cz_url)
        self.ardos_cz_url.setPlaceholderText("https://server.tailnet.ts.net")
        self.ardos_cz_preference = QComboBox()
        self.ardos_cz_preference.addItem(
            dual("Prefer server, RF fallback", "Přednostně server, jinak RF"), "server_first")
        self.ardos_cz_preference.addItem(
            dual("RF; explicit server deposit only", "RF; pouze výslovný depozit na server"), "rf_only")
        self.ardos_cz_preference.setCurrentIndex(max(
            0, self.ardos_cz_preference.findData(self.config.ardos_cz_preference)))
        form.addRow(self.ardos_cz_enabled)
        form.addRow("ARDOS CZ URL", self.ardos_cz_url)
        form.addRow(dual("Transport preference", "Preference přenosu"), self.ardos_cz_preference)
        if not self.radio_only:
            from .ardos_cz_panel import ArdosPanel
            form.addRow(ArdosPanel(getattr(self.operations, "ardos_cz", None)))

    def _settings_locked_reason(self) -> str | None:
        """Return why applying a new station profile must wait.

        The dialog edits a live ``StationConfig`` object.  Check the runtime
        before touching it so a later Operations guard cannot leave half of a
        profile applied while an AutoTune run, payload transfer, or radio
        handoff still owns the path.
        """
        operations = self.operations
        if operations is None:
            return None
        server = getattr(operations, "ardos_cz", None)
        if server is not None and server._active:
            return dual("Wait for the current ARDOS CZ request.", "Počkejte na dokončení požadavku ARDOS CZ.")
        coordinator = getattr(operations, "coordinator", None)
        if coordinator is not None and coordinator.busy():
            return dual("Wait for both radios to finish their current operations.",
                        "Počkejte, až obě rádia dokončí aktuální operace.")
        payload_active = getattr(operations, "payload_active", None)
        if callable(payload_active) and payload_active():
            return dual(
                "Settings cannot be applied while a payload transfer is active.",
                "Nastavení nelze použít, dokud probíhá přenos dat.",
            )
        handoff_pending = getattr(operations, "payload_handoff_pending", None)
        if callable(handoff_pending) and handoff_pending():
            return dual(
                "Settings cannot be applied while the radio handoff is active.",
                "Nastavení nelze použít během předávání rádia.",
            )
        status = getattr(operations, "station_lab", None)
        state = str(getattr(status, "state", "") or "").strip().lower()
        active_states = {
            "offering",
            "waiting_approval",
            "preparing",
            "measuring",
            "waiting_report",
        }
        if state in active_states or bool(getattr(status, "pending_offer", False)):
            return dual(
                "Settings cannot be applied while Station Lab AutoTune is active.",
                "Nastavení nelze použít během AutoTune ve Station Lab.",
            )
        # A profile handshake owns the current backend before Operations sets
        # its payload-active event.  Use the explicit Operations contract when
        # the live runtime supplies it; lightweight preview/test doubles may
        # omit the method and are already covered by the guards above.
        network_busy = getattr(operations, "network_settings_busy", None)
        if callable(network_busy) and network_busy():
            return dual(
                "Settings cannot be applied while a network session is active.",
                "Nastavení nelze použít během aktivní síťové relace.",
            )
        return None

    @property
    def selected_theme(self) -> ThemePreference:
        return ThemePreference(self.theme.currentData())

    @property
    def selected_language(self) -> Language:
        return Language(self.language.currentData())

    def validation_errors(self) -> list[str]:
        errors: list[str] = []
        # SC-FTN can negotiate a VARA fallback; ARDOP cannot use VARA.
        uses_vara = self.payload_backend.currentData() != "ardop"
        if self.ardos_cz_enabled.isChecked():
            from ..ardos_cz.client import server_url
            try:
                server_url(self.ardos_cz_url.text())
            except ValueError as exc:
                errors.append(str(exc))
        callsign = normalize_address(self.callsign.text(), minimum=3)
        if not callsign:
            errors.append(tr("callsign.invalid"))
        elif self.payload_backend.currentData() == "ardop":
            try:
                from ..ardop import Engine
                with Engine(modem_address(callsign)):
                    pass
            except (ValueError, RuntimeError, OSError) as exc:
                errors.append(f"ARDOP: {exc}")
        if not self.rigctld_host.text().strip():
            errors.append(dual("rigctld host cannot be empty.", "Adresa rigctld nesmí být prázdná."))
        if uses_vara and not self.vara_host.text().strip():
            errors.append(dual("VARA host cannot be empty.", "Adresa VARA nesmí být prázdná."))
        if self.radio_backend.currentData() == "hamlib" and self.radio_model.currentData() < 1:
            errors.append(
                dual(
                    "Choose a supported radio model when Hamlib control is enabled.",
                    "Při řízení přes Hamlib vyberte podporovaný model rádia.",
                )
            )
        backend = self.radio_backend.currentData()
        digirig_method = self.digirig_ptt.currentData() if backend == "digirig" else ""
        if backend in {"guardian_k5", "guardian_k61", "vox"} or digirig_method in SERIAL_PTT:
            if not self.selected_cat_port():
                errors.append(
                    dual(
                        "Choose the serial port used by the selected PTT/radio path.",
                        "Vyberte sériový port pro zvolenou cestu rádia/PTT.",
                    )
                )
        if digirig_method == "GPIO3" and not self.digirig_hid.currentData():
            errors.append(dual("Select the Digirig C-Media USB device for GPIO3 PTT.",
                               "Pro PTT přes GPIO3 vyberte zařízení USB C-Media."))
        if self._active_digirig_flrig() and not self.digirig_flrig_host.text().strip():
            errors.append(dual("FLRig host cannot be empty.", "Adresa FLRig nesmí být prázdná."))
        if digirig_method in AUDIO_PTT and not self.audio_output.currentText().strip():
            errors.append(dual("Select a stereo Digirig audio output for audio PTT.",
                               "Pro zvukové PTT vyberte stereofonní zvukový výstup Digirig."))
        executable_fields = [] if backend == "digirig" else [("rigctld", self.rigctld_path)]
        if uses_vara:
            executable_fields.extend((("VARA FM", self.vara_fm_path),
                                      ("VARA HF", self.vara_hf_path)))
        for label, field in executable_fields:
            value = field.text()
            if value and Path(value).suffix.lower() == ".exe" and not Path(value).is_file():
                errors.append(
                    dual(
                        f"{label} executable does not exist: {value}",
                        f"Program {label} neexistuje: {value}",
                    )
                )
        if not self.radio_only and self.dual_radio_enabled.isChecked():
            second = self.second_editor
            errors.extend(f"Radio 2: {error}" for error in second.validation_errors())
            def host(value):
                value = value.text().strip().lower()
                return "localhost" if value in {"localhost", "127.0.0.1", "::1"} else value
            def ports(editor):
                return ({editor.vara_hf_cmd.value(), editor.vara_hf_data.value()}
                        if editor.vara_mode.currentText() == "HF" else
                        {editor.vara_fm_cmd.value(), editor.vara_fm_data.value()})
            if (uses_vara and second.payload_backend.currentData() != "ardop"
                    and host(self.vara_host) == host(second.vara_host)
                    and ports(self) & ports(second)):
                errors.append(dual("The two VARA instances must use different TCP ports.",
                                   "Dvě instance VARA musí používat různé TCP porty."))
            def active_serial(editor):
                if (editor.radio_backend.currentData() == "digirig"
                        and editor.digirig_ptt.currentData() not in SERIAL_PTT):
                    return ""
                return editor.selected_cat_port().upper()
            if active_serial(self) and active_serial(self) == active_serial(second):
                errors.append(dual("Each radio needs its own CAT/PTT port.", "Každé rádio potřebuje vlastní CAT/PTT port."))
            if (self._active_digirig_flrig() and second._active_digirig_flrig()
                    and host(self.digirig_flrig_host) == host(second.digirig_flrig_host)
                    and self.digirig_flrig_port.value() == second.digirig_flrig_port.value()):
                errors.append(dual("Each radio needs its own FLRig endpoint.",
                                   "Každé rádio potřebuje vlastní adresu nebo port FLRig."))
            if (self.radio_backend.currentData() == second.radio_backend.currentData() == "digirig"
                    and self.digirig_ptt.currentData() == second.digirig_ptt.currentData() == "GPIO3"
                    and self.digirig_hid.currentData() == second.digirig_hid.currentData()):
                errors.append(dual("Each radio needs its own C-Media USB device.",
                                   "Každé rádio potřebuje vlastní zařízení USB C-Media."))
            if (self.radio_backend.currentData() == second.radio_backend.currentData() == "hamlib"
                    and host(self.rigctld_host) == host(second.rigctld_host)
                    and self.rigctld_port.value() == second.rigctld_port.value()):
                errors.append(dual("Each Hamlib radio needs its own rigctld TCP port.",
                                   "Každé rádio Hamlib potřebuje vlastní TCP port rigctld."))
            for direction in ("audio_input", "audio_output"):
                first = getattr(self, direction).currentText().strip()
                other = getattr(second, direction).currentText().strip()
                if first and first == other:
                    errors.append(dual(f"Select separate {direction} devices for the radios.",
                                       f"Vyberte pro rádia odlišná zařízení {direction}."))
            for number, editor in enumerate((self, second), 1):
                if (editor.radio_backend.currentData() in {"none", "vox"}
                        or (editor.radio_backend.currentData() == "digirig" and not editor.digirig_cat.isChecked())
                        or (editor.radio_backend.currentData() == "hamlib" and editor.radio_model.currentData() == 1)):
                    if editor.manual_frequency.value() <= 0:
                        errors.append(dual(f"Radio {number}: enter the actual dial frequency.",
                                           f"Rádio {number}: zadejte skutečnou frekvenci rádia."))
        if self.vara_mode.currentText() == "HF":
            cmd, data = self.vara_hf_cmd.value(), self.vara_hf_data.value()
        else:
            cmd, data = self.vara_fm_cmd.value(), self.vara_fm_data.value()
        if uses_vara and cmd == data:
            errors.append(dual("VARA command and data ports must differ.", "Řídicí a datový port VARA musí být odlišné."))
        return errors

    def apply(self) -> bool:
        errors = self.validation_errors()
        if errors:
            self.error.setText("\n".join(f"• {message}" for message in errors))
            self.error.show()
            return False
        locked = self._settings_locked_reason()
        if locked is not None:
            self.error.setText(locked)
            self.error.show()
            return False
        if (not self.radio_only and self.dual_radio_enabled.isChecked()
                and not self.second_editor.apply()):
            self.error.setText(self.second_editor.error.text())
            self.error.show()
            return False
        self.error.hide()
        cfg = self.config
        cfg.manual_frequency_hz = self.manual_frequency.value()
        cfg.callsign = self.callsign.text().strip().upper() or "NOCALL"
        cfg.operator_name = self.operator_name.text().strip()
        cfg.notify_incoming = self.notify_incoming.isChecked()
        cfg.notify_sound = self.notify_sound.isChecked()
        # The same reading of the radio page a profile stores, so what gets
        # saved under a name and what reaches the station cannot drift apart.
        for field_name, value in self._radio_form_values().items():
            setattr(cfg, field_name, value)
        cfg.audio_input = self.audio_input.currentText().strip()
        cfg.audio_output = self.audio_output.currentText().strip()
        cfg.audio_aioc = self.audio_aioc.isChecked()
        cfg.vara_host = self.vara_host.text().strip()
        cfg.vara_fm_cmd_port = self.vara_fm_cmd.value()
        cfg.vara_fm_data_port = self.vara_fm_data.value()
        cfg.vara_hf_cmd_port = self.vara_hf_cmd.value()
        cfg.vara_hf_data_port = self.vara_hf_data.value()
        cfg.vara_fm_path = self.vara_fm_path.text()
        cfg.vara_hf_path = self.vara_hf_path.text()
        cfg.payload_backend = self.payload_backend.currentData()
        cfg.ardop_tx_percent = self.ardop_tx_percent.value()
        cfg.g2_waveform = SC_FTN_WAVEFORM
        cfg.g2_bandwidth = str(self.g2_bandwidth.currentData() or "2K7").upper()
        cfg.g2_adaptive_mcs = True
        if cfg.payload_backend == "ofdm_vhf":
            policy = automatic_g2_policy(
                cfg.g2_waveform,
                cfg.g2_bandwidth,
                radio_backend=cfg.radio_backend,
                radio_model=cfg.radio,
            )
            cfg.g2_mcs = policy.maximum_mcs
            # Keep the historical ofdm_* settings populated with the selected
            # policy so older payload/link callers see the same negotiated values.
            cfg.ofdm_profile = policy.profile_name
            cfg.ofdm_mcs = policy.maximum_mcs
            cfg.ofdm_max_retries = policy.maximum_retries + policy.rescue_retries
            cfg.ofdm_adaptive_fec = True
            cfg.ofdm_modern_ldpc = True
            cfg.ofdm_fec = policy.fec_label
            cfg.ofdm_adaptive_burst = True
            cfg.ofdm_burst_bytes = policy.initial_burst_bytes
            cfg.ofdm_min_burst_bytes = policy.minimum_burst_bytes
            cfg.ofdm_max_burst_bytes = policy.maximum_burst_bytes
            cfg.ofdm_arq_block_bytes = policy.arq_block_bytes
            cfg.ofdm_timeout_multiplier = 1.0
            cfg.ofdm_legacy_mode = False
            cfg.ofdm_train_bursts = 1
            cfg.ofdm_adaptive_train = False
            cfg.ofdm_superframe = True
            cfg.ofdm_train_gap_ms = 30
            cfg.ofdm_max_train_seconds = policy.maximum_train_seconds
            # The burst controls are radio-profile fields, but AUTO derives
            # their safe values. Keep the page truthful after Apply.
            self.ofdm_min_burst_bytes.setValue(policy.minimum_burst_bytes)
            self.ofdm_arq_block_bytes.setValue(policy.arq_block_bytes)
        cfg.control_modem = self.control_modem.currentData()
        cfg.vara_hf_bandwidth = self.vara_hf_bandwidth.currentData()
        cfg.vara_host_ptt = True
        cfg.vara_file_compression = False
        cfg.guardian_compression = False
        cfg.guardian_aggressive_compression = (
            self.guardian_aggressive_compression.isChecked()
        )
        cfg.morse_id_after_ack = self.morse_id_after_ack.isChecked()
        cfg.apply_vara_mode(self.vara_mode.currentText())
        cfg.default_ttl = self.default_ttl.value()
        cfg.ardos_cz_enabled = self.ardos_cz_enabled.isChecked()
        cfg.ardos_cz_url = self.ardos_cz_url.text().strip().rstrip("/")
        cfg.ardos_cz_preference = self.ardos_cz_preference.currentData()
        cfg.auto_route = True
        cfg.auto_relay = True
        cfg.auto_deliver = True
        cfg.auto_qsy = True
        cfg.separate_working_channels = self.separate_working_channels.isChecked()
        cfg.beacon_enabled = self.beacon_enabled.isChecked()
        cfg.beacon_interval = float(self.beacon_interval.value())
        cfg.scan_dwell = float(self.scan_dwell.value())
        cfg.discovery_forward = True
        cfg.discovery_ttl = self.discovery_ttl.value()
        cfg.discovery_route_lifetime = float(self.discovery_lifetime.value() * 60)
        cfg.discovery_frame_budget = self.discovery_budget.value()
        cfg.discovery_allowlist = callsign_list(self.discovery_allowlist.text())
        cfg.discovery_denylist = callsign_list(self.discovery_denylist.text())
        cfg.appearance = self.selected_theme.value.title()
        cfg.enforce_production_policy()
        if self.radio_only:
            return True
        cfg.dual_radio_enabled = self.dual_radio_enabled.isChecked()
        if cfg.dual_radio_enabled:
            cfg.second_radio = self.second_editor.config.radio_channel_profile()
        cfg.save()
        selected_language = self.selected_language
        self.settings.setValue(LAYOUT_KEY, self.workspace_layout.currentData())
        self.settings.setValue("ui/language", selected_language.value)
        self.settings.sync()
        set_language(selected_language)
        self.saved.emit()
        return True

    def _save_and_accept(self) -> None:
        if self.apply():
            self.accept()
