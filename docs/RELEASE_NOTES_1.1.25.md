# Guardian 1.1.25 — Guard Mesh API v3, Windows and Linux

This release extends Guardian's PC-side Guard Mesh BLE API with detailed station status, permission-controlled operations and bidirectional alerts. Existing v1/v2 devices remain supported. Guard Mesh firmware is maintained separately and was not modified in this release.

## Downloads

- **Windows x64:** use `Guardian-1.1.25-setup-win-x64.exe`, or extract the complete `Guardian-1.1.25-win-x64.zip` portable package.
- **Linux x64:** extract the complete `Guardian-1.1.25-linux-x64.tar.gz` archive and run `./Guardian/Guardian`. This build requires **glibc 2.36 or newer**, standard Qt/PortAudio system libraries and BlueZ/D-Bus for BLE. Python, Qt, native SC-FTN and ARDOP are bundled. VARA and Hamlib are external components.
- SHA-256 checksums and platform-specific update manifests are included as release assets. Linux updates download and verify the archive, then offer the download folder and manual extraction instructions.

For ARDOS CZ on Linux, install and unlock a desktop Secret Service provider such as GNOME Keyring. Device credentials use that provider; Windows continues to use Credential Manager.

## Guard Mesh API v3

- Detailed state for both radios: frequency, mode, PTT, modem connection/readiness, control channel, transfers, scanner, AutoTune, mailbox and server. Unverified native-modem readiness is reported as `null`.
- Operational commands target an explicit radio and use Guardian's existing busy/PTT checks. Available operations include connection, control start/stop, beacon, scanner, calibration, tuning and saved profile selection. Control is disabled by default and must be enabled on the PC for the paired device.
- Emergency and operational alerts travel in either direction between Guardian and a BLE display. Persistent IDs, deduplication and read acknowledgements prepare the interface for future forwarding. **New alerts are display-only in this release; they are not automatically forwarded over RF or MeshCore/LoRa.**
- A dedicated Event Write characteristic lets the PC write events to the firmware's GATT server. Persistent history supports replay after disconnects. Command tokens prevent duplicate execution; interrupted commands become `unknown` after restart and are not automatically retried.

The firmware integration contract includes UUIDs, message formats, limits, examples and reference fragments:

- [Guard Mesh BLE API v3 specification (Czech)](https://github.com/bubakbubak500/ARDOS-Guardian/blob/v1.1.25/docs/GUARD_MESH_BLE_V3_CS.md)
- [Reference JSON and hexadecimal fragments](https://github.com/bubakbubak500/ARDOS-Guardian/blob/v1.1.25/docs/guard_mesh_ble_v3_vectors.json)

Both packages include these files in their `docs` directory.

## Packaging and compatibility

- Adds a native Linux build script, CI workflow and frozen-package checks.
- Restores Linux-specific update selection and desktop credential storage.
- Includes Zopfli's Windows DLL dependencies.
- Supports lossless JPEG XL reconstruction with Linux libjxl 0.7 and Windows libjxl 0.12, retaining exact-byte and SHA-256 verification.

## Validation

The full Linux test suite passed with 1,228 tests and 13 existing skips before the final platform fixes. Targeted Windows and Linux regressions cover BLE v1/v2/v3, station controls, persistent alerts and command recovery, platform-specific updates, credential storage, Qt and packaging.

Both frozen packages were checked for Qt/BLE backend imports, JPEG XL/Zopfli/XZ, native ARDOP and two isolated Production LAB processes without RF. Linux additionally checks the packaged Secret Service backend by importing it without accessing a credential store.

These checks use simulated drivers and isolated profiles. Physical BLE interoperability and radio commands with the new v3 firmware require hardware validation after the firmware is implemented separately.
