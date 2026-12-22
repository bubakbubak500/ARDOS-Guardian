"""K5 and K61 serial protocol checks using simulated ports."""

from __future__ import annotations

import struct

import pytest

from guardian.radio.guardian_handheld import GuardianK5Radio, GuardianK61Radio
from guardian.radio.guardian_uart import (
    GET_CAPABILITIES,
    GET_VFOS,
    READ_EEPROM,
    SET_BOTH_VFOS,
    SET_PROFILE,
    GuardianCompatibilityError,
    GuardianProtocolError,
    GuardianRadioRejected,
    crc16_xmodem,
    decode_k5_envelope,
    encode_k5_envelope,
    encode_k61_frame,
    k5_packet,
    parse_k5_packet,
)


class FakeGuardianRadio:
    """A pyserial-like K5/K61 radio with real framing in both directions."""

    def __init__(self, kind: str, *, version: str = "*GK5 1.5") -> None:
        self.kind = kind
        self.version = version
        self.port = ""
        self.baudrate = 0
        self.timeout = 0.1
        self.write_timeout = 1.0
        self.is_open = False
        self.incoming = bytearray()
        self.line_events: list[tuple[str, bool]] = []
        self._dtr = False
        self._rts = False
        self.session = 0
        self.active_vfo = 0
        self.profile = 0 if kind == "k61" else 2
        self.dual_watch = False if kind == "k61" else True
        self.vfos = [[14_550_000, 14_550_000], [43_350_000, 43_350_000]]
        self.set_requests: list[tuple[int, ...]] = []
        self.operations: list[int] = []
        self.reject_result = 0
        self.readback_delta = 0
        self.eeprom = bytearray((index & 0xFF) for index in range(0x10000))

    @property
    def dtr(self) -> bool:
        return self._dtr

    @dtr.setter
    def dtr(self, value: bool) -> None:
        self._dtr = bool(value)
        self.line_events.append(("dtr", self._dtr))

    @property
    def rts(self) -> bool:
        return self._rts

    @rts.setter
    def rts(self, value: bool) -> None:
        self._rts = bool(value)
        self.line_events.append(("rts", self._rts))

    def open(self) -> None:
        self.is_open = True

    def close(self) -> None:
        self.is_open = False

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self.incoming.clear()

    def read(self, size: int = 1) -> bytes:
        data = bytes(self.incoming[:size])
        del self.incoming[:size]
        return data

    def _state_payload(self, first: int) -> bytes:
        return struct.pack(
            "<BBBBIIIIHH",
            first,
            self.active_vfo,
            self.profile,
            int(self.dual_watch),
            *self.vfos[0],
            *self.vfos[1],
            0,
            0,
        )

    def _handle(self, operation: int, payload: bytes) -> tuple[int, bytes]:
        self.operations.append(operation)
        if operation == 0x0514:
            (self.session,) = struct.unpack("<I", payload)
            return 0x0515, self.version.encode("ascii").ljust(16, b"\0") + bytes(4)
        if operation == GET_CAPABILITIES:
            return operation + 1, struct.pack("<BBBBH", 3, 2, self.profile, 0, 0)
        if operation == READ_EEPROM:
            offset, size, padding, token = struct.unpack("<HBBI", payload)
            assert padding == 0 and token == self.session
            data = bytes(self.eeprom[offset : offset + size])
            return operation + 1, struct.pack("<HBB", offset, size, 0) + data
        if operation == GET_VFOS:
            (token,) = struct.unpack("<I", payload)
            assert token == (self.session if self.kind == "k5" else token)
            if self.readback_delta and self.set_requests:
                self.vfos[1][0] += self.readback_delta
                reply = self._state_payload(3)
                self.vfos[1][0] -= self.readback_delta
                return operation + 1, reply
            return operation + 1, self._state_payload(3)
        if operation == SET_PROFILE:
            token, profile, persist = struct.unpack("<IBBxx", payload)
            assert token == self.session and persist in (0, 1)
            result = self.reject_result
            if not result:
                self.profile = profile
            return operation + 1, struct.pack("<BBH", result, self.profile, 0x36A8)
        if operation == SET_BOTH_VFOS:
            request = struct.unpack("<IIIIIBBBB", payload)
            self.set_requests.append(request)
            token, arx, atx, brx, btx, active, requested_profile, dual, flags = request
            assert token == (self.session if self.kind == "k5" else token)
            assert requested_profile == 0xFF and flags == 0
            result = self.reject_result
            if not result:
                self.vfos = [[arx, atx], [brx, btx]]
                self.active_vfo = active
                self.dual_watch = bool(dual)
            return operation + 1, self._state_payload(result)
        raise AssertionError(hex(operation))

    def write(self, data: bytes) -> int:
        if self.kind == "k5":
            operation, payload = parse_k5_packet(decode_k5_envelope(data))
            reply_operation, reply = self._handle(operation, payload)
            self.incoming.extend(encode_k5_envelope(k5_packet(reply_operation, reply)))
        else:
            assert data[0] == 0xA6 and data[1] == 0x47
            operation = int.from_bytes(data[2:4], "big")
            length = int.from_bytes(data[4:6], "big")
            payload = data[6 : 6 + length]
            assert int.from_bytes(data[-2:], "big") == crc16_xmodem(data[1:-2])
            reply_operation, reply = self._handle(operation, payload)
            self.incoming.extend(encode_k61_frame(reply_operation, reply))
        return len(data)


