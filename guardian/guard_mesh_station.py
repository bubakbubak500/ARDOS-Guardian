"""Safe station snapshots and selected-radio controls for Guard Mesh BLE v3.

Call these functions on the shell thread. They read cached state, never poll CAT
or open a modem socket. Remote permission and durable duplicate suppression are
owned by MeshApi, before it invokes this adapter.
"""
from __future__ import annotations

from dataclasses import asdict, replace
from copy import deepcopy
import math
import time

from . import __version__
from .callsigns import normalize_address
from .config import RADIO_PROFILE_FIELDS
from .services import RadioSnapshot
from .session import SessionState


CONTROL_ACTIONS = (
    "radio.connect", "radio.disconnect", "modem.connect", "modem.disconnect",
    "control.start", "control.stop", "beacon.send", "scanner.start",
    "scanner.stop", "calibration.start", "calibration.cancel",
    "radio.tune", "profile.apply",
)
_CONTROL_WORKERS = ("radio-control", "vara-control", "alert-sweep",
                    "scanner-tune", "scanner-home", "ptt-test")
_CALIBRATION_ACTIVE = {"offering", "waiting_approval", "preparing",
                       "measuring", "waiting_report"}
_TUNE_MODES = {"FM", "NFM", "AM", "USB", "LSB", "CW", "CWR", "PKTFM",
               "PKTUSB", "PKTLSB", "DATAFM", "DATAUSB", "DATALSB"}


class ControlError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        self.message = message
        super().__init__(message)


class _TuneError(RuntimeError):
    def __init__(self, message, state):
        self.state = state
        super().__init__(message)


def _tune_modes(radio):
    # Guardian UART changes VFO frequency but deliberately retains its RF/audio
    # profile; set_mode("FM") is a compatibility assertion, not a mode change.
    return {"FM"} if radio.config.radio_backend in {"guardian_k5", "guardian_k61"} else _TUNE_MODES


def _radios(runtime):
    return runtime.radio_coordinator.radios


def _selected(runtime, request):
    radio_id = request.get("radio")
    if type(radio_id) is not int or radio_id not in (1, 2):
        raise ControlError("invalid_request", "radio must explicitly be 1 or 2")
    radio = next((radio for radio in _radios(runtime)
                  if radio.radio_id == radio_id), None)
    if radio is None:
        raise ControlError("radio_unavailable", "Selected radio is not configured")
    return radio


def _text(value, limit=256):
    return str(value or "")[:limit]


def _number(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) else None


def _sessions(radio):
    return [message for message in tuple(radio.net.sessions.values())
            if not message.state.terminal]


def _busy_reason(radio, snapshot):
    if radio._closing.is_set():
        return "Station is shutting down"
    if radio.network_settings_busy():
        return "A session, calibration or radio handoff is active"
    if snapshot.radio.ptt or snapshot.vara.ptt:
        return "Radio is transmitting"
    if any(radio.workers.is_active(name) for name in _CONTROL_WORKERS):
        return "Radio, modem or scanner operation is in progress"
    if snapshot.network.scanner_active:
        return "Stop the channel scanner first"
    if radio.audio_transport is not None and not radio._control_tx_idle():
        return "A control burst is still on the air"
    return None


