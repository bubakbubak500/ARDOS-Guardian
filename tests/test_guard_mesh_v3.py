"""BLE v3 durability, display-only alerts and permission-gated commands."""
import copy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace as NS
import uuid

import pytest

from guardian.config import StationConfig
from guardian.guard_mesh_rpc import MeshApi, json_bytes
from guardian.guard_mesh_state import ALERT_LIMIT, EVENT_LIMIT, MeshState
from guardian.message import MessageStore
from guardian.operations import AlertRecord
from guardian.services import MailboxSnapshot, SnapshotStore, TaskResult


@pytest.fixture
def runtime(tmp_path):
    def forbidden(*args, **kwargs):
        pytest.fail("Display alerts must not transmit, queue mail or start a radio")

    snapshots = SnapshotStore()
    snapshots.update(mailbox=MailboxSnapshot(inbox=3, unread=1, outbox=2))
    operations = NS(alerts=[], send_alert=forbidden, start_control_channel=forbidden,
                    connect_radio=forbidden, radio_id=1)
    return NS(config=StationConfig(callsign="OK7PS", station_grid="JN99CS"),
              mailstore=MessageStore(tmp_path / "mail"), snapshots=snapshots,
              operations=operations, radio_coordinator=NS(radios=[]))


def request(api, op, *, peer="device-A", protocol=3, control_allowed=False, **fields):
    return api.handle({"id": "request-1", "op": op, **fields}, peer,
                      protocol=protocol, control_allowed=control_allowed)


def publish(api, **fields):
    return request(api, "alert.publish", **{
        "token": "7c830595-5a8b-469b-a1b1-ebca00000001",
        "code": 1, "note": "Potřebuji pomoc u školy.", **fields})


def result(response):
    assert response["ok"], response
    return response["result"]


def test_v3_operations_are_version_gated_and_old_message_queue_still_works(runtime):
    api = MeshApi(runtime)
    for protocol in (1, 2, 4):
        response = request(api, "alert.publish", protocol=protocol, token=str(uuid.uuid4()), code=1)
        assert response["error"]["code"] == "unknown_operation"
        assert not runtime.operations.alerts
    old = request(api, "message.queue", protocol=2, token=str(uuid.uuid4()),
                  to="OK1ABC", subject="Legacy", body="v2 still queues mail")
    assert result(old)["accepted"]
    assert len(runtime.mailstore.list()) == 1


def test_capabilities_and_station_use_cached_state_without_control_permission(runtime):
    api = MeshApi(runtime)
    capabilities = result(request(api, "capabilities.get"))
    assert capabilities["api_version"] == 3
    assert capabilities["control_allowed"] is False
    assert capabilities["mesh_forwarding"] is False
    assert "control.execute" in capabilities["operations"]
    assert capabilities["limits"]["event_history"] == EVENT_LIMIT
    station = result(request(api, "station.get"))
    assert (station["callsign"], station["grid"]) == ("OK7PS", "JN99CS")
    assert station["mailbox"]["inbox"] == 3
    assert station["alerts"] == {"total": 0, "unseen": 0}
    assert len(json_bytes(station)) <= capabilities["limits"]["json_bytes"]


def test_display_alert_is_unicode_and_never_enters_radio_or_mailbox(runtime):
    api = MeshApi(runtime)
    published = result(publish(api))
    assert published["accepted"] and published["delivery"] == "display"
    assert published["forwarded"] is False and published["duplicate"] is False
    assert runtime.mailstore.list() == []
    assert len(runtime.operations.alerts) == 1
    record = runtime.operations.alerts[0]
    assert record.note == "Potřebuji pomoc u školy."
    assert record.event_id == published["alert_id"] and not record.mine
    alert = result(request(api, "alerts.list"))["items"][0]
    assert alert["source"] == "OK7PS" and alert["forwarded"] is False
    assert alert["origin"] == {"network": "guard_mesh_ble", "device": "device-a"}
    assert "token_key" not in alert and "digest" not in alert
    kinds = result(request(api, "alert.types"))
    assert any(item["code"] == 1 for item in kinds["items"])
    assert kinds["mesh_forwarding"] is False


