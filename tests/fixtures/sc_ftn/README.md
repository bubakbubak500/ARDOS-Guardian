# SC-FTN compatibility fixtures

The reference data came from Guardian G2 2.4.8, commit
`685f2fd004b361aecaf11d8ad2ade5117ca46051`. It was captured in a separate
process and checked against the original parity tests before their migration.
The current test suite uses only this repository. A missing fixture fails the
suite. No checkout, network access, radio or local audit directory is required.

Run `python -m pytest tests/test_g1_port_parity.py tests/test_sc_port_core.py tests/test_guardian_uart_radio.py tests/test_radio_independent_recovery.py`.

* `reference.json` contains the six profile descriptions, four radio choices
  per profile, FEC outputs, PHY and ACK bytes, burst lengths, payload checksums,
  clock recovery measurements and ARQ history. The tests specify intentional
  changes to the current capacity policy separately.
* `audio.npz` holds seven mono float64 arrays at 48 kHz. Keys `1K2` through
  `20K` use the two-block frame with message ID `0x10203040`. Key `frame` is
  the 64-byte 2K7 frame with ID `0xA24`. The test compares every sample with
  absolute tolerance 1e-12 to allow floating-point differences between CPUs.
* The radio and recovery tests originated in the same revision. Pytest runs
  them directly with this project's drivers and simulated ports and streams.

Keep these vectors independent of the implementation under test. For a deliberate
protocol revision, record the inputs, the independent source revision and the
expected change alongside the new vectors. Never regenerate expected values
from a failing test's output.
