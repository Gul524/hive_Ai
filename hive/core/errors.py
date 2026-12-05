"""Errors that callers can handle without inspecting implementation details."""


class HiveError(Exception):
    """Base class for expected Hive failures."""


class ConfigurationError(HiveError):
    """Configuration is missing, unreadable, or invalid."""


class StateError(HiveError):
    """Persistent state could not be opened or initialized."""


class SettingsError(ConfigurationError):
    """A setting key or value is invalid, or the settings file cannot be updated."""


class SecretStoreError(HiveError):
    """A secret could not be stored, read or deleted. Never contains a secret value."""


class ProviderError(HiveError):
    """A model provider could not answer. Never contains prompt text, response bodies or keys."""

    def __init__(self, provider: str, reason: str, message: str, *,
                 retry_after: float | None = None) -> None:
        from hive.observability.logger import redact
        super().__init__(redact(f"{provider}: {message}"))
        self.provider = provider
        self.reason = reason
        self.retry_after = retry_after


class ProviderUnavailable(ProviderError):
    """The provider cannot serve requests right now (limit, login, network, not installed ...)."""


class ProviderRequestError(ProviderError):
    """The provider rejected this request or returned something Hive cannot parse."""


class PrivacyBlocked(ProviderError):
    """A private request has no provider allowed by privacy.allowed_private_providers."""


class AllProvidersFailed(ProviderError):
    """Every candidate provider was skipped or failed. `attempts` says why, per provider."""

    def __init__(self, attempts: list[tuple[str, str]]) -> None:
        summary = ", ".join(f"{name}={reason}" for name, reason in attempts) or "no providers configured"
        super().__init__("pool", "all_failed", f"No provider could answer: {summary}")
        self.attempts = attempts


class RegisterError(HiveError):
    """A register request is invalid. `code` is a stable machine-readable reason."""

    code = "invalid"


class RegisterNotFound(RegisterError):
    """No register item matches the given id or prefix."""

    code = "not_found"


class RegisterAmbiguous(RegisterError):
    """An id prefix matches more than one register item."""

    code = "ambiguous"


class RegisterStateError(RegisterError):
    """The item's status does not allow this change (e.g. editing a done item)."""

    code = "conflict"


class TimeParseError(RegisterError):
    """A time text could not be read."""

    code = "bad_time"


class ManagerError(HiveError):
    """A manager, tool or sub-agent request is invalid or cannot be served. `code` is stable."""

    def __init__(self, message: str, *, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


class DaemonError(HiveError):
    """A daemon, inbox or unit-file request failed. `code` is stable."""

    def __init__(self, message: str, *, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code