def test_alert_retry_is_durable_peer_scoped_and_conflicting_content_is_rejected(runtime):
    api = MeshApi(runtime)
    original = result(publish(api))
    path = api.state.path
    persisted = MeshState(path)
    assert persisted.data["stream"] == api.state.data["stream"]
    runtime.operations.alerts.clear()
    restarted = MeshApi(runtime)
    duplicate = result(publish(restarted, peer="DEVICE-a"))
    assert duplicate["duplicate"] and duplicate["alert_id"] == original["alert_id"]
    assert len(restarted.state.data["alerts"]) == 1
    assert publish(restarted, note="Jiný obsah")["error"]["code"] == "token_conflict"
    assert len(restarted.state.data["events"]) == 1
    restarted.tick()
    assert len(runtime.operations.alerts) == 1
    assert runtime.operations.alerts[0].event_id == original["alert_id"]
    other = result(publish(restarted, peer="device-B"))
    assert other["alert_id"] != original["alert_id"] and not other["duplicate"]


def test_event_replay_ack_is_durable_and_ack_does_not_mark_alert_seen(runtime):
    api = MeshApi(runtime)
    published = result(publish(api))
    page = result(request(api, "events.list", limit=1))
    assert len(page["items"]) == 1 and page["items"][0]["type"] == "alert.created"
    assert page["items"][0]["data"]["alert_id"] == published["alert_id"]
    acknowledged = result(request(api, "events.ack", cursor=page["cursor"], stream=page["stream"]))
    assert acknowledged["cursor"] == page["cursor"]
    assert result(request(api, "alerts.list"))["items"][0]["seen"] is False
    resumed = MeshApi(runtime)
    assert resumed.state.peer_cursor("DEVICE-A") == page["cursor"]
    assert resumed.state.peer_cursor("device-B") == 0
    assert result(request(resumed, "events.list", after=page["cursor"], stream=page["stream"]))["items"] == []
    assert result(request(resumed, "events.ack", cursor=0, stream=page["stream"]))["cursor"] == page["cursor"]
    # Event UUIDs and the stream survive restart; replayed notifications dedup by UUID.
    replayed = result(request(resumed, "events.list"))
    assert replayed["stream"] == page["stream"] and replayed["items"] == page["items"]


def test_alert_seen_is_separate_idempotent_operator_action(runtime):
    api = MeshApi(runtime)
    alert_id = result(publish(api))["alert_id"]
    first = result(request(api, "alert.seen", alert_id=alert_id))
    assert first == {"alert_id": alert_id, "seen": True}
    assert result(request(api, "alert.seen", alert_id=alert_id)) == first
    events = result(request(api, "events.list"))["items"]
    assert [event["type"] for event in events] == ["alert.created", "alert.seen"]
    assert result(request(MeshApi(runtime), "alerts.list"))["items"][0]["seen"]
    assert request(api, "alert.seen", alert_id=str(uuid.uuid4()))["error"]["code"] == "not_found"


def test_two_radio_reception_dedups_one_rf_alert_but_preserves_new_identity(runtime):
    api = MeshApi(runtime)
    first = AlertRecord(1, "Help", "OK1ABC", 1_800_000_000.0, False, message_id=123)
    radio1 = NS(radio_id=1, alerts=[first])
    radio2 = NS(radio_id=2, alerts=[replace(first, radio=2, received=first.received + .2)])
    runtime.radio_coordinator.radios = [radio1, radio2]
    api.tick()
    api.tick()
    rows = result(request(api, "alerts.list"))["items"]
    assert len(rows) == 1 and rows[0]["origin"]["network"] == "guardian_rf"
    assert rows[0]["rf_id"] == 123 and rows[0]["radio"] == 1
    radio2.alerts.append(replace(first, message_id=124, received=first.received + 1))
    radio2.alerts.append(replace(first, source="OK2XYZ", received=first.received + 2))
    api.tick()
    assert result(request(api, "alerts.list"))["total"] == 3
    # Message IDs can wrap/recur; an old ID outside the 15-minute window is new.
    radio1.alerts.append(replace(first, received=first.received + 901))
    api.tick()
    assert result(request(api, "alerts.list"))["total"] == 4


