"""Credential-store routing is verified without contacting a desktop service."""
import ctypes
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from guardian.ardos_cz import credentials


def _service(monkeypatch):
    backend = Mock()
    backend.get_password.return_value = None
    factory = Mock(return_value=backend)
    keyring = ModuleType("keyring")
    keyring.__path__ = []
    keyring.get_keyring = Mock(side_effect=AssertionError("Generic fallback used"))
    keyring.get_password = Mock(side_effect=AssertionError("Generic fallback used"))
    keyring.set_password = Mock(side_effect=AssertionError("Generic fallback used"))
    backends = ModuleType("keyring.backends")
    backends.__path__ = []
    secret_service = ModuleType("keyring.backends.SecretService")
    secret_service.Keyring = factory
    for module in (keyring, backends, secret_service):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(credentials.sys, "platform", "linux")
    return backend, factory, keyring


def test_linux_credentials_roundtrip_uses_explicit_secret_service(monkeypatch):
    backend, factory, keyring = _service(monkeypatch)
    store = credentials.WindowsCredentials("https://server.test", "STATION", "primary")
    value = {"device_id": "device-42", "device_secret": "private-test-secret"}
    backend.get_password.return_value = json.dumps(value)

    store.save(value)
    assert store.load() == value

    assert factory.call_count == 2
    backend.set_password.assert_called_once_with(
        store.target, "Guardian ARDOS CZ", json.dumps(value))
    backend.get_password.assert_called_once_with(store.target, "Guardian ARDOS CZ")
    keyring.get_keyring.assert_not_called()
    keyring.get_password.assert_not_called()
    keyring.set_password.assert_not_called()


def test_linux_missing_device_credentials_return_none(monkeypatch):
    backend, factory, _ = _service(monkeypatch)
    store = credentials.WindowsCredentials("https://server.test", "STATION", "primary")
    assert store.load() is None
    factory.assert_called_once_with()
    backend.set_password.assert_not_called()


@pytest.mark.parametrize("operation", ["load", "save"])
@pytest.mark.parametrize("failure", ["backend", "store"])
def test_linux_locked_or_unavailable_service_does_not_fall_back(
        monkeypatch, operation, failure):
    backend, factory, keyring = _service(monkeypatch)
    error = RuntimeError("D-Bus failure containing private-test-secret")
    if failure == "backend":
        factory.side_effect = error
    else:
        getattr(backend, f"{'get' if operation == 'load' else 'set'}_password").side_effect = error
    store = credentials.WindowsCredentials("https://server.test", "STATION", "primary")

    with pytest.raises(RuntimeError, match="Secret Service") as captured:
        store.load() if operation == "load" else store.save({"device_secret": "secret"})

    assert "private-test-secret" not in str(captured.value)
    assert captured.value.__suppress_context__ is True
    keyring.get_keyring.assert_not_called()
    keyring.get_password.assert_not_called()
    keyring.set_password.assert_not_called()


def test_linux_malformed_stored_secret_is_not_replaced(monkeypatch):
    backend, _, keyring = _service(monkeypatch)
    backend.get_password.return_value = "{broken-json"
    store = credentials.WindowsCredentials("https://server.test", "STATION", "primary")
    with pytest.raises(json.JSONDecodeError):
        store.load()
    backend.set_password.assert_not_called()
    keyring.get_keyring.assert_not_called()


def test_windows_missing_credentials_still_use_credential_manager(monkeypatch):
    _, factory, _ = _service(monkeypatch)
    monkeypatch.setattr(credentials.sys, "platform", "win32")

    class Credential(ctypes.Structure):
        _fields_ = []

    read = Mock(return_value=False)
    monkeypatch.setattr(credentials.WindowsCredentials, "_api",
                        lambda self: (SimpleNamespace(CredReadW=read), Credential))
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 1168, raising=False)
    store = credentials.WindowsCredentials("https://server.test", "STATION", "primary")
    assert store.load() is None
    read.assert_called_once()
    factory.assert_not_called()


def test_windows_save_preserves_credential_blob_and_target(monkeypatch):
    _, factory, _ = _service(monkeypatch)
    monkeypatch.setattr(credentials.sys, "platform", "win32")

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Type", ctypes.c_ulong), ("TargetName", ctypes.c_wchar_p),
            ("CredentialBlobSize", ctypes.c_ulong),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", ctypes.c_ulong), ("UserName", ctypes.c_wchar_p),
        ]

    written = []
    def write(pointer, flags):
        value = pointer._obj
        written.append((value.TargetName, value.Type, value.Persist,
                        value.UserName, json.loads(ctypes.string_at(
                            value.CredentialBlob, value.CredentialBlobSize)), flags))
        return True

    monkeypatch.setattr(credentials.WindowsCredentials, "_api",
                        lambda self: (SimpleNamespace(CredWriteW=write), Credential))
    store = credentials.WindowsCredentials("https://server.test", "STATION", "primary")
    secret = {"device_id": "device-42", "device_secret": "private-test-secret"}
    store.save(secret)
    assert written == [(store.target, 1, 2, "Guardian ARDOS CZ", secret, 0)]
    factory.assert_not_called()