def test_crc_and_both_uart_envelopes_have_stable_golden_shapes() -> None:
    assert crc16_xmodem(b"123456789") == 0x31C3
    raw = k5_packet(0x06A4, struct.pack("<I", 0x6457396A))
    assert decode_k5_envelope(encode_k5_envelope(raw)) == raw
    assert encode_k61_frame(0x06A4, b"\0\0\0\0").hex() == (
        "a64706a4000400000000e376"
    )
    damaged = bytearray(encode_k5_envelope(raw))
    damaged[6] ^= 1
    with pytest.raises(GuardianProtocolError, match="CRC"):
        decode_k5_envelope(bytes(damaged))


@pytest.mark.parametrize(
    ("driver_type", "kind", "baud"),
    ((GuardianK5Radio, "k5", 38_400), (GuardianK61Radio, "k61", 115_200)),
)
def test_profiles_read_both_vfos_and_switch_working_then_control(
    driver_type, kind: str, baud: int
) -> None:
    fake = FakeGuardianRadio(kind)
    radio = driver_type("COM7", serial_factory=lambda: fake)

    radio.open()
    assert radio.is_open and fake.baudrate == baud
    assert radio.get_state().frequency_hz == 145_500_000
    original_profile = fake.profile

    radio.set_frequency(433_550_000)
    assert radio.get_state().frequency_hz == 433_550_000
    assert fake.active_vfo == 1
    assert fake.vfos[0] == [14_550_000, 14_550_000]
    assert fake.vfos[1] == [43_355_000, 43_355_000]

    radio.set_frequency(145_500_000)
    assert radio.get_state().frequency_hz == 145_500_000
    assert fake.active_vfo == 0
    assert fake.vfos[1] == [43_355_000, 43_355_000]
    assert fake.profile == original_profile
    assert all(request[6] == 0xFF for request in fake.set_requests)

    radio.close()
    assert not fake.is_open and (fake.dtr, fake.rts) == (False, True)


def test_aioc_ptt_uses_safe_complementary_order_and_uart_never_keys_on_open() -> None:
    fake = FakeGuardianRadio("k5")
    radio = GuardianK5Radio("COM3", serial_factory=lambda: fake)
    radio.open()

    assert (fake.dtr, fake.rts) == (False, True)
    fake.line_events.clear()
    radio.set_ptt(True)
    radio.set_ptt(False)

    assert fake.line_events == [
        ("rts", False),
        ("dtr", True),
        ("dtr", False),
        ("rts", True),
    ]
    assert not radio.get_state().ptt


