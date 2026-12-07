"""Bounded BLE request framing and the Guard Mesh application API.

Framing runs on the BLE worker. MeshApi.handle runs only on the shell thread.
v3 controls use the normal operational controller, gated by per-device consent.
No request executes code, opens arbitrary paths or transfers attachments.
"""
from __future__ import annotations

from dataclasses import asdict
import hashlib
import json
import re
import struct
import time
import uuid
import zipfile

from .callsigns import normalize_address

HEADER = struct.Struct("<BBH")  # flags, transfer ID, fragment index
MAX_JSON = 32768
FRAGMENT_BYTES = 16
ASSEMBLY_TIMEOUT = 30.0


def json_bytes(value) -> bytes:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(data) > MAX_JSON:
        raise ValueError("JSON exceeds 32768 bytes")
    return data


def _reject_json_constant(_value):
    raise ValueError("Invalid JSON number")


def fragments(value, transfer_id):
    data = json_bytes(value)
    for offset in range(0, len(data), FRAGMENT_BYTES):
        flags = (1 if offset == 0 else 0) | (2 if offset + FRAGMENT_BYTES >= len(data) else 0)
        yield HEADER.pack(flags, transfer_id, offset // FRAGMENT_BYTES) + data[offset:offset + FRAGMENT_BYTES]


class Assembler:
    def __init__(self):
        self.data = bytearray()
        self.transfer_id = None
        self.index = 0
        self.started = 0.0

    def feed(self, packet, now=None):
        now = time.monotonic() if now is None else now
        if not 5 <= len(packet) <= 20:
            raise ValueError("Invalid BLE fragment length")
        flags, tid, index = HEADER.unpack_from(packet)
        if flags & ~3:
            raise ValueError("Invalid BLE fragment flags")
        if flags & 1:
            if index != 0 or self.transfer_id is not None:
                raise ValueError("Unexpected BLE start fragment")
            self.data.clear()
            self.transfer_id, self.index, self.started = tid, 0, now
        if (self.transfer_id != tid or self.index != index
                or now - self.started > ASSEMBLY_TIMEOUT):
            raise ValueError("Missing, reordered or expired BLE fragment")
        self.data.extend(packet[HEADER.size:])
        self.index += 1
        if len(self.data) > MAX_JSON:
            raise ValueError("BLE request too large")
        if not flags & 2:
            return None
        raw = bytes(self.data)
        self.transfer_id = None
        self.data.clear()
        value = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        if not isinstance(value, dict):
            raise ValueError("BLE request must be a JSON object")
        return tid, value


class ApiError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def integer(request, name, default, low, high):
    value = request.get(name, default)
    if type(value) is not int or not low <= value <= high:
        raise ApiError("invalid_request", f"{name} must be an integer in {low}..{high}")
    return value


class MeshApi:
    def __init__(self, runtime):
        self.runtime = runtime
        self._state = None
        self._observed_alerts = set()
        self._restored = False

    @property
    def state(self):
        if self._state is None:
            from .guard_mesh_state import MeshState
            self._state = MeshState(self.runtime.mailstore.root.parent / "guard-mesh" / "state.json")
        return self._state

    def handle(self, request, peer, *, protocol=2, control_allowed=False):
        request_id = request.get("id")
        try:
            if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", request_id):
                raise ApiError("invalid_request", "id must contain 1..64 ASCII letters, digits, dot, dash or underscore")
            op = request.get("op")
            if op == "status.get":
                from .guard_mesh import guardian_status
                result = asdict(guardian_status(self.runtime))
            elif op == "contacts.list":
                result = self._contacts(request)
            elif op == "messages.list":
                result = self._messages(request)
            elif op == "message.get":
                result = self._message(request)
            elif op == "message.queue":
                result = self._queue(request, peer)
            elif protocol == 3:
                result = self._v3(request, peer, control_allowed)
            else:
                raise ApiError("unknown_operation", "Unknown operation")
            return {"id": request_id, "ok": True, "result": result}
        except ApiError as exc:
            return {"id": request_id if isinstance(request_id, str) and len(request_id) <= 64 else None,
                    "ok": False, "error": {"code": exc.code, "message": str(exc)}}
        except (OSError, ValueError, zipfile.BadZipFile):
            return {"id": request_id, "ok": False,
                    "error": {"code": "storage_error", "message": "Message storage is unavailable"}}

    def _v3(self, request, peer, control_allowed):
        from .guard_mesh_station import capabilities, station_state
        op = request.get("op")
        if op == "capabilities.get":
            result = capabilities(self.runtime)
            result.update(control_allowed=control_allowed, mesh_forwarding=False,
                          operations=["status.get", "contacts.list", "messages.list", "message.get", "message.queue",
                                      "capabilities.get", "station.get", "control.execute", "command.get",
                                      "alert.types", "alert.publish", "alerts.list", "alert.seen",
                                      "events.list", "events.ack"],
                          limits={"json_bytes": MAX_JSON, "display_note_chars": 512,
                                  "event_history": 256, "alert_history": 128, "command_history": 128})
            return result
        if op == "station.get":
            result = station_state(self.runtime)
            result["alerts"] = {"total": len(self.state.data["alerts"]),
                                "unseen": sum(not alert["seen_by"] for alert in self.state.data["alerts"])}
            return result
        if op == "alert.types":
            from .i18n import tr
            from .protocol.alerts import ALERTS
            return {"items": [{"code": kind.code, "key": kind.key, "label": tr(kind.key),
                               "priority": int(kind.priority)} for kind in ALERTS],
                    "display_note_chars": 512, "mesh_forwarding": False}
        if op == "alert.publish":
            return self._publish_alert(request, peer)
        if op == "alerts.list":
            return self._bounded_page(request, self.state.alerts())
        if op == "alert.seen":
            alert_id = self._uuid(request, "alert_id")
            try:
                return self.state.mark_seen(alert_id, peer)
            except KeyError:
                raise ApiError("not_found", "Alert not found") from None
        if op == "events.list":
            after = integer(request, "after", 0, 0, 2**53 - 1)
            limit = integer(request, "limit", 10, 1, 20)
            stream = request.get("stream")
            if stream is not None:
                stream = self._uuid(request, "stream")
            while True:
                result = self.state.event_slice(after, limit, stream)
                try:
                    if len(json_bytes(result)) > MAX_JSON - 256:
                        raise ValueError("Response envelope too large")
                    return result
                except ValueError:
                    if limit == 1:
                        raise ApiError("response_too_large", "Event exceeds BLE response limit") from None
                    limit -= 1
        if op == "events.ack":
            seq = integer(request, "cursor", None, 0, 2**53 - 1)
            stream = self._uuid(request, "stream")
            try:
                return self.state.acknowledge(peer, seq, stream)
            except ValueError:
                raise ApiError("invalid_request", "Invalid event stream or cursor") from None
        if op == "control.execute":
            if not control_allowed:
                raise ApiError("control_denied", "Enable station control for this paired device on the PC")
            return self._control(request, peer)
        if op == "command.get":
            command_id = self._uuid(request, "command_id")
            try:
                return self.state.command(command_id, peer)
            except KeyError:
                raise ApiError("not_found", "Command not found") from None
        raise ApiError("unknown_operation", "Unknown operation")

    @staticmethod
    def _uuid(request, name):
        try:
            return str(uuid.UUID(request.get(name, "")))
        except (ValueError, TypeError, AttributeError):
            raise ApiError("invalid_request", f"{name} must be a UUID") from None

    def _bounded_page(self, request, rows):
        result = self._page(request, rows)
        while True:
            try:
                if len(json_bytes(result)) > MAX_JSON - 256:
                    raise ValueError("Response envelope too large")
                return result
            except ValueError:
                if len(result["items"]) <= 1:
                    raise ApiError("response_too_large", "Item exceeds BLE response limit") from None
                result["items"].pop()
                result["next_offset"] = request.get("offset", 0) + len(result["items"])

    def _publish_alert(self, request, peer):
        from .operations import AlertRecord, _ALERT_HISTORY
        from .protocol.alerts import alert_kind
        if request.keys() - {"id", "op", "token", "code", "note"}:
            raise ApiError("invalid_request", "Unsupported alert fields; forwarding is not enabled")
        token = self._uuid(request, "token")
        code = integer(request, "code", None, 1, 255)
        if alert_kind(code) is None:
            raise ApiError("invalid_request", "Unknown alert code; use alert.types")
        note = request.get("note", "")
        if not isinstance(note, str) or len(note) > 512 or "\x00" in note:
            raise ApiError("invalid_request", "note must contain at most 512 characters without NUL")
        source = self.runtime.config.callsign.strip().upper()
        digest = hashlib.sha256(json_bytes({"code": code, "note": note})).hexdigest()
        try:
            alert, duplicate = self.state.add_alert(code, note, source,
                {"network": "guard_mesh_ble", "device": peer.casefold()},
                token_key=peer.casefold() + ":" + token, digest=digest)
        except ValueError as exc:
            if str(exc) == "token_conflict":
                raise ApiError("token_conflict", "Token already belongs to another alert") from None
            raise
        if not duplicate:
            self.runtime.operations.alerts.insert(0, AlertRecord(code, note, "Guard Mesh", alert["created"],
                False, event_id=alert["alert_id"]))
            del self.runtime.operations.alerts[_ALERT_HISTORY:]
        return {"accepted": True, "alert_id": alert["alert_id"], "duplicate": duplicate,
                "delivery": "display", "forwarded": False}

    def _control(self, request, peer):
        from .guard_mesh_station import CONTROL_ACTIONS, ControlError, execute_control
        token = self._uuid(request, "token")
        action = request.get("action")
        if action not in CONTROL_ACTIONS:
            raise ApiError("unsupported_action", "Use an action from capabilities.get")
        radio_id = integer(request, "radio", None, 1, 2)
        digest = hashlib.sha256(json_bytes({key: value for key, value in request.items()
                                           if key not in ("id", "token")})).hexdigest()
        state = self.state  # Corrupt state is a storage error, never a busy gate.
        try:
            command, duplicate = state.begin_command(peer.casefold() + ":" + token,
                digest, action, radio_id, peer)
        except ValueError as exc:
            code = "token_conflict" if str(exc) == "token_conflict" else "busy"
            raise ApiError(code, "Token conflict or command history is full") from None
        if duplicate:
            return {**self.state.command_view(command), "duplicate": True}
        if action not in {"control.stop", "scanner.stop", "calibration.cancel"} and any(
                other is not command and other["radio"] == radio_id and other["state"] == "pending"
                for other in self.state.data["commands"].values()):
            return {**self.state.finish_command(command, error={"code": "busy",
                    "message": "Another remote command is still pending on this radio"}), "duplicate": False}
        try:
            result = execute_control(self.runtime, action, request)
        except ControlError as exc:
            return {**self.state.finish_command(command, error={"code": exc.code, "message": str(exc)}),
                    "duplicate": False}
        except Exception as exc:
            return {**self.state.finish_command(command, error={"code": "operation_failed", "message": str(exc)[:512]}),
                    "duplicate": False}
        return {**self.state.finish_command(command, result=result), "duplicate": False}

    def observe_results(self, radio_id, results):
        if self._state is None:
            return
        for result in results:
            for command in self.state.data["commands"].values():
                if (command["state"] == "pending" and command["radio"] == radio_id
                        and command.get("worker") == result.name):
                    if result.error:
                        self.state.finish_command(command, error={"code": "operation_failed",
                            "message": str(result.error)[:512]})
                    else:
                        self.state.finish_command(command, result={"state": "completed", "accepted": True})

    def tick(self):
        """Capture alerts on either radio even when the BLE device is offline."""
        from .operations import AlertRecord, _ALERT_HISTORY
        if not self._restored:
            for alert in self.state.alerts():
                if alert["origin"]["network"] == "guard_mesh_ble":
                    self.runtime.operations.alerts.append(AlertRecord(alert["code"], alert["note"],
                        "Guard Mesh", alert["created"], False, event_id=alert["alert_id"]))
            self.runtime.operations.alerts.sort(key=lambda record: record.received, reverse=True)
            del self.runtime.operations.alerts[_ALERT_HISTORY:]
            self._restored = True
        current = set()
        for radio_id, radio in enumerate(self.runtime.radio_coordinator.radios, 1):
            for record in tuple(getattr(radio, "alerts", ())):
                key = (record.source, record.received, radio_id)
                current.add(key)
                if getattr(record, "event_id", "") or key in self._observed_alerts:
                    continue
                if type(record.code) is not int or not 1 <= record.code <= 255:
                    continue  # Empty/malformed RF alerts must not poison durable history.
                _alert, duplicate = self.state.add_alert(record.code, record.note, record.source,
                    {"network": "guardian_rf", "local": record.mine},
                    received=record.received, rf_id=getattr(record, "message_id", None), radio=radio_id)
                if radio_id != 1 and not duplicate:
                    self.runtime.operations.alerts.append(record)
                    self.runtime.operations.alerts.sort(key=lambda item: item.received, reverse=True)
                    del self.runtime.operations.alerts[_ALERT_HISTORY:]
        self._observed_alerts = current
        for command in self.state.data["commands"].values():
            if command["state"] != "pending" or command["action"] != "calibration.start":
                continue
            radio = next((radio for radio in self.runtime.radio_coordinator.radios
                          if radio.radio_id == command["radio"]), None)
            if radio is None:
                self.state.finish_command(command, error={"code": "radio_unavailable", "message": "Radio removed"})
            else:
                state = radio.station_lab.state
                if state in {"complete", "completed", "cancelled", "rejected", "failed", "error"}:
                    error = ({"code": "operation_failed", "message": radio.station_lab.error[:512]}
                             if state in {"failed", "error", "rejected"} else None)
                    self.state.finish_command(command, result={"state": "completed"}, error=error)

    def _page(self, request, rows):
        offset = integer(request, "offset", 0, 0, 0xFFFFFFFF)
        limit = integer(request, "limit", 10, 1, 20)
        revision = hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False,
                                            allow_nan=False).encode()).hexdigest()[:16]
        if "revision" in request and request["revision"] != revision:
            raise ApiError("list_changed", "List changed; restart at offset 0")
        page = rows[offset:offset + limit]
        return {"items": page, "total": len(rows), "revision": revision,
                "next_offset": offset + len(page) if offset + len(page) < len(rows) else None}

    def _contacts(self, request):
        source = request.get("source", "all")
        if source not in ("all", "live", "saved"):
            raise ApiError("invalid_request", "source must be all, live or saved")
        rows = {}
        if source != "live":
            for route in self.runtime.routes:
                if route.source != "manual":
                    continue
                rows[route.destination] = {"callsign": route.destination, "live": False,
                                           "saved": True, "next_hop": route.preferred}
        if source != "saved":
            now = time.monotonic()
            for station in self.runtime.heard.active(now):
                row = rows.setdefault(station.callsign, {"callsign": station.callsign, "saved": False})
                row.update(live=True, grid=station.grid, frequency_hz=station.last_freq_hz,
                           live_next_hop=station.callsign, approved=True)
            for radio in self.runtime.radio_coordinator.radios:
                for route in radio.net.discovery.routes.routes(now):
                    row = rows.setdefault(route.destination, {"callsign": route.destination, "saved": False})
                    if not row.get("live"):
                        row.update(live=True, live_next_hop=route.next_hop, approved=route.approved)
        return self._page(request, [rows[key] for key in sorted(rows)])

    def _messages(self, request):
        folder = request.get("folder", "inbox")
        if folder not in ("inbox", "outbox", "sent", "draft", "transit"):
            raise ApiError("invalid_request", "Unknown folder")
        fields = ("msg_id", "source", "final_dest", "subject", "created", "status", "read", "priority")
        rows = [{key: meta.get(key) for key in fields}
                for meta in self.runtime.mailstore.list(folder)]
        rows.sort(key=lambda row: (row["created"] or 0, row["msg_id"]), reverse=True)
        # Bound individual metadata too; full subject is available in message.get.
        for row in rows:
            row["subject"] = str(row["subject"] or "")[:160]
        return self._page(request, rows)

    def _message(self, request):
        msg_id = integer(request, "msg_id", None, 0, 0xFFFFFFFF)
        offset = integer(request, "offset", 0, 0, 0xFFFFFFFF)
        limit = integer(request, "limit", 512, 1, 1024)
        value = self.runtime.mailstore.get_text(msg_id)
        if value is None:
            raise ApiError("not_found", "Message not found")
        meta, text = value
        revision = hashlib.sha256((str(meta.get("subject", "")) + "\x00" + text).encode("utf-8")).hexdigest()[:16]
        if "revision" in request and request["revision"] != revision:
            raise ApiError("message_changed", "Message changed; restart at offset 0")
        return {"msg_id": msg_id, "source": meta["source"], "final_dest": meta["final_dest"],
                "subject": str(meta.get("subject", ""))[:256], "body": text[offset:offset + limit],
                "offset": offset, "total_chars": len(text), "revision": revision,
                "next_offset": offset + limit if offset + limit < len(text) else None}

    def _queue(self, request, peer):
        from .message import Folder, MailMessage, Status
        allowed = {"id", "op", "token", "to", "subject", "body", "priority"}
        if request.keys() - allowed:
            raise ApiError("invalid_request", "Unsupported message fields")
        requested = request.get("to")
        destination = normalize_address(requested, allow_group=True) if isinstance(requested, str) else ""
        subject, body = request.get("subject", ""), request.get("body")
        if not destination:
            raise ApiError("invalid_request", "to must be a 1..16 character callsign or group")
        if not isinstance(subject, str) or len(subject) > 256 or "\x00" in subject:
            raise ApiError("invalid_request", "subject must contain at most 256 characters")
        if not isinstance(body, str) or not body.strip() or len(body) > 4096 or "\x00" in body:
            raise ApiError("invalid_request", "body must contain 1..4096 characters")
        priority = integer(request, "priority", 0, 0, 3)
        try:
            token = str(uuid.UUID(request.get("token", "")))
        except (ValueError, TypeError, AttributeError):
            raise ApiError("invalid_request", "token must be a UUID") from None
        source = self.runtime.config.callsign.strip().upper()
        if not source or source == "NOCALL":
            raise ApiError("station_not_configured", "Configure the Guardian station callsign first")
        normalized = {"to": destination, "subject": subject, "body": body, "priority": priority}
        digest = hashlib.sha256(json_bytes(normalized)).hexdigest()
        message = MailMessage(msg_id=0, source=source, final_dest=normalized["to"], subject=subject,
                              body=body, priority=priority, created=time.time(), hops=[source],
                              folder=Folder.OUTBOX, status=Status.QUEUED)
        try:
            msg_id, duplicate = self.runtime.mailstore.queue_remote_text(
                message, peer.casefold() + ":" + token, digest)
        except ValueError:
            raise ApiError("token_conflict", "Token already belongs to different message content") from None
        return {"msg_id": msg_id, "accepted": True, "duplicate": duplicate}
