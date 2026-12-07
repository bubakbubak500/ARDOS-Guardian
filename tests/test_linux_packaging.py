"""Cross-platform bundle selection and acceptance failures need no hardware."""
import json
from pathlib import Path
import runpy
import sys
from types import ModuleType, SimpleNamespace

import pytest

from tools import test_frozen_linux


ROOT = Path(__file__).resolve().parents[1]


def _spec(monkeypatch, tmp_path, platform, **environment):
    calls = {"packages": [], "submodules": [], "delvewheel": []}
    for name in ("guardian_ardop.dll", "libguardian_ardop.so"):
        path = tmp_path / "native/ardop/bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"native library")
    for name in ("cjxl.exe", "djxl.exe"):
        path = tmp_path / "codecs/vendor/jpegxl/bin" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"windows executable")
    for name in ("cjxl", "djxl"):
        path = tmp_path / "linux-tools" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"linux executable")
        path.chmod(0o755)
        monkeypatch.setenv(f"GUARDIAN_{name.upper()}", str(path))
    license_path = tmp_path / "copyright"
    license_path.write_text("upstream licences", encoding="utf-8")
    monkeypatch.setenv("GUARDIAN_JPEGXL_LICENSE", str(license_path))
    for name, value in environment.items():
        monkeypatch.setenv(name, value)

    hooks = ModuleType("PyInstaller.utils.hooks")
    def collect_all(package):
        calls["packages"].append(package)
        return [], [], []
    def collect_submodules(package):
        calls["submodules"].append(package)
        return [package]
    hooks.collect_all = collect_all
    hooks.collect_submodules = collect_submodules
    hooks.copy_metadata = lambda package: [(f"{package}.dist-info", f"{package}.dist-info")]
    def collect_delvewheel_libs_directory(package, *, datas, binaries):
        calls["delvewheel"].append(package)
        return datas, binaries
    hooks.collect_delvewheel_libs_directory = collect_delvewheel_libs_directory
    monkeypatch.setitem(sys.modules, "PyInstaller.utils.hooks", hooks)
    monkeypatch.setattr(sys, "platform", platform)

    def analysis(scripts, **kwargs):
        calls["analysis"] = kwargs
        return SimpleNamespace(pure=[], scripts=scripts, binaries=[], datas=[])
    def exe(*args, **kwargs):
        calls["exe"] = kwargs
        return object()
    runpy.run_path(str(ROOT / "Guardian.spec"), init_globals={
        "SPECPATH": str(tmp_path), "Analysis": analysis, "EXE": exe,
        "PYZ": lambda *args: object(), "COLLECT": lambda *args, **kwargs: object(),
    })
    return calls


def test_linux_spec_uses_native_library_and_no_windows_packages(monkeypatch, tmp_path):
    calls = _spec(monkeypatch, tmp_path, "linux")
    names = {Path(source).name for source, _ in calls["analysis"]["binaries"]}
    assert names == {"libguardian_ardop.so", "cjxl", "djxl"}
    assert ("hidapi.dist-info", "hidapi.dist-info") in calls["analysis"]["datas"]
    assert "pycaw" not in calls["packages"] and "comtypes" not in calls["packages"]
    assert not any(name.startswith("winrt") for name in calls["submodules"])
    assert calls["delvewheel"] == []
    assert calls["exe"]["console"] is True
    assert calls["exe"]["version"] is None
    assert calls["exe"]["icon"] is None


def test_windows_spec_preserves_native_dll_and_optional_packages(monkeypatch, tmp_path):
    calls = _spec(monkeypatch, tmp_path, "win32")
    names = {Path(source).name for source, _ in calls["analysis"]["binaries"]}
    assert names == {"guardian_ardop.dll", "cjxl.exe", "djxl.exe"}
    assert ("hidapi.dist-info", "hidapi.dist-info") in calls["analysis"]["datas"]
    assert {"pycaw", "comtypes"} <= set(calls["packages"])
    assert calls["delvewheel"] == ["zopfli"]
    assert "winrt.windows.devices.geolocation" in calls["submodules"]
    assert calls["exe"]["console"] is False
    assert Path(calls["exe"]["version"]).name == "version_info.txt"


