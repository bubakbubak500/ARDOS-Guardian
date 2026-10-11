import hashlib
import json
import sys

import pytest

from guardian.updates import (
    DEFAULT_MANIFEST_URL,
    default_manifest_url,
    UpdateError,
    UpdateInfo,
    check_for_update,
    download_installer,
    is_newer,
)


class Response:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.offset = 0
        self.headers = {"Content-Length": str(len(payload))}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            result = self.payload[self.offset :]
            self.offset = len(self.payload)
            return result
        result = self.payload[self.offset : self.offset + size]
        self.offset += len(result)
        return result


def opener_for(payload: bytes):
    return lambda _request, timeout: Response(payload)


def test_version_comparison_handles_different_component_counts() -> None:
    assert DEFAULT_MANIFEST_URL == default_manifest_url()
    assert is_newer("0.2.0", "0.1.9")
    assert is_newer("1.0", "0.9.99")
    assert not is_newer("0.1", "0.1.0")


def test_manifest_requires_trusted_https_and_reports_new_version(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    payload = b"\xef\xbb\xbf" + json.dumps(
        {
            "version": "0.2.0",
            "installer_url": (
                "https://github.com/example/project/releases/download/"
                "v0.2.0/setup.exe"
            ),
            "sha256": "a" * 64,
            "notes_url": "https://github.com/example/project/releases/tag/v0.2.0",
        }
    ).encode()
    result = check_for_update(
        "https://raw.githubusercontent.com/example/project/main/manifest.json",
        current_version="0.1.0",
        opener=opener_for(payload),
    )
    assert result is not None
    assert result.version == "0.2.0"

    with pytest.raises(UpdateError, match="HTTPS"):
        check_for_update("http://raw.githubusercontent.com/a/b/main/x.json")

    with pytest.raises(UpdateError, match="large"):
        check_for_update(
            "https://github.com/example/project/releases/latest/download/"
            "release-manifest.json",
            opener=opener_for(b"{" + b" " * 1_000_000),
        )


def test_download_is_published_only_after_sha256_verification(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    payload = b"verified installer bytes"
    target = tmp_path / "Guardian-0.2.0.exe"
    info = UpdateInfo(
        "0.2.0",
        "https://github.com/example/project/releases/download/v0.2.0/setup.exe",
        hashlib.sha256(payload).hexdigest(),
    )
    result = download_installer(
        info,
        destination=target,
        opener=opener_for(payload),
    )
    assert result == target
    assert target.read_bytes() == payload
    assert not target.with_suffix(".exe.part").exists()

    invalid = UpdateInfo(info.version, info.installer_url, "0" * 64)
    with pytest.raises(UpdateError, match="SHA-256"):
        download_installer(
            invalid,
            destination=tmp_path / "invalid.exe",
            opener=opener_for(payload),
        )
    assert not (tmp_path / "invalid.exe").exists()


def test_download_reports_byte_progress_through_verification(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    payload = b"x" * (1024 * 1024 + 17)
    info = UpdateInfo(
        "0.3.0",
        "https://github.com/example/project/releases/download/v0.3.0/setup.exe",
        hashlib.sha256(payload).hexdigest(),
    )
    updates = []

    download_installer(
        info,
        destination=tmp_path / "Guardian-0.3.0.exe",
        opener=opener_for(payload),
        progress=lambda received, total: updates.append((received, total)),
    )

    assert updates[0] == (0, len(payload))
    assert updates[-1] == (len(payload), len(payload))
    assert len(updates) >= 3


@pytest.mark.parametrize("system,platform,manifest,package", [
    ("win32", "win-x64", "release-manifest.json", "setup.exe"),
    ("linux", "linux-x64", "release-manifest-linux-x64.json", "Guardian.tar.gz"),
])
def test_default_manifest_and_package_match_platform(
    monkeypatch, system, platform, manifest, package,
) -> None:
    monkeypatch.setattr(sys, "platform", system)
    requested = []
    payload = json.dumps({
        "version": "9.0.0", "platform": platform,
        "installer_url": f"https://github.com/example/project/releases/download/v9/{package}",
        "sha256": "a" * 64,
    }).encode()

    def opener(request, timeout):
        requested.append(request.full_url)
        return Response(payload)

    info = check_for_update(current_version="1.1.25", opener=opener)
    assert requested == [default_manifest_url()]
    assert requested[0].endswith("/" + manifest)
    assert info.platform == platform


@pytest.mark.parametrize("system,platform,package", [
    ("linux", "win-x64", "setup.exe"),
    ("win32", "linux-x64", "Guardian.tar.gz"),
    ("linux", "linux-x64", "setup.exe"),
    ("win32", "win-x64", "Guardian.tar.gz"),
])
def test_wrong_platform_package_is_rejected_before_download(
    monkeypatch, tmp_path, system, platform, package,
) -> None:
    monkeypatch.setattr(sys, "platform", system)
    info = UpdateInfo("9.0.0", f"https://github.com/example/project/{package}",
                      "a" * 64, platform=platform)
    payload = json.dumps({"version": info.version, "installer_url": info.installer_url,
                          "sha256": info.sha256, "platform": platform}).encode()
    with pytest.raises(UpdateError, match="operating system"):
        check_for_update(opener=opener_for(payload))

    def forbidden_opener(*args, **kwargs):
        pytest.fail("A package for another operating system must not be downloaded")

    with pytest.raises(UpdateError, match="operating system"):
        download_installer(info, destination=tmp_path / package, opener=forbidden_opener)
    assert not list(tmp_path.iterdir())


def test_linux_archive_uses_default_path_and_verified_bytes(tmp_path, monkeypatch) -> None:
    import guardian.updates as updates
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(updates, "config_dir", lambda: tmp_path)
    payload = b"verified Linux archive bytes"
    info = UpdateInfo("1.1.25", "https://github.com/example/project/Guardian.tar%2Egz",
                      hashlib.sha256(payload).hexdigest())
    progress = []
    target = download_installer(info, opener=opener_for(payload),
                               progress=lambda received, total: progress.append((received, total)))
    assert target == tmp_path / "updates" / "Guardian-1.1.25-linux-x64.tar.gz"
    assert target.read_bytes() == payload
    assert progress[-1] == (len(payload), len(payload))
    assert not target.with_suffix(".gz.part").exists()
    with pytest.raises(UpdateError, match="SHA-256"):
        download_installer(UpdateInfo(info.version, info.installer_url, "0" * 64),
                           opener=opener_for(payload))
    assert target.read_bytes() == payload
    assert not target.with_suffix(".gz.part").exists()
