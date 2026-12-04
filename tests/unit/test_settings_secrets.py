"""Tests for secret storage backends (no real keyring)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import keyring.backends.fail
import keyring.errors
import pytest

from hive.core.errors import SecretStoreError
from hive.settings.secrets import (FileSecretStore, KeyringSecretStore, mask_secret,
                                   open_secret_store, validate_secret_name,
                                   validate_secret_value)


class FakeKeyring:
    priority = 5

    def __init__(self, fail: bool = False) -> None:
        self.data: dict[tuple[str, str], str] = {}
        self.fail = fail

    def _check(self) -> None:
        if self.fail:
            raise keyring.errors.KeyringError("boom")

    def get_password(self, service: str, name: str) -> str | None:
        self._check()
        return self.data.get((service, name))

    def set_password(self, service: str, name: str, value: str) -> None:
        self._check()
        self.data[(service, name)] = value

    def delete_password(self, service: str, name: str) -> None:
        self._check()
        if (service, name) not in self.data:
            raise keyring.errors.PasswordDeleteError("missing")
        del self.data[(service, name)]


def test_file_store_round_trip_and_permissions(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    store = FileSecretStore(config_dir)
    assert store.get("gemini.api_key") is None
    store.set("gemini.api_key", "value-1\n")
    store.set("a.key", "value-2")
    assert store.get("gemini.api_key") == "value-1"
    assert store.names() == ["a.key", "gemini.api_key"]
    assert stat.S_IMODE((config_dir / "secrets.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert store.delete("a.key") is True
    assert store.delete("a.key") is False
    assert store.names() == ["gemini.api_key"]


def test_file_store_tightens_loose_permissions(tmp_path: Path) -> None:
    path = tmp_path / "secrets.json"
    path.write_text(json.dumps({"a.key": "v"}))
    os.chmod(path, 0o644)
    assert FileSecretStore(tmp_path).get("a.key") == "v"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_secret_name_validation(tmp_path: Path) -> None:
    assert validate_secret_name("gemini.api_key") == "gemini.api_key"
    for bad in ("", "Bad", "-x", "a b", "x" * 65):
        with pytest.raises(SecretStoreError, match="Invalid secret name"):
            validate_secret_name(bad)
    with pytest.raises(SecretStoreError):
        FileSecretStore(tmp_path).get("BAD")


def test_secret_value_validation_never_echoes_value() -> None:
    assert validate_secret_value("abc\r\n") == "abc"
    with pytest.raises(SecretStoreError, match="empty"):
        validate_secret_value("\n")
    too_long = "z" * 9000
    with pytest.raises(SecretStoreError) as info:
        validate_secret_value(too_long)
    assert "too long" in str(info.value)
    assert "zzzz" not in str(info.value)


def test_keyring_store_with_fake_backend(tmp_path: Path) -> None:
    fake = FakeKeyring()
    store = KeyringSecretStore(fake, tmp_path)
    store.set("gemini.api_key", "supersecret")
    assert fake.data == {("hive-ai", "gemini.api_key"): "supersecret"}
    assert store.get("gemini.api_key") == "supersecret"
    assert store.names() == ["gemini.api_key"]
    index = (tmp_path / "secret_names.json").read_text()
    assert "gemini.api_key" in index
    assert "supersecret" not in index
    assert store.healthcheck() == "keyring (FakeKeyring)"
    assert store.delete("gemini.api_key") is True
    assert store.delete("gemini.api_key") is False
    assert store.names() == []


def test_keyring_store_wraps_backend_errors(tmp_path: Path) -> None:
    store = KeyringSecretStore(FakeKeyring(fail=True), tmp_path)
    with pytest.raises(SecretStoreError) as info:
        store.set("gemini.api_key", "v")
    assert "Keyring unavailable" in str(info.value)
    assert "boom" not in str(info.value)
    with pytest.raises(SecretStoreError, match="Keyring unavailable"):
        store.get("gemini.api_key")
    with pytest.raises(SecretStoreError, match="Keyring unavailable"):
        store.healthcheck()


def test_open_secret_store_auto_falls_back_to_file(tmp_path: Path) -> None:
    store = open_secret_store(tmp_path, environ={},
                              keyring_backend=keyring.backends.fail.Keyring())
    assert isinstance(store, FileSecretStore)


def test_open_secret_store_auto_uses_usable_keyring(tmp_path: Path) -> None:
    store = open_secret_store(tmp_path, environ={}, keyring_backend=FakeKeyring())
    assert isinstance(store, KeyringSecretStore)


def test_open_secret_store_forced_modes(tmp_path: Path) -> None:
    fail = keyring.backends.fail.Keyring()
    assert isinstance(open_secret_store(tmp_path, environ={"HIVE_SECRET_BACKEND": "file"},
                                        keyring_backend=FakeKeyring()), FileSecretStore)
    with pytest.raises(SecretStoreError, match="No usable keyring"):
        open_secret_store(tmp_path, environ={"HIVE_SECRET_BACKEND": "keyring"},
                          keyring_backend=fail)
    with pytest.raises(SecretStoreError, match="Unknown HIVE_SECRET_BACKEND value: bogus"):
        open_secret_store(tmp_path, environ={"HIVE_SECRET_BACKEND": "bogus"})


def test_mask_secret() -> None:
    assert mask_secret(None) == "(not set)"
    assert mask_secret("anything") == "********"
    assert mask_secret("") == "********"
