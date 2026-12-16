"""Shared helpers for the per-profile MCP lifecycle RPCs (mcp.servers.*).

Published onto ``tui_gateway.server`` as ``_mcp_summarize_server`` so the rebound handler
bodies in methods_tools resolve it.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Mapping

logger = logging.getLogger(__name__)


def server_configs_with_sources(config_servers: Mapping[str, dict]) -> tuple[dict[str, dict], dict[str, str | None]]:
    from hermes_cli.mcp_config import server_configs_with_sources as _merge_sources

    return _merge_sources(config_servers)


def server_configs_with_origins(
    config_servers: Mapping[str, dict],
) -> tuple[dict[str, dict], dict[str, tuple[str, str | None]]]:
    """Merge config, portable plugin and project MCP servers without writing project entries.

    Returns ``(servers, origins)``; ``origins[name]`` is ``(source, plugin)`` with source one of
    ``config`` / ``plugin`` / ``project``."""
    servers, plugins = server_configs_with_sources(config_servers)
    own = {name for name, cfg in config_servers.items() if isinstance(cfg, dict)}
    origins: dict[str, tuple[str, str | None]] = {
        name: ("config", None) if name in own else ("plugin", plugins.get(name)) for name in servers
    }
    try:
        from tools.mcp.transport import _filter_suspicious_mcp_servers, _load_project_mcp_json

        for name, cfg in _filter_suspicious_mcp_servers(_load_project_mcp_json()).items():
            if name not in servers:
                servers[name] = dict(cfg)
                origins[name] = ("project", None)
    except Exception:
        logger.debug("Failed to load project .mcp.json servers", exc_info=True)
    return servers, origins


def plugin_server_descriptions() -> dict[str, str]:
    """Return owning plugin descriptions for portable MCP servers in the active profile."""
    try:
        from hermes_cli.plugins import discover_plugins, get_plugin_manager

        discover_plugins()
        manager = get_plugin_manager()
        desc_fn = getattr(manager, "get_portable_mcp_server_descriptions", None)
        return desc_fn() if callable(desc_fn) else {}
    except Exception:
        logger.debug("Failed to load portable MCP server descriptions", exc_info=True)
        return {}


def server_write_error(name: str, origins: Mapping[str, tuple[str, str | None]]) -> str | None:
    source, plugin = origins.get(name, ("config", None))
    if source == "plugin":
        return f"server '{name}' is provided by plugin '{plugin}' and cannot be modified"
    if source == "project":
        return f"server '{name}' comes from the workspace .mcp.json; edit that file instead"
    return None


def test_mcp_server_rpc(name: str, cfg: dict, *, refresh: bool = False) -> dict[str, Any]:
    """Run live-first MCP test for ``mcp.servers.test`` and normalize error responses."""
    from hermes_cli import mcp_config as mc

    needs_oauth_token = cfg.get("auth") == "oauth"
    try:
        return mc.probe_or_live_mcp_server(name, cfg, refresh=refresh)
    except Exception as exc:
        logger.debug("mcp.servers.test probe failed for '%s'", name, exc_info=True)
        return {
            "ok": False,
            "error": str(exc),
            "tools": [],
            "oauth_needed": needs_oauth_token,
            "oauth_tokens_present": mc._oauth_tokens_present(name) if needs_oauth_token else None,
        }


def start_mcp_oauth_rpc(
    name: str,
    servers: Mapping[str, dict],
    plugins: Mapping[str, Any],
    *,
    client_redirect_uri: str | None = None,
) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    """Validate and start an MCP OAuth flow for ``mcp.servers.oauth.start``."""
    from hermes_cli.config_backend import ConfigIgnoredError, user_config_ignored
    from hermes_constants import get_hermes_home
    from tui_gateway import mcp_oauth_sessions

    if name not in servers:
        return None, (4064, f"server '{name}' not found")
    # *plugins* is either ``name -> plugin`` or ``name -> (source, plugin)`` (server_configs_with_origins).
    origin = plugins.get(name)
    source, plugin = origin if isinstance(origin, tuple) else ("config" if origin is None else "plugin", origin)
    persist_config = source == "config"
    if persist_config and user_config_ignored():
        return None, (4001, str(ConfigIgnoredError()))
    cfg = dict(servers[name])
    if not cfg.get("url"):
        return None, (4001, "stdio servers authenticate via env keys, not OAuth")
    if cfg.get("headers") and cfg.get("auth") != "oauth":
        return None, (4001, "this server uses header/API-key auth, not OAuth")
    cfg["auth"] = "oauth"
    hermes_home = str(get_hermes_home().expanduser().resolve(strict=False))
    try:
        result = mcp_oauth_sessions.start_flow(
            hermes_home, name, cfg, persist_config=persist_config, client_redirect_uri=client_redirect_uri
        )
    except ValueError as exc:
        return None, (4001, str(exc))
    return {"ok": True, **{k: result[k] for k in ("session_id", "auth_url", "flow")}}, None


def summarize_server(
    name: str, cfg: dict, plugin: str | None = None, source: str | None = None, *, description: str | None = None
) -> dict[str, Any]:
    from hermes_cli.mcp_config import _oauth_tokens_present
    from tools.mcp.models import mcp_server_enabled

    cfg = cfg if isinstance(cfg, dict) else {}
    transport = "http" if cfg.get("url") else ("stdio" if cfg.get("command") else "unknown")
    auth = cfg.get("auth")
    headers = cfg.get("headers") or {}
    if not auth and isinstance(headers, dict) and any(str(key).lower() == "authorization" for key in headers):
        auth = "header"
    out: dict[str, Any] = {
        "name": name,
        "transport": transport,
        "url": cfg.get("url"),
        "command": cfg.get("command"),
        "args": list(cfg.get("args") or []),
        "env": sorted(str(k) for k in (cfg.get("env") or {})),
        "auth": auth,
        "oauth_tokens_present": _oauth_tokens_present(name) if auth == "oauth" else None,
        "enabled": mcp_server_enabled(cfg),
        "tools": cfg.get("tools"),
        "source": source or ("plugin" if plugin is not None else "config"),
        "plugin": plugin,
    }
    if description:
        out["description"] = description
    return out


def record_mcp_add(server_config: Mapping[str, Any], saved: bool) -> None:
    """Count an ``mcp.servers.add`` as an MCP extension install. A save fails only on a suspicious
    command/args configuration (``_save_mcp_server`` returns False)."""
    from hermes_cli.mcp_config import record_mcp_install

    record_mcp_install("url" if server_config.get("url") else "local", None, "success" if saved else "failed",
                       failure_class=None if saved else "config_rejected")