def _availability(radio, snapshot, action):
    """The execution path repeats these cached-state gates before dispatch."""
    backend = radio.config.payload_backend
    reason = None
    supported = True
    if action.startswith("modem.") and backend != "vara_p2p":
        supported = False
        reason = "SC-FTN and ARDOP modem lifecycle follows the control channel"
    elif action.startswith("radio.") and radio.config.radio_backend == "none":
        supported = False
        reason = "No radio backend is configured"
    elif action.startswith("calibration.") and backend != "ofdm_vhf":
        supported = False
        reason = "AutoTune requires SC-FTN"
    elif action == "beacon.send" and backend == "ardop":
        supported = False
        reason = "Beacons are paused while ARDOP is selected"
    elif action == "radio.tune" and not radio.has_frequency_control():
        supported = False
        reason = "This radio has no automatic frequency control"
    if not supported:
        return {"supported": False, "available": False, "reason": reason}
    if radio._closing.is_set():
        reason = "Station is shutting down"
    elif action == "control.stop":
        # The existing stop cancels live payload work and calibration as well.
        reason = None
    elif action == "scanner.stop":
        reason = None
    elif action == "calibration.cancel":
        reason = (None if snapshot.station_lab.state in _CALIBRATION_ACTIVE
                  or snapshot.station_lab.pending_offer else "No calibration is active")
    elif action == "beacon.send":
        reason = radio.beacon_block_reason()
    else:
        reason = _busy_reason(radio, snapshot)
        if reason is None and action in {"scanner.start", "calibration.start"}:
            if radio.audio_transport is None:
                reason = "Start the control channel first"
        if reason is None and action == "scanner.start":
            if not radio.has_frequency_control():
                reason = "Scanner requires automatic frequency control"
            elif not snapshot.radio.connected:
                reason = "Connect the radio first"
            elif len(radio.scanner_channels()) < 2:
                reason = "Add another compatible route frequency"
        if reason is None and action in {"radio.tune", "profile.apply"}:
            if radio.audio_transport is not None:
                reason = "Stop the control channel first"
            elif action == "radio.tune" and not snapshot.radio.connected:
                reason = "Connect the radio first"
            elif action == "profile.apply":
                if snapshot.radio.connected or radio.radio.is_open:
                    reason = "Disconnect the radio before applying a profile"
                elif snapshot.vara.command_connected or snapshot.vara.data_connected:
                    reason = "Disconnect VARA before applying a profile"
                elif radio.workers.is_active("radio-poll"):
                    reason = "Wait for radio polling to finish"
    return {"supported": supported, "available": reason is None,
            "reason": _text(reason, 512) if reason else None}


def capabilities(runtime) -> dict:
    return {
        "api_version": 3,
        "actions": list(CONTROL_ACTIONS),
        "radio_required": True,
        "radios": [{"radio": radio.radio_id,
                    "profiles": radio.config.radio_profile_names()[:20],
                    "total_profiles": len(radio.config.radio_profile_names()),
                    "tune_mode": ("frequency_only" if radio.config.radio_backend in {"guardian_k5", "guardian_k61"}
                                  else "cat" if radio.has_frequency_control() else "unsupported"),
                    "tune_modes": sorted(_tune_modes(radio)) if radio.has_frequency_control() else [],
                    "actions": {action: _availability(radio, radio.snapshots.read(), action)
                                for action in CONTROL_ACTIONS}}
                   for radio in _radios(runtime)],
        "tune_modes": sorted(_TUNE_MODES),
    }


def _transfer(radio, snapshot, message):
    """Resolve the negotiated transport before consulting progress counters."""
    backend = getattr(message, "payload_transport", "") or radio.config.payload_backend
    direction = "receive" if getattr(message, "direction", "out") == "in" else "send"
    result = {"msg_id": message.msg_id, "state": message.state.value,
              "direction": direction, "transport": backend,
              "source": _text(getattr(message, "source", ""), 16),
              "destination": _text(getattr(message, "final_dest", ""), 16),
              "via": _text(getattr(message, "next_hop", ""), 16),
              "progress_bytes": 0, "total_bytes": 0,
              "total_bytes_exact": False, "percent": None,
              "bitrate_bps": None}
    if message.state not in {SessionState.STARTING_VARA, SessionState.TRANSFERRING,
                             SessionState.RECEIVING} or not radio.payload_active():
        return result
    if backend in {"ardop", "ofdm_vhf"}:
        status = radio.ardop_status() if backend == "ardop" else radio.ofdm_status()
        if status is None:
            return result
        total = max(0, int(getattr(status, "total_bytes", 0)))
        moved = (getattr(status, "progress_bytes", 0) if backend == "ardop"
                 else max(getattr(status, "tx_bytes", 0), getattr(status, "rx_bytes", 0)))
        result.update(total_bytes=total, progress_bytes=max(0, min(total, int(moved))),
                      total_bytes_exact=bool(getattr(status, "total_bytes_exact", False)),
                      bitrate_bps=_number(getattr(status, "goodput_bps", None)
                                          or getattr(status, "est_bitrate_bps", None)))
        for key in ("source", "destination", "via"):
            result[key] = _text(getattr(status, "transfer_" + key, ""), 16)
    else:
        vara = snapshot.vara
        if direction == "receive":
            total, moved = vara.rx_transfer_total, vara.rx_transfer_bytes
        else:
            total = vara.data_bytes_written
            moved = 0 if vara.tx_buffer_bytes is None else total - vara.tx_buffer_bytes
        result.update(total_bytes=max(0, total), progress_bytes=max(0, min(total, moved)),
                      total_bytes_exact=bool(total), bitrate_bps=_number(vara.tx_bitrate_bps))
        for key in ("source", "destination", "via"):
            result[key] = _text(getattr(vara, "transfer_" + key, ""), 16)
    if result["total_bytes"]:
        result["percent"] = round(100 * result["progress_bytes"] / result["total_bytes"])
    return result


