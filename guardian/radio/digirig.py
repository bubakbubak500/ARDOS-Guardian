"""Digirig serial, USB GPIO and audio keying with optional FLRig CAT."""

from __future__ import annotations

import http.client
import os
from xmlrpc.client import ServerProxy, Transport

from .base import RadioDriver, RadioState
from .generic_vox import VoxRadio


SERIAL_PTT = {"RTS", "DTR"}
AUDIO_PTT = {"TONE", "VOX"}
PTT_METHODS = SERIAL_PTT | AUDIO_PTT | {"GPIO3", "FLRIG"}
_CMEDIA_VENDOR = 0x0D8C
_CMEDIA_PRODUCTS = set(range(0x0008, 0x0010)) | {0x0012, 0x0013, 0x0139, 0x013A, 0x013C}


def _hid():
    try:
        import hid
    except ImportError as exc:
        raise RuntimeError("C-Media PTT requires HIDAPI") from exc
    return hid


def list_gpio_devices() -> list[tuple[str, str]]:
    """Return display labels and paths for C-Media USB audio HID devices."""
    devices = {}
    for info in _hid().enumerate(_CMEDIA_VENDOR, 0):
        if info["product_id"] not in _CMEDIA_PRODUCTS:
            continue
        path = os.fsdecode(info["path"])
        name = info.get("product_string") or "C-Media USB audio"
        serial = info.get("serial_number")
        devices[path] = f"{name} · {serial or path}"
    return sorted(((label, path) for path, label in devices.items()), key=lambda pair: pair[0])


class CMediaPTT:
    """Drive GPIO3 on the explicitly selected C-Media USB audio interface."""

    def __init__(self, path: str):
        self.path = path
        self.device = None

    def open(self) -> None:
        if self.path not in {path for _, path in list_gpio_devices()}:
            raise ConnectionError("Selected C-Media USB HID device is unavailable; refresh the device list")
        device = _hid().device()
        try:
            device.open_path(os.fsencode(self.path))
            self.device = device
            self.set_ptt(False)
        except Exception:
            self.device = None
            device.close()
            raise

    def set_ptt(self, on: bool) -> None:
        # Report ID, register byte, GPIO data, GPIO output mask, register byte.
        gpio3 = 1 << 2
        report = bytes((0, 0, gpio3 if on else 0, gpio3, 0))
        if self.device.write(report) != len(report):
            raise OSError("Incomplete C-Media GPIO3 output report")

    def close(self) -> None:
        if self.device is not None:
            try:
                self.set_ptt(False)
            finally:
                device, self.device = self.device, None
                device.close()


class _FLRigTransport(Transport):
    def make_connection(self, host):
        if self._connection[0] != host:
            self.close()
            self._connection = (host, http.client.HTTPConnection(host, timeout=1.5))
        return self._connection[1]

    def request(self, host, handler, request_body, verbose=False):
        # A failed POST may already have reached FLRig.
        return self.single_request(host, handler, request_body, verbose)


class DigirigRadio(RadioDriver):
    name = "Digirig"

    def __init__(self, cfg):
        self.method = str(cfg.digirig_ptt or "").strip().upper()
        self.no_cat = not cfg.digirig_cat
        self.manual_frequency_hz = int(cfg.manual_frequency_hz or 0)
        self._ptt = False
        self._open = False
        self._port = cfg.cat_port.strip()
        self._hid_path = cfg.digirig_hid_path
        self._host = cfg.digirig_flrig_host.strip()
        self._port_number = cfg.digirig_flrig_port
        self._keyer = None
        self._rpc = None
        self._transport = None

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        if self._open:
            return
        if self.method not in PTT_METHODS:
            raise ValueError(f"Unknown Digirig PTT method: {self.method}")
        if self.method in SERIAL_PTT and not self._port:
            raise ValueError("Select the Digirig PTT serial port")
        if self.method == "GPIO3" and not self._hid_path:
            raise ValueError("Select the Digirig C-Media USB HID device")
        try:
            if not self.no_cat or self.method == "FLRIG":
                if not self._host or any(c in self._host for c in "/?#@") or any(c.isspace() for c in self._host):
                    raise ValueError("Enter a FLRig host name or IP address")
                host = self._host
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                self._transport = _FLRigTransport()
                self._rpc = ServerProxy(f"http://{host}:{self._port_number}/RPC2",
                                        transport=self._transport)
                self._require_flrig_radio()
                if not self.no_cat:
                    self._read_frequency()
            if self.method in SERIAL_PTT:
                self._keyer = VoxRadio(self._port, ptt_line=self.method)
            elif self.method == "GPIO3":
                self._keyer = CMediaPTT(self._hid_path)
            if self._keyer is not None:
                self._keyer.open()
            self._open = True
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        try:
            if self.method == "FLRIG" and self._ptt:
                self.set_ptt(False)
        finally:
            try:
                if self._keyer is not None:
                    self._keyer.close()
            finally:
                if self._transport is not None:
                    self._transport.close()
                self._keyer = self._rpc = self._transport = None
                self._ptt = self._open = False

    def set_ptt(self, on: bool) -> None:
        if not self._open:
            if not on:
                return
            raise ConnectionError("Digirig is not connected")
        if self.method == "FLRIG":
            # A failed TX response can still mean that the command reached
            # FLRig. Keep enough state to send RX during cleanup.
            if on:
                self._ptt = True
            self._rpc.rig.set_ptt(int(on))
            if bool(int(self._rpc.rig.get_ptt())) != bool(on):
                raise OSError("FLRig did not reach the requested PTT state")
        elif self._keyer is not None:
            self._keyer.set_ptt(on)
        self._ptt = bool(on)

    def _read_frequency(self) -> int:
        frequency = int(float(self._rpc.rig.get_vfo()))
        if frequency <= 0:
            raise ConnectionError("FLRig did not report a valid VFO frequency")
        return frequency

    def _require_flrig_radio(self) -> None:
        # FLRig can return a default VFO frequency when CAT is offline.
        if not str(self._rpc.rig.get_xcvr() or "").strip():
            raise ConnectionError("FLRig has no initialized radio or XML-RPC control is disabled")

    def get_state(self) -> RadioState:
        if not self._open:
            return RadioState()
        if self._rpc is not None:
            self._require_flrig_radio()
        if self.no_cat:
            return RadioState(connected=True, frequency_hz=self.manual_frequency_hz or None,
                              ptt=self._ptt)
        return RadioState(connected=True, frequency_hz=self._read_frequency(),
                          mode=str(self._rpc.rig.get_mode()).strip().upper() or None,
                          ptt=self._ptt)

    def _require_cat(self):
        if self.no_cat:
            raise NotImplementedError("Enable FLRig CAT to tune the Digirig station")
        if not self._open:
            raise ConnectionError("Digirig is not connected")
        return self._rpc.rig

    def set_frequency(self, hz: int) -> None:
        if not self._require_cat().set_frequency(float(hz)):
            raise OSError("FLRig rejected the frequency change")

    def set_mode(self, mode: str) -> None:
        rig = self._require_cat()
        requested = mode.strip().upper()
        available = {str(value).strip().upper(): value for value in rig.get_modes()}
        if requested not in available:
            raise ValueError(f"FLRig does not offer mode {requested}")
        if not rig.set_mode(available[requested]):
            raise OSError(f"FLRig rejected mode {requested}")
