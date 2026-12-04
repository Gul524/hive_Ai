# M0 — Settings (`hive settings`)

Status: ready to implement · Depends on: Settings decision (DISCUSSION.md §6) · Read first:
[CODING_GUIDELINES.md](CODING_GUIDELINES.md)

## 1. Goal

The user manages every option and API key from Hive itself, never by editing code:

- Normal options live in `config.yaml` (path: `HivePaths.config_file`), are addressed with
  dotted keys (`awareness.daily_brief_time`) and are validated by the pydantic schema in
  `hive/config/schema.py` **before** anything is written.
- Secrets (API keys) live in the Linux keyring through the `keyring` package, with a fallback
  to a `0600` JSON file in the Hive config dir when no keyring backend exists. Secret values are
  never printed, logged or written to YAML.

## 2. Out of scope (do NOT build)

- Using stored secrets anywhere (router, providers, `api_key_env`): that is M1.
- Provider pings in `settings test`: M1 extends `settings test` later.
- A `register` config section, sub-agent sections, quiet hours, L1/L2/L3 switches.
- Runtime reload / file watching (no daemon exists yet; `load_config` already re-reads the file).
- Preserving YAML comments (`yaml.safe_dump` drops them; this is accepted).
- TUI/GUI settings screens. Changes to `hive config show/edit` (leave them as they are).

## 3. Dependency

**Yes, add `keyring` to `pyproject.toml`.** It is installed in `.venv` (25.7.0) only by accident;
a fresh `pip install .` would not get it. Add to `[project].dependencies`:

```toml
  "keyring>=24,<26",
```

No other new dependency. Do not edit `uv.lock` by hand.

## 4. File list

| File | Action |
|---|---|
| `pyproject.toml` | Edit: add the dependency above |
| `hive/core/errors.py` | Edit: add `SettingsError`, `SecretStoreError` (§5.1) |
| `hive/config/schema.py` | Edit: add `AwarenessConfig`, `ManagerConfig`, `PrivacyConfig` and register them in `HiveConfig` (§5.2) |
| `config.example.yaml` | Edit: append the three new sections with their defaults (§5.2) |
| `hive/settings/__init__.py` | New: docstring + re-exports (§5.3) |
| `hive/settings/keys.py` | New: dotted keys, value parsing/formatting (§5.4) |
| `hive/settings/store.py` | New: `SettingsFile` — read/validate/atomic write (§5.5) |
| `hive/settings/secrets.py` | New: `SecretStore` ABC + keyring and file backends (§5.6) |
| `hive/cli/settings.py` | New: argparse parsers and handler (§5.7) |
| `hive/cli/app.py` | Edit: exactly 3 additions (§5.8) |
| `tests/unit/test_settings_keys.py` | New (§7) |
| `tests/unit/test_settings_store.py` | New (§7) |
| `tests/unit/test_settings_secrets.py` | New (§7) |
| `tests/unit/test_settings_cli.py` | New (§7) |
| `docs/TRACKING.md` | Edit: M0 row → 🟡 with a short note; one change-log line; test count |

## 5. Design

### 5.1 Errors (`hive/core/errors.py`)

```python
class SettingsError(ConfigurationError):
    """A setting key or value is invalid, or the settings file cannot be updated."""


class SecretStoreError(HiveError):
    """A secret could not be stored, read or deleted. Never contains a secret value."""
```

`main()` already prints `HiveError` messages and returns `1`; no other handling is needed.

### 5.2 New config sections (`hive/config/schema.py`)

Add above `HiveConfig`:

```python
NotifyChannel = Literal["desktop", "chat", "voice"]
ProviderName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,39}$")]


class AwarenessConfig(StrictModel):
    daily_brief_time: str = Field(default="08:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    notify_channels: list[NotifyChannel] = Field(default_factory=lambda: ["desktop", "chat"])

    # field_validator("daily_brief_time", mode="before"):
    #   if the value is an int (YAML 1.1 reads unquoted 10:30 as 630), and 0 <= v < 1440,
    #   return f"{v // 60:02d}:{v % 60:02d}"; otherwise return the value unchanged.
    # field_validator("notify_channels"): raise ValueError("duplicate channel") on duplicates.
    #   An empty list is allowed (means: no notifications).


class ManagerConfig(StrictModel):
    provider_order: list[ProviderName] = Field(
        default_factory=lambda: ["claude_cli", "gemini_free"], min_length=1)
    # field_validator: raise ValueError("duplicate provider") on duplicates.


class PrivacyConfig(StrictModel):
    allowed_private_providers: list[ProviderName] = Field(
        default_factory=lambda: ["claude_cli"])
    # field_validator: raise ValueError("duplicate provider") on duplicates.
```

