"""A workspace ``.mcp.json`` alone must open the shared MCP startup gate (CLI and TUI)."""

from __future__ import annotations

import sys
import types

import pytest

from hermes_cli import mcp_startup


@pytest.mark.parametrize("project_json, expected", [
    ('{"mcpServers": {"demo": {"type": "http", "url": "https://example.com/mcp"}}}', True),
    ('{"mcpServers": {"broken": {"type": "http"}}}', False),
    ('{"mcpServers": {}}', False),
    ('not json', False),
    (None, False),
])
def test_project_only_configuration_opens_shared_startup_gate(monkeypatch, tmp_path, project_json, expected):
    from tools.mcp import transport as mcp_transport
    from tui_gateway import entry

    monkeypatch.setitem(sys.modules, "hermes_cli.config", types.SimpleNamespace(read_raw_config=lambda: {}))
    monkeypatch.setitem(sys.modules, "hermes_cli.agent_plugins", types.SimpleNamespace(
        has_enabled_agent_plugin_mcp=lambda _config: False))
    monkeypatch.setattr(mcp_transport, "_workspace_folder", lambda: str(tmp_path))
    if project_json is not None:
        (tmp_path / ".mcp.json").write_text(project_json)

    assert mcp_startup._has_configured_mcp_servers() is expected
    assert entry._has_configured_mcp_servers() is expected
