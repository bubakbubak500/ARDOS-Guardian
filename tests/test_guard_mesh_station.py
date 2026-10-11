"""Guard Mesh uses cached station state and the selected radio's controls."""
import json
import threading
from types import SimpleNamespace as NS

import pytest

from guardian.config import StationConfig
from guardian.guard_mesh_station import ControlError, capabilities, execute_control, station_state
from guardian.radio.base import RadioState
from guardian.services import (MailboxSnapshot, NetworkSnapshot, RadioSnapshot,
                               SnapshotStore, StationLabSnapshot, TaskResult, VaraSnapshot)
from guardian.session import SessionState


class FakeWorkers:
    def __init__(self):
        self.active = set()
        self.tasks = []

    def is_active(self, name):
        return name in self.active

    def submit(self, name, operation, callback):
        if name in self.active:
            return False
        self.active.add(name)
        self.tasks.append((name, operation, callback))
        return True

    def run(self):
        name, operation, callback = self.tasks.pop(0)
        try:
            result = TaskResult(name, value=operation())
        except Exception as exc:
            result = TaskResult(name, error=exc)
        self.active.remove(name)
        callback(result)
        return result


class FakeDriver:
    name = "fake-cat"
    is_open = False

    def __init__(self):
        self.state = RadioState(connected=True, frequency_hz=145500000, mode="FM")
        self.calls = []

    def get_state(self):
        self.calls.append("read")
        return self.state

    def set_frequency(self, frequency):
        self.calls.append(("frequency", frequency))
        self.state.frequency_hz = frequency

    def set_mode(self, mode):
        self.calls.append(("mode", mode))
        self.state.mode = mode


class FakeOperations:
    def __init__(self, radio_id=1, backend="vara_p2p", connected=False, control=False):
        self.radio_id = radio_id
        self.config = StationConfig(callsign="OK7PS", station_grid="JN99CS",
                                    radio_backend="hamlib", payload_backend=backend)
        self.saves = []
        self.config.save = lambda: self.saves.append(self.config.radio_profile())
        self.snapshots = SnapshotStore()
        self.snapshots.update(radio=RadioSnapshot(connected=connected, frequency_hz=145500000, mode="FM"),
                              network=NetworkSnapshot(control_channel_active=control))
        self.radio = FakeDriver()
        self.workers = FakeWorkers()
        self._closing = threading.Event()
        self._radio_lock = threading.RLock()
        self.net = NS(sessions={})
        self.audio_transport = object() if control else None
        self.scanner = None
        self.busy = False
        self.tx_idle = True
        self.calls = []
        self.accepted = True
        self.active_payload = False
        self.sc_status = self.ar_status = None
        self.beacon_reason = None

    def network_settings_busy(self):
        return self.busy

    def _control_tx_idle(self):
        return self.tx_idle

    def current_frequency(self):
        return self.snapshots.read().radio.frequency_hz

    def has_frequency_control(self):
        return self.config.radio_backend == "hamlib" and self.config.rig_model != 1

    def payload_active(self):
        return self.active_payload

    def payload_handoff_pending(self):
        return False

    def payload_handoff_error(self):
        return ""

    def ofdm_status(self):
        return self.sc_status

    def ardop_status(self):
        return self.ar_status

    def scanner_channels(self):
        return [1, 2]

    def beacon_block_reason(self):
        return self.beacon_reason

    def _called(self, name, *args):
        self.calls.append((name, *args))
        return self.accepted

    def connect_radio(self):
        return self._called("connect_radio")

    def disconnect_radio(self):
        return self._called("disconnect_radio")

    def connect_vara(self):
        return self._called("connect_vara")

    def disconnect_vara(self):
        return self._called("disconnect_vara")

    def start_control_channel(self):
        return self._called("start_control_channel")

    def stop_control_channel(self):
        self._called("stop_control_channel")
        self.audio_transport = None

    def _queue_beacon(self, now, *, manual):
        assert manual and now > 0
        return self._called("queue_beacon")

    def send_beacon_now(self):
        pytest.fail("Selected radio must not broadcast through the coordinator")

    def start_scanner(self):
        return self._called("start_scanner")

    def stop_scanner(self):
        return self._called("stop_scanner")

    def start_station_calibration(self, peer, mode):
        return self._called("start_station_calibration", peer, mode)

    def cancel_station_calibration(self):
        return self._called("cancel_station_calibration")

    def reconfigure_radio(self):
        return self._called("reconfigure_radio")

    def _log(self, message, **kwargs):
        self.calls.append(("log", message))


