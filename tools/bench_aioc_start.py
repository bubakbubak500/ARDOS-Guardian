"""Compare SC-FTN start levels on a simulated 2K7 path. Never opens audio or PTT.

Run with python -m tools.bench_aioc_start. The distortion is only applied to
forward data. The return ACK path is clean. Airtime is the sum of generated
waveform lengths in both directions, excluding idle and processing time.
"""
import json
import threading

import numpy as np

from guardian.config import AIOC_INITIAL_DRIVE
from guardian.ofdm.channel import ChannelSpec
from guardian.ofdm.link import simulated_pair
from guardian.payload.ofdm_vhf import OfdmVhfBackend


def measure(scale: float, gain: float) -> dict:
    tx = OfdmVhfBackend(g2_tx_scale=scale)
    rx = OfdmVhfBackend()
    forward, reverse = simulated_pair(tx.profile, ChannelSpec(snr_db=None), seed=47)
    sender = tx._make_link(forward)
    receiver = rx._make_link(reverse)
    sender.ptt_turnaround = receiver.ptt_turnaround = 0.01
    rng = np.random.default_rng(42)
    payload = rng.integers(0, 256, 24 * 1024, dtype=np.uint8).tobytes()
    observations = []

    def distort(_index, samples):
        raw = samples * gain * tx.tx_scale
        observations.append({
            "mcs": sender.mcs_index,
            "clipped_percent": round(100 * float(np.mean(np.abs(raw) >= 1)), 3),
        })
        return np.clip(raw, -1, 1) + rng.normal(0, 0.0008, len(raw))

    forward.damage = distort
    received = []

    def listen():
        received.append(receiver.receive_message(177))

    peer = threading.Thread(target=listen, daemon=True)
    peer.start()
    success = sender.send_message(177, payload)
    peer.join(timeout=8)
    seconds = (forward.samples_sent + reverse.samples_sent) / tx.profile.sample_rate
    return {
        "gain": gain, "drive": scale, "bytes": len(payload),
        "delivered": success and received == [payload],
        "waveform_seconds": round(seconds, 2),
        "forward_bursts": observations,
    }


if __name__ == "__main__":
    results = [measure(scale, gain) for gain in (14.0, 1.0)
               for scale in (AIOC_INITIAL_DRIVE, 1.0)]
    print(json.dumps(results, indent=2))
    if not all(row["delivered"] for row in results):
        raise SystemExit(1)
