"""Fake GATT proves v3 event delivery without a Bluetooth adapter or radio."""
import asyncio
from queue import Empty
import threading
import time
from types import SimpleNamespace as NS

import pytest

from guardian.guard_mesh import (
    EVENT_UUID, PROGRESS_UUID, PROTOCOL_UUID, PROTOCOL_VERSION, PROTOCOL_V2,
    PROTOCOL_V3, REQUEST_UUID, RESPONSE_UUID, SERVICE_UUID, STATUS_UUID,
    GuardianStatus, MeshBleClient, MeshDevice,
)
from guardian.guard_mesh_rpc import Assembler, fragments


DEVICE = MeshDevice("Guard Mesh fake", "device-1", -40, object())


class FakeGatt:
    def __init__(self, device, *, version=PROTOCOL_V3, event_properties=("write",),
                 write_delay=0, **kwargs):
        assert device is DEVICE.device and kwargs["pair"] is True
        self.callback = kwargs["disconnected_callback"]
        self.version = version
        self.event_properties = event_properties
        self.write_delay = write_delay
        self.loop = None
        self.notify = None
        self.disconnected = False
        self.condition = threading.Condition()
        self.writes = []
        self.values = {EVENT_UUID: [], RESPONSE_UUID: []}
        # The firmware must keep one assembler for each characteristic.
        self.assemblers = {EVENT_UUID: Assembler(), RESPONSE_UUID: Assembler()}
        self.services = NS(get_service=lambda uuid: NS(get_characteristic=self.characteristic)
                           if uuid == SERVICE_UUID else None)

    def characteristic(self, uuid):
        if uuid == EVENT_UUID:
            return None if self.event_properties is None else NS(uuid=uuid, properties=self.event_properties)
        return NS(uuid=uuid, properties=["read"] if uuid == PROTOCOL_UUID
                  else ["notify"] if uuid == REQUEST_UUID else ["write"])

    async def connect(self):
        self.loop = asyncio.get_running_loop()

    async def disconnect(self):
        self.disconnected = True

    async def read_gatt_char(self, characteristic):
        assert characteristic.uuid == PROTOCOL_UUID
        return self.version

    async def start_notify(self, characteristic, callback):
        assert characteristic.uuid == REQUEST_UUID
        self.notify = callback

    async def write_gatt_char(self, characteristic, data, *, response):
        assert response is True
        if self.write_delay:
            await asyncio.sleep(self.write_delay)
        with self.condition:
            self.writes.append((characteristic.uuid, bytes(data), time.monotonic()))
            if characteristic.uuid in self.assemblers:
                value = self.assemblers[characteristic.uuid].feed(data)
                if value is not None:
                    self.values[characteristic.uuid].append(value)
            self.condition.notify_all()

    def request(self, value, transfer_id):
        assert self.notify is not None
        for part in fragments(value, transfer_id):
            self.loop.call_soon_threadsafe(self.notify, None, part)

    def wait(self, predicate, timeout=5):
        with self.condition:
            return self.condition.wait_for(lambda: predicate(self), timeout)


