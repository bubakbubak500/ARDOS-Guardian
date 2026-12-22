"""Focused SC-FTN Pair/Quick AutoTune contracts."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

from guardian.config import SC_FTN_BANDWIDTHS, StationConfig
from guardian.operations import Operations, StationLabStatus
from guardian.protocol import ControlFrame, FrameType, MAX_CONTROL_FRAME_BYTES
from guardian.routing import HeardStations, RouteTable
from guardian.services import EventBus, SnapshotStore, WorkerPool
from guardian.message import MessageStore
from guardian.station_lab import (
    GainSnapshot,
    ProbeCommand,
    ProbeResult,
    full_plan,
    quick_plan,
)


def _operations(tmp_path, **overrides):
    config = StationConfig(callsign="OK7PS", radio_backend="none", **overrides)
    workers = WorkerPool(max_workers=1)
    operations = Operations(
        config,
        EventBus(),
        SnapshotStore(),
        workers,
        MessageStore(tmp_path / "mail"),
        RouteTable(),
        HeardStations(),
    )
    return operations, workers


def test_probe_wire_token_is_sc_only_and_normalizes_case():
    command = ProbeCommand(3, "SC_FTN", 1, 1, 0.25, "2k7")
    decoded = ProbeCommand.decode(command.encode())
    assert decoded.waveform == "sc_ftn"
    assert decoded.bandwidth == "2K7"

    with pytest.raises(ValueError, match="SC-FTN"):
        ProbeCommand(0, "ofdm", 1, 1, 0.5).encode()


@pytest.mark.parametrize("backend", ["vox", "guardian_k5", "guardian_k61", "hamlib"])
def test_aioc_drive_is_local_to_calibrated_audio_path(tmp_path, monkeypatch, backend):
    operations, workers = _operations(tmp_path, payload_backend="ofdm_vhf")
    cfg = operations.config
    monkeypatch.setattr(cfg, "save", lambda: None)
    monkeypatch.setattr("guardian.operations.audio_device_host_api", lambda *_: "MME")
    try:
        assert operations._current_g2_tx_scale() == 1.0
        cfg.radio_backend = backend
        cfg.ptt_line = "AIOC"
        cfg.audio_output = "Speakers (AIOC)" if backend == "hamlib" else "USB Audio"
        assert operations._payload_dependencies()["g2_tx_scale"] == 0.063
        operations._apply_quick_station_level("sc_ftn", cfg.g2_bandwidth, 0.125)
        assert operations._current_g2_tx_scale() == 0.125
        assert operations.net.payload.backends["ofdm_vhf"].tx_scale == 0.125
        cfg.cat_port = "COM77"
        assert operations._current_g2_tx_scale() == 0.063
        cfg.g2_tx_scales["sc_ftn"] = 0.016
        assert operations._current_g2_tx_scale() == 0.016
    finally:
        operations.close()
        workers.close(wait=True)


@pytest.mark.parametrize("verified,clipped,accepted", [
    (False, 0, False), (True, 1, False), (True, 0, True),
])
def test_quick_summary_cannot_duplicate_a_single_crc(tmp_path, monkeypatch,
                                                     verified, clipped, accepted):
    from guardian.station_lab import CalibrationReport

    ops, workers = _operations(tmp_path, payload_backend="ofdm_vhf")
    ops.station_lab = StationLabStatus(peer="OK1ABC", session_id=77, mode="quick")
    ops._calibration_initiator = True
    report = CalibrationReport(77, "OK1ABC", "quick", "outbound", "2026-01-01")
    monkeypatch.setattr(report, "save", lambda: (None, None))
    monkeypatch.setattr(ops.config, "save", lambda: None)
    monkeypatch.setattr("guardian.operations.CALIBRATION_PROBE_GUARD_SECONDS", 0)
    monkeypatch.setattr("guardian.operations.audio_device_host_api", lambda *_: "MME")
    sent = []
    ops.net.send_calibration_frame = lambda *args: sent.append(args)

    def sweep(plan):
        point = plan[6]
        result = ProbeResult(
            point.sequence, point.tx_scale, point.waveform, point.mcs, point.fec,
            True, header_ok=True, audio_peak=0.4, clipped_samples=clipped,
            repeat_verified=verified,
        )
        ops._on_calibration_frame(ControlFrame(
            FrameType.CAL_REPORT, "OK1ABC", "OK7PS", result.encode_report(), 77
        ))
        return len(plan)

    ops._transmit_quick_calibration = sweep
    try:
        if accepted:
            ops._run_quick_station_calibration(report)
            assert report.applied
            assert ops._current_g2_tx_scale() == ops._quick_calibration_plan()[6].tx_scale
        else:
            with pytest.raises(RuntimeError):
                ops._run_quick_station_calibration(report)
            assert sent[-1][0] is FrameType.CAL_CANCEL
            assert not ops.config.g2_tx_calibrations
        assert len(report.results) == 1
    finally:
        ops.close()
        workers.close(wait=True)


@pytest.mark.parametrize("width", SC_FTN_BANDWIDTHS)
def test_aioc_probe_is_decodable_by_production_modem(tmp_path, width):
    ops, workers = _operations(tmp_path, payload_backend="ofdm_vhf", g2_bandwidth=width,
                               audio_output="AIOC")
    try:
        ops.station_lab = StationLabStatus(session_id=79)
        backend = ops.net.payload.backends["ofdm_vhf"]
        plan = ops._quick_calibration_plan()
        point = next(p for p in plan if p.tx_scale == 0.063)
        profile, _, audio = ops._build_calibration_waveform(point, len(plan))
        assert profile == backend.profile
        assert backend.tx_scale == point.tx_scale
        noise = np.random.default_rng(42).normal(0, 0.0001, audio.size)
        decoded = backend.codec.decode_burst(backend.profile, audio * backend.tx_scale + noise)
        assert decoded.ok
        assert decoded.header.msg_id == 79
        assert decoded.header.block_seq == point.sequence
    finally:
        ops.close()
        workers.close(wait=True)


def test_aioc_first_data_block_and_restart(tmp_path, monkeypatch):
    """Capture actual scaled DATA at the playback boundary without opening audio."""
    path = tmp_path / "station.json"
    monkeypatch.setattr("guardian.config.DEFAULT_CONFIG_PATH", path)
    monkeypatch.setattr("guardian.operations.audio_device_host_api", lambda *_: "MME")
    monkeypatch.setattr("guardian.payload.ofdm_vhf.resolve_device", lambda *_: 0)
    ops, workers = _operations(tmp_path, payload_backend="ofdm_vhf", audio_aioc=True,
                               audio_output="USB Audio Device")
    captured = []

    class Captured(Exception):
        pass

    def collect(sd, samples, **kwargs):
        captured.append(samples)
        raise Captured

    monkeypatch.setattr("guardian.payload.ofdm_vhf.transmit_waveform", collect)

    def first_block():
        backend = ops.net.payload.backends["ofdm_vhf"]
        pipe = backend._make_pipe()
        pipe._sd = object()
        link = backend._make_link(pipe)
        with pytest.raises(Captured):
            link.send_message(700, b"First SC-FTN data" * 20)
        assert backend.codec.decode_burst(backend.profile, captured[-1]).ok

    try:
        first_block()
        assert ops.sc_ftn_drive() == 0.063
        ops._apply_quick_station_level("sc_ftn", ops.config.g2_bandwidth, 0.125)
        ops.config = StationConfig.load(path)
        assert ops.config.uses_aioc_audio()
        ops.net.payload = ops._make_payload_backend()
        first_block()
        assert ops.sc_ftn_drive() == 0.125
        np.testing.assert_allclose(captured[0] / 0.063, captured[1] / 0.125, atol=1e-8)
    finally:
        ops.close()
        workers.close(wait=True)


def test_real_quick_sweep_rejects_overdriven_points(tmp_path, monkeypatch):
    """Keep the live codec and receiver. Replace only the air path and disk I/O."""
    from guardian.station_lab import CalibrationReport

    ops, workers = _operations(tmp_path, payload_backend="ofdm_vhf", g2_bandwidth="2K7",
                               audio_output="AIOC")
    ops.station_lab = StationLabStatus(session_id=81, peer="OK1ABC", mode="quick")
    plan = ops._quick_calibration_plan()
    rng = np.random.default_rng(42)
    points = iter(plan)
    overloaded = set()

    class Loopback:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

        def stop(self):
            pass

        def receive(self, timeout):
            point = next(points, None)
            if point is None:
                ops._calibration_cancel.set()
                return None
            _, _, audio = ops._build_calibration_waveform(point, len(plan))
            samples = 14 * point.tx_scale * audio + rng.normal(0, 0.0005, audio.size)
            if np.abs(samples).max() >= 1:
                overloaded.add(point.tx_scale)
            return np.clip(samples, -1, 1)

    monkeypatch.setattr("guardian.operations.resolve_device", lambda *_: 0)
    monkeypatch.setattr("guardian.operations.CALIBRATION_RX_SETTLE_SECONDS", 0)
    monkeypatch.setattr("guardian.payload.ofdm_vhf.RadioAudioPipe", Loopback)
    monkeypatch.setattr("guardian.ofdm.bench.write_wav", lambda *args: tmp_path / "fake.wav")
    monkeypatch.setattr(CalibrationReport, "save", lambda self: (None, None))
    try:
        sweep = ops._receive_quick_calibration(plan[0])
        assert overloaded and len(sweep.report.results) == len(plan)
        assert sweep.selected.repeat_verified
        assert sweep.selected.tx_scale < min(overloaded)
        pair = [p for p in sweep.report.results if p.tx_scale == sweep.selected.tx_scale]
        assert len(pair) == 2 and all(p.frame_ok and p.safe for p in pair)
        assert any(p.clipped_samples for p in sweep.report.results)
    finally:
        ops.close()
        workers.close(wait=True)


def test_old_autotune_offer_rejected_before_probe(tmp_path):
    ops, workers = _operations(tmp_path, payload_backend="ofdm_vhf")
    sent = []
    ops.net.send_calibration_frame = lambda *args: sent.append(args)
    try:
        ops._on_calibration_frame(ControlFrame(
            FrameType.CAL_OFFER, "OK1ABC", "OK7PS", "Q5-1", 78
        ))
        assert sent == [(FrameType.CAL_BUSY, "OK1ABC", 78, "VERSION")]
        assert not ops.station_lab.pending_offer
    finally:
        ops.close()
        workers.close(wait=True)


def test_vara_cannot_start_or_accept_sc_calibration(tmp_path):
    operations, workers = _operations(tmp_path, payload_backend="vara_p2p")
    sent = []
    operations.net.send_calibration_frame = lambda *args: sent.append(args)
    try:
        assert not operations.start_station_calibration("OK1ABC")
        operations.station_lab.pending_offer = True
        operations.station_lab.peer = "OK1ABC"
        operations.station_lab.session_id = 1
        assert not operations.accept_station_calibration()
        assert not sent
    finally:
        operations.close()
        workers.close()


def test_quick_and_full_plans_never_generate_non_sc_commands():
    quick = quick_plan("SC_FTN", 1, 1, "2K7")
    full = full_plan()
    assert quick
    assert full
    assert {item.waveform for item in quick + full} == {"sc_ftn"}
    assert {item.bandwidth for item in full} <= set(SC_FTN_BANDWIDTHS)

    with pytest.raises(ValueError, match="SC-FTN"):
        full_plan(["ofdm"])


def test_calibration_identity_includes_rigctld_endpoint_even_with_a_cat_port(
    tmp_path,
):
    operations, workers = _operations(
        tmp_path,
        cat_port="COM3",
        rigctld_host="127.0.0.1",
        rigctld_port=4532,
    )
    try:
        first = operations._g2_calibration_key()
        operations.config.rigctld_host = "192.0.2.44"
        assert operations._g2_calibration_key() != first
    finally:
        operations.close()
        workers.close(wait=True)


def test_old_calibration_key_is_not_reused_as_a_verified_scale(tmp_path):
    operations, workers = _operations(tmp_path)
    try:
        operations.config.g2_tx_scales["sc_ftn"] = 0.83
        operations.config.g2_tx_calibrations[
            operations._g2_calibration_key_v2()
        ] = {"tx_scale": 1.7}
        assert operations._current_g2_tx_scale() == pytest.approx(0.83)
    finally:
        operations.close()
        workers.close(wait=True)


def test_worst_case_sc_report_stays_inside_control_frame_limit():
    command = ProbeCommand(255, "sc_ftn", 17, 9, 1.0, "20K")
    result = ProbeCommand.decode(command.encode())
    assert result.waveform == "sc_ftn"
    report = ProbeResult(
        255,
        1.0,
        "sc_ftn",
        17,
        9,
        True,
        header_ok=True,
        snr_db=40.0,
        evm_rms=0.01,
        audio_peak=0.9,
        clipped_samples=0,
        sync_confidence=1.0,
        bandwidth="20K",
    )
    frame = ControlFrame(
        FrameType.CAL_REPORT,
        "OK1234567",
        "OL1234567",
        report.encode_report(),
        0xFFFFFFFF,
    )
    assert len(frame.encode()) <= MAX_CONTROL_FRAME_BYTES


def test_failed_gain_restore_keeps_crash_journal_for_retry(monkeypatch):
    """A mixer failure must leave the recovery marker armed."""
    snapshot = GainSnapshot(
        endpoint_volume=0.42,
        endpoint_muted=False,
        session_volume=0.37,
        supported=True,
        device="guardian output",
        host_api="WASAPI/Core Audio",
    )

    class Journal:
        def __init__(self):
            self.cleared = False

        def load(self):
            return snapshot

        def clear(self):
            self.cleared = True

    class FailingGain:
        def snapshot(self):
            return snapshot

        def restore(self, _snapshot):
            raise OSError("mixer endpoint disappeared")

    journal = Journal()
    monkeypatch.setattr("guardian.operations.GainJournal", lambda: journal)
    monkeypatch.setattr(
        "guardian.operations.WindowsGainController",
        lambda _hint: FailingGain(),
    )
    operations = SimpleNamespace(
        config=SimpleNamespace(audio_output="guardian output"),
        station_lab=StationLabStatus(),
        _log=lambda *args, **kwargs: None,
    )

    Operations._restore_calibration_gain_after_crash(operations)

    assert not journal.cleared
    assert "mixer endpoint disappeared" in operations.station_lab.error
