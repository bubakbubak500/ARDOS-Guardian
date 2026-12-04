import threading
from types import SimpleNamespace
from xmlrpc.server import SimpleXMLRPCServer

import numpy as np
import pytest

from guardian.config import StationConfig
from guardian.modem.audio import transmit_waveform
from guardian.radio import make_driver
from guardian.radio import digirig, generic_vox


@pytest.mark.parametrize(("method", "active_lines"), [("RTS", (True, False)), ("DTR", (False, True))])
def test_serial_ptt_opens_and_closes_in_receive(monkeypatch, method, active_lines):
    observed = []

    class SerialPort:
        is_open = False

        def open(self):
            observed.append(("open", self.rts, self.dtr))
            self.is_open = True

        def close(self):
            observed.append(("close", self.rts, self.dtr))
            self.is_open = False

    serial_port = SerialPort()
    monkeypatch.setattr(generic_vox, "serial", SimpleNamespace(Serial=lambda **_: serial_port))
    radio = make_driver(StationConfig(radio_backend="digirig", digirig_ptt=method,
                                     cat_port="COM7", manual_frequency_hz=145_500_000))
    radio.open()
    radio.set_ptt(True)
    assert (serial_port.rts, serial_port.dtr) == active_lines
    assert radio.get_state().ptt and not radio.reports_ptt
    assert radio.get_state().frequency_hz == 145_500_000
    radio.close()
    assert observed == [("open", False, False), ("close", False, False)]


def test_gpio3_uses_only_the_selected_device_and_releases_it(monkeypatch):
    reports = []
    events = []
    fail = False

    class Device:
        def open_path(self, path):
            events.append(path)

        def write(self, report):
            reports.append(report)
            return 0 if fail else len(report)

        def close(self):
            events.append("close")

    monkeypatch.setattr(digirig, "_hid", lambda: SimpleNamespace(
        enumerate=lambda *_: [{"path": b"chosen", "product_id": 0x0012},
                              {"path": b"unrelated", "product_id": 0x7777}],
        device=Device,
    ))
    radio = make_driver(StationConfig(radio_backend="digirig", digirig_ptt="GPIO3",
                                     digirig_hid_path="unrelated"))
    with pytest.raises(ConnectionError):
        radio.open()
    assert not events
    radio = make_driver(StationConfig(radio_backend="digirig", digirig_ptt="GPIO3",
                                     digirig_hid_path="chosen"))
    radio.open()
    radio.set_ptt(True)
    fail = True
    with pytest.raises(OSError):
        radio.close()
    assert events == [b"chosen", "close"]
    assert reports == [b"\x00\x00\x00\x04\x00", b"\x00\x00\x04\x04\x00", b"\x00\x00\x00\x04\x00"]
    assert not radio.is_open


def test_flrig_cat_and_ptt_over_xmlrpc():
    state = {"hz": 7_077_000, "mode": "USB", "ptt": 0, "name": ""}

    def set_value(key, value):
        state[key] = value
        return 1

    with SimpleXMLRPCServer(("127.0.0.1", 0), logRequests=False, allow_none=True) as server:
        for name, function in {
            "rig.get_xcvr": lambda: state["name"],
            "rig.get_vfo": lambda: str(state["hz"]),
            "rig.get_mode": lambda: state["mode"],
            "rig.get_modes": lambda: ["USB", "FM"],
            "rig.get_ptt": lambda: state["ptt"],
            "rig.set_frequency": lambda hz: set_value("hz", int(hz)),
            "rig.set_mode": lambda mode: set_value("mode", mode),
            "rig.set_ptt": lambda ptt: set_value("ptt", ptt),
        }.items():
            server.register_function(function, name)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        radio = make_driver(StationConfig(
            radio_backend="digirig", digirig_ptt="FLRIG", digirig_cat=True,
            digirig_flrig_port=server.server_address[1],
        ))
        try:
            with pytest.raises(ConnectionError, match="no initialized radio"):
                radio.open()
            state["name"] = "Example transceiver"
            radio.open()
            radio.set_frequency(145_500_000)
            radio.set_mode("fm")
            radio.set_ptt(True)
            assert state["ptt"] == 1
            assert radio.get_state().frequency_hz == 145_500_000
            assert radio.get_state().mode == "FM"
            assert not radio.reports_ptt
            with pytest.raises(ValueError):
                radio.set_mode("AM")
        finally:
            try:
                radio.close()
            finally:
                server.shutdown()
                worker.join()
        assert state["ptt"] == 0


@pytest.mark.parametrize("method", ["LEFT", "TONE", "VOX"])
def test_digirig_audio_routes_payload_and_keying_separately(monkeypatch, method):
    monkeypatch.setattr("guardian.modem.audio.time.sleep", lambda _: None)
    written = []
    edges = []
    stream = SimpleNamespace(start=lambda: None, stop=lambda **_: None,
                             close=lambda: None, write=written.append)

    def open_stream(**kwargs):
        assert kwargs["channels"] == 2
        return stream

    samples = np.full(32, 0.1)
    transmit_waveform(SimpleNamespace(OutputStream=open_stream), samples,
                      device=1, sample_rate=8_000, ptt=edges.append, audio_ptt=method,
                      lead_seconds=0.01, tail_seconds=0.01, guard_seconds=0)
    left, right = written[0].T
    assert edges == [True, False]
    if method == "TONE":
        assert left.size == 192 and not left[:80].any() and not left[-80:].any()
        assert np.allclose(left[80:-80], samples)
        assert np.any(right[:80]) and np.any(right[-80:])
    else:
        assert np.allclose(left, samples)
        assert np.allclose(right, samples if method == "VOX" else 0)


def test_digirig_settings_retained_in_radio_profiles(tmp_path):
    cfg = StationConfig(radio_backend="digirig", digirig_ptt="GPIO3",
                        digirig_hid_path="hid-1", digirig_cat=True)
    cfg.second_radio = cfg.radio_channel_profile() | {"digirig_hid_path": "hid-2"}
    saved = StationConfig.load(cfg.save(tmp_path / "station.json"))
    assert saved.radio_profile()["digirig_hid_path"] == "hid-1"
    assert saved.second_radio_config().digirig_hid_path == "hid-2"
    assert saved.second_radio_config().digirig_cat
