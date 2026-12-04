"""Secret storage: Linux keyring with a 0600 JSON-file fallback."""

from __future__ import annotations

import json
import os
import re
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Mapping

from hive.core.errors import SecretStoreError

SERVICE_NAME = "hive-ai"
BACKEND_ENV = "HIVE_SECRET_BACKEND"
SECRETS_FILE = "secrets.json"
NAMES_FILE = "secret_names.json"
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_SECRET_LENGTH = 8192
HEALTHCHECK_NAME = "__hive_healthcheck__"


def validate_secret_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_PATTERN.match(name):
        raise SecretStoreError(
            f"Invalid secret name '{name}': use lowercase letters, digits, '.', '_', '-' (max 64)")
    return name


def validate_secret_value(value: str) -> str:
    if value.endswith("\r\n"):
        value = value[:-2]
    elif value.endswith("\n"):
        value = value[:-1]
    if not value:
        raise SecretStoreError("Secret value is empty")
    if len(value) > MAX_SECRET_LENGTH:
        raise SecretStoreError("Secret value is too long")
    return value


def mask_secret(value: str | None) -> str:
    return "(not set)" if value is None else "********"


def _write_private_json(path: Path, payload: Any) -> None:
    temp_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".secrets-",
                suffix=".tmp", delete=False) as handle:
            temp_name = handle.name
            os.chmod(temp_name, 0o600)
            json.dump(payload, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
    except OSError as exc:
        if temp_name is not None and os.path.exists(temp_name):
            try:
                os.remove(temp_name)
            except OSError:
                pass
        raise SecretStoreError(f"Cannot write {path}: {type(exc).__name__}") from None


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        if os.stat(path).st_mode & 0o077:
            os.chmod(path, 0o600)
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SecretStoreError(f"Secrets file is corrupt: {path}") from None
    if not isinstance(data, dict):
        raise SecretStoreError(f"Secrets file is corrupt: {path}")
    return data


class SecretStore(ABC):
    backend_name: str

    @abstractmethod
    def get(self, name: str) -> str | None: ...

    @abstractmethod
    def set(self, name: str, value: str) -> None: ...

    @abstractmethod
    def delete(self, name: str) -> bool: ...

    @abstractmethod
    def names(self) -> list[str]: ...

    @abstractmethod
    def healthcheck(self) -> str: ...


class KeyringSecretStore(SecretStore):
    backend_name = "keyring"

    def __init__(self, backend: Any, config_dir: Path) -> None:
        self._backend = backend
        self._names_path = config_dir / NAMES_FILE

    def _index(self) -> list[str]:
        data = self._read_names()
        return sorted(set(data))

    def _read_names(self) -> list[str]:
        if not self._names_path.exists():
            return []
        try:
            data = json.loads(self._names_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise SecretStoreError(f"Secrets file is corrupt: {self._names_path}") from None
        if not isinstance(data, list) or not all(isinstance(n, str) for n in data):
            raise SecretStoreError(f"Secrets file is corrupt: {self._names_path}")
        return data

    def _unavailable(self, exc: Exception) -> SecretStoreError:
        return SecretStoreError(
            f"Keyring unavailable ({type(exc).__name__}). Unlock your keyring or set "
            f"{BACKEND_ENV}=file.")

    def get(self, name: str) -> str | None:
        from keyring.errors import KeyringError
        validate_secret_name(name)
        try:
            return self._backend.get_password(SERVICE_NAME, name)
        except KeyringError as exc:
            raise self._unavailable(exc) from None

    def set(self, name: str, value: str) -> None:
        from keyring.errors import KeyringError
        validate_secret_name(name)
        value = validate_secret_value(value)
        try:
            self._backend.set_password(SERVICE_NAME, name, value)
        except KeyringError as exc:
            raise self._unavailable(exc) from None
        _write_private_json(self._names_path, sorted({*self._index(), name}))

    def delete(self, name: str) -> bool:
        from keyring.errors import KeyringError, PasswordDeleteError
        validate_secret_name(name)
        index = self._index()
        if name not in index:
            return False
        try:
            self._backend.delete_password(SERVICE_NAME, name)
        except PasswordDeleteError:
            pass
        except KeyringError as exc:
            raise self._unavailable(exc) from None
        _write_private_json(self._names_path, [n for n in index if n != name])
        return True

    def names(self) -> list[str]:
        return self._index()

    def healthcheck(self) -> str:
        from keyring.errors import KeyringError
        try:
            self._backend.get_password(SERVICE_NAME, HEALTHCHECK_NAME)
        except KeyringError as exc:
            raise self._unavailable(exc) from None
        return f"keyring ({type(self._backend).__name__})"


class FileSecretStore(SecretStore):
    backend_name = "file"

    def __init__(self, config_dir: Path) -> None:
        self._path = config_dir / SECRETS_FILE

    def get(self, name: str) -> str | None:
        validate_secret_name(name)
        value = _read_json_object(self._path).get(name)
        return value if isinstance(value, str) else None

    def set(self, name: str, value: str) -> None:
        validate_secret_name(name)
        value = validate_secret_value(value)
        data = _read_json_object(self._path)
        data[name] = value
        _write_private_json(self._path, data)

    def delete(self, name: str) -> bool:
        validate_secret_name(name)
        data = _read_json_object(self._path)
        if name not in data:
            return False
        del data[name]
        _write_private_json(self._path, data)
        return True

    def names(self) -> list[str]:
        return sorted(_read_json_object(self._path))

    def healthcheck(self) -> str:
        _read_json_object(self._path)
        return f"file {self._path} (unencrypted)"


def keyring_usable(backend: Any) -> bool:
    try:
        from keyring.backends import fail, null
        if isinstance(backend, (fail.Keyring, null.Keyring)):
            return False
        return getattr(backend, "priority", 0) > 0
    except Exception:
        return False


def open_secret_store(config_dir: Path, *, environ: Mapping[str, str] | None = None,
                      keyring_backend: Any | None = None) -> SecretStore:
    mode = (os.environ if environ is None else environ).get(BACKEND_ENV, "auto")
    if mode == "file":
        return FileSecretStore(config_dir)
    if mode not in {"auto", "keyring"}:
        raise SecretStoreError(f"Unknown {BACKEND_ENV} value: {mode}")
    backend = keyring_backend
    if backend is None:
        try:
            import keyring
            backend = keyring.get_keyring()
        except Exception:
            backend = None
    if backend is not None and keyring_usable(backend):
        return KeyringSecretStore(backend, config_dir)
    if mode == "keyring":
        raise SecretStoreError(f"No usable keyring backend; set {BACKEND_ENV}=file")
    return FileSecretStore(config_dir)