def runtime(*radios):
    snapshots = SnapshotStore()
    snapshots.update(mailbox=MailboxSnapshot(inbox=7, unread=3, outbox=2, transit=1))
    return NS(config=radios[0].config, snapshots=snapshots,
              radio_coordinator=NS(radios=list(radios)))


def test_state_is_separate_for_both_radios_and_never_reads_hardware_or_secrets():
    first = FakeOperations(1, connected=True, control=True)
    second = FakeOperations(2, "ardop", connected=True, control=True)
    first.snapshots.update(vara=VaraSnapshot(command_connected=True, data_connected=True,
                                           data_peer_endpoint="private:8000"),
                           station_lab=StationLabSnapshot(report_json="C:/secret/report.json"))
    station = runtime(first, second)
    station.ardos_cz = NS(snapshot=lambda: {"state": "online", "last_verified": 99,
                                          "token": "secret-token", "password": "secret-password"})
    result = station_state(station)
    assert result["callsign"] == "OK7PS" and result["grid"] == "JN99CS"
    assert result["ready"] and result["updated_at"] > 0
    assert result["mailbox"] == {"inbox": 7, "unread": 3, "outbox": 2,
                                 "outbox_failed": 0, "transit": 1}
    assert [row["modem"]["name"] for row in result["radios"]] == ["VARA", "ARDOP"]
    assert result["server"]["state"] == "online"
    encoded = json.dumps(result, allow_nan=False)
    assert "secret" not in encoded and "private:8000" not in encoded
    assert first.radio.calls == second.radio.calls == []


@pytest.mark.parametrize("backend", ["ofdm_vhf", "ardop"])
def test_native_modems_follow_control_lifecycle_and_do_not_connect_unused_vara(backend):
    radio = FakeOperations(backend=backend)
    station = runtime(radio)
    cap = capabilities(station)["radios"][0]["actions"]
    assert not cap["modem.connect"]["supported"]
    with pytest.raises(ControlError, match="lifecycle") as error:
        execute_control(station, "modem.connect", {"radio": 1})
    assert error.value.code == "unsupported_action" and radio.calls == []


@pytest.mark.parametrize("backend", ["ofdm_vhf", "ardop"])
def test_native_readiness_is_unverified_until_backend_starts_per_transfer(backend):
    radio = FakeOperations(backend=backend, connected=True)
    station = runtime(radio)
    configured = station_state(station)["radios"][0]["modem"]
    assert configured["state"] == "configured" and configured["ready"] is False
    radio.audio_transport = object()
    state = station_state(station)
    modem = state["radios"][0]["modem"]
    assert state["ready"] is None and not state["readiness_verified"]
    assert modem["state"] == "control_ready" and modem["ready"] is None
    assert not modem["started"] and modem["lifecycle"] == "per_transfer"
    radio.net.sessions[1] = NS(msg_id=1, state=SessionState.TRANSFERRING,
                              payload_transport=backend, direction="out")
    radio.active_payload = True
    status = NS(state="sending", total_bytes=0)
    if backend == "ofdm_vhf":
        radio.sc_status = status
    else:
        radio.ar_status = status
    state = station_state(station)
    assert state["ready"] is True and state["readiness_verified"]
    assert state["radios"][0]["modem"]["started"]


def test_vara_readiness_requires_both_sockets_and_no_transport_failure():
    radio = FakeOperations(connected=True, control=True)
    radio.snapshots.update(vara=VaraSnapshot(command_connected=True))
    assert station_state(runtime(radio))["radios"][0]["modem"]["state"] == "partial"
    assert station_state(runtime(radio))["ready"] is False
    radio.snapshots.update(vara=VaraSnapshot(command_connected=True, data_connected=True, transport_lost=True))
    assert station_state(runtime(radio))["ready"] is False