def test_rf_alerts_with_no_identity_are_not_merged_by_matching_note(runtime):
    api = MeshApi(runtime)
    runtime.radio_coordinator.radios = [NS(radio_id=1, alerts=[
        AlertRecord(1, "Help", "OK1ABC", 1_800_000_000.0, False),
        AlertRecord(1, "Help", "OK1ABC", 1_800_000_001.0, False)])]
    api.tick()
    assert result(request(api, "alerts.list"))["total"] == 2


def test_invalid_zero_rf_alert_does_not_poison_history_on_restart(runtime):
    api = MeshApi(runtime)
    runtime.radio_coordinator.radios = [NS(radio_id=1, alerts=[
        AlertRecord(0, "", "OK1ABC", 1_800_000_000.0, False, message_id=120),
        AlertRecord(1, "Help", "OK1ABC", 1_800_000_001.0, False, message_id=121),
        AlertRecord(255, "Future alert type", "OK1ABC", 1_800_000_002.0, False, message_id=122)])]
    api.tick()
    assert {alert["code"] for alert in api.state.alerts()} == {1, 255}
    restarted = MeshApi(runtime)
    alerts = result(request(restarted, "alerts.list"))
    assert alerts["total"] == 2 and {alert["code"] for alert in alerts["items"]} == {1, 255}


def test_bounded_history_reports_gap_and_wrong_stream_instead_of_silent_loss(runtime, monkeypatch):
    api = MeshApi(runtime)
    state = api.state
    # Exercise pruning as one batch; real atomic saves are covered by restart tests.
    monkeypatch.setattr(state, "save", lambda: None)
    for index in range(EVENT_LIMIT + 5):
        state.add_alert(1, str(index), "OK1ABC", {"network": "guardian_rf"},
                        received=1_800_000_000.0 + index, rf_id=index)
    assert len(state.data["events"]) == EVENT_LIMIT
    assert len(state.data["alerts"]) == ALERT_LIMIT
    MeshState.save(state)
    assert len(MeshState(state.path).data["events"]) == EVENT_LIMIT
    page = result(request(api, "events.list", after=0, limit=20))
    assert page["truncated"] and page["has_more"]
    assert page["items"][0]["seq"] == 6 and page["latest"] == EVENT_LIMIT + 5
    continued = result(request(api, "events.list", after=page["cursor"], stream=page["stream"]))
    assert not continued["truncated"]
    reset = result(request(api, "events.list", after=page["cursor"], stream=str(uuid.uuid4())))
    assert reset["truncated"] and reset["items"][0]["seq"] == 6
    future = result(request(api, "events.list", after=page["latest"] + 1))
    assert future["truncated"] and future["items"][0]["seq"] == 6


def test_alert_pagination_revision_changes_on_seen_or_new_alert(runtime):
    api = MeshApi(runtime)
    first = result(publish(api))["alert_id"]
    result(publish(api, token=str(uuid.uuid4()), note="Second"))
    page = result(request(api, "alerts.list", limit=1))
    assert page["total"] == 2 and page["next_offset"] == 1
    next_page = result(request(api, "alerts.list", offset=1, revision=page["revision"]))
    assert next_page["items"][0]["alert_id"] == first
    result(request(api, "alert.seen", alert_id=first))
    assert request(api, "alerts.list", revision=page["revision"])["error"]["code"] == "list_changed"


def test_control_denied_before_dispatch_and_persistence(runtime, monkeypatch):
    monkeypatch.setattr("guardian.guard_mesh_station.execute_control",
                        lambda *args: pytest.fail("Permission gate must run before dispatch"))
    api = MeshApi(runtime)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 1}
    assert request(api, "control.execute", **fields)["error"]["code"] == "control_denied"
    assert api._state is None
    assert request(api, "control.execute", protocol=2, control_allowed=True,
                   **fields)["error"]["code"] == "unknown_operation"


