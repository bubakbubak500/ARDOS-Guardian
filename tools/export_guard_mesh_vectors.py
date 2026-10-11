"""Export deterministic BLE v3 firmware fixtures, without station/hardware IO.

Run from the repository root: python -m tools.export_guard_mesh_vectors
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from guardian.guard_mesh import (EVENT_UUID, PROTOCOL_V3, REQUEST_UUID,
                                RESPONSE_UUID, GuardianStatus)
from guardian.guard_mesh_rpc import Assembler, fragments


def vectors():
    alert_id = "44444444-4444-4444-8444-444444444444"
    command_id = "22222222-2222-4222-8222-222222222222"
    stream = "55555555-5555-4555-8555-555555555555"
    alert = {"alert_id": alert_id, "code": 2, "note": "Cvičení: bod A.",
             "source": "OK7PS", "origin": {"network": "guardian_rf", "local": False},
             "created": 1791712800.0, "radio": 1, "rf_id": 123,
             "forwarded": False, "seen": False}
    samples = [
        ("request-capabilities", REQUEST_UUID, 1, {"id": "cap1", "op": "capabilities.get"}),
        ("request-station", REQUEST_UUID, 2, {"id": "s1", "op": "station.get"}),
        ("request-alert-publish", REQUEST_UUID, 3,
         {"id": "a1", "op": "alert.publish", "token": "33333333-3333-4333-8333-333333333333",
          "code": 2, "note": "Cvičení: potřeba pomoci, bod A."}),
        ("response-alert-publish", RESPONSE_UUID, 3,
         {"id": "a1", "ok": True, "result": {"accepted": True, "alert_id": alert_id,
          "duplicate": False, "delivery": "display", "forwarded": False}}),
        ("request-radio-connect", REQUEST_UUID, 4,
         {"id": "c1", "op": "control.execute", "token": "11111111-1111-4111-8111-111111111111",
          "radio": 1, "action": "radio.connect"}),
        ("response-radio-pending", RESPONSE_UUID, 4,
         {"id": "c1", "ok": True, "result": {"command_id": command_id, "action": "radio.connect",
          "radio": 1, "accepted": True, "state": "pending", "worker": "radio-control",
          "duplicate": False, "created": 1791712800.0}}),
        # ID 4 intentionally also occurs on Response: separate assemblers.
        ("event-alert-created", EVENT_UUID, 4,
         {"stream": stream, "history_truncated": False, "seq": 1,
          "event_id": "66666666-6666-4666-8666-666666666666", "type": "alert.created",
          "created": 1791712800.0, "data": alert}),
        ("request-event-ack", REQUEST_UUID, 5,
         {"id": "e1", "op": "events.ack", "stream": stream, "cursor": 1}),
        ("request-event-recovery", REQUEST_UUID, 6,
         {"id": "e2", "op": "events.list", "stream": stream, "after": 1, "limit": 10}),
        ("response-control-denied", RESPONSE_UUID, 7,
         {"id": "c3", "ok": False, "error": {"code": "control_denied",
          "message": "Enable station control for this paired device on the PC"}}),
    ]
    transfers = []
    for name, characteristic, transfer_id, value in samples:
        packets = list(fragments(value, transfer_id))
        assembler = Assembler()
        decoded = None
        for packet in packets:
            decoded = assembler.feed(packet, now=0)
        assert decoded == (transfer_id, value)
        transfers.append({"name": name, "characteristic": characteristic,
                          "transfer_id": transfer_id, "json": value,
                          "fragments_hex": [packet.hex(" ") for packet in packets]})
    status = GuardianStatus(tx=True, rx=True, inbox=5, unread=2, outbox=1, tx_percent=72)
    return {"guardian_version": "1.1.25", "api_version": 3,
            "protocol_hex": PROTOCOL_V3.hex(" "),
            "status_v1_hex": status.encode(7).hex(" "),
            "progress_v2_hex": status.encode_progress(7).hex(" "),
            "framing": {"header": "<BBH", "max_packet_bytes": 20,
                        "payload_bytes": 16, "max_json_bytes": 32768},
            "transfers": transfers}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path,
                        default=Path(__file__).resolve().parents[1] / "docs" / "guard_mesh_ble_v3_vectors.json")
    args = parser.parse_args()
    args.output.write_text(json.dumps(vectors(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    main()
