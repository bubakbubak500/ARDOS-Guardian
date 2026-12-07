import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from types import SimpleNamespace

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
)

from guardian.config import StationConfig
from guardian.i18n import tr
from guardian.modem.audio import AudioDeviceScan
from guardian.install.dependencies import DependencyKind, DependencyStatus
from guardian.operations import PTT_TEST_SECONDS
from guardian.qt.diagnostics_dialog import DiagnosticsDialog
from guardian.qt.readiness_dialog import ReadinessDialog
from guardian.qt.runtime import ShellRuntime
from guardian.qt.settings_dialog import SettingsDialog
from guardian.qt.theme import ThemePreference
from guardian.vara.client import VaraState


def _application() -> QApplication:
    return QApplication.instance() or QApplication([])


def test_settings_validate_and_apply_grouped_station_profile() -> None:
    _application()
    config = StationConfig()
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        dialog.callsign.setText("x")
        assert not dialog.apply()
        assert dialog.error.isVisibleTo(dialog)

        dialog.callsign.setText("OK7PS-100")
        assert not dialog.apply()

        dialog.callsign.setText("ok7ps/p")
        dialog.operator_name.setText("Operator")
        dialog.vara_mode.setCurrentText("HF")
        dialog.audio_input.setCurrentText("USB Audio CODEC RX")
        dialog.audio_output.setCurrentText("USB Audio CODEC TX")
        dialog.radio_backend.setCurrentIndex(
            dialog.radio_backend.findData("hamlib")
        )
        dialog.radio_model.setCurrentIndex(
            dialog.radio_model.findData(3073)
        )
        assert dialog.apply()
        assert config.callsign == "OK7PS/P"
        assert config.operator_name == "Operator"
        assert config.vara_mode == "HF"
        assert config.vara_cmd_port == config.vara_hf_cmd_port
        # VARA remains the default while the opt-in SC-FTN transport is
        # available beside it.
        assert [
            dialog.payload_backend.itemData(index)
            for index in range(dialog.payload_backend.count())
        ] == ["vara_p2p", "ofdm_vhf", "ardop"]
        assert config.payload_backend == "vara_p2p"
        assert config.audio_input == "USB Audio CODEC RX"
        assert config.audio_output == "USB Audio CODEC TX"
        assert config.radio == "Icom IC-7300"
        assert config.rig_model == 3073
    finally:
        dialog.close()


def test_ardop_disables_vara_mode_and_keeps_sc_ftn_selectable() -> None:
    _application()
    dialog = SettingsDialog(
        StationConfig(payload_backend="ardop", vara_mode="HF"),
        ThemePreference.SYSTEM,
    )
    try:
        assert not dialog.vara_mode.isEnabled()
        assert not dialog._modem_form.labelForField(dialog.vara_mode).isEnabled()
        assert dialog.payload_backend.isEnabled()
        assert not dialog.control_modem.isEnabled()

        dialog.payload_backend.setCurrentIndex(
            dialog.payload_backend.findData("ofdm_vhf")
        )
        assert dialog.payload_backend.currentData() == "ofdm_vhf"
        assert dialog._modem_form.isRowVisible(dialog.g2_bandwidth)
        assert dialog.control_modem.isEnabled()
        assert dialog.vara_mode.isEnabled()
        assert dialog.vara_mode.currentText() == "HF"

        dialog.payload_backend.setCurrentIndex(
            dialog.payload_backend.findData("vara_p2p")
        )
        assert dialog.vara_mode.isEnabled()
        assert not dialog.vara_hf_bandwidth.isHidden()
        dialog.payload_backend.setCurrentIndex(
            dialog.payload_backend.findData("ardop")
        )
        assert not dialog.vara_mode.isEnabled()
    finally:
        dialog.close()


def test_network_behaviour_page_owns_the_discovery_limits_and_trust_lists() -> None:
    # The limits are station configuration, so they live beside relay and TTL
    # instead of stealing table space on the operational discovery page.
    _application()
    config = StationConfig(callsign="OK7PS")
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        assert not hasattr(dialog, "discovery_forward")
        dialog.discovery_ttl.setValue(6)
        dialog.discovery_lifetime.setValue(45)
        dialog.discovery_budget.setValue(9)
        dialog.discovery_allowlist.setText("n1, n2")
        dialog.discovery_denylist.setText("bad")
        assert dialog.apply()

        assert config.discovery_forward is True
        assert config.discovery_ttl == 6
        assert config.discovery_route_lifetime == 2700
        assert config.discovery_frame_budget == 9
        assert config.discovery_allowlist == ["N1", "N2"]
        assert config.discovery_denylist == ["BAD"]
        # The mode itself stays on the Network page the operator works from.
        assert config.discovery_mode == "assisted"
    finally:
        dialog.close()


