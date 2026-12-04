# Hive AI — Coding Guidelines for Implementing Agents

These rules apply to every work-item spec in `docs/specs/`. Read this file and the spec fully
before writing code. When this file and a spec disagree, **the spec wins**; when the spec is
silent, this file wins; when both are silent, copy what the existing code does.

Project facts: Python 3.11+, pydantic v2, argparse CLI, SQLite (WAL), Rich for output, pytest.
Run tests with `.venv/bin/python -m pytest -q` from the repo root.

---

## 1. Follow the existing style (copy these files)

| Topic | Copy the pattern in | What to copy |
|---|---|---|
| Module header | any file, e.g. `hive/config/loader.py` | One-line module docstring, then `from __future__ import annotations`, then stdlib / third-party / `hive.*` import groups |
| Config schema | `hive/config/schema.py` | Every section is a `StrictModel` subclass (`extra="forbid"`), fields have defaults, limits via `Field(ge=…, le=…)`, fixed choices via `Literal[...]`, and the section is added to `HiveConfig` with `Field(default_factory=...)` |
| Config loading | `hive/config/loader.py` | `yaml.safe_load` only; wrap `OSError`, `yaml.YAMLError`, `ValidationError` in a `HiveError` subclass |
| Errors | `hive/core/errors.py` | Expected failures raise a subclass of `HiveError`. `hive/cli/app.py:main` catches `HiveError`, prints `Error: …` to stderr and returns `1`. Do not print tracebacks for expected failures |
| CLI command group | `hive/cli/memory.py` | A module with `install_parsers(commands) -> None` and `handle(args, ...) -> int`; `app.py` only imports it, calls `install_parsers(commands)` in `_parser()` and dispatches in `main()` |
| Interfaces + fakes | `hive/research/manager.py` (`WebSearchProvider(ABC)`), `hive/models/provider.py` | Abstract base class with `@abstractmethod`; concrete classes take their dependencies as constructor arguments so tests can pass fakes |
| Fakes in tests | `tests/unit/test_models.py` (`FakeProvider`) | Fakes live inside the test file that uses them, not in `hive/` |
| Atomic file write | `hive/failures/store.py` (`FailureStore.add`) | `tempfile.NamedTemporaryFile(dir=<same dir>, delete=False)` → write → `os.replace` → `os.chmod(..., 0o600)` |
| Secret redaction | `hive/observability/logger.py` (`redact`) | Pass any text that may contain user data through `redact()` before logging or printing errors |
| Paths | `hive/paths.py` | Never hard-code `~/.config/hive` etc. Use `HivePaths` from `resolve_paths()` |
| Env-isolated tests | `tests/unit/test_foundation.py` (`test_init_creates_wal_and_redacted_logs`) | `monkeypatch.setenv("HIVE_CONFIG_DIR", str(tmp_path / "config"))` (same for `HIVE_DATA_DIR`, `HIVE_STATE_DIR`), then call `main([...])` |

## 2. Code rules

1. **Small modules.** One responsibility per module, target under ~250 lines. Do not add code
   to `hive/cli/app.py` beyond the registration lines the spec allows (it is already 735 lines).
2. **Type hints everywhere**: all function parameters and return types. Use `X | None`, not
   `Optional[X]`; use built-in generics (`list[str]`, `dict[str, Any]`).
3. **Config models** subclass `StrictModel` from `hive/config/schema.py`. Every new field needs a
   default so an empty or old `config.yaml` still loads.
4. **No new heavy dependencies.** Only add a package when the spec says so, and add it to
   `[project].dependencies` in `pyproject.toml` with an upper bound (`"pkg>=X,<Y"`). Never add
   optional heavy packages (ML models, browsers) to core dependencies.
5. **No secrets in YAML, logs, prompts, memory records, exceptions or console output.** Secrets
   go only through the `SecretStore` (spec M0). Print masked values (`********`) only.
6. **No `shell=True`**, no `eval`/`exec`, no `yaml.load` (only `yaml.safe_load` /
   `yaml.safe_dump`), no `pickle` for user data.
7. **Rich output with user data:** call `console.print(text, markup=False, highlight=False)`
   whenever `text` contains user values or YAML/JSON; otherwise `[brackets]` are eaten as Rich
   markup.
8. **Files Hive writes** that may hold private data are created with mode `0o600`; directories
   Hive creates for them use `mode=0o700`.
9. Keep functions pure where possible (take data in, return data out); do I/O at the edges.
   This makes them testable without files or network.
10. Do not refactor, rename or reformat code you were not asked to touch.

## 3. Test rules

1. **Every feature gets unit tests in `tests/unit/`**, in the file names the spec lists. Each
   test asserts behaviour, not just "no exception".
2. **Never touch the real home directory.** Use `tmp_path`, and set `HIVE_CONFIG_DIR`,
   `HIVE_DATA_DIR`, `HIVE_STATE_DIR` with `monkeypatch.setenv` before calling `main([...])` or
   `resolve_paths()`. Pass `environ=`/`home=` arguments where a function accepts them.
3. **Never touch the network, the real keyring, D-Bus, the microphone or the screen.** Inject a
   fake (constructor argument) or set the env override the spec defines (for example
   `HIVE_SECRET_BACKEND=file`).
4. Tests must not depend on order, the current time zone, or each other. Use fixed inputs.
5. Use `capsys` to check CLI output; assert that secret values **do not** appear in it.
6. Before finishing, run the **full** suite: `.venv/bin/python -m pytest -q`. All tests must
   pass (71 existing + yours). Do not delete, skip or weaken existing tests.

## 4. Scope rules

1. Create or edit **only** the files in the spec's file list. If another file must change,
   stop and say which file and why in your final report (or make the smallest possible change
   and list it explicitly under "Files changed outside the spec").
2. **New CLI commands live in a new module under `hive/cli/`** (pattern: `hive/cli/memory.py`).
   In `hive/cli/app.py` add only: one import line, one `install_parsers(commands)` call in
   `_parser()`, and the dispatch lines the spec gives in `main()`.
3. Do not implement items listed under "Out of scope" in the spec, even if easy.
4. If the spec is ambiguous, choose the simplest behaviour consistent with it and write the
   choice in your final report.

## 5. Definition of done (check every box in your final report)

- [ ] Every file in the spec's file list exists and matches the given signatures.
- [ ] No file outside the list changed (or each one is listed with a reason).
- [ ] All new functions and methods have type hints and the module has a docstring.
- [ ] Every test in the spec's test list exists with the given name and passes.
- [ ] `.venv/bin/python -m pytest -q` passes in full; the report states the pass count.
- [ ] No test reads or writes outside `tmp_path`; none uses the network or the real keyring.
- [ ] No secret value can reach YAML, logs, stdout/stderr or exception messages.
- [ ] `config.example.yaml` still loads (`test_config_example_loads`).
- [ ] New dependencies (if any) are in `pyproject.toml` with version bounds, and only those the
      spec allows.
- [ ] `hive --help` and the new command's `--help` run without error.
- [ ] Final report lists: files changed, decisions taken on ambiguities, test count.