Import `Annotated` from `typing` and `field_validator` from `pydantic`. Add to `HiveConfig`:

```python
    awareness: AwarenessConfig = Field(default_factory=AwarenessConfig)
    manager: ManagerConfig = Field(default_factory=ManagerConfig)
    privacy: PrivacyConfig = Field(default_factory=PrivacyConfig)
```

Provider names are free strings checked only for format; M1 gives them meaning. Append to
`config.example.yaml` (times **quoted**):

```yaml
awareness:
  daily_brief_time: "08:00"
  notify_channels: [desktop, chat]

manager:
  provider_order: [claude_cli, gemini_free]

privacy:
  allowed_private_providers: [claude_cli]
```

### 5.3 `hive/settings/__init__.py`

```python
"""Hive settings: validated config edits and secret storage."""

from hive.settings.keys import SettingKey, resolve_key
from hive.settings.secrets import SecretStore, mask_secret, open_secret_store
from hive.settings.store import SettingsFile

__all__ = ["SecretStore", "SettingKey", "SettingsFile", "mask_secret", "open_secret_store",
           "resolve_key"]
```

### 5.4 `hive/settings/keys.py` (pure functions, no I/O)

```python
@dataclass(frozen=True)
class SettingKey:
    parts: tuple[str, ...]
    is_section: bool          # True when the key names a StrictModel (e.g. "awareness")

    @property
    def dotted(self) -> str: ...            # ".".join(parts)


def resolve_key(key: str, model: type[BaseModel] = HiveConfig) -> SettingKey: ...
def leaf_keys(model: type[BaseModel] = HiveConfig, prefix: str = "") -> list[str]: ...
def get_path(data: Mapping[str, Any], parts: Sequence[str]) -> Any: ...
def set_path(data: dict[str, Any], parts: Sequence[str], value: Any) -> None: ...
def remove_path(data: dict[str, Any], parts: Sequence[str]) -> bool: ...
def parse_value(raw: str) -> Any: ...
def format_value(value: Any) -> str: ...
```

Rules:

- **`resolve_key`**: strip `key`; split on `"."`. Empty key or any empty segment (`"a..b"`,
  `".a"`) → `SettingsError("Invalid setting key: '<key>'")`. Walk `model.model_fields`
  segment by segment. A field whose `annotation` is a `BaseModel` subclass
  (`isinstance(ann, type) and issubclass(ann, BaseModel)`) is a section — descend into it.
  Unknown segment → `SettingsError("Unknown setting '<dotted so far>'. Valid keys under
  '<parent or (top level)>': a, b, c")` (sorted field names). A segment after a leaf
  → `SettingsError("'<leaf>' is a value, not a section")`.
- **`leaf_keys`**: all dotted leaf keys in schema order (used by `show --keys`).
- **`get_path`**: walk nested dicts; missing → `KeyError`.
- **`set_path`**: create missing intermediate dicts; if an intermediate exists and is not a
  dict → `SettingsError("Cannot set '<key>': '<prefix>' is not a mapping in config.yaml")`.
- **`remove_path`**: delete the key if present, then delete parent dicts that became empty.
  Return `True` if something was removed, else `False`.
- **`parse_value`** (turns CLI text into Python data before pydantic validation):
  1. `s = raw.strip()`.
  2. If `s` starts with `[` or `{` → `yaml.safe_load(s)`; YAML error or a result that is not a
     list/dict → `SettingsError("Cannot parse value: <raw>")`.
  3. If `s.lower()` is `null`, `none` or `~` → `None`.
  4. Otherwise return `raw` **unchanged as a string** (never run scalars through YAML, because
     YAML turns `10:30` into `630`). Pydantic's lax mode then converts `"5"`→`5`,
     `"true"`/`"false"`/`"yes"`/`"no"`→bool, `"0.5"`→float, strings to `Path`/`HttpUrl`.
  Lists must be written as `[desktop, chat]` or JSON `["desktop","chat"]`.