@pytest.mark.parametrize("backend,status", [
    ("ofdm_vhf", NS(total_bytes=100, tx_bytes=40, rx_bytes=0, total_bytes_exact=True,
                    goodput_bps=float("nan"), transfer_source="OK7PS", transfer_destination="OK1ABC",
                    transfer_via="OK2XYZ")),
    ("ardop", NS(total_bytes=100, progress_bytes=40, total_bytes_exact=True,
                 transfer_source="OK7PS", transfer_destination="OK1ABC", transfer_via="OK2XYZ")),
])
def test_native_transfer_progress_is_selected_by_actual_session_transport(backend, status):
    radio = FakeOperations(backend=backend, connected=True, control=True)
    radio.active_payload = True
    radio.sc_status = status if backend == "ofdm_vhf" else None
    radio.ar_status = status if backend == "ardop" else None
    radio.snapshots.update(vara=VaraSnapshot(data_bytes_written=9999, tx_buffer_bytes=0))
    radio.net.sessions[5] = NS(msg_id=5, state=SessionState.TRANSFERRING,
                              payload_transport=backend, direction="out")
    transfer = station_state(runtime(radio))["radios"][0]["transfers"][0]
    assert transfer["progress_bytes"] == 40 and transfer["total_bytes"] == 100
    assert transfer["percent"] == 40 and transfer["via"] == "OK2XYZ"
    assert transfer["bitrate_bps"] is None


def test_sc_ftn_fallback_uses_vara_counts_and_terminal_sessions_are_omitted():
    radio = FakeOperations(backend="ofdm_vhf", control=True)
    radio.active_payload = True
    radio.sc_status = NS(total_bytes=9999, tx_bytes=9999)
    radio.snapshots.update(vara=VaraSnapshot(data_bytes_written=100, tx_buffer_bytes=25))
    radio.net.sessions[1] = NS(msg_id=1, state=SessionState.TRANSFERRING,
                              payload_transport="vara_p2p", direction="out")
    radio.net.sessions[2] = NS(msg_id=2, state=SessionState.FAILED)
    result = station_state(runtime(radio))["radios"][0]
    assert result["total_sessions"] == 1
    assert result["transfers"][0]["percent"] == 75


@pytest.mark.parametrize("selection", [{}, {"radio": True}, {"radio": "1"}, {"radio": 0}, {"radio": 3}])
def test_every_action_requires_explicit_integer_radio(selection):
    radio = FakeOperations()
    with pytest.raises(ControlError) as error:
        execute_control(runtime(radio), "radio.connect", selection)
    assert error.value.code == "invalid_request" and not radio.calls


def test_missing_second_radio_is_not_silently_mapped_to_first():
    radio = FakeOperations()
    with pytest.raises(ControlError) as error:
        execute_control(runtime(radio), "radio.connect", {"radio": 2})
    assert error.value.code == "radio_unavailable" and not radio.calls


@pytest.mark.parametrize("action,method,state", [
    ("radio.connect", "connect_radio", "pending"),
    ("radio.disconnect", "disconnect_radio", "pending"),
    ("modem.connect", "connect_vara", "pending"),
    ("modem.disconnect", "disconnect_vara", "pending"),
    ("control.start", "start_control_channel", "completed"),
    ("control.stop", "stop_control_channel", "completed"),
    ("beacon.send", "queue_beacon", "queued"),
    ("scanner.start", "start_scanner", "completed"),
    ("scanner.stop", "stop_scanner", "completed"),
])
def test_controls_use_only_selected_radio_existing_methods(action, method, state):
    first, second = FakeOperations(), FakeOperations(2, connected=True, control=True)
    result = execute_control(runtime(first, second), action, {"radio": 2})
    assert result["accepted"] and result["state"] == state
    assert second.calls == [(method,)] and first.calls == []