def test_k5_waits_for_firmware_uart_guard_and_status_poll_uses_cache() -> None:
    fake = FakeGuardianRadio("k5")
    now = [100.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    radio = GuardianK5Radio(
        "COM3",
        serial_factory=lambda: fake,
        uart_guard_seconds=6.25,
        monotonic=lambda: now[0],
        sleeper=sleep,
    )
    radio.open()
    operations_after_open = list(fake.operations)

    assert radio.get_state().frequency_hz == 145_500_000
    assert radio.get_state().frequency_hz == 145_500_000
    assert fake.operations == operations_after_open

    radio.set_ptt(True)

    assert sleeps == [pytest.approx(6.25)]
    assert (fake.dtr, fake.rts) == (True, False)
    radio.set_ptt(False)


def test_k5_filter_profile_can_be_changed_transiently_without_a_state_poll() -> None:
    fake = FakeGuardianRadio("k5")
    radio = GuardianK5Radio("COM3", serial_factory=lambda: fake)
    radio.open()

    radio.set_guardian_profile(4, persist=False)

    assert fake.profile == 4
    assert fake.operations[-1] == SET_PROFILE
    assert radio.guardian_vfo_state.active_profile == 4


def test_k5_eeprom_diagnostics_are_bounded_read_only_and_extend_uart_guard() -> None:
    fake = FakeGuardianRadio("k5")
    radio = GuardianK5Radio("COM3", serial_factory=lambda: fake)
    radio.open()

    assert radio.read_guardian_eeprom(0x1EF0, 9) == bytes(range(0xF0, 0xF9))
    assert fake.operations[-1] == READ_EEPROM
    with pytest.raises(ValueError, match="1..128"):
        radio.read_guardian_eeprom(0, 129)
    with pytest.raises(ValueError, match="in-range"):
        radio.read_guardian_eeprom(0xFFFF, 2)


@pytest.mark.parametrize(
    ("result", "message"),
    (
        (1, "invalid VFO"),
        (2, "invalid RX"),
        (3, "frequency lock"),
        (4, "profile"),
        (5, "transmitting"),
        (6, "flags"),
        (7, "Dual Watch"),
    ),
)
def test_definite_radio_rejections_are_reported_without_retry(
    result: int, message: str
) -> None:
    fake = FakeGuardianRadio("k61")
    radio = GuardianK61Radio("COM8", serial_factory=lambda: fake)
    radio.open()
    fake.reject_result = result

    with pytest.raises(GuardianRadioRejected, match=message):
        radio.set_frequency(433_600_000)

    assert len(fake.set_requests) == 1
    assert radio.get_state().frequency_hz == 145_500_000


def test_k5_profile_rejects_firmware_without_runtime_v3_support() -> None:
    fake = FakeGuardianRadio("k5", version="*GK5 1.4")
    radio = GuardianK5Radio("COM3", serial_factory=lambda: fake)

    with pytest.raises(GuardianCompatibilityError, match=r"1\.5\+"):
        radio.open()

    assert not fake.is_open


def test_tuning_is_refused_while_aioc_ptt_is_active() -> None:
    fake = FakeGuardianRadio("k5")
    radio = GuardianK5Radio("COM3", serial_factory=lambda: fake)
    radio.open()
    radio.set_ptt(True)

    with pytest.raises(RuntimeError, match="PTT"):
        radio.set_frequency(433_600_000)

    assert fake.set_requests == []
    radio.set_ptt(False)


def test_unconfirmed_vfo_readback_is_never_reported_as_a_success() -> None:
    fake = FakeGuardianRadio("k5")
    radio = GuardianK5Radio("COM3", serial_factory=lambda: fake)
    radio.open()
    fake.readback_delta = 1

    with pytest.raises(GuardianProtocolError, match="read-back mismatch"):
        radio.set_frequency(433_600_000)