def test_radio_profile_is_saved_from_the_page_and_restored_by_the_picker(
    monkeypatch,
) -> None:
    # Swapping between a CAT radio and a handheld on an AIOC cable is nine
    # fields re-entered from memory. One name, one pick.
    _application()
    config = StationConfig(callsign="OK7PS")
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        # Read back rather than assert a name: the audio picker resolves to
        # whatever this machine actually has, and the claim under test is that
        # a radio profile does not touch it.
        audio_before = dialog.audio_input.currentText()
        dialog.radio_backend.setCurrentIndex(
            dialog.radio_backend.findData("hamlib")
        )
        dialog.radio_model.setCurrentIndex(dialog.radio_model.findData(3085))
        dialog.cat_port.setCurrentText("COM4")
        dialog.ptt_type.setCurrentIndex(dialog.ptt_type.findData("RIG"))
        dialog.vara_ptt_delay.setValue(0)
        monkeypatch.setattr(
            "guardian.qt.settings_dialog.QInputDialog.getText",
            lambda *args, **kwargs: ("IC-705", True),
        )
        dialog._save_radio_profile()
        assert config.radio_profile_names() == ["IC-705"]

        # The handheld: different rig, different keying, a keying tail.
        dialog.radio_model.setCurrentIndex(dialog.radio_model.findData(1))
        dialog.cat_port.setCurrentText("COM9")
        dialog.ptt_type.setCurrentIndex(dialog.ptt_type.findData("RTS"))
        dialog.vara_ptt_delay.setValue(120)
        monkeypatch.setattr(
            "guardian.qt.settings_dialog.QInputDialog.getText",
            lambda *args, **kwargs: ("AIOC", True),
        )
        dialog._save_radio_profile()
        assert config.radio_profile_names() == ["AIOC", "IC-705"]

        picker = dialog.radio_profile_picker
        picker.setCurrentIndex(picker.findData("IC-705"))

        assert dialog.radio_model.currentData() == 3085
        assert dialog.selected_cat_port() == "COM4"
        assert dialog.ptt_type.currentData() == "RIG"
        assert dialog.vara_ptt_delay.value() == 0
        # Nothing reaches the station until the operator says so.
        assert config.rig_model == 0
        # And a profile is a radio, not a station.
        assert dialog.callsign.text() == "OK7PS"
        assert dialog.audio_input.currentText() == audio_before
        assert dialog.apply()
        assert (config.rig_model, config.cat_port) == (3085, "COM4")
        assert config.callsign == "OK7PS"

        picker.setCurrentIndex(picker.findData("AIOC"))
        assert dialog.vara_ptt_delay.value() == 120
        dialog._delete_radio_profile()
        assert config.radio_profile_names() == ["IC-705"]
    finally:
        dialog.close()


def test_an_unnamed_radio_profile_is_refused(monkeypatch) -> None:
    _application()
    config = StationConfig(callsign="OK7PS")
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        monkeypatch.setattr(
            "guardian.qt.settings_dialog.QInputDialog.getText",
            lambda *args, **kwargs: ("   ", True),
        )
        dialog._save_radio_profile()
        assert config.radio_profiles == {}

        monkeypatch.setattr(
            "guardian.qt.settings_dialog.QInputDialog.getText",
            lambda *args, **kwargs: ("Cancelled", False),
        )
        dialog._save_radio_profile()
        assert config.radio_profiles == {}
    finally:
        dialog.close()


def test_clear_mail_asks_first_and_reports_what_it_deleted(monkeypatch) -> None:
    _application()
    cleared: list[int] = []
    operations = SimpleNamespace(
        mailstore=SimpleNamespace(list=lambda: [1, 2, 3]),
        clear_mailstore=lambda: cleared.append(3) or 3,
    )
    dialog = SettingsDialog(
        StationConfig(callsign="OK7PS"),
        ThemePreference.SYSTEM,
        operations=operations,
    )
    try:
        monkeypatch.setattr(
            QMessageBox,
            "question",
            lambda *a, **k: QMessageBox.StandardButton.Cancel,
        )
        dialog._clear_mail()
        assert cleared == []  # Cancel means exactly nothing happens

        monkeypatch.setattr(
            QMessageBox,
            "question",
            lambda *a, **k: QMessageBox.StandardButton.Yes,
        )
        told: list[str] = []
        monkeypatch.setattr(
            QMessageBox,
            "information",
            lambda _parent, _title, text: told.append(text),
        )
        dialog._clear_mail()
        assert cleared == [3]
        assert told and "3" in told[0]
    finally:
        dialog.close()