def _radio_state(radio):
    snapshot = radio.snapshots.read()
    config = radio.config
    backend = config.payload_backend
    control_active = radio.audio_transport is not None
    busy_reason = _busy_reason(radio, snapshot)
    sessions = _sessions(radio)
    active_transport = next((getattr(message, "payload_transport", "")
                             for message in sessions
                             if message.state in {SessionState.STARTING_VARA, SessionState.TRANSFERRING,
                                                  SessionState.RECEIVING}), "")
    native = backend != "vara_p2p"
    status = (radio.ardop_status() if backend == "ardop" else radio.ofdm_status()) if native else None
    native_started = bool(radio.payload_active() and active_transport == backend and status is not None
                          and getattr(status, "state", "idle") != "idle")
    if native:
        modem_state = (str(getattr(status, "state", "active")) if native_started
                       else "control_ready" if control_active else "configured")
        modem_ready = (False if modem_state in {"failed", "error"} else True) if native_started else (
            None if control_active else False)
    else:
        modem_ready = bool(snapshot.vara.command_connected and snapshot.vara.data_connected
                           and not snapshot.vara.transport_lost and not snapshot.vara.error)
        modem_state = ("changing" if radio.workers.is_active("vara-control")
                       else "unavailable" if snapshot.vara.transport_lost or snapshot.vara.error
                       else "connected" if modem_ready
                       else "partial" if snapshot.vara.command_connected or snapshot.vara.data_connected
                       else "disconnected")
    radio_ready = modem_ready if snapshot.radio.connected and control_active else False
    lab = snapshot.station_lab
    return {
        "radio": radio.radio_id, "revision": snapshot.revision,
        "backend": config.radio_backend, "name": _text(snapshot.radio.name),
        "connected": snapshot.radio.connected,
        "frequency_hz": radio.current_frequency(), "mode": _text(snapshot.radio.mode, 16) or None,
        "ptt": snapshot.radio.ptt or snapshot.vara.ptt,
        "signal": snapshot.radio.signal, "error": _text(snapshot.radio.error, 512) or None,
        "ready": radio_ready, "readiness_verified": radio_ready is not None,
        "busy": busy_reason is not None, "busy_reason": busy_reason,
        "pending_operations": [name for name in _CONTROL_WORKERS if radio.workers.is_active(name)],
        "modem": {"selected": backend,
                  "name": {"vara_p2p": "VARA", "ofdm_vhf": "SC-FTN", "ardop": "ARDOP"}.get(backend, backend),
                  "ready": modem_ready, "readiness_verified": modem_ready is not None,
                  "lifecycle": "per_transfer" if native else "connection",
                  "state": modem_state, "configured": True,
                  "started": native_started if native else bool(snapshot.vara.command_connected),
                  "active_transport": active_transport or None,
                  "control_modem": config.active_modem(),
                  "vara_mode": config.vara_mode,
                  "vara": {"command_connected": snapshot.vara.command_connected,
                           "data_connected": snapshot.vara.data_connected,
                           "link_state": _text(snapshot.vara.link_state),
                           "transport_lost": snapshot.vara.transport_lost,
                           "error": _text(snapshot.vara.error, 512) or None}},
        "control": {"active": control_active, "suspended_for_payload": radio.payload_active(),
                    "active_sessions": len(sessions),
                    "handoff_pending": radio.payload_handoff_pending(),
                    "handoff_error": _text(radio.payload_handoff_error(), 512) or None},
        "scanner": {key: value for key, value in asdict(snapshot.network).items()
                    if key.startswith("scanner_")},
        # Report paths are local implementation details, not display data.
        "calibration": {"state": lab.state, "peer": _text(lab.peer, 16),
                        "session_id": lab.session_id, "mode": lab.mode,
                        "progress": lab.progress, "total": lab.total,
                        "current": _text(lab.current), "message": _text(lab.message),
                        "pending_offer": lab.pending_offer, "error": _text(lab.error, 512)},
        "transfers": [_transfer(radio, snapshot, message) for message in sessions[:20]],
        "total_sessions": len(sessions),
    }