def dispatch_recorder(monkeypatch):
    calls = []

    def execute(runtime, action, payload):
        calls.append((action, payload["radio"]))
        return {"accepted": True, "state": "pending", "worker": "radio-control"}

    monkeypatch.setattr("guardian.guard_mesh_station.execute_control", execute)
    return calls


def test_control_duplicate_conflict_and_async_completion_are_peer_and_radio_scoped(runtime, monkeypatch):
    calls = dispatch_recorder(monkeypatch)
    api = MeshApi(runtime)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 2}
    original = result(request(api, "control.execute", control_allowed=True, **fields))
    assert original["state"] == "pending" and calls == [("radio.connect", 2)]
    duplicate = result(request(api, "control.execute", peer="DEVICE-A", control_allowed=True, **fields))
    assert duplicate["duplicate"] and duplicate["command_id"] == original["command_id"]
    assert len(calls) == 1
    assert request(api, "control.execute", control_allowed=True,
                   **{**fields, "action": "radio.disconnect"})["error"]["code"] == "token_conflict"
    api.observe_results(1, [TaskResult("radio-control")])
    api.observe_results(2, [TaskResult("vara-control")])
    assert result(request(api, "command.get", command_id=original["command_id"]))["state"] == "pending"
    api.observe_results(2, [TaskResult("radio-control")])
    completed = result(request(api, "command.get", command_id=original["command_id"]))
    assert completed["state"] == "completed" and completed["accepted"]
    assert request(api, "command.get", peer="device-B",
                   command_id=original["command_id"])["error"]["code"] == "not_found"
    assert "peer" not in completed and "digest" not in completed
    repeated = result(request(api, "control.execute", control_allowed=True, **fields))
    assert repeated["state"] == "completed" and repeated["duplicate"] and len(calls) == 1


def test_command_worker_error_is_reported_and_not_reexecuted(runtime, monkeypatch):
    calls = dispatch_recorder(monkeypatch)
    api = MeshApi(runtime)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 1}
    original = result(request(api, "control.execute", control_allowed=True, **fields))
    api.observe_results(1, [TaskResult("radio-control", error=OSError("CAT unavailable"))])
    failed = result(request(api, "command.get", command_id=original["command_id"]))
    assert failed["state"] == "failed" and failed["accepted"]
    assert failed["error"]["code"] == "operation_failed" and "CAT unavailable" in failed["error"]["message"]
    duplicate = result(request(api, "control.execute", control_allowed=True, **fields))
    assert duplicate["state"] == "failed" and duplicate["duplicate"] and len(calls) == 1


def test_restart_marks_pending_command_unknown_and_never_replays_hardware(runtime, monkeypatch):
    calls = dispatch_recorder(monkeypatch)
    api = MeshApi(runtime)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 1}
    original = result(request(api, "control.execute", control_allowed=True, **fields))
    resumed = MeshApi(runtime)
    unknown = result(request(resumed, "command.get", command_id=original["command_id"]))
    assert unknown["state"] == "unknown" and unknown["error"]["code"] == "interrupted"
    duplicate = result(request(resumed, "control.execute", control_allowed=True, **fields))
    assert duplicate["duplicate"] and duplicate["state"] == "unknown" and len(calls) == 1
    changes = result(request(resumed, "events.list"))["items"]
    assert changes[-1]["data"]["state"] == "unknown"
    resumed.observe_results(1, [TaskResult("radio-control")])
    assert result(request(resumed, "command.get", command_id=original["command_id"]))["state"] == "unknown"


@pytest.mark.parametrize("change", [{"token": "invalid"}, {"token": None}, {"code": True},
                                    {"code": 0}, {"code": 255}, {"code": "1"},
                                    {"note": None}, {"note": "x" * 513}, {"note": "a\x00b"},
                                    {"source": "OTHER"}, {"forwarded": True}, {"radio": 1},
                                    {"mesh_forwarding": True}, {"destination": "BROADCAST"}])
def test_malformed_or_forwarding_alerts_have_no_side_effect(runtime, change):
    api = MeshApi(runtime)
    assert publish(api, **change)["error"]["code"] == "invalid_request"
    assert api._state is None and not runtime.operations.alerts and runtime.mailstore.list() == []


