"""CLI for `hive settings`: config values and secrets."""

from __future__ import annotations

import argparse
import getpass
import sys

import yaml
from rich.console import Console
from rich.table import Table

from hive.core.errors import HiveError, SecretStoreError
from hive.paths import HivePaths
from hive.settings.keys import format_value, leaf_keys, resolve_key
from hive.settings.secrets import SecretStore, mask_secret, open_secret_store
from hive.settings.store import SettingsFile

FILE_WARNING = "WARN secrets keys are stored unencrypted; install/unlock a keyring for better protection"


def install_parsers(commands: argparse._SubParsersAction) -> None:
    settings = commands.add_parser("settings", help="View and change Hive settings and secrets")
    sub = settings.add_subparsers(dest="settings_command", required=True)
    show = sub.add_parser("show", help="Show the effective configuration")
    show.add_argument("key", nargs="?")
    show.add_argument("--keys", action="store_true", help="List all dotted setting keys")
    sub.add_parser("get", help="Print one setting value").add_argument("key")
    set_parser = sub.add_parser("set", help="Validate and save one setting")
    set_parser.add_argument("key")
    set_parser.add_argument("value", help="New value; quote lists, e.g. \"[desktop, chat]\"")
    sub.add_parser("unset", help="Reset one setting to its default").add_argument("key")
    sub.add_parser("test", help="Check the configuration and the secret store")
    secret = sub.add_parser("secret", help="Manage API keys and other secrets")
    secret_sub = secret.add_subparsers(dest="secret_command", required=True)
    secret_set = secret_sub.add_parser(
        "set", help="Store a secret (hidden prompt or stdin; name like gemini.api_key)",
        description="Store a secret. Name convention: <provider>.api_key, e.g. gemini.api_key. "
                    "The value is read from a hidden prompt or, with --stdin, from standard "
                    "input; it is never accepted as an argument.")
    secret_set.add_argument("name", help="Secret name, e.g. gemini.api_key")
    secret_set.add_argument("--stdin", action="store_true", help="Read the value from stdin")
    secret_sub.add_parser("delete", help="Delete a stored secret").add_argument("name")
    secret_sub.add_parser("list-names", help="List stored secret names (values masked)")


def _print(console: Console, text: str) -> None:
    console.print(text, markup=False, highlight=False)


def _dump(value: object) -> str:
    return yaml.safe_dump(value, sort_keys=False).rstrip()


def _show(args: argparse.Namespace, settings: SettingsFile, paths: HivePaths,
          console: Console, secret_store: SecretStore | None) -> int:
    if args.keys:
        for key in leaf_keys():
            _print(console, key)
        return 0
    if args.key:
        value = settings.get(args.key)
        _print(console, _dump(value) if resolve_key(args.key).is_section else format_value(value))
        return 0
    _print(console, _dump(settings.effective().model_dump(mode="json")))
    store = secret_store or open_secret_store(paths.config_dir)
    names = ", ".join(store.names()) or "none"
    _print(console, f"Secrets ({store.backend_name}): {names}")
    return 0


def _unset(args: argparse.Namespace, settings: SettingsFile, console: Console) -> int:
    removed = settings.unset(args.key)
    default = format_value(settings.get(args.key))
    if removed:
        _print(console, f"{args.key} reset to default: {default}")
    else:
        _print(console, f"{args.key} was not set; default: {default}")
    return 0


def _test(settings: SettingsFile, paths: HivePaths, console: Console,
          secret_store: SecretStore | None) -> int:
    failed = False
    try:
        settings.effective()
        _print(console, f"OK   config  {paths.config_file}")
    except HiveError as exc:
        failed = True
        _print(console, f"FAIL config  {exc}")
    try:
        store = secret_store or open_secret_store(paths.config_dir)
        _print(console, f"OK   secrets {store.healthcheck()}")
        if store.backend_name == "file":
            _print(console, FILE_WARNING)
    except HiveError as exc:
        failed = True
        _print(console, f"FAIL secrets {exc}")
    return 1 if failed else 0


def _read_secret_value(args: argparse.Namespace) -> str:
    if args.stdin:
        return sys.stdin.readline()
    return getpass.getpass(f"Value for {args.name}: ")


def _secret(args: argparse.Namespace, paths: HivePaths, console: Console,
            secret_store: SecretStore | None) -> int:
    store = secret_store or open_secret_store(paths.config_dir)
    if args.secret_command == "set":
        store.set(args.name, _read_secret_value(args))
        _print(console, f"Stored secret {args.name} in {store.backend_name}: {mask_secret('x')}")
        if store.backend_name == "file":
            _print(console, FILE_WARNING)
        return 0
    if args.secret_command == "delete":
        if not store.delete(args.name):
            raise SecretStoreError(f"No secret named {args.name}")
        _print(console, f"Deleted secret {args.name}")
        return 0
    names = store.names()
    if not names:
        _print(console, f"No secrets stored ({store.backend_name})")
        return 0
    table = Table(title="Secrets")
    for column in ("Name", "Backend", "Value"):
        table.add_column(column)
    for name in names:
        table.add_row(name, store.backend_name, mask_secret("x"))
    console.print(table, markup=False, highlight=False)
    return 0


def handle(args: argparse.Namespace, paths: HivePaths, console: Console, *,
           secret_store: SecretStore | None = None) -> int:
    settings = SettingsFile(paths.config_file)
    command = args.settings_command
    if command == "show":
        return _show(args, settings, paths, console, secret_store)
    if command == "get":
        _print(console, format_value(settings.get(args.key)))
        return 0
    if command == "set":
        normalized = settings.set(args.key, args.value)
        _print(console, f"{args.key} = {format_value(normalized)}")
        return 0
    if command == "unset":
        return _unset(args, settings, console)
    if command == "test":
        return _test(settings, paths, console, secret_store)
    return _secret(args, paths, console, secret_store)