- **`format_value`**: `None`→`"null"`; `bool`→`"true"`/`"false"`; `list`→`json.dumps(value)`;
  `dict`→`yaml.safe_dump(value, sort_keys=False, default_flow_style=False).rstrip()`;
  anything else → `str(value)`.

### 5.5 `hive/settings/store.py`

```python
class SettingsFile:
    def __init__(self, path: Path) -> None: ...
    def read_raw(self) -> dict[str, Any]: ...
    def write_raw(self, data: dict[str, Any]) -> None: ...
    def effective(self) -> HiveConfig: ...
    def get(self, key: str) -> Any: ...
    def set(self, key: str, raw_value: str) -> Any: ...
    def unset(self, key: str) -> bool: ...


def format_validation_error(exc: ValidationError) -> str: ...
```

- **`read_raw`**: missing file → `{}`. `yaml.safe_load`; `None` → `{}`; not a dict →
  `SettingsError("Config must be a YAML mapping: <path>")`; `OSError`/`yaml.YAMLError` →
  `SettingsError(f"Cannot read {path}: {exc}")`. Never writes.
- **`write_raw`**: `path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)`; text =
  `yaml.safe_dump(data, sort_keys=False, default_flow_style=False, allow_unicode=True)`;
  write to `tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
  prefix=".config-", suffix=".tmp", delete=False)`, `flush()` + `os.fsync()`, then
  `os.chmod(temp, 0o600)` and `os.replace(temp, path)`. On any `OSError`: remove the temp file
  if it exists and raise `SettingsError(f"Cannot write {path}: {exc}")`. The original file must
  be untouched on failure.
- **`effective`**: `HiveConfig.model_validate(self.read_raw())`; `ValidationError` →
  `SettingsError(format_validation_error(exc))`.
- **`get(key)`**: `k = resolve_key(key)`; return
  `get_path(self.effective().model_dump(mode="json"), k.parts)` (a dict for a section).
- **`set(key, raw_value)`**, in this order:
  1. `k = resolve_key(key)`; if `k.is_section` → `SettingsError("'<key>' is a section; set its
     fields one by one, e.g. <first leaf>")`.
  2. If `redact(raw_value) != raw_value` (`hive.observability.logger.redact`) →
     `SettingsError("Value looks like a secret. Store it with: hive settings secret set NAME")`.
  3. `data = self.read_raw()`; `candidate = copy.deepcopy(data)`;
     `set_path(candidate, k.parts, parse_value(raw_value))`.
  4. `validated = HiveConfig.model_validate(candidate)`; on `ValidationError` →
     `SettingsError(f"Invalid value for {k.dotted}: {format_validation_error(exc)}")`. Nothing
     is written.
  5. `normalized = get_path(validated.model_dump(mode="json"), k.parts)`;
     `set_path(data, k.parts, normalized)`; `self.write_raw(data)`; return `normalized`.
  (Validating the whole file means a file that was invalid before can be fixed with `set`, and
  a change that breaks nothing else is the only one saved.)
- **`unset(key)`**: `k = resolve_key(key)` (sections allowed); `data = self.read_raw()`;
  if `remove_path(data, k.parts)` → `write_raw(data)` and return `True`; else return `False`
  without writing.
- **`format_validation_error`**: join the errors as
  `"; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())`.
  Pass the result through `redact()`.

### 5.6 `hive/settings/secrets.py`