@pytest.mark.parametrize("busy_kind", ["session", "ptt", "worker", "scanner", "control_tx"])
def test_busy_gates_block_radio_changes_without_side_effects(busy_kind):
    radio = FakeOperations(control=True)
    if busy_kind == "session":
        radio.busy = True
    elif busy_kind == "ptt":
        radio.snapshots.update(radio=RadioSnapshot(ptt=True))
    elif busy_kind == "worker":
        radio.workers.active.add("alert-sweep")
    elif busy_kind == "scanner":
        radio.snapshots.update(network=NetworkSnapshot(scanner_active=True))
    else:
        radio.tx_idle = False
    with pytest.raises(ControlError) as error:
        execute_control(runtime(radio), "radio.disconnect", {"radio": 1})
    assert error.value.code == "busy" and not radio.calls
    assert not capabilities(runtime(radio))["radios"][0]["actions"]["radio.disconnect"]["available"]


def test_control_stop_remains_available_during_payload_to_use_existing_cancellation():
    radio = FakeOperations(control=True)
    radio.busy = True
    assert execute_control(runtime(radio), "control.stop", {"radio": 1})["accepted"]
    assert radio.audio_transport is None


def test_backend_rejection_is_reported_instead_of_claiming_success():
    radio = FakeOperations()
    radio.accepted = False
    with pytest.raises(ControlError) as error:
        execute_control(runtime(radio), "radio.connect", {"radio": 1})
    assert error.value.code == "operation_rejected"


def test_calibration_validates_peer_and_mode_and_uses_existing_offer():
    radio = FakeOperations(backend="ofdm_vhf", control=True)
    assert execute_control(runtime(radio), "calibration.start", {
        "radio": 1, "peer": "ok1abc", "mode": "full"})["state"] == "pending"
    assert radio.calls == [("start_station_calibration", "OK1ABC", "full")]
    for request in ({"peer": "OK7PS"}, {"peer": "../bad"}, {"peer": "X", "mode": "x"}):
        with pytest.raises(ControlError):
            execute_control(runtime(radio), "calibration.start", dict(radio=1, **request))


def test_tune_is_a_worker_and_refreshes_snapshot_from_real_readback():
    radio = FakeOperations(connected=True)
    result = execute_control(runtime(radio), "radio.tune", {
        "radio": 1, "frequency_hz": 144800000, "mode": "nfm"})
    assert result["state"] == "pending" and result["worker"] == "radio-control"
    assert radio.radio.calls == []
    task = radio.workers.run()
    assert task.succeeded
    assert radio.radio.calls == ["read", ("frequency", 144800000), ("mode", "NFM"), "read"]
    snapshot = radio.snapshots.read().radio
    assert snapshot.frequency_hz == 144800000 and snapshot.mode == "NFM"


def test_tune_rechecks_actual_ptt_on_worker_before_mutating_radio():
    radio = FakeOperations(connected=True)
    execute_control(runtime(radio), "radio.tune", {"radio": 1, "frequency_hz": 144800000, "mode": "FM"})
    radio.radio.state.ptt = True
    task = radio.workers.run()
    assert not task.succeeded and radio.radio.calls == ["read"]
    assert radio.snapshots.read().radio.error


def test_tune_readback_mismatch_is_failed_and_preserves_actual_frequency():
    radio = FakeOperations(connected=True)
    def rounded_frequency(frequency):
        radio.radio.state.frequency_hz = frequency + 100
    radio.radio.set_frequency = rounded_frequency
    execute_control(runtime(radio), "radio.tune", {"radio": 1, "frequency_hz": 144800000, "mode": "FM"})
    task = radio.workers.run()
    assert not task.succeeded and "readback" in str(task.error)
    assert radio.snapshots.read().radio.frequency_hz == 144800100


def test_handheld_tune_declares_frequency_only_and_rejects_unsupported_mode_before_tuning():
    radio = FakeOperations(connected=True)
    radio.config.radio_backend = "guardian_k5"
    radio.has_frequency_control = lambda: True
    cap = capabilities(runtime(radio))["radios"][0]
    assert cap["tune_mode"] == "frequency_only" and cap["tune_modes"] == ["FM"]
    for fields in ({"frequency_hz": 144800000, "mode": "USB"},
                   {"frequency_hz": 144800001, "mode": "FM"}):
        with pytest.raises(ControlError):
            execute_control(runtime(radio), "radio.tune", dict(radio=1, **fields))
    assert not radio.workers.tasks and not radio.radio.calls