def test_separate_working_channels_are_opt_in_and_enable_auto_qsy() -> None:
    _application()
    config = StationConfig(auto_qsy=False)
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        assert not dialog.separate_working_channels.isChecked()
        dialog.separate_working_channels.setChecked(True)
        assert not hasattr(dialog, "auto_qsy")
        dialog.callsign.setText("OK7PS")
        assert dialog.apply()
        assert config.separate_working_channels is True
        assert config.auto_qsy is True
    finally:
        dialog.close()


def test_settings_radio_model_is_selected_by_name_not_typed_as_id() -> None:
    _application()
    config = StationConfig(
        radio_backend="hamlib",
        radio="Yaesu FT-891",
        rig_model=1036,
    )
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        assert not dialog.radio_model.isEditable()
        assert dialog.radio_model.currentText() == "Yaesu FT-891"
        assert dialog.radio_model.currentData() == 1036
        labels = {
            label.text()
            for label in dialog.findChildren(QLabel)
        }
        assert "Hamlib model ID" not in labels
        assert "ID modelu Hamlib" not in labels
        assert all(spin.maximum() != 999_999 for spin in dialog.findChildren(QSpinBox))
    finally:
        dialog.close()


def test_readiness_and_diagnostics_are_non_transmitting(tmp_path) -> None:
    _application()
    settings = QSettings(
        str(tmp_path / "readiness.ini"),
        QSettings.Format.IniFormat,
    )
    runtime = ShellRuntime()
    readiness = ReadinessDialog(runtime, settings)
    diagnostics = DiagnosticsDialog(runtime)
    try:
        report = diagnostics.report()
        assert report["guardian_version"]
        assert "configuration" in report
        assert "snapshot" in report
        assert "message bodies" not in diagnostics.viewer.toPlainText().lower()

        readiness._finish()
        assert settings.value("onboarding/completed", type=bool)
    finally:
        diagnostics.close()
        readiness.close()
        runtime.close()


def test_diagnostics_identify_waiting_transfer_without_exporting_contents(monkeypatch) -> None:
    _application()
    runtime = ShellRuntime()
    monkeypatch.setattr(
        "guardian.qt.diagnostics_dialog.audio_backend_report", lambda: {},
    )
    diagnostics = DiagnosticsDialog(runtime)
    try:
        net = runtime.operations.net
        msg = net.send_message(
            "OK2JLD", "private diagnostic body", msg_id=987654,
            next_hop="OK2IPW", payload_bytes=b"private attachment bytes",
        )
        report = diagnostics.report()["protocol"]
        entry = next(item for item in report["sessions"] if item["message_id"] == msg.msg_id)
        assert entry["state"] == "announcing"
        assert entry["next_hop"] == "OK2IPW"
        assert entry["destination"] == "OK2JLD"
        assert entry["payload_bytes"] == len(b"private attachment bytes")
        assert not report["payload_active"]
        assert not report["handoff_pending"]
        assert "private diagnostic body" not in str(report)
        assert "private attachment bytes" not in str(report)
    finally:
        diagnostics.close()
        runtime.close()


def test_vara_probe_finds_the_client_and_never_writes_without_a_link() -> None:
    _application()
    runtime = ShellRuntime()
    diagnostics = DiagnosticsDialog(runtime)
    try:
        # The probe used to look for runtime.vara, which does not exist, so it
        # reported a connected VARA as disconnected.
        assert runtime.operations.vara is not None

        written = []
        state = VaraState(
            cmd_connected=True,
            data_connected=True,
            link_state="DISCONNECTED",
            data_peer_endpoint="127.0.0.1:8301",
        )
        runtime.operations.vara = SimpleNamespace(
            connected=True,
            state=state,
            data_socket_alive=lambda: True,
            write_data=written.append,
        )

        diagnostics._probe_vara()
        text = diagnostics.viewer.toPlainText()

        assert "není připojena" not in text
        assert "data socket  : alive" in text
        # Port 8301 only bridges during a link; a stray write would land in
        # the next real transfer.
        assert written == []
    finally:
        diagnostics.close()
        runtime.close()


