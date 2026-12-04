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