@pytest.mark.parametrize("op,fields", [
    ("events.list", {"after": True}), ("events.list", {"after": -1}),
    ("events.list", {"limit": 21}), ("events.list", {"stream": "bad"}),
    ("events.ack", {"cursor": 0, "stream": "bad"}),
    ("events.ack", {"cursor": -1, "stream": str(uuid.uuid4())}),
    ("alert.seen", {"alert_id": "bad"}), ("command.get", {"command_id": None}),
    ("alerts.list", {"offset": True}),
])
def test_malformed_event_and_identity_requests_are_rejected(runtime, op, fields):
    assert request(MeshApi(runtime), op, **fields)["error"]["code"] == "invalid_request"


def test_ack_rejects_unknown_stream_and_future_cursor(runtime):
    api = MeshApi(runtime)
    result(publish(api))
    stream = api.state.data["stream"]
    for fields in ({"stream": str(uuid.uuid4()), "cursor": 1}, {"stream": stream, "cursor": 2}):
        assert request(api, "events.ack", **fields)["error"]["code"] == "invalid_request"
    assert api.state.peer_cursor("device-A") == 0


@pytest.mark.parametrize("change,code", [
    ({"token": "bad"}, "invalid_request"), ({"radio": True}, "invalid_request"),
    ({"radio": 0}, "invalid_request"), ({"radio": 3}, "invalid_request"),
    ({"action": "execute-code"}, "unsupported_action"), ({"action": None}, "unsupported_action"),
])
def test_bad_control_inputs_do_not_dispatch(runtime, monkeypatch, change, code):
    calls = dispatch_recorder(monkeypatch)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 1, **change}
    response = request(MeshApi(runtime), "control.execute", control_allowed=True, **fields)
    assert response["error"]["code"] == code
    assert calls == []


@pytest.mark.parametrize("path,value", [
    (("stream",), "invalid-uuid"),
    (("commands", "first"), None),
    (("commands", "first", "state"), "unexpected"),
    (("commands", "first", "command_id"), "invalid-uuid"),
    (("commands", "first", "radio"), True),
    (("commands", "first", "peer"), None),
    (("commands", "first", "digest"), None),
    (("commands", "first", "worker"), []),
    (("events", 0, "seq"), "1"),
    (("events", 0, "event_id"), "invalid-uuid"),
    (("events", 0, "data"), None),
    (("alerts", 0, "seen_by"), {}),
    (("alerts", 0, "origin"), None),
    (("alerts", 0, "alert_id"), "invalid-uuid"),
    (("alerts", 0, "note"), "x" * 513),
    (("acks", "device-a"), "1"),
    (("acks", "device-a"), 999999),
    (("next_seq",), 0),
], ids=["stream", "command-record", "command-state", "command-id", "bool-radio",
        "command-peer", "command-digest", "worker", "string-sequence", "event-id",
        "event-data", "readers", "origin", "alert-id", "oversize-note", "string-ack",
        "future-ack", "zero-sequence"])
def test_corrupt_nested_state_is_a_storage_error_before_control_dispatch(runtime, monkeypatch, path, value):
    calls = dispatch_recorder(monkeypatch)
    api = MeshApi(runtime)
    result(publish(api))
    result(request(api, "control.execute", control_allowed=True,
                   token=str(uuid.uuid4()), action="radio.connect", radio=1))
    api.observe_results(1, [TaskResult("radio-control")])
    original = copy.deepcopy(api.state.data)
    assert original["commands"]
    command_key = next(iter(original["commands"]))
    resolved_path = tuple(command_key if key == "first" else key for key in path)
    destination = original
    for key in resolved_path[:-1]:
        destination = destination[key]
    destination[resolved_path[-1]] = value
    api.state.path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    calls.clear()
    resumed = MeshApi(runtime)
    response = request(resumed, "control.execute", control_allowed=True,
                       token=str(uuid.uuid4()), action="radio.connect", radio=1)
    assert response["error"]["code"] == "storage_error"
    assert calls == []
    assert not resumed._state