```python
SERVICE_NAME = "hive-ai"
BACKEND_ENV = "HIVE_SECRET_BACKEND"          # "auto" (default) | "keyring" | "file"
SECRETS_FILE = "secrets.json"                # file backend, in config_dir
NAMES_FILE = "secret_names.json"             # keyring backend's name index, in config_dir
NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
MAX_SECRET_LENGTH = 8192


def validate_secret_name(name: str) -> str: ...
def validate_secret_value(value: str) -> str: ...
def mask_secret(value: str | None) -> str: ...


class SecretStore(ABC):
    backend_name: str                        # "keyring" or "file"

    @abstractmethod
    def get(self, name: str) -> str | None: ...
    @abstractmethod
    def set(self, name: str, value: str) -> None: ...
    @abstractmethod
    def delete(self, name: str) -> bool: ...
    @abstractmethod
    def names(self) -> list[str]: ...
    @abstractmethod
    def healthcheck(self) -> str: ...        # short human description; raises SecretStoreError


class KeyringSecretStore(SecretStore):
    backend_name = "keyring"
    def __init__(self, backend: Any, config_dir: Path) -> None: ...


class FileSecretStore(SecretStore):
    backend_name = "file"
    def __init__(self, config_dir: Path) -> None: ...


def keyring_usable(backend: Any) -> bool: ...
def open_secret_store(config_dir: Path, *, environ: Mapping[str, str] | None = None,
                      keyring_backend: Any | None = None) -> SecretStore: ...
```

Rules:

- **`validate_secret_name`**: return the name if it matches `NAME_PATTERN`, else
  `SecretStoreError("Invalid secret name '<name>': use lowercase letters, digits, '.', '_',
  '-' (max 64)")`. Convention (document in `--help`): `<provider>.api_key`, e.g.
  `gemini.api_key`.
- **`validate_secret_value`**: strip a trailing `"\r\n"`/`"\n"` only. Empty → `SecretStoreError
  ("Secret value is empty")`; longer than `MAX_SECRET_LENGTH` → `SecretStoreError("Secret value
  is too long")`. Error messages never include the value.
- **`mask_secret`**: `None` → `"(not set)"`; anything else → `"********"` (always 8 stars; never
  reveal length or any character).
- Every public method validates the name (and `set` the value) first. `names()` returns a
  sorted list. `delete` returns `False` if the name was not stored.
- **`KeyringSecretStore`** — `backend` is a keyring backend object (real one from
  `keyring.get_keyring()`, or a fake in tests) used as `backend.get_password(SERVICE_NAME,
  name)`, `backend.set_password(SERVICE_NAME, name, value)`,
  `backend.delete_password(SERVICE_NAME, name)`. Keyring cannot list entries, so keep a sorted
  JSON list of **names only** in `config_dir / NAMES_FILE` (atomic write, `0600`, same helper as
  the file backend). `set` adds the name, `delete` removes it. `delete` of a name not in the
  index → return `False` without calling the backend; if the backend raises
  `keyring.errors.PasswordDeleteError`, still remove it from the index and return `True`.
  Wrap every `keyring.errors.KeyringError` as
  `SecretStoreError(f"Keyring unavailable ({type(exc).__name__}). Unlock your keyring or set
  HIVE_SECRET_BACKEND=file.")` with `from None` (the original message could contain data).
  `healthcheck` calls `backend.get_password(SERVICE_NAME, "__hive_healthcheck__")` (read
  only) and returns `f"keyring ({type(backend).__name__})"`. Never fall back to the file
  backend after the store was opened (secrets must not be split across backends).
- **`FileSecretStore`** — file `config_dir / SECRETS_FILE` holds a JSON object
  `{name: value}`. Missing file → empty. Before reading, if `st_mode & 0o077` is non-zero,
  `os.chmod(file, 0o600)`. Corrupt JSON / not an object → `SecretStoreError("Secrets file is
  corrupt: <path>")`. Writes: create `config_dir` with `mode=0o700`; write atomically like
  `SettingsFile.write_raw` (temp file in the same dir, `os.chmod(temp, 0o600)` **before**
  writing the value, then `os.replace`). Put the shared helper in this module as
  `_write_private_json(path: Path, payload: Any) -> None`. `healthcheck` reads the file (if it
  exists) and returns `f"file {path} (unencrypted)"`.
- **`keyring_usable(backend)`**: `False` if `backend` is an instance of
  `keyring.backends.fail.Keyring` or `keyring.backends.null.Keyring`, or if
  `getattr(backend, "priority", 0)` is not `> 0`; otherwise `True`. Any exception while
  reading `priority` → `False`.
