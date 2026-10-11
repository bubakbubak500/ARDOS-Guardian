"""Verified web-manifest update checks and installer downloads."""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

from . import __version__
from .config import config_dir
from .i18n import dual

_RELEASE_DOWNLOAD_URL = (
    "https://github.com/bubakbubak500/ARDOS-Guardian/"
    "releases/latest/download/"
)


def update_platform() -> str:
    return "linux-x64" if sys.platform == "linux" else "win-x64"


def default_manifest_url() -> str:
    name = "release-manifest-linux-x64.json" if sys.platform == "linux" else "release-manifest.json"
    return _RELEASE_DOWNLOAD_URL + name


DEFAULT_MANIFEST_URL = default_manifest_url()
ALLOWED_DOWNLOAD_HOSTS = {
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "raw.githubusercontent.com",
}
_VERSION_PART = re.compile(r"\d+")


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class UpdateInfo:
    version: str
    installer_url: str
    sha256: str
    notes_url: str = ""
    platform: str = ""


def _require_platform_package(info: UpdateInfo) -> str:
    selected = update_platform()
    platform = info.platform or selected
    extension = ".tar.gz" if platform == "linux-x64" else ".exe"
    if platform != selected or not unquote(urlparse(info.installer_url).path).lower().endswith(extension):
        raise UpdateError(dual(
            "The update package does not match this operating system.",
            "Balíček aktualizace neodpovídá tomuto operačnímu systému.",
        ))
    return platform


def version_key(value: str) -> tuple[int, ...]:
    parts = tuple(int(item) for item in _VERSION_PART.findall(value))
    if not parts:
        raise UpdateError(dual(
            f"Invalid version: {value!r}",
            f"Neplatná verze: {value!r}",
        ))
    return parts


def is_newer(candidate: str, current: str = __version__) -> bool:
    left = version_key(candidate)
    right = version_key(current)
    length = max(len(left), len(right))
    return left + (0,) * (length - len(left)) > right + (0,) * (
        length - len(right)
    )


def _require_trusted_https(url: str, *, manifest: bool = False) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise UpdateError(dual(
            "Update URLs must use HTTPS.",
            "Adresy aktualizací musí používat HTTPS.",
        ))
    allowed = (
        {
            "github.com",
            "release-assets.githubusercontent.com",
            "raw.githubusercontent.com",
        }
        if manifest
        else ALLOWED_DOWNLOAD_HOSTS
    )
    if parsed.hostname not in allowed:
        raise UpdateError(dual(
            f"Untrusted update host: {parsed.hostname or '(none)'}",
            f"Nedůvěryhodný server aktualizace: {parsed.hostname or '(žádný)'}",
        ))


def check_for_update(
    manifest_url: str | None = None,
    *,
    current_version: str = __version__,
    opener=urlopen,
    timeout: float = 8.0,
) -> UpdateInfo | None:
    manifest_url = manifest_url or default_manifest_url()
    _require_trusted_https(manifest_url, manifest=True)
    request = Request(
        manifest_url,
        headers={"User-Agent": f"ARDOS-Guardian/{current_version}"},
    )
    try:
        with opener(request, timeout=timeout) as response:
            final_url = str(
                getattr(response, "geturl", lambda: manifest_url)()
            )
            _require_trusted_https(final_url, manifest=True)
            raw = response.read(1_000_001)
            if len(raw) > 1_000_000:
                raise UpdateError(dual(
                    "The update manifest is unexpectedly large.",
                    "Manifest aktualizace je neočekávaně velký.",
                ))
            payload = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise UpdateError(dual(
            f"Could not read the update manifest: {exc}",
            f"Manifest aktualizace nelze načíst: {exc}",
        )) from exc
    try:
        info = UpdateInfo(
            version=str(payload["version"]),
            installer_url=str(payload["installer_url"]),
            sha256=str(payload["sha256"]).lower(),
            notes_url=str(payload.get("notes_url", "")),
            platform=str(payload.get("platform", update_platform())),
        )
    except (KeyError, TypeError) as exc:
        raise UpdateError(dual(
            "The update manifest is incomplete.",
            "Manifest aktualizace není úplný.",
        )) from exc
    _require_trusted_https(info.installer_url)
    _require_platform_package(info)
    if info.notes_url:
        _require_trusted_https(info.notes_url)
    if not re.fullmatch(r"[0-9a-f]{64}", info.sha256):
        raise UpdateError(dual(
            "The update manifest has an invalid SHA-256 value.",
            "Manifest aktualizace obsahuje neplatnou hodnotu SHA-256.",
        ))
    return info if is_newer(info.version, current_version) else None


def download_installer(
    info: UpdateInfo,
    *,
    destination: Path | None = None,
    opener=urlopen,
    timeout: float = 60.0,
    progress: Callable[[int, int | None], None] | None = None,
) -> Path:
    _require_trusted_https(info.installer_url)
    platform = _require_platform_package(info)
    filename = (f"Guardian-{info.version}-linux-x64.tar.gz" if platform == "linux-x64"
                else f"Guardian-{info.version}-setup-win-x64.exe")
    target = destination or (
        config_dir() / "updates" / filename
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_suffix(target.suffix + ".part")
    request = Request(
        info.installer_url,
        headers={"User-Agent": f"ARDOS-Guardian/{__version__}"},
    )
    digest = hashlib.sha256()
    try:
        with opener(request, timeout=timeout) as response, temporary.open("wb") as out:
            final_url = str(
                getattr(response, "geturl", lambda: info.installer_url)()
            )
            _require_trusted_https(final_url)
            total: int | None = None
            headers = getattr(response, "headers", None)
            content_length = (
                headers.get("Content-Length")
                if headers is not None and hasattr(headers, "get")
                else None
            )
            if content_length:
                try:
                    total = int(content_length)
                except (TypeError, ValueError):
                    total = None
            received = 0
            if progress is not None:
                progress(received, total)
            while chunk := response.read(1024 * 1024):
                digest.update(chunk)
                out.write(chunk)
                received += len(chunk)
                if progress is not None:
                    progress(received, total)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise UpdateError(dual(
            f"Could not download the installer: {exc}",
            f"Instalátor nelze stáhnout: {exc}",
        )) from exc
    if digest.hexdigest().lower() != info.sha256.lower():
        temporary.unlink(missing_ok=True)
        raise UpdateError(dual(
            "Downloaded installer failed SHA-256 verification.",
            "Stažený instalátor neprošel ověřením SHA-256.",
        ))
    temporary.replace(target)
    return target