def test_corrupt_state_missing_required_command_field_does_not_dispatch(runtime, monkeypatch):
    calls = dispatch_recorder(monkeypatch)
    api = MeshApi(runtime)
    result(request(api, "control.execute", control_allowed=True,
                   token=str(uuid.uuid4()), action="radio.connect", radio=1))
    original = copy.deepcopy(api.state.data)
    del next(iter(original["commands"].values()))["state"]
    api.state.path.write_text(json.dumps(original), encoding="utf-8")
    calls.clear()
    response = request(MeshApi(runtime), "control.execute", control_allowed=True,
                       token=str(uuid.uuid4()), action="radio.connect", radio=1)
    assert response["error"]["code"] == "storage_error" and calls == []


def test_failed_alert_save_rolls_back_token_and_retry_is_a_new_acceptance(runtime, monkeypatch):
    api = MeshApi(runtime)
    result(publish(api))
    before = copy.deepcopy(api.state.data)
    disk_before = api.state.path.read_text(encoding="utf-8")
    second_token = str(uuid.uuid4())
    original_replace = Path.replace
    attempts = []

    def locked_replace(path, target):
        if path == api.state.path.with_suffix(".tmp"):
            attempts.append(target)
            raise PermissionError("Simulated locked state file")
        return original_replace(path, target)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "replace", locked_replace)
        rejected = publish(api, token=second_token, note="Second alert")
    assert rejected["error"]["code"] == "storage_error"
    assert len(attempts) == 3
    assert api.state.data == before and api.state.path.read_text(encoding="utf-8") == disk_before
    assert len(runtime.operations.alerts) == 1
    retried = result(publish(api, token=second_token, note="Second alert"))
    assert retried["accepted"] and not retried["duplicate"]
    assert len(runtime.operations.alerts) == 2
    assert result(publish(api, token=second_token, note="Second alert"))["duplicate"]
    assert [event["seq"] for event in api.state.data["events"]] == [1, 2]


def test_failed_command_intent_save_never_dispatches_and_retry_runs_once(runtime, monkeypatch):
    calls = dispatch_recorder(monkeypatch)
    api = MeshApi(runtime)
    state = api.state
    before = copy.deepcopy(state.data)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 1}

    def locked_replace(*args):
        raise PermissionError("State locked")

    with monkeypatch.context() as failure:
        failure.setattr(Path, "replace", locked_replace)
        rejected = request(api, "control.execute", control_allowed=True, **fields)
    assert rejected["error"]["code"] == "storage_error"
    assert calls == [] and state.data == before
    retried = result(request(api, "control.execute", control_allowed=True, **fields))
    assert not retried["duplicate"] and retried["state"] == "pending"
    assert calls == [("radio.connect", 1)]
    duplicate = result(request(api, "control.execute", control_allowed=True, **fields))
    assert duplicate["duplicate"] and len(calls) == 1


def test_failed_result_save_after_dispatch_keeps_intent_and_never_replays_command(runtime, monkeypatch):
    calls = []
    api = MeshApi(runtime)

    def execute(runtime, action, payload):
        calls.append(action)
        # Intent was persisted before dispatch. Fail only the subsequent result save.
        def locked_replace(*args):
            raise PermissionError("State locked after hardware dispatch")

        monkeypatch.setattr(Path, "replace", locked_replace)
        return {"accepted": True, "state": "pending", "worker": "radio-control"}

    monkeypatch.setattr("guardian.guard_mesh_station.execute_control", execute)
    fields = {"token": str(uuid.uuid4()), "action": "radio.connect", "radio": 1}
    original_replace = Path.replace
    first = request(api, "control.execute", control_allowed=True, **fields)
    assert first["error"]["code"] == "storage_error" and calls == ["radio.connect"]
    monkeypatch.setattr(Path, "replace", original_replace)
    retry = result(request(api, "control.execute", control_allowed=True, **fields))
    assert retry["duplicate"] and retry["state"] == "executing" and calls == ["radio.connect"]
    restarted = MeshApi(runtime)
    after_restart = result(request(restarted, "control.execute", control_allowed=True, **fields))
    assert after_restart["duplicate"] and after_restart["state"] == "unknown"
    assert calls == ["radio.connect"]