- **`open_secret_store`**: `mode = (environ or os.environ).get(BACKEND_ENV, "auto")`.
  - `"file"` → `FileSecretStore(config_dir)`.
  - `"keyring"` → backend = `keyring_backend` or `keyring.get_keyring()`; if not
    `keyring_usable` → `SecretStoreError("No usable keyring backend; set
    HIVE_SECRET_BACKEND=file")`; else `KeyringSecretStore`.
  - `"auto"` → same detection; usable → `KeyringSecretStore`, otherwise `FileSecretStore`.
  - any other value → `SecretStoreError(f"Unknown {BACKEND_ENV} value: <mode>")`.
  Import `keyring` **inside** this function and inside `KeyringSecretStore` methods (keeps
  `hive` startup fast). Exceptions from `keyring.get_keyring()` count as "not usable".

### 5.7 CLI (`hive/cli/settings.py`)

```python
def install_parsers(commands: argparse._SubParsersAction) -> None: ...
def handle(args: argparse.Namespace, paths: HivePaths, console: Console, *,
           secret_store: SecretStore | None = None) -> int: ...
```

`handle` builds `SettingsFile(paths.config_file)` and, only for commands that need it,
`secret_store or open_secret_store(paths.config_dir)`. All user values are printed with
`console.print(text, markup=False, highlight=False)`.

| Command | Behaviour | Output (exact first words) | Exit |
|---|---|---|---|
| `hive settings show [KEY] [--keys]` | No KEY: effective config as YAML (`yaml.safe_dump(model_dump(mode="json"), sort_keys=False)`), then a line `Secrets (<backend_name>): name1, name2` or `Secrets (<backend_name>): none`. With KEY: YAML of that section, or `format_value` of a leaf. `--keys`: one dotted leaf key per line (`leaf_keys()`), nothing else | YAML text | 0 |
| `hive settings get KEY` | `format_value(SettingsFile.get(KEY))` | the value only | 0 |
| `hive settings set KEY VALUE` | `SettingsFile.set`; VALUE is one argv item (quote lists in the shell) | `<key> = <format_value(normalized)>` | 0 |
| `hive settings unset KEY` | `SettingsFile.unset`; then show the default via `get` | `<key> reset to default: <value>` or `<key> was not set; default: <value>` | 0 |
| `hive settings test` | Check 1: `SettingsFile.effective()` → `OK   config  <path>` or `FAIL config  <message>`. Check 2: `open_secret_store(...)` + `healthcheck()` → `OK   secrets <description>` or `FAIL secrets <message>`; if the backend is `file`, add `WARN secrets keys are stored unencrypted; install/unlock a keyring for better protection` | lines as given | 0 if no FAIL, else 1 |
| `hive settings secret set NAME [--stdin]` | Read the value with `getpass.getpass(f"Value for {name}: ")`, or with `--stdin` one line from `sys.stdin` (look up `sys.stdin` at call time). **Never accept the value as an argv argument.** `store.set`. If backend is `file`, also print the WARN line above | `Stored secret <name> in <backend_name>: ********` | 0 |
| `hive settings secret delete NAME` | `store.delete`; `False` → `SecretStoreError(f"No secret named {name}")` | `Deleted secret <name>` | 0 / 1 |
| `hive settings secret list-names` | Rich `Table(title="Secrets")` with columns `Name`, `Backend`, `Value`; Value is always `mask_secret(...)` of a non-None marker (i.e. `********`) — do **not** call `get` | table, or `No secrets stored (<backend_name>)` | 0 |

Parser layout (argparse dests): top-level parser `settings` with
`add_subparsers(dest="settings_command", required=True)`; `secret` has
`add_subparsers(dest="secret_command", required=True)`. Give every parser a one-line `help`.
`secret set --help` must mention the naming convention and that the value is read from a hidden
prompt or stdin.

### 5.8 `hive/cli/app.py` — exactly these additions

1. Import, next to the memory import:
   `from hive.cli.settings import install_parsers as install_settings_parsers, handle as handle_settings`
