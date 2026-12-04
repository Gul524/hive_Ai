"""Hive manager agent: conversation loop, tool registry and MCP server."""

from __future__ import annotations

from hive.manager.loop import Manager, ManagerReply
from hive.manager.registry import ToolContext, ToolRegistry, wrap_tool_result
from hive.manager.tools import build_registry

__all__ = ["Manager", "ManagerReply", "ToolContext", "ToolRegistry", "build_registry",
           "wrap_tool_result"]
