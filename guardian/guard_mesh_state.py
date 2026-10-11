"""Durable, bounded BLE events, display alerts and idempotent control requests.

Owned by the shell thread. An interrupted hardware command is reported as
unknown after restart; it is never replayed automatically.
"""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import time
import uuid

EVENT_LIMIT = 256
ALERT_LIMIT = 128
COMMAND_LIMIT = 128


def _validate(value):
    """Reject corrupt nested records before a control request can be dispatched."""
    def identifier(item):
        return isinstance(item, str) and str(uuid.UUID(item)) == item

    def timestamp(item):
        return type(item) in (int, float) and math.isfinite(item) and item >= 0

    try:
        if (not isinstance(value, dict) or value.get("schema") != 1
                or not identifier(value.get("stream"))
                or type(value.get("next_seq")) is not int
                or not 1 <= value["next_seq"] <= 2**53
                or not isinstance(value.get("events"), list)
                or len(value["events"]) > EVENT_LIMIT
                or not isinstance(value.get("alerts"), list)
                or len(value["alerts"]) > ALERT_LIMIT
                or not isinstance(value.get("commands"), dict)
                or len(value["commands"]) > COMMAND_LIMIT
                or not isinstance(value.get("acks"), dict) or len(value["acks"]) > 32):
            raise ValueError
        previous = 0
        for event in value["events"]:
            if (not isinstance(event, dict) or type(event.get("seq")) is not int
                    or not previous < event["seq"] < value["next_seq"]
                    or not identifier(event.get("event_id"))
                    or not isinstance(event.get("type"), str)
                    or not timestamp(event.get("created")) or not isinstance(event.get("data"), dict)):
                raise ValueError
            previous = event["seq"]
        for alert in value["alerts"]:
            if (not isinstance(alert, dict) or not identifier(alert.get("alert_id"))
                    or type(alert.get("code")) is not int or not 1 <= alert["code"] <= 255
                    or not isinstance(alert.get("note"), str) or len(alert["note"]) > 512
                    or not isinstance(alert.get("source"), str)
                    or not isinstance(alert.get("origin"), dict)
                    or not isinstance(alert["origin"].get("network"), str)
                    or not timestamp(alert.get("created"))
                    or not isinstance(alert.get("seen_by"), list) or len(alert["seen_by"]) > 32
                    or any(not isinstance(peer, str) for peer in alert["seen_by"])
                    or type(alert.get("forwarded")) is not bool):
                raise ValueError
        for key, command in value["commands"].items():
            if (not isinstance(key, str) or not isinstance(command, dict)
                    or not identifier(command.get("command_id"))
                    or command.get("state") not in {"executing", "pending", "queued", "completed", "failed", "unknown"}
                    or not isinstance(command.get("action"), str)
                    or type(command.get("radio")) is not int or command["radio"] not in (1, 2)
                    or not isinstance(command.get("peer"), str)
                    or not isinstance(command.get("digest"), str)
                    or ("worker" in command and not isinstance(command["worker"], str))
                    or not timestamp(command.get("created")) or type(command.get("accepted")) is not bool):
                raise ValueError
        for peer, cursor in value["acks"].items():
            if not isinstance(peer, str) or type(cursor) is not int or not 0 <= cursor < value["next_seq"]:
                raise ValueError
    except (ValueError, TypeError, AttributeError, KeyError):
        raise ValueError("Invalid Guard Mesh state") from None