2. In `_parser()`, after `install_memory_parsers(commands)`: `install_settings_parsers(commands)`
3. In `main()`, between `base_paths = resolve_paths()` and `config = load_config(...)`:
   ```python
           if args.command == "settings":
               return handle_settings(args, base_paths, console)
   ```
   This runs **before** `load_config`, so `hive settings` still works (and can repair the file)
   when `config.yaml` is invalid. It uses `base_paths` (same file `hive config edit` points to).

## 6. Error handling summary

| Situation | Error | Message must contain | File changed? |
|---|---|---|---|
| Unknown / malformed key | `SettingsError` | the key and valid children | No |
| Value fails schema | `SettingsError` | `Invalid value for <key>` + pydantic message | No |
| `set` on a section | `SettingsError` | `is a section` | No |
| Value looks like a secret | `SettingsError` | `hive settings secret set` | No |
| config.yaml not a mapping / bad YAML | `SettingsError` | the path | No |
| Write fails | `SettingsError` | `Cannot write` | No (temp removed) |
| Bad secret name / empty / too long | `SecretStoreError` | the name (never the value) | No |
| Keyring error | `SecretStoreError` | `Keyring unavailable`, exception **type** only | No |
| Delete missing secret | `SecretStoreError` | `No secret named` | No |

All exit code 1 through the existing `except HiveError` in `main()`.

## 7. Unit tests (write all; names are mandatory)

Shared rules: use `tmp_path`; CLI tests set `HIVE_CONFIG_DIR`, `HIVE_DATA_DIR`,
`HIVE_STATE_DIR` to `tmp_path/...` **and** `HIVE_SECRET_BACKEND=file` with `monkeypatch.setenv`,
call `main([...])`, read output with `capsys`. No test may use the real keyring: keyring tests
pass a fake backend object defined in the test file:

```python
class FakeKeyring:
    priority = 5
    def __init__(self, fail: bool = False): self.data, self.fail = {}, fail
    def get_password(self, service, name): ...   # raise keyring.errors.KeyringError("boom") if fail
    def set_password(self, service, name, value): ...
    def delete_password(self, service, name): ...  # raise PasswordDeleteError if missing
```

**`tests/unit/test_settings_keys.py`**
1. `test_resolve_key_leaf_and_section` — `awareness.daily_brief_time` → leaf; `awareness` → section.
2. `test_resolve_key_unknown_segment_lists_valid_children` — `awareness.nope` → message contains `daily_brief_time` and `notify_channels`.
3. `test_resolve_key_rejects_empty_segments` — `""`, `"a..b"`, `".core"` raise `SettingsError`.
4. `test_resolve_key_rejects_path_below_leaf` — `core.language.x`.
5. `test_parse_value_variants` — `"5"`→`"5"`, `"true"`→`"true"`, `"null"`→`None`, `"10:30"`→`"10:30"`, `"[desktop, chat]"`→list, `'{"a": 1}'`→dict, `"[unclosed"` raises.
6. `test_format_value_variants` — None, bool, list (JSON), dict (YAML), int.
7. `test_set_path_and_remove_path_prune_empty_parents`.
8. `test_new_section_defaults` — `HiveConfig()` gives `"08:00"`, `["desktop","chat"]`, `["claude_cli","gemini_free"]`, `["claude_cli"]`.
9. `test_daily_brief_time_validation` — accepts `"00:00"`, `"23:59"`; rejects `"24:00"`, `"8:00"`, `"ab:cd"`; int `630` becomes `"10:30"`.
10. `test_notify_channels_rejects_unknown_and_duplicates`.
11. `test_provider_lists_validate_names_and_duplicates` — rejects `"Bad Name"`, duplicates, and empty `provider_order`; allows empty `allowed_private_providers`.

