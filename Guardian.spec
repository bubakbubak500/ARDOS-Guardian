# -*- mode: python ; coding: utf-8 -*-
"""Portable PyInstaller definition for the Guardian Windows/Linux application.

The optional compression and Core Audio paths are packaged explicitly.  This
keeps the G1 application identity and data directory while avoiding the G2
Companion/hotspot dependency set.
"""

from pathlib import Path
import os
import shutil
import sys

from PyInstaller.utils.hooks import (
    collect_all, collect_submodules, collect_delvewheel_libs_directory, copy_metadata,
)


root = Path(SPECPATH).resolve()
windows = sys.platform == "win32"
if not windows and sys.platform != "linux":
    raise RuntimeError("Guardian distributions are built on Windows or Linux")
datas = []
datas += copy_metadata("hidapi")
binaries = []
hiddenimports = []
datas.append((str(root / "guardian" / "lab" / "dashboard.html"), "guardian/lab"))
datas.append((str(root / "build" / "guardian-build.json"), "."))
hiddenimports += collect_submodules("guardian.lab")

ardop_root = root / "native" / "ardop"
ardop_library = ardop_root / "bin" / (
    "guardian_ardop.dll" if windows else "libguardian_ardop.so"
)
if not ardop_library.is_file():
    raise FileNotFoundError("Build the ARDOP library with tools/build_ardop.py first")
binaries.append((str(ardop_library), "ardop"))
datas.append((str(ardop_root / "vendor" / "LICENSE"), "ardop"))
datas.append((str(ardop_root / "UPSTREAM.md"), "ardop"))

packages = ["sounddevice", "zopfli", "bleak"]
if windows:
    packages += ["pycaw", "comtypes"]
for package in packages:
    package_datas, package_binaries, package_hiddenimports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

if windows:
    # Windows wheels may keep hashed VC dependencies beside the package.
    datas, binaries = collect_delvewheel_libs_directory("zopfli", datas=datas, binaries=binaries)
else:
    # Use only the explicit desktop Secret Service backend for ARDOS CZ.
    hiddenimports.append("keyring.backends.SecretService")

# G1's consent-first map still loads only the two existing geolocation
# projections dynamically.  Do not collect the broad WinRT namespace: that
# would pull in unrelated G2 Companion/WiFi APIs and their dependencies.
if windows:
    for package in (
        "winrt.windows.devices.geolocation",
        "winrt.windows.foundation",
    ):
        hiddenimports += collect_submodules(package)

jpegxl_root = root / "codecs" / "vendor" / "jpegxl"
for name in ("cjxl", "djxl"):
    if windows:
        path = jpegxl_root / "bin" / f"{name}.exe"
    else:
        # Exact overrides are useful for a pinned toolchain.  An invalid
        # override must fail rather than silently using a different binary.
        supplied = os.environ.get(f"GUARDIAN_{name.upper()}")
        discovered = shutil.which(name) if not supplied else None
        path = Path(supplied or discovered or "")
        if path.name != name or not path.is_file() or not os.access(path, os.X_OK):
            raise FileNotFoundError(
                f"Supply an executable {name} with GUARDIAN_{name.upper()} "
                "or install libjxl-tools on PATH."
            )
    if not path.is_file():
        raise FileNotFoundError(
            f"Missing {path}; run tools\\fetch_jpegxl.ps1 before PyInstaller."
        )
    binaries.append((str(path), "jpegxl"))
licenses = jpegxl_root / "licenses"
if windows and licenses.is_dir():
    datas.append((str(licenses), "jpegxl/licenses"))
elif not windows:
    # Ubuntu's tools carry the upstream and dependency licence notices here.
    copyright_path = Path(os.environ.get(
        "GUARDIAN_JPEGXL_LICENSE", "/usr/share/doc/libjxl-tools/copyright"
    ))
    if not copyright_path.is_file():
        raise FileNotFoundError(
            "Supply libjxl licence notices with GUARDIAN_JPEGXL_LICENSE"
        )
    datas.append((str(copyright_path), "jpegxl/licenses"))

analysis = Analysis(
    [str(root / "guardian_launch.py")],
    pathex=[str(root)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

# Qt6Core resolves ICU through the Windows installation when the PySide6
# wheel is used.  PyInstaller's dependency scan can instead pick up the
# Codex-runtime ICU 78 pair; its ``icuuc.dll`` does not export the unversioned
# symbols requested by Qt6Core on this supported Windows image.  Keep the
# source and frozen behavior aligned by leaving the system ICU resolution in
# place and dropping only these incompatible auto-collected files.
if sys.platform == "win32":
    analysis.binaries[:] = [
        _entry
        for _entry in analysis.binaries
        if Path(_entry[0]).name.lower() != "icuuc.dll"
        and not Path(_entry[0]).name.lower().startswith("icudt")
    ]

pyz = PYZ(analysis.pure)

exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="Guardian",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=not windows,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(root / "guardian" / "assets" / "guardian.ico") if windows else None,
    version=str(root / "build" / "version_info.txt") if windows else None,
)

collection = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="Guardian",
)