def test_readiness_offers_direct_vara_downloads(tmp_path) -> None:
    _application()
    settings = QSettings(
        str(tmp_path / "vara-readiness.ini"),
        QSettings.Format.IniFormat,
    )
    runtime = ShellRuntime()
    runtime.dependency_statuses = (
        DependencyStatus(
            DependencyKind.HAMLIB,
            "Hamlib / rigctld",
            True,
            "rigctld.exe",
            "rigctld.exe",
        ),
        DependencyStatus(
            DependencyKind.VARA_FM,
            "VARA FM",
            False,
            None,
            "missing",
            "https://downloads.winlink.org/VARA%20Products/",
            True,
        ),
        DependencyStatus(
            DependencyKind.VARA_HF,
            "VARA HF",
            False,
            None,
            "missing",
            "https://downloads.winlink.org/VARA%20Products/",
            True,
        ),
    )
    readiness = ReadinessDialog(runtime, settings)
    try:
        readiness._scan_pending = False
        readiness._render()
        labels = {
            button.text()
            for button in readiness.findChildren(QPushButton)
        }
        assert "Download and install…" in labels
        assert "Official page" in labels
    finally:
        readiness.close()
        runtime.close()


class _FakeOperations:
    """Stands in for the live station: records what the button asked for."""

    def __init__(self, refuse: bool = False) -> None:
        self.calls: list[float] = []
        self.refuse = refuse

    def run_ptt_test(self, seconds=PTT_TEST_SECONDS, on_result=None) -> bool:
        self.calls.append(seconds)
        if self.refuse:
            if on_result is not None:
                on_result(False, "no radio control")
            return False
        if on_result is not None:
            on_result(True, "PTT test passed")
        return True


def test_ptt_test_keys_on_the_click_with_nothing_in_the_way(monkeypatch) -> None:
    # One click, one carrier: the operator asked for no confirmation step, so
    # a dialog appearing here would be the regression.
    _application()
    config = StationConfig(radio_backend="hamlib", rig_model=3073)
    operations = _FakeOperations()
    dialog = SettingsDialog(
        config, ThemePreference.SYSTEM, operations=operations
    )
    popups: list[str] = []
    for name in ("question", "information", "warning"):
        monkeypatch.setattr(
            QMessageBox, name,
            staticmethod(
                lambda *a, _name=name, **k: popups.append(_name)
                or QMessageBox.StandardButton.Yes
            ),
        )
    try:
        assert dialog.ptt_test_button.isEnabled()
        dialog.ptt_test_button.click()

        assert operations.calls == [PTT_TEST_SECONDS]
        assert popups == []
        assert dialog.ptt_status.text() == "PTT test passed"
        # The button comes back for a second attempt once the result is in.
        assert dialog.ptt_test_button.isEnabled()
    finally:
        dialog.close()


def test_ptt_test_will_not_key_settings_that_were_never_applied() -> None:
    # The live driver still holds the old port; keying it would prove nothing
    # about what is on screen. Said in the status line, not in a dialog.
    _application()
    config = StationConfig(radio_backend="hamlib", rig_model=3073, cat_port="COM7")
    operations = _FakeOperations()
    dialog = SettingsDialog(
        config, ThemePreference.SYSTEM, operations=operations
    )
    try:
        dialog.cat_port.setCurrentText("COM9")
        dialog.ptt_test_button.click()

        assert operations.calls == []
        assert dialog.ptt_status.text() == tr("settings.ptt_test_unsaved")
    finally:
        dialog.close()


def test_the_serial_port_is_picked_from_the_ports_that_exist(monkeypatch) -> None:
    # It used to be a bare text field: the operator had to remember "COM7".
    _application()
    monkeypatch.setattr(
        "guardian.qt.settings_dialog.list_serial_ports",
        lambda: ["COM3 — USB Serial CH340", "COM7 — Silicon Labs CP210x"],
    )
    config = StationConfig(radio_backend="hamlib", rig_model=3073, cat_port="COM7")
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        assert dialog.cat_port.isEditable(), "an unplugged port is still valid"
        assert dialog.cat_port.currentText() == "COM7 — Silicon Labs CP210x"
        # The description is a label for the operator, never part of the value.
        assert dialog.selected_cat_port() == "COM7"

        dialog.cat_port.setCurrentText("COM3 — USB Serial CH340")
        assert dialog.apply()
        assert config.cat_port == "COM3"

        # A port that is not plugged in right now survives the refresh.
        dialog.cat_port.setCurrentText("COM11")
        dialog._refresh_serial_ports()
        assert dialog.selected_cat_port() == "COM11"
    finally:
        dialog.close()