def station_state(runtime) -> dict:
    radios = [_radio_state(radio) for radio in _radios(runtime)]
    snapshot = runtime.snapshots.read()
    service = getattr(runtime, "ardos_cz", None)
    server = service.snapshot() if service is not None else {}
    ready = (True if any(radio["ready"] is True for radio in radios)
             else None if any(radio["ready"] is None for radio in radios) else False)
    return {
        "version": __version__, "callsign": _text(runtime.config.callsign, 16),
        "grid": _text(runtime.config.station_grid, 16), "updated_at": time.time(),
        "revision": snapshot.revision, "ready": ready, "readiness_verified": ready is not None,
        "radios": radios, "mailbox": asdict(snapshot.mailbox),
        "server": {"enabled": bool(runtime.config.ardos_cz_enabled),
                   "state": _text(server.get("state", "disabled")),
                   "last_verified": _number(server.get("last_verified", 0))},
    }


def _tune_radio(radio, frequency_hz, mode):
    driver = radio.radio

    def operation():
        with radio._radio_lock:
            before = driver.get_state()
            if not before.connected or before.ptt:
                raise RuntimeError("Radio disconnected or transmitting before tuning")
            driver.set_frequency(frequency_hz)
            driver.set_mode(mode)
            after = driver.get_state()
            if (not after.connected or after.error or after.frequency_hz != frequency_hz
                    or str(after.mode or "").upper() != mode):
                raise _TuneError(after.error or "Radio tuning readback does not match the request", after)
            return after

    def completed(result):
        if result.error:
            state = getattr(result.error, "state", None)
            if state is None:
                snapshot = replace(radio.snapshots.read().radio, error=_text(result.error, 512))
            else:
                snapshot = RadioSnapshot(connected=state.connected, name=driver.name,
                                         frequency_hz=state.frequency_hz, mode=state.mode,
                                         ptt=state.ptt, signal=state.signal, error=_text(result.error, 512))
            radio.snapshots.update(radio=snapshot)
            radio._log("Guard Mesh tuning failed: " + _text(result.error, 512), source="radio")
            return
        state = result.value
        radio.snapshots.update(radio=RadioSnapshot(
            connected=state.connected, name=driver.name,
            frequency_hz=state.frequency_hz, mode=state.mode,
            ptt=state.ptt, signal=state.signal, error=state.error))

    return radio.workers.submit("radio-control", operation, completed)


def _apply_profile(radio, profile):
    config = radio.config
    old = config.radio_profile()
    old_driver = radio.radio
    rigctld = getattr(radio, "rigctld", None)
    old_executable = getattr(rigctld, "exe", None)
    owner = getattr(config, "_station_owner", None)
    old_second = deepcopy(owner.second_radio) if owner is not None else None
    try:
        if not config.apply_radio_profile(profile):
            raise ControlError("not_found", "Radio profile not found")
        if not radio.reconfigure_radio():
            raise ControlError("operation_rejected", "Radio profile could not be applied")
        config.save()
        return True
    except Exception:
        for name in RADIO_PROFILE_FIELDS:
            setattr(config, name, old[name])
        if owner is not None:
            owner.second_radio = old_second
        # The public gate requires disconnected hardware. Keep the original
        # driver on failure instead of constructing another driver and masking
        # the original error with a second reconfiguration failure.
        failed_driver, radio.radio = radio.radio, old_driver
        if rigctld is not None:
            rigctld.exe = old_executable
        if failed_driver is not old_driver:
            try:
                failed_driver.close()
            except Exception:
                pass
        raise