**`tests/unit/test_settings_store.py`**
12. `test_set_creates_file_with_normalized_value` — no file; `set("multi_agent.max_active_agents", "5")` → YAML holds int `5`; file mode `0o600`.
13. `test_set_preserves_other_keys` — existing `core.language` and `voice.enabled` survive.
14. `test_set_invalid_value_leaves_file_unchanged` — bytes identical; message contains the key.
15. `test_set_section_rejected`.
16. `test_set_rejects_secret_looking_value` — e.g. `"sk-" + "a" * 24`.
17. `test_set_list_and_time_round_trip_through_load_config` — `notify_channels "[desktop]"`, `daily_brief_time "10:30"`; `load_config(path)` returns them.
18. `test_unset_reverts_to_default_and_prunes_section`.
19. `test_unset_missing_key_returns_false_without_writing` — file mtime/bytes unchanged (or file still absent).
20. `test_read_raw_rejects_non_mapping_and_bad_yaml`.
21. `test_set_repairs_previously_invalid_file` — file has `retry: {max_retries: 3}`; `set("retry.max_retries", "1")` succeeds.
22. `test_write_failure_keeps_original_and_removes_temp` — monkeypatch `os.replace` to raise `OSError`; `SettingsError`; original bytes intact; no `.config-*.tmp` left.

**`tests/unit/test_settings_secrets.py`**
23. `test_file_store_round_trip_and_permissions` — set/get/names/delete; file `0o600`, dir `0o700`.
24. `test_file_store_tightens_loose_permissions` — pre-create file `0o644`; after `get`, mode `0o600`.
25. `test_secret_name_validation`.
26. `test_secret_value_validation_never_echoes_value` — empty and too-long values; message excludes the value.
27. `test_keyring_store_with_fake_backend` — service is `"hive-ai"`; `secret_names.json` contains the name and **not** the value.
28. `test_keyring_store_wraps_backend_errors` — `FakeKeyring(fail=True)` → `SecretStoreError` with `Keyring unavailable`, no `"boom"`.
29. `test_open_secret_store_auto_falls_back_to_file` — `keyring_backend=keyring.backends.fail.Keyring()`, `environ={}` → `FileSecretStore`.
30. `test_open_secret_store_auto_uses_usable_keyring` — `FakeKeyring()` → `KeyringSecretStore`.
31. `test_open_secret_store_forced_modes` — `file`; `keyring` with fail backend raises; `bogus` raises.
32. `test_mask_secret` — `None` → `"(not set)"`; any value → `"********"`.

**`tests/unit/test_settings_cli.py`**
33. `test_cli_settings_set_get_unset` — exit codes 0; `get` prints the new value then the default after `unset`.
34. `test_cli_settings_get_list_prints_exact_json` — `get awareness.notify_channels` stripped output equals `["desktop", "chat"]` exactly (proves Rich markup/highlighting is off); `show awareness` output contains `daily_brief_time`.
35. `test_cli_settings_show_keys_lists_new_keys` — `show --keys` contains `manager.provider_order`.
36. `test_cli_settings_invalid_value_exit_1` — e.g. `set multi_agent.max_active_agents 0`.
37. `test_cli_settings_works_when_config_invalid` — invalid file: `main(["config-check"]) == 1`, then `settings set retry.max_retries 1` returns 0 and `config-check` returns 0.
38. `test_cli_secret_set_from_stdin_is_never_printed` — monkeypatch `sys.stdin` with `io.StringIO("topsecretvalue123\n")`; run `secret set gemini.api_key --stdin`, `secret list-names`, `settings show`; the value appears in no output and not in `config.yaml`; the name appears in `list-names`.
39. `test_cli_secret_delete_missing_exit_1`.
40. `test_cli_settings_test_ok_with_file_backend_warning` — exit 0; output contains `OK` and `WARN`.
41. `test_cli_settings_test_fails_on_invalid_config` — exit 1; output contains `FAIL`.

## 8. Done when

The checklist in [CODING_GUIDELINES.md §5](CODING_GUIDELINES.md#5-definition-of-done-check-every-box-in-your-final-report)
is complete, the full suite passes (71 existing + 41 new = 112), and these work by hand in a
temp dir (`HIVE_CONFIG_DIR=$(mktemp -d)`):
`hive settings set awareness.daily_brief_time 07:30`, `hive settings get awareness.daily_brief_time`,
`hive settings set awareness.notify_channels "[desktop]"`, `hive settings test`,
`printf 'x\n' | HIVE_SECRET_BACKEND=file hive settings secret set demo.api_key --stdin`,
`hive settings secret list-names`.