def test_ptt_test_is_offered_but_disabled_without_a_live_station() -> None:
    _application()
    dialog = SettingsDialog(StationConfig(), ThemePreference.SYSTEM)
    try:
        assert dialog.ptt_test_button.text() == tr("settings.ptt_test")
        assert not dialog.ptt_test_button.isEnabled()
    finally:
        dialog.close()


def test_hamlib_ptt_wiring_is_a_setting_and_participates_in_the_unsaved_check() -> None:
    _application()
    config = StationConfig(radio_backend="hamlib", rig_model=1, cat_port="COM7")
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        assert dialog.ptt_type.currentData() == "RIG"

        dialog.ptt_type.setCurrentIndex(dialog.ptt_type.findData("RTS"))
        # PTT test refuses this state: the live rigctld still keys the old way.
        assert dialog._radio_settings_changed()

        assert dialog.apply()
        assert config.ptt_type == "RTS"
        assert not dialog._radio_settings_changed()
    finally:
        dialog.close()


def test_vara_keying_delay_is_a_radio_setting_with_a_safe_default() -> None:
    _application()
    config = StationConfig(radio_backend="hamlib", rig_model=1)
    dialog = SettingsDialog(config, ThemePreference.SYSTEM)
    try:
        assert dialog.vara_ptt_delay.value() == 0, "default keeps today's timing"

        dialog.vara_ptt_delay.setValue(300)
        assert dialog.apply()
        assert config.vara_ptt_delay_ms == 300
    finally:
        dialog.close()


def test_refresh_rescans_the_hardware_but_never_under_a_live_channel(
    monkeypatch,
) -> None:
    # Re-initialising PortAudio is what makes a newly plugged codec appear --
    # and it would pull the device out from under a running control channel,
    # so the button must not do it while one is open.
    _application()
    asked: list[bool] = []
    monkeypatch.setattr(
        "guardian.qt.settings_dialog.scan_audio_devices",
        lambda *, reinitialise=False: asked.append(reinitialise)
        or AudioDeviceScan(inputs=["Mic (USB Audio CODEC)"], outputs=["Speakers"]),
    )
    operations = SimpleNamespace(audio_transport=None)
    dialog = SettingsDialog(
        StationConfig(), ThemePreference.SYSTEM, operations=operations
    )
    try:
        asked.clear()
        dialog._rescan_audio_devices()
        assert asked == [True], "idle: really look at the hardware again"

        operations.audio_transport = SimpleNamespace()
        asked.clear()
        dialog._rescan_audio_devices()
        assert asked == [False], "live channel: list only, do not re-initialise"
        assert "control channel" in dialog.audio_status.text()
    finally:
        dialog.close()


def test_an_empty_picker_states_the_reason_it_is_empty(monkeypatch) -> None:
    # "Check the interface and Windows privacy settings" sent an operator
    # hunting through Windows for what turned out to be an unreadable device.
    _application()
    monkeypatch.setattr(
        "guardian.qt.settings_dialog.scan_audio_devices",
        lambda *, reinitialise=False: AudioDeviceScan(
            error="the audio backend could not be loaded (ImportError: DLL load failed)"
        ),
    )
    dialog = SettingsDialog(StationConfig(), ThemePreference.SYSTEM)
    try:
        text = dialog.audio_status.text()
        assert "DLL load failed" in text
        assert "Diagnostics" in text or "Diagnostika" in text
    finally:
        dialog.close()


def test_diagnostics_carry_what_the_audio_backend_itself_reports() -> None:
    # Without this the only evidence of an empty picker was the operator's
    # word for it; now the report says what PortAudio saw, unfiltered.
    _application()
    runtime = ShellRuntime()
    diagnostics = DiagnosticsDialog(runtime)
    try:
        audio = diagnostics.report()["audio_backend"]
        assert audio["backend"] == "sounddevice/PortAudio"
        assert "guardian_sees" in audio
        assert "devices" in audio or "devices_error" in audio
        assert "host_apis" in audio or "host_apis_error" in audio
    finally:
        diagnostics.close()
        runtime.close()