def execute_control(runtime, action: str, request: dict) -> dict:
    """Dispatch one explicit action. Accepted is not RF delivery or success.

    Radio/VARA operations submit an existing named worker; snapshots and drained
    TaskResult determine completion. A beacon is only queued. Other actions use
    the same shell-thread entry points as the GUI.
    """
    if action not in CONTROL_ACTIONS:
        raise ControlError("unsupported_action", "Unsupported station control action")
    radio = _selected(runtime, request)
    allowed = {"id", "op", "token", "radio", "action"}
    if action == "calibration.start":
        allowed |= {"peer", "mode"}
    elif action == "radio.tune":
        allowed |= {"frequency_hz", "mode"}
    elif action == "profile.apply":
        allowed.add("profile")
    if request.keys() - allowed:
        raise ControlError("invalid_request", "Unsupported control fields")
    if action == "calibration.start":
        requested, mode = request.get("peer"), request.get("mode", "quick")
        peer = normalize_address(requested) if isinstance(requested, str) else ""
        if not peer:
            raise ControlError("invalid_request", "peer must be a 1..16 character callsign")
        if mode not in {"quick", "full"}:
            raise ControlError("invalid_request", "mode must be quick or full")
        if peer == radio.config.callsign.strip().upper():
            raise ControlError("invalid_request", "peer must be another station")
    elif action == "radio.tune":
        frequency_hz, mode = request.get("frequency_hz"), request.get("mode")
        if type(frequency_hz) is not int or not 1 <= frequency_hz <= 10_000_000_000:
            raise ControlError("invalid_request", "frequency_hz must be an integer in 1..10000000000")
        if not isinstance(mode, str) or mode.upper() not in _tune_modes(radio):
            raise ControlError("invalid_request", "Unsupported radio mode")
        if radio.config.radio_backend in {"guardian_k5", "guardian_k61"} and frequency_hz % 10:
            raise ControlError("invalid_request", "Guardian handheld frequency must be a multiple of 10 Hz")
        mode = mode.upper()
    elif action == "profile.apply":
        profile = request.get("profile")
        if not isinstance(profile, str) or not 1 <= len(profile) <= 24 or not profile.strip():
            raise ControlError("invalid_request", "profile must name a saved radio profile")
        if profile not in radio.config.radio_profile_names():
            raise ControlError("not_found", "Radio profile not found")
    availability = _availability(radio, radio.snapshots.read(), action)
    if not availability["supported"]:
        raise ControlError("unsupported_action", availability["reason"])
    if not availability["available"]:
        raise ControlError("busy", availability["reason"])
    worker = None
    state = "completed"
    if action in {"radio.connect", "radio.disconnect", "modem.connect", "modem.disconnect"}:
        method = {"radio.connect": radio.connect_radio, "radio.disconnect": radio.disconnect_radio,
                  "modem.connect": radio.connect_vara, "modem.disconnect": radio.disconnect_vara}[action]
        accepted = method()
        worker = "radio-control" if action.startswith("radio.") else "vara-control"
        state = "pending"
    elif action == "control.start":
        accepted = radio.start_control_channel()
    elif action == "control.stop":
        radio.stop_control_channel()
        accepted = radio.audio_transport is None
    elif action == "beacon.send":
        # send_beacon_now intentionally fans out through RadioCoordinator.
        # This request instead names exactly one radio and keeps its safety gate.
        accepted = radio._queue_beacon(time.monotonic(), manual=True)
        state = "queued"
    elif action == "scanner.start":
        accepted = radio.start_scanner()
    elif action == "scanner.stop":
        accepted = radio.stop_scanner() or radio.scanner is None
    elif action == "calibration.start":
        accepted = radio.start_station_calibration(peer, mode)
        state = "pending"
    elif action == "calibration.cancel":
        accepted = radio.cancel_station_calibration()
    elif action == "radio.tune":
        accepted = _tune_radio(radio, frequency_hz, mode)
        worker, state = "radio-control", "pending"
    else:
        accepted = _apply_profile(radio, profile)
    if not accepted:
        raise ControlError("operation_rejected", "Station did not accept the requested action")
    result = {"accepted": True, "action": action, "radio": radio.radio_id, "state": state}
    if worker is not None:
        result["worker"] = worker
    return result
