"""Hardware failure must not be reported as a successful audio transmission."""

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from guardian.modem.audio import AudioControlTransport, transmit_waveform
from guardian.operations import Operations
from guardian.protocol import ControlFrame, FrameType


@pytest.mark.parametrize("edge", [True, False])
def test_keying_failure_always_closes_the_audio_stream(edge) -> None:
    events = []

    class Stream:
        def start(self):
            events.append("start")

        def write(self, samples):
            events.append("write")

        def stop(self, **kwargs):
            events.append("stop")

        def close(self):
            events.append("close")

    def ptt(enabled):
        events.append(enabled)
        if enabled == edge:
            raise OSError("interface disconnected")

    with pytest.raises(OSError, match="disconnected"):
        transmit_waveform(SimpleNamespace(OutputStream=lambda **kw: Stream()),
                          np.zeros(32), device=0, sample_rate=48000, ptt=ptt,
                          lead_seconds=0, tail_seconds=0, guard_seconds=0)
    assert events[-1] == "close"
    assert events.index("stop") < len(events) - 1
    if edge:
        assert "write" not in events


@pytest.mark.parametrize("drain_fails", [False, True])
def test_audio_is_drained_while_keyed_and_drain_failure_still_unkeys(drain_fails) -> None:
    events = []

    class Stream:
        def start(self):
            pass

        def write(self, samples):
            events.append("write")

        def stop(self, *, ignore_errors):
            assert ignore_errors is False
            events.append("drain")
            assert events[-2] == "write"
            if drain_fails:
                raise OSError("drain failed")

        def close(self):
            events.append("close")

    def run():
        transmit_waveform(SimpleNamespace(OutputStream=lambda **kw: Stream()),
                          np.ones(32), device=0, sample_rate=48000,
                          ptt=events.append, lead_seconds=0, tail_seconds=0,
                          guard_seconds=0)

    if drain_fails:
        with pytest.raises(OSError, match="drain failed"):
            run()
    else:
        run()
    assert events == [True, "write", "drain", False, "close"]


def test_operations_propagates_a_rejected_ptt_to_the_transmitter() -> None:
    operation = Operations.__new__(Operations)
    operation._radio_lock = threading.RLock()

    def reject(enabled):
        raise OSError("PTT refused")

    operation.radio = SimpleNamespace(set_ptt=reject)
    logs = []
    operation._log = lambda message, *args, **kw: logs.append(message)
    with pytest.raises(OSError, match="PTT refused"):
        operation._radio_ptt(True)
    assert logs == ["PTT error: PTT refused"]


def test_failed_control_send_is_not_a_successful_flush_and_can_be_retried() -> None:
    logs = []
    transport = AudioControlTransport(on_log=logs.append)

    def failed(frame):
        raise OSError("PTT refused")

    transport._tx = failed
    frame = ControlFrame(FrameType.BEACON, "TEST")
    transport.send(frame)
    assert transport.wait_tx_idle(2) is False
    assert logs == ["Audio TX failed: PTT refused"]
    delivered = []
    transport._tx = delivered.append
    transport.send(frame)
    assert transport.wait_tx_idle(2) is True
    assert delivered == [frame]
