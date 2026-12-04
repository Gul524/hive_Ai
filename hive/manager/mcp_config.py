"""Write the MCP config file that points the Claude CLI at `python -m hive mcp-serve`."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from hive.core.errors import ManagerError
from hive.manager.mcp_server import SERVER_NAME
from hive.manager.registry import ToolRegistry
from hive.models.factory import CLAUDE_WORKDIR
from hive.paths import HivePaths

MCP_CONFIG_FILE = "hive_mcp.json"      # under paths.state_dir / CLAUDE_WORKDIR


def mcp_tool_names(registry: ToolRegistry) -> list[str]:
    return [f"mcp__{SERVER_NAME}__{name}" for name in registry.names()]


def write_mcp_config(base_paths: HivePaths, paths: HivePaths, *,
                     python: str = sys.executable) -> Path:
    directory = paths.state_dir / CLAUDE_WORKDIR
    target = directory / MCP_CONFIG_FILE
    payload = {"mcpServers": {SERVER_NAME: {
        "type": "stdio", "command": python, "args": ["-m", "hive", "mcp-serve"],
        "env": {"HIVE_CONFIG_DIR": str(base_paths.config_dir),
                "HIVE_DATA_DIR": str(paths.data_dir),
                "HIVE_STATE_DIR": str(paths.state_dir)}}}}
    tmp_name: str | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False,
                                         prefix=".hive_mcp.", suffix=".tmp") as handle:
            tmp_name = handle.name
            handle.write(json.dumps(payload, indent=2))
        os.replace(tmp_name, target)
        tmp_name = None
        os.chmod(target, 0o600)
    except OSError:
        raise ManagerError("Cannot write the MCP config file", code="storage") from None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return target
