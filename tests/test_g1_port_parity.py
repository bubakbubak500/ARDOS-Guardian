"""SC-FTN compatibility with independently captured reference frames and audio."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from guardian.ofdm import BENCH
from guardian.ofdm.adaptation import AdaptationConfig, LinkAdaptationController
from guardian.ofdm.automatic import automatic_g2_policy
from guardian.ofdm.channel import Channel, ChannelSpec
from guardian.ofdm.coding import FEC_SPECS, FecProfile, decode_soft, encode_bits
from guardian.ofdm.config import sc_mcs
from guardian.ofdm.framing import AckBitmap, OfdmFrameType, PhyHeader, SubBlock
from guardian.ofdm.link import BurstTxState, OfdmLink, RxBurstState
from guardian.ofdm.metrics import LinkMetrics
from guardian.waveforms.config import SC_FTN_2K7, profile_for
from guardian.waveforms.framing import ExperimentalBurstCodec


FIXTURES = Path(__file__).parent / "fixtures" / "sc_ftn"
REFERENCE = json.loads((FIXTURES / "reference.json").read_text(encoding="utf-8"))
WIDTHS = ("1K2", "2K7", "4K5", "5K", "10K", "20K")


def _assert_audio(key: str, actual: np.ndarray) -> None:
    # SIMD and math libraries can round the last bits differently across platforms.
    with np.load(FIXTURES / "audio.npz", allow_pickle=False) as audio:
        np.testing.assert_allclose(actual, audio[key], rtol=0, atol=1e-12, equal_nan=False)


@pytest.mark.parametrize("width", WIDTHS)
def test_sc_policy_inventory(width: str) -> None:
    """Check all four radio choices, including the deliberate capacity changes."""
    reference = REFERENCE["profiles"][width]
    profile = profile_for("sc_ftn", width).describe()
    profile["occupied_band_hz"] = list(profile["occupied_band_hz"])
    assert profile == reference["profile"]
    cases = (("generic", ""), ("guardian_k5", ""),
             ("generic", "UV-K5"), ("generic", "UV-K61"))
    wide = width in ("10K", "20K")
    for (backend, model), row in zip(cases, reference["policies"], strict=True):
        assert (backend, model) == (row["backend"], row["model"])
        policy = automatic_g2_policy(
            "sc_ftn", width, radio_backend=backend, radio_model=model,
        )
        expected = dict(row, initial_mcs=1, maximum_mcs=19, initial_fec=5,
                        initial_burst_bytes=2048 if wide else 512,
                        minimum_burst_bytes=2048 if wide else 512,
                        arq_block_bytes=2048 if wide else 256,
                        rapid_acquisition=True, clean_bursts_to_upgrade=1,
                        maximum_retries=1, rescue_mcs=0)
        if width == "2K7" and backend == "generic" and model != "UV-K5":
            expected["maximum_train_seconds"] = 18.0
        for key, value in expected.items():
            if key not in ("backend", "model"):
                assert getattr(policy, key) == value, (backend, model, key)


def test_sc_wire_fec_and_audio_lengths() -> None:
    """Keep the wire format, FEC and every clean audio sample compatible."""
    rng = np.random.default_rng(0x5C)
    raw_bits = rng.integers(0, 2, 512 * 8, dtype=np.int8)
    fec_rows = []
    for spec in FEC_SPECS:
        coded = encode_bits(raw_bits, spec.profile)
        decoded = decode_soft((2.0 * coded - 1.0) * 20.0, 512, spec.profile)
        fec_rows.append({
            "profile": int(spec.profile),
            "family": spec.family,
            "encoded_bits": len(coded),
            "sha256": hashlib.sha256(np.asarray(coded, dtype=np.int8).tobytes()).hexdigest(),
            "round_trip": bool(np.array_equal(decoded[:len(raw_bits)], raw_bits)),
        })

    header = PhyHeader(
        OfdmFrameType.DATA, 0x10203040, block_seq=7, block_count=9,
        mcs=17, fec=6, payload_len=51, subblock_count=2,
        retransmission=True, version=2,
    )
    encoded_header = header.encode()
    decoded_header = PhyHeader.decode(encoded_header, mcs_lookup=sc_mcs)
    header_row = {
        "wire": encoded_header.hex(),
        "version": decoded_header.version,
        "frame_type": int(decoded_header.frame_type),
        "msg_id": decoded_header.msg_id,
        "block_seq": decoded_header.block_seq,
        "block_count": decoded_header.block_count,
        "mcs": decoded_header.mcs,
        "fec": int(decoded_header.fec),
        "payload_len": decoded_header.payload_len,
        "subblock_count": decoded_header.subblock_count,
        "retransmission": decoded_header.retransmission,
    }
    ack = AckBitmap(130, frozenset({0, 1, 63, 64, 129}),
                    remote_snr_db=12.25, remote_evm_rms=0.135)
    ack_decoded = AckBitmap.decode(ack.encode_compact())
    ack_row = {
        "wire": ack.encode_compact().hex(),
        "total_blocks": ack_decoded.total_blocks,
        "received": sorted(ack_decoded.received),
        "remote_snr_db": ack_decoded.remote_snr_db,
        "remote_evm_rms": round(ack_decoded.remote_evm_rms or 0.0, 6),
    }

    blocks = [SubBlock(4, bytes(range(32))), SubBlock(6, bytes(range(31, 50)))]
    bursts = []
    for width in WIDTHS:
        profile = profile_for("sc_ftn", width)
        burst = ExperimentalBurstCodec.build_burst(profile, header, blocks=blocks)
        _assert_audio(width, burst)
        decoded = ExperimentalBurstCodec.decode_burst(profile, burst)
        bursts.append({
            "width": width,
            "samples": len(burst),
            "expected_samples": ExperimentalBurstCodec.burst_samples(
                profile, header, [len(item.payload) for item in blocks],
            ),
            "ok": bool(decoded.ok),
            "block_order": list(decoded.block_order),
            "payload_sha256": hashlib.sha256(
                b"".join(decoded.blocks[index] for index in decoded.block_order)
            ).hexdigest() if decoded.ok else "",
            "error": decoded.metrics.error,
        })
    assert {"fec": fec_rows, "header": header_row, "ack": ack_row,
            "bursts": bursts} == REFERENCE["wire"]
    assert all(row["ok"] and row["samples"] == row["expected_samples"] for row in bursts)


def test_sc_2k7_long_clock_tracking() -> None:
    """A long burst survives seeded noise, CFO and a sample-clock offset."""
    profile = profile_for("sc_ftn", "2K7")
    payload = np.random.default_rng(0x2A7).integers(
        0, 256, 4096, dtype=np.uint8,
    ).tobytes()
    blocks = [SubBlock(index, payload[index * 256:(index + 1) * 256])
              for index in range(16)]
    header = PhyHeader(
        OfdmFrameType.DATA, 0x2A7, block_count=16, block_seq=3, mcs=1,
        fec=FecProfile.FEC_1_2, payload_len=len(payload),
        subblock_count=len(blocks), version=3,
    )
    waveform = ExperimentalBurstCodec.build_burst(profile, header, blocks=blocks)
    aired = Channel(profile, ChannelSpec(
        snr_db=22.0, freq_offset_hz=2.0, phase_offset=0.2,
        ppm=40.0, trailing=1000,
    ), seed=0x2A7)(waveform)
    decoded = ExperimentalBurstCodec.decode_burst(profile, aired)
    metrics = decoded.metrics
    expected = REFERENCE["2k7"]
    assert decoded.ok and expected["ok"]
    assert len(waveform) == expected["waveform_samples"]
    assert len(aired) == expected["aired_samples"]
    assert list(decoded.block_order) == expected["block_order"]
    recovered = b"".join(decoded.blocks[i] for i in decoded.block_order)
    assert recovered == payload
    assert hashlib.sha256(recovered).hexdigest() == expected["payload_sha256"]
    assert metrics.sample_clock_ppm == pytest.approx(expected["sample_clock_ppm"], abs=1e-3)
    assert metrics.cfo_hz == pytest.approx(expected["cfo_hz"], abs=1e-3)


def test_sc_arq_adaptation_history_and_block_retention() -> None:
    """DATA/ACK/POLL feedback keeps rescue and held blocks stable."""
    controller = LinkAdaptationController(AdaptationConfig(), mcs_index=3)
    history = []
    for _ in range(3):
        controller.report_burst(
            sent_blocks=4, acked_blocks=4, unique_bytes=2048,
            elapsed_seconds=10.0, remote_snr_db=14.0, remote_evm_rms=0.12,
        )
        history.append([int(controller.profile.fec), controller.profile.burst_bytes])
    for _ in range(3):
        controller.report_burst(sent_blocks=4, acked_blocks=4,
                                unique_bytes=2048, elapsed_seconds=9.0)
        history.append([int(controller.profile.fec), controller.profile.burst_bytes])
    controller.report_burst(sent_blocks=8, acked_blocks=7,
                            retransmitted_bytes=512, unique_bytes=3584,
                            elapsed_seconds=12.0)
    history.append([int(controller.profile.fec), controller.profile.burst_bytes])
    retry_fec = [int(controller.fec_for_retry(index)) for index in range(5)]

    link = OfdmLink(BENCH, None, mcs_index=3, max_train_seconds=60.0,
                    rescue_after_attempt=2, rescue_mcs_index=0,
                    controller=LinkAdaptationController(
                        AdaptationConfig(modern_ldpc=True), mcs_index=3,
                    ))
    rescue = [[int(link._fec_for_attempt(index)), link._mcs_for_attempt(index)]
              for index in range(4)]
    state = BurstTxState(
        msg_id=0x958, burst_id=4, total_blocks=5,
        blocks={index: bytes([index]) * 512 for index in range(5)},
        pending=set(range(5)), retry_count={index: 0 for index in range(5)},
    )
    first_header = link._window_data_header(
        state, [0, 1], FecProfile.FEC_1_2, retransmission=True,
    )
    link.max_train_seconds = link._burst_duration(
        first_header, [512, 512]
    ) + 1e-6
    batches = link._bounded_window_batches(
        state, list(range(5)), FecProfile.FEC_1_2, retransmission=True,
    )

    # The receiver has already retained blocks 0 and 2. A DATA report and a POLL
    # for the same window repeat that state; a different POLL cannot reuse stale
    # quality measurements. This is the compact ACK path used during rescue.
    receiver = OfdmLink(BENCH, None)
    rx_state = RxBurstState(0x958, 4, blocks={0: b"x", 2: b"z"}, train_seen=True)
    replies = []

    def build(header, payload=b"", **_kwargs):
        replies.append((header.frame_type.name, AckBitmap.decode(payload)))
        return np.ones(1)

    receiver._build_burst = build
    receiver._transmit = lambda *args, **kwargs: None
    receiver._guard_peer_receiver = lambda: None
    data = PhyHeader(OfdmFrameType.DATA, 0x958, block_seq=7, block_count=4)
    poll = PhyHeader(OfdmFrameType.POLL, 0x958, block_seq=7, block_count=4)
    receiver._answer_bitmap(OfdmFrameType.ACK, data, rx_state,
                            LinkMetrics(residual_snr_db=12, evm_rms=0.2))
    receiver._answer_bitmap(OfdmFrameType.ACK, poll, rx_state,
                            LinkMetrics(residual_snr_db=25, evm_rms=0.01))
    receiver._answer_bitmap(OfdmFrameType.ACK,
                            PhyHeader(OfdmFrameType.POLL, 0x958,
                                      block_seq=8, block_count=4),
                            rx_state, LinkMetrics(residual_snr_db=25, evm_rms=0.01))
    reply_summary = [
        [kind, sorted(item.received), item.remote_snr_db,
         round(item.remote_evm_rms or 0.0, 3)]
        for kind, item in replies
    ]
    assert {
        "adaptation": history,
        "retry_fec": retry_fec,
        "rescue": rescue,
        "batches": batches,
        "reply_history": reply_summary,
        "held_blocks": sorted(rx_state.blocks),
    } == REFERENCE["arq"]


def test_sc_audio_matches_reference_frame() -> None:
    payload = bytes(range(64))
    header = PhyHeader(
        OfdmFrameType.DATA,
        0xA24,
        mcs=5,
        fec=FecProfile.LDPC_1_2,
        payload_len=len(payload),
        subblock_count=1,
    )
    codec = ExperimentalBurstCodec()
    waveform = codec.build_burst(SC_FTN_2K7, header, blocks=[SubBlock(0, payload)])
    local_decoded = codec.decode_burst(SC_FTN_2K7, waveform)
    expected = REFERENCE["frame"]
    assert header.encode().hex() == expected["header"]
    _assert_audio("frame", waveform)
    assert local_decoded.ok
    assert local_decoded.payload == bytes.fromhex(expected["payload"]) == payload
