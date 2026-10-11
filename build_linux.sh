#!/usr/bin/env bash
# Native Linux x64 build; never cross-freeze a Windows Python installation.
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: bash build_linux.sh [--skip-tests]

Prerequisites (Ubuntu 22.04 or newer, x86_64):
  Python >=3.11 with `python -m pip install -e '.[dev]'`
  build-essential, git, tar, gzip, libjxl-tools, libportaudio2, libdbus-1-3,
  libgl1, libegl1, libopengl0, libxkbcommon0, libxkbcommon-x11-0,
  libxcb-cursor0, libxcb-icccm4, libxcb-image0, libxcb-keysyms1,
  libxcb-render-util0, libxcb-randr0, libxcb-shape0, libxcb-xfixes0

GUARDIAN_BUILD_PYTHON selects a Python executable (default .venv/bin/python,
then python3). CC selects the C11 compiler. GUARDIAN_CJXL/GUARDIAN_DJXL
select exact executable paths named cjxl/djxl (default tools on PATH).
GUARDIAN_JPEGXL_LICENSE selects their licence notices (default Ubuntu
libjxl-tools copyright). SOURCE_DATE_EPOCH fixes archive timestamps (default
Git commit time); tar/gzip metadata is deterministic for identical contents.

The frozen Qt, compression, native ARDOP, and LAB CLI/parity smoke tests always
run, including with --skip-tests. They do not open radio/audio/BLE hardware.
Output: release/Guardian-VERSION-linux-x64.tar.gz and its SHA-256 file.
Runtime: Linux x64 with glibc >= the build host's version, the Qt/PortAudio
system libraries above, and a graphical desktop. BLE needs BlueZ/D-Bus and
normal Bluetooth permissions. VARA is an external optional modem.
EOF
}

skip_tests=false
for argument in "$@"; do
    case "$argument" in
        --skip-tests) skip_tests=true ;;
        --help|-h) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd -- "$root"
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
    echo 'Build on a native Linux x86_64 host.' >&2
    exit 1
fi
python=${GUARDIAN_BUILD_PYTHON:-}
if [[ -z $python && -x .venv/bin/python ]]; then python=$root/.venv/bin/python; fi
python=${python:-python3}
for command in "$python" git tar gzip; do
    if ! command -v -- "$command" >/dev/null; then
        echo "Missing prerequisite: $command (see --help)." >&2
        exit 1
    fi
done
export PYTHONPATH="$root${PYTHONPATH:+:$PYTHONPATH}"
export LC_ALL=C
export TZ=UTC
export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-$(git log -1 --format=%ct)}
if [[ ! $SOURCE_DATE_EPOCH =~ ^[0-9]+$ ]]; then
    echo 'SOURCE_DATE_EPOCH must be a nonnegative integer.' >&2
    exit 1
fi
export PYTHONHASHSEED=0
"$python" -c 'import sys; assert sys.version_info >= (3, 11), "Python >=3.11 required"; import PyInstaller, PySide6, sounddevice, bleak, zopfli'
for tool in CJXL DJXL; do
    variable=GUARDIAN_$tool
    path=${!variable:-}
    if [[ -z $path ]]; then path=$(command -v "${tool,,}" || true); fi
    if [[ ! -f $path || ! -x $path || ${path##*/} != "${tool,,}" ]]; then
        echo "Set $variable to an executable ${tool,,}, or install libjxl-tools." >&2
        exit 1
    fi
    # Resolve relative overrides before PyInstaller changes its working paths.
    path=$("$python" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).absolute())' "$path")
    export "$variable=$path"
done
mkdir -p .build-temp build release
export TMPDIR=$root/.build-temp
export QT_QPA_PLATFORM=offscreen
"$python" tools/build_ardop.py
if [[ ! -f native/ardop/bin/libguardian_ardop.so ]]; then
    echo 'Native ARDOP build did not produce libguardian_ardop.so.' >&2
    exit 1
fi
if [[ $skip_tests == false ]]; then
    "$python" -m pytest -p no:cacheprovider
fi
"$python" tools/write_build_identity.py
"$python" -m PyInstaller --noconfirm --clean --distpath dist/linux --workpath build/linux Guardian.spec
executable=$root/dist/linux/Guardian/Guardian
if [[ ! -x $executable ]]; then
    echo 'PyInstaller did not produce the Guardian Linux executable.' >&2
    exit 1
fi
mkdir -p dist/linux/Guardian/maps
cp installer/MAPS_README.txt dist/linux/Guardian/maps/README.txt
mkdir -p dist/linux/Guardian/docs
for document in GUARD_MESH_BLE_V1_CS.md GUARD_MESH_BLE_V2_CS.md \
                GUARD_MESH_BLE_V3_CS.md guard_mesh_ble_v3_vectors.json; do
    cp "docs/$document" dist/linux/Guardian/docs/
done
"$python" - <<'PY'
from pathlib import Path
import platform
from guardian import __version__
libc, minimum = platform.libc_ver()
Path("dist/linux/Guardian/README-Linux.txt").write_text(
    f"Guardian {__version__} for Linux x64\n\n"
    "Extract the complete Guardian directory, then run ./Guardian from it.\n"
    "Keep _internal next to the executable. No system Python is required.\n"
    f"Requires Linux x64, {libc} >= {minimum}, and a graphical desktop.\n"
    "Qt/PortAudio system libraries are required; see build_linux.sh --help\n"
    "in the source repository for the Ubuntu package list.\n"
    "Guard Mesh BLE uses BlueZ/D-Bus and your normal Bluetooth permissions.\n"
    "Radio serial ports require your normal serial-device permissions.\n"
    "Station state is stored in ~/.guardian unless GUARDIAN_STATE_DIR is set.\n"
    "VARA is an optional external modem. ARDOP and SC-FTN are included.\n"
    "ARDOS CZ credentials require an unlocked desktop Secret Service provider\n"
    "such as GNOME Keyring. Updates verify archives for manual extraction.\n",
    encoding="utf-8",
)
PY
"$python" tools/test_frozen_linux.py --executable "$executable"
version=$("$python" -c 'from guardian import __version__; print(__version__)')
if [[ ! $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo 'Guardian version must use major.minor.patch format.' >&2
    exit 1
fi
archive=release/Guardian-$version-linux-x64.tar.gz
# Stable ownership, ordering, timestamps, and gzip header; no source/temp files.
tar --sort=name --format=gnu --mtime="@$SOURCE_DATE_EPOCH" \
    --owner=0 --group=0 --numeric-owner -C dist/linux -cf - Guardian | gzip -n > "$archive"
"$python" - "$archive" <<'PY'
from pathlib import Path
import hashlib
import sys
path = Path(sys.argv[1])
with path.open("rb") as stream:
    digest = hashlib.file_digest(stream, "sha256").hexdigest()
path.with_suffix(path.suffix + ".sha256").write_text(
    f"{digest}  {path.name}\n", encoding="ascii"
)
print(f"Build complete: {path}\nSHA-256: {digest}")
PY
