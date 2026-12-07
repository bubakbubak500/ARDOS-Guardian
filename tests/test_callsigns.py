import pytest

from guardian.ardos_cz.protocol import callsign, inspect_bundle
from guardian.callsigns import modem_address, normalize_address
from guardian.message import MailMessage
from guardian.protocol import ControlFrame, FrameType, MAX_CONTROL_FRAME_BYTES
from guardian.session import LoopbackBus, Orchestrator, SessionState
from guardian.vara.client import VaraClient


@pytest.mark.parametrize(("typed", "expected"), [
    (" ok1abc ", "OK1ABC"),
    ("ok1abc/m", "OK1ABC/M"),
    ("ok1abc/p", "OK1ABC/P"),
    ("ok1abc-3", "OK1ABC-3"),
    ("ok1abc-10", "OK1ABC-10"),
    ("ok1abc-99", "OK1ABC-99"),
    ("ea8/ok1abc/p", "EA8/OK1ABC/P"),
])
def test_station_and_server_use_the_same_address(typed, expected):
    assert normalize_address(typed, minimum=3) == expected
    assert callsign(typed) == expected


@pytest.mark.parametrize("value", ["OK1ABC-100", "OK1ABC-", "OK1ABC//P",
                                   "OK1ABC P", "OK1ABC--1", "OK1ABC-١",
                                   "A" * 17])
def test_rejects_malformed_station_and_destination(value):
    assert not normalize_address(value)
    assert not normalize_address(value, allow_group=True)
    with pytest.raises(ValueError, match="invalid_callsign"):
        callsign(value)


def test_preserves_hyphenated_group_names_in_destinations():
    assert normalize_address("region-north", allow_group=True) == "REGION-NORTH"
    assert not normalize_address("region-north", minimum=3)


@pytest.mark.parametrize(("station", "native"), [
    ("OK1ABC-10", "OK1ABC-10"), ("OK1ABC/P", "OK1ABC"),
    ("OK1ABC-99", "OK1ABC"), ("OK1ABC-03", "OK1ABC-3"),
    ("OK1ABC-00", "OK1ABC"), ("EA8/OK1ABC/M", "OK1ABC"),
])
def test_vara_uses_native_ids_without_changing_guardian_identity(monkeypatch, station, native):
    client = VaraClient()
    commands = []
    monkeypatch.setattr(client, "send_command", commands.append)
    client.set_mycall(station)
    client.connect_to("OK2XYZ-10")
    assert commands == [f"MYCALL {native}", f"CONNECT {native} OK2XYZ-10"]
    assert client.state.mycall == station
    assert modem_address("OK2XYZ/M") == "OK2XYZ"


@pytest.mark.parametrize("destination", ["OK2XYZ/P", "OK2XYZ-10", "OK2XYZ-99"])
def test_direct_transfer_and_receipt_match_the_exact_variant(destination):
    bus = LoopbackBus()
    sender = Orchestrator("OK1ABC/M", bus.endpoint("sender"), auto_route=False)
    receiver = Orchestrator(destination, bus.endpoint("receiver"), auto_complete=True)
    other = Orchestrator("OK2XYZ", bus.endpoint("other"), auto_complete=True)
    msg = sender.send_message(destination.lower(), "Hello", msg_id=315, next_hop=destination)
    for step in range(20):
        delivered = bus.pump()
        for station in (sender, receiver, other):
            station.tick(1.0 + step * 0.25)
        if not delivered and bus.idle:
            break
    assert msg.state is SessionState.DELIVERED
    assert receiver.sessions[315].source == "OK1ABC/M"
    assert receiver.sessions[315].final_dest == destination
    assert 315 not in other.sessions
    assert sender.learned_paths == {destination: destination}


def test_ardop_control_roundtrips_three_maximum_length_addresses():
    from guardian.modem.ardop import ArdopControlModem

    frame = ControlFrame(FrameType.HAVE_MSG, "AAA/BBBBBBBBB-10",
                         "BBB/CCCCCCCCCC/P", "CCC/DDDDDDDDDD/M",
                         profile_token="S123")
    encoded = frame.encode()
    assert len(encoded) == MAX_CONTROL_FRAME_BYTES
    modem = ArdopControlModem()
    waveform = modem.modulate(encoded)
    assert len(waveform) / modem.fs == pytest.approx(modem.airtime(len(encoded)), abs=0.05)
    assert [ControlFrame.decode(raw) for raw in modem.demodulate(waveform)] == [frame]


def test_bundle_keeps_portable_sender_and_numbered_recipient():
    message = MailMessage(msg_id=5, source="OK1ABC/P", final_dest="OK2XYZ-99",
                          subject="Variant test", body="Portable")
    manifest = inspect_bundle(message.to_bundle())
    assert manifest["source"] == "OK1ABC/P"
    assert manifest["final_dest"] == "OK2XYZ-99"