def test_invalid_explicit_codec_path_fails_without_fallback(monkeypatch, tmp_path):
    with pytest.raises(FileNotFoundError, match="GUARDIAN_CJXL"):
        _spec(monkeypatch, tmp_path, "linux", GUARDIAN_CJXL=str(tmp_path / "absent/cjxl"))


def _bundle(tmp_path):
    executable = tmp_path / "Guardian" / "Guardian"
    executable.parent.mkdir()
    executable.write_bytes(b"executable")
    bundle = executable.parent / "_internal"
    for name in ("ardop/libguardian_ardop.so", "jpegxl/cjxl", "jpegxl/djxl"):
        path = bundle / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"bundled")
    (bundle / "guardian-build.json").write_text(json.dumps({
        "version": "1.1.25", "revision": "source-revision"
    }), encoding="utf-8")
    return executable


def _fake_frozen(monkeypatch, *, identity_override=None, qt_report="PASS\nQt\n", lab_override=None):
    commands = []
    def execute(executable, arguments, env, timeout=60):
        commands.append(arguments)
        assert env["QT_QPA_PLATFORM"] == "offscreen"
        assert Path(env["GUARDIAN_STATE_DIR"]).is_dir()
        if arguments[0] != "--lab":
            report = qt_report if arguments[0] == "--qt-self-test" else "PASS\n"
            Path(arguments[-1]).write_text(report, encoding="utf-8")
            return
        command = arguments[1]
        value = {
            "identity": {"frozen": True, "version": "1.1.25", "revision": "source-revision",
                         "fingerprint": "runtime-fingerprint",
                         "files": {"bundle/ardop/libguardian_ardop.so": "hash"}},
            "template": {"schema_version": 1, "endpoints": {"a": {}, "b": {}}},
            "self-test": {"passed": True, "rf_started": False,
                          "fingerprint": "runtime-fingerprint"},
        }[command]
        if command == "identity": value.update(identity_override or {})
        if command == "self-test": value.update(lab_override or {})
        Path(arguments[-1]).write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setattr(test_frozen_linux, "_execute", execute)
    return commands


def test_frozen_acceptance_checks_cli_and_isolated_no_rf_parity(monkeypatch, tmp_path):
    executable = _bundle(tmp_path)
    commands = _fake_frozen(monkeypatch)
    test_frozen_linux.run(executable, tmp_path / "reports")
    assert [c[0] if c[0] != "--lab" else c[1] for c in commands] == [
        "--qt-self-test", "--compression-self-test", "--ardop-self-test",
        "identity", "template", "self-test",
    ]
    assert not list((tmp_path / "reports").glob("state-*"))


@pytest.mark.parametrize("options, error", [
    ({"identity_override": {"frozen": False}}, "version/identity"),
    ({"identity_override": {"version": "old"}}, "version/identity"),
    ({"identity_override": {"files": {}}}, "omits.*ARDOP"),
    ({"qt_report": "FAIL\n"}, "frozen qt report"),
    ({"lab_override": {"rf_started": True}}, "no-hardware parity"),
    ({"lab_override": {"fingerprint": "different"}}, "different runtime identities"),
])
def test_frozen_acceptance_rejects_false_success(monkeypatch, tmp_path, options, error):
    executable = _bundle(tmp_path)
    _fake_frozen(monkeypatch, **options)
    with pytest.raises(RuntimeError, match=error):
        test_frozen_linux.run(executable, tmp_path / "reports")


def test_frozen_acceptance_requires_native_linux_library(tmp_path):
    executable = _bundle(tmp_path)
    (executable.parent / "_internal/ardop/libguardian_ardop.so").unlink()
    with pytest.raises(RuntimeError, match="Missing bundled ardop/libguardian_ardop.so"):
        test_frozen_linux.run(executable, tmp_path / "reports")