class MeshState:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = {"schema": 1, "stream": str(uuid.uuid4()), "next_seq": 1,
                     "events": [], "alerts": [], "commands": {}, "acks": {}}
        self._persisted = copy.deepcopy(self.data)
        if self.path.exists():
            value = json.loads(self.path.read_text(encoding="utf-8"))
            _validate(value)
            self.data = value
            self._persisted = copy.deepcopy(value)
            changed = False
            for command in self.data["commands"].values():
                if command["state"] in ("executing", "pending"):
                    command.update(state="unknown", error={"code": "interrupted",
                        "message": "Guardian restarted before the command result was known"})
                    self._event("command.changed", self.command_view(command))
                    changed = True
            if changed:
                self.save()

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(self.data, ensure_ascii=False, allow_nan=False), encoding="utf-8")
            for attempt in range(3):
                try:
                    temporary.replace(self.path)
                    break
                except PermissionError:
                    if attempt == 2:
                        raise
                    # Windows scanners can briefly hold the destination open.
                    time.sleep(0.02 * (attempt + 1))
        except (OSError, ValueError):
            self.data = copy.deepcopy(self._persisted)
            raise
        self._persisted = copy.deepcopy(self.data)

    def _event(self, kind, data):
        event = {"seq": self.data["next_seq"], "event_id": str(uuid.uuid4()),
                 "type": kind, "created": time.time(), "data": copy.deepcopy(data)}
        self.data["next_seq"] += 1
        self.data["events"].append(event)
        del self.data["events"][:-EVENT_LIMIT]
        return event

    def event_slice(self, after=0, limit=20, stream=None):
        events = self.data["events"]
        latest = self.data["next_seq"] - 1
        changed = stream is not None and stream != self.data["stream"]
        truncated = changed or bool(events and after < events[0]["seq"] - 1) or after > latest
        effective_after = 0 if changed or after > latest else after
        page = [event for event in events if event["seq"] > effective_after][:limit]
        return {"stream": self.data["stream"], "items": copy.deepcopy(page),
                "cursor": page[-1]["seq"] if page else min(effective_after, latest),
                "latest": latest, "truncated": truncated,
                "has_more": bool(page and page[-1]["seq"] < latest)}

    def acknowledge(self, peer, seq, stream):
        if stream != self.data["stream"] or not 0 <= seq < self.data["next_seq"]:
            raise ValueError("Invalid event stream or cursor")
        key = peer.casefold()
        previous = self.data["acks"].get(key, 0)
        if seq > previous:
            if key not in self.data["acks"] and len(self.data["acks"]) >= 32:
                raise ValueError("Too many acknowledged peers")
            self.data["acks"][key] = seq
            self.save()
        return {"stream": stream, "cursor": max(seq, previous)}

    def peer_cursor(self, peer):
        return self.data["acks"].get(peer.casefold(), 0)

    def add_alert(self, code, note, source, origin, *, received=None, rf_id=None, radio=None,
                  token_key=None, digest=None):
        now = time.time() if received is None else received
        for alert in reversed(self.data["alerts"]):
            if token_key and alert.get("token_key") == token_key:
                if alert.get("digest") != digest:
                    raise ValueError("token_conflict")
                return self.alert_view(alert), True
            # The same RF broadcast can be heard by both radios. Radio IDs are
            # local transport metadata, not the identity of a new alert.
            if (rf_id is not None and alert.get("rf_id") == rf_id and alert["source"] == source
                    and alert["code"] == code and alert["note"] == note
                    and abs(now - alert["created"]) < 900):
                return self.alert_view(alert), True
        alert = {"alert_id": str(uuid.uuid4()), "code": code, "note": note,
                 "source": source, "origin": origin, "created": now, "radio": radio,
                 "rf_id": rf_id, "forwarded": False, "seen_by": []}
        if token_key:
            alert.update(token_key=token_key, digest=digest)
        self.data["alerts"].append(alert)
        del self.data["alerts"][:-ALERT_LIMIT]
        self._event("alert.created", self.alert_view(alert))
        self.save()
        return self.alert_view(alert), False

    @staticmethod
    def alert_view(alert):
        value = {key: value for key, value in alert.items()
                 if key not in ("token_key", "digest", "seen_by")}
        value["seen"] = bool(alert["seen_by"])
        return copy.deepcopy(value)

    def alerts(self):
        return [self.alert_view(alert) for alert in reversed(self.data["alerts"])]

    def mark_seen(self, alert_id, peer):
        for alert in self.data["alerts"]:
            if alert["alert_id"] == alert_id:
                key = peer.casefold()
                if key not in alert["seen_by"]:
                    if len(alert["seen_by"]) >= 32:
                        raise ValueError("Too many alert readers")
                    alert["seen_by"].append(key)
                    self._event("alert.seen", {"alert_id": alert_id, "peer": key})
                    self.save()
                return {"alert_id": alert_id, "seen": True}
        raise KeyError(alert_id)

    def begin_command(self, key, digest, action, radio, peer):
        existing = self.data["commands"].get(key)
        if existing is not None:
            if existing["digest"] != digest:
                raise ValueError("token_conflict")
            return existing, True
        if len(self.data["commands"]) >= COMMAND_LIMIT:
            removable = next((key for key, value in self.data["commands"].items()
                              if value["state"] not in ("executing", "pending")), None)
            if removable is None:
                raise ValueError("command_limit")
            del self.data["commands"][removable]
        command = {"command_id": str(uuid.uuid4()), "digest": digest, "action": action,
                   "radio": radio, "peer": peer.casefold(), "created": time.time(),
                   "state": "executing", "accepted": False}
        self.data["commands"][key] = command
        self.save()  # Record intent before any hardware side effect.
        return command, False

    @staticmethod
    def command_view(command):
        return copy.deepcopy({key: value for key, value in command.items()
                              if key not in ("digest", "peer")})

    def finish_command(self, command, result=None, error=None):
        if error:
            command.update(state="failed", error=error)
        else:
            command.update(result or {})
        self._event("command.changed", self.command_view(command))
        self.save()
        return self.command_view(command)

    def command(self, command_id, peer):
        for command in self.data["commands"].values():
            if command["command_id"] == command_id and command["peer"] == peer.casefold():
                return self.command_view(command)
        raise KeyError(command_id)