def wait_event(client, wanted, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            kind, payload = client.events.get(timeout=max(.01, deadline - time.monotonic()))
        except Empty:
            break
        if kind == wanted:
            return payload
        if kind == "error":
            pytest.fail("Unexpected BLE transport error: " + payload)
    pytest.fail("Missing BLE event " + wanted)


def start(**options):
    captured = []
    def factory(*args, **kwargs):
        fake = FakeGatt(*args, **kwargs, **options)
        captured.append(fake)
        return fake
    client = MeshBleClient(client_factory=factory)
    client.publish(GuardianStatus(inbox=5, unread=2))
    assert client.connect(DEVICE)
    wait_event(client, "connected")
    wait_event(client, "sent")
    return client, captured[0]


def stop(client):
    client.stop()
    client._thread.join(5)
    assert not client.busy


def event(number, body="Emergency notice"):
    return {"event_id": f"00000000-0000-0000-0000-{number:012d}",
            "seq": number, "type": "alert.created", "data": {"note": body}}


@pytest.mark.parametrize("properties", [None, ("notify",), ("write-without-response",)])
def test_v3_requires_event_write_characteristic(properties):
    captured = []
    def factory(*args, **kwargs):
        fake = FakeGatt(*args, **kwargs, event_properties=properties)
        captured.append(fake)
        return fake
    client = MeshBleClient(client_factory=factory)
    client.publish(GuardianStatus())
    assert client.connect(DEVICE)
    try:
        error = wait_event(client, "error")
        assert "Event Write is required" in error
        assert client.session_info() == (None, 0, "")
    finally:
        stop(client)
    assert captured[0].disconnected and not captured[0].writes
    assert captured[0].notify is None  # Invalid v3 services must never enable Request CCCD.


def test_immediate_request_on_subscription_uses_validated_v3_session():
    captured = []
    class ImmediateRequest(FakeGatt):
        event_validated = False

        def characteristic(self, uuid):
            if uuid == EVENT_UUID:
                self.event_validated = True
            return super().characteristic(uuid)

        async def start_notify(self, characteristic, callback):
            assert self.event_validated
            self.session_at_subscription = client.session_info()
            assert self.session_at_subscription[1] == 3
            await super().start_notify(characteristic, callback)
            # Firmware can notify before start_notify returns to its caller.
            for part in fragments({"id": "early", "op": "capabilities.get"}, 91):
                callback(characteristic, part)
            await asyncio.sleep(0)

    def factory(*args, **kwargs):
        fake = ImmediateRequest(*args, **kwargs)
        captured.append(fake)
        return fake

    client = MeshBleClient(client_factory=factory)
    client.publish(GuardianStatus())
    assert client.connect(DEVICE)
    try:
        session, transfer_id, request, peer = wait_event(client, "request")
        fake = captured[0]
        assert fake.session_at_subscription == (session, 3, DEVICE.address)
        assert client.session_active(session) and peer == DEVICE.address
        assert request == {"id": "early", "op": "capabilities.get"} and transfer_id == 91
        response = {"id": "early", "ok": True, "result": {"api_version": 3}}
        assert client.reply(session, transfer_id, response)
        assert fake.wait(lambda f: len(f.values[RESPONSE_UUID]) == 1)
        assert fake.values[RESPONSE_UUID] == [(91, response)]
    finally:
        stop(client)


def test_events_and_responses_use_independent_assemblers_and_transfer_ids():
    client, fake = start()
    try:
        session, protocol, peer = client.session_info()
        assert protocol == 3 and peer == DEVICE.address
        fake.request({"id": "request-1", "op": "station.get"}, 0)
        incoming = wait_event(client, "request")
        assert incoming[:2] == (session, 0)
        response = {"id": "request-1", "ok": True, "result": {"detail": "Ž🙂" * 200}}
        first = event(1, "Ž🙂" * 150)
        assert client.reply(session, 0, response)
        assert client.queue_event(session, first)
        assert fake.wait(lambda f: len(f.values[EVENT_UUID]) == len(f.values[RESPONSE_UUID]) == 1)
        assert fake.values[RESPONSE_UUID] == [(0, response)]
        assert fake.values[EVENT_UUID] == [(0, first)]
        # The next Event transfer increments independently of request ID 73.
        fake.request({"id": "request-2", "op": "events.list"}, 73)
        incoming = wait_event(client, "request")
        second = event(2)
        assert client.reply(incoming[0], 73, {"id": "request-2", "ok": True})
        assert client.queue_event(session, second)
        assert fake.wait(lambda f: len(f.values[EVENT_UUID]) == len(f.values[RESPONSE_UUID]) == 2)
        assert fake.values[EVENT_UUID][1] == (1, second)
        assert fake.values[RESPONSE_UUID][1][0] == 73
        assert all(len(data) <= 20 for uuid, data, _ in fake.writes if uuid in {EVENT_UUID, RESPONSE_UUID})
    finally:
        stop(client)


def test_long_events_and_replies_both_progress_while_heartbeat_continues(monkeypatch):
    monkeypatch.setattr("guardian.guard_mesh.HEARTBEAT_SECONDS", .03)
    client, fake = start()
    try:
        session = client.session_info()[0]
        fake.request({"id": "large", "op": "station.get"}, 51)
        wait_event(client, "request")
        assert client.reply(session, 51, {"id": "large", "ok": True, "result": "r" * 4096})
        assert client.queue_event(session, event(1, "e" * 4096))
        assert fake.wait(lambda f: len(f.values[EVENT_UUID]) == len(f.values[RESPONSE_UUID]) == 1)
        relevant = [(uuid, data) for uuid, data, _ in fake.writes if uuid in {EVENT_UUID, RESPONSE_UUID}]
        first_final = next(index for index, (_, data) in enumerate(relevant) if data[0] & 2)
        assert {uuid for uuid, _ in relevant[:first_final]} == {EVENT_UUID, RESPONSE_UUID}
        payload_start = next(index for index, (uuid, _, _) in enumerate(fake.writes)
                             if uuid in {EVENT_UUID, RESPONSE_UUID})
        payload_end = max(index for index, (uuid, _, _) in enumerate(fake.writes)
                          if uuid in {EVENT_UUID, RESPONSE_UUID})
        assert any(uuid == STATUS_UUID for uuid, _, _ in fake.writes[payload_start:payload_end])
        assert any(uuid == PROGRESS_UUID for uuid, _, _ in fake.writes[payload_start:payload_end])
    finally:
        stop(client)


def test_reconnect_rejects_old_session_work_and_resends_events_with_fresh_ids():
    captured = []
    def factory(*args, **kwargs):
        fake = FakeGatt(*args, **kwargs)
        captured.append(fake)
        return fake
    client = MeshBleClient(client_factory=factory)
    client.publish(GuardianStatus())
    assert client.connect(DEVICE)
    try:
        wait_event(client, "sent")
        first_session = client.session_info()[0]
        first = captured[0]
        notice = event(1)
        assert client.queue_event(first_session, notice)
        assert first.wait(lambda f: len(f.values[EVENT_UUID]) == 1)
        # Deduplication applies within a connected session only.
        assert client.queue_event(first_session, notice)
        assert client._outbound_events.empty()
        first.callback(first)
        wait_event(client, "finished")
        client._thread.join(5)
        assert not client.reply(first_session, 0, {})
        assert not client.queue_event(first_session, event(2))
        assert client.connect(DEVICE)
        wait_event(client, "sent")
        second_session = client.session_info()[0]
        assert second_session != first_session
        second = captured[1]
        first.callback(first)  # A late OS disconnect must not clear the new connection.
        assert client.session_active(second_session)
        assert not client.reply(first_session, 73, {"id": "stale"})
        assert not client.queue_event(first_session, event(2))
        assert client.queue_event(second_session, notice)
        assert second.wait(lambda f: len(f.values[EVENT_UUID]) == 1)
        assert second.values[EVENT_UUID] == [(0, notice)]
        assert second.values[RESPONSE_UUID] == []
    finally:
        stop(client)


@pytest.mark.parametrize("version", [PROTOCOL_VERSION, PROTOCOL_V2])
def test_older_firmware_connects_without_event_characteristic_and_gets_no_events(version):
    client, fake = start(version=version, event_properties=None)
    try:
        session, protocol, _ = client.session_info()
        assert protocol == version[2]
        assert not client.queue_event(session, event(1))
        assert all(uuid != EVENT_UUID for uuid, _, _ in fake.writes)
        if version == PROTOCOL_VERSION:
            assert fake.notify is None
            assert {uuid for uuid, _, _ in fake.writes} == {STATUS_UUID}
        else:
            assert fake.notify is not None
            fake.request({"id": "v2", "op": "status.get"}, 6)
            incoming = wait_event(client, "request")
            assert client.reply(incoming[0], 6, {"id": "v2", "ok": True})
            assert fake.wait(lambda f: len(f.values[RESPONSE_UUID]) == 1)
            assert {uuid for uuid, _, _ in fake.writes} == {STATUS_UUID, PROGRESS_UUID, RESPONSE_UUID}
    finally:
        stop(client)