@pytest.mark.parametrize("fields", [
    {"frequency_hz": True, "mode": "FM"}, {"frequency_hz": 0, "mode": "FM"},
    {"frequency_hz": 144800000, "mode": "PTT"}, {"frequency_hz": 144800000},
    {"frequency_hz": 144800000, "mode": "FM", "ptt": True},
])
def test_tune_rejects_invalid_requests_without_hardware(fields):
    radio = FakeOperations(connected=True)
    with pytest.raises(ControlError):
        execute_control(runtime(radio), "radio.tune", dict(radio=1, **fields))
    assert not radio.workers.tasks and not radio.radio.calls


def test_tune_requires_control_off_and_never_claims_to_tune_no_cat_radio():
    radio = FakeOperations(connected=True, control=True)
    with pytest.raises(ControlError, match="Stop the control"):
        execute_control(runtime(radio), "radio.tune", {"radio": 1, "frequency_hz": 144800000, "mode": "FM"})
    radio.audio_transport = None
    radio.config.radio_backend = "vox"
    assert capabilities(runtime(radio))["radios"][0]["tune_mode"] == "unsupported"
    with pytest.raises(ControlError, match="frequency control"):
        execute_control(runtime(radio), "radio.tune", {"radio": 1, "frequency_hz": 144800000, "mode": "FM"})


def test_profile_apply_is_selected_disconnected_saved_profile_only():
    first, second = FakeOperations(), FakeOperations(2)
    second.config.radio_profiles["Portable"] = {"cat_port": "COM9"}
    result = execute_control(runtime(first, second), "profile.apply", {"radio": 2, "profile": "Portable"})
    assert result["state"] == "completed" and second.config.cat_port == "COM9"
    assert second.calls == [("reconfigure_radio",)] and len(second.saves) == 1
    assert not first.calls
    assert capabilities(runtime(second))["radios"][0]["profiles"] == ["Portable"]


def test_profile_failure_restores_settings_and_does_not_persist_failed_profile():
    radio = FakeOperations()
    original = radio.config.cat_port
    radio.config.radio_profiles["Portable"] = {"cat_port": "COM9"}
    attempts = []
    def reconfigure():
        attempts.append(radio.config.cat_port)
        return len(attempts) > 1
    radio.reconfigure_radio = reconfigure
    with pytest.raises(ControlError):
        execute_control(runtime(radio), "profile.apply", {"radio": 1, "profile": "Portable"})
    assert radio.config.cat_port == original and attempts == ["COM9"]
    assert radio.saves == []


def test_profile_save_failure_restores_driver_and_second_radio_owner():
    radio = FakeOperations(2)
    original_driver = radio.radio
    original_port = radio.config.cat_port
    owner = StationConfig(second_radio={"cat_port": "OWNER-ORIGINAL"})
    radio.config._station_owner = owner
    radio.config.radio_profiles["Portable"] = {"cat_port": "COM9"}
    closed = []
    failed_driver = NS(close=lambda: closed.append(True))
    def reconfigure():
        radio.radio = failed_driver
        return True
    def save():
        owner.second_radio = radio.config.radio_channel_profile()
        raise OSError("Disk unavailable")
    radio.reconfigure_radio, radio.config.save = reconfigure, save
    with pytest.raises(OSError, match="Disk unavailable"):
        execute_control(runtime(radio), "profile.apply", {"radio": 2, "profile": "Portable"})
    assert radio.radio is original_driver and radio.config.cat_port == original_port
    assert owner.second_radio == {"cat_port": "OWNER-ORIGINAL"} and closed == [True]


def test_profile_requires_disconnected_radio_and_rejects_inline_configuration():
    radio = FakeOperations(connected=True)
    radio.config.radio_profiles["Portable"] = {"cat_port": "COM9"}
    with pytest.raises(ControlError, match="Disconnect the radio"):
        execute_control(runtime(radio), "profile.apply", {"radio": 1, "profile": "Portable"})
    with pytest.raises(ControlError, match="Unsupported control fields"):
        execute_control(runtime(radio), "profile.apply", {"radio": 1, "profile": "Portable", "cat_port": "COM99"})
    assert not radio.calls
