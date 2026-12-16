"""Subscription usage tool: read current usage status for all configured providers."""

from __future__ import annotations

import json
from typing import Optional

from tools.registry import registry, tool_error, tool_result


def subscription_usage_tool(provider: Optional[str] = None, read_only: bool = True) -> str:
    """
    Fetch current subscription usage for the active provider or all providers with credentials.
    
    Args:
        provider: Specific provider to check (e.g., "anthropic", "openai-codex", "openrouter").
                  If None, checks all providers that have configured credentials.
        read_only: If True, uses read-only fetchers that don't attempt credential refresh.
                   If False, may rotate/refresh credentials on failure.
    
    Returns:
        JSON string with usage info per provider, or error message.
    """
    from agent.account_usage import fetch_account_usage
    import os
    
    # If a specific provider is requested, fetch just that one
    if provider:
        provider = provider.strip().lower()
        if not provider:
            return tool_error("provider cannot be empty")
        
        # fetch_account_usage handles credential resolution internally
        snapshot = fetch_account_usage(provider, read_only=read_only)
        if snapshot is None:
            return tool_error(f"Could not fetch usage for '{provider}' (no credentials or fetch failed)")
        
        return tool_result(_format_snapshot(snapshot))
    
    # Otherwise, check all known providers that have credentials
    known_providers = ["anthropic", "openai-codex", "openrouter"]
    results = {}
    
    for prov in known_providers:
        if _provider_has_credentials(prov):
            snapshot = fetch_account_usage(prov, read_only=read_only)
            if snapshot and snapshot.available:
                results[prov] = _format_snapshot(snapshot)
            elif snapshot:
                results[prov] = {"error": snapshot.unavailable_reason or "Usage data unavailable"}
            else:
                results[prov] = {"error": "Fetch failed or no credentials"}
    
    if not results:
        return tool_result({"message": "No providers with configured credentials found"})
    
    return tool_result(results)


def _provider_has_credentials(provider: str) -> bool:
    """Check if a provider has any credentials configured."""
    from agent.credential_pool import load_pool
    from agent.anthropic_credentials import resolve_anthropic_token
    from hermes_cli.auth import _read_codex_tokens
    import os
    
    provider = provider.strip().lower()
    
    if provider == "anthropic":
        # Check for Anthropic credentials
        token = os.environ.get("ANTHROPIC_TOKEN") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if token or api_key:
            return True
        # Check credential pool
        try:
            pool = load_pool("anthropic")
            if pool and pool.entries:
                return True
        except Exception:
            pass
        # Check ~/.claude/.credentials.json
        from pathlib import Path
        claude_creds = Path.home() / ".claude" / ".credentials.json"
        if claude_creds.exists():
            return True
        return False
    
    elif provider == "openai-codex":
        # Check for Codex credentials
        try:
            tokens = _read_codex_tokens()
            if tokens:
                return True
        except Exception:
            pass
        # Check OPENAI_API_KEY with codex base_url
        api_key = os.environ.get("OPENAI_API_KEY")
        base_url = os.environ.get("OPENAI_BASE_URL") or os.environ.get("CODEX_BASE_URL")
        if api_key and base_url and "codex" in base_url.lower():
            return True
        return False
    
    elif provider == "openrouter":
        api_key = os.environ.get("OPENROUTER_API_KEY")
        return bool(api_key)
    
    return False


def _get_provider_credentials(provider: str) -> tuple[Optional[str], Optional[str]]:
    """Get base_url and api_key for a provider from environment/credential pool."""
    from agent.anthropic_credentials import resolve_anthropic_token
    from hermes_cli.auth import _read_codex_tokens
    import os
    
    provider = provider.strip().lower()
    base_url = None
    api_key = None
    
    if provider == "anthropic":
        # Try to resolve Anthropic token
        token = resolve_anthropic_token()
        if token:
            if _is_oauth_token(token):
                # For OAuth, we use the token as api_key with anthropic base_url
                api_key = token
                base_url = "https://api.anthropic.com"
            else:
                api_key = token
                base_url = "https://api.anthropic.com"
    
    elif provider == "openai-codex":
        # Try to resolve Codex credentials
        tokens = _read_codex_tokens()
        if tokens:
            # Use the first available token
            for t in tokens:
                if t.get("access_token"):
                    api_key = t["access_token"]
                    base_url = t.get("base_url") or "https://chatgpt.com/backend-api/codex"
                    break
        # Fallback to OPENAI_API_KEY with codex base_url
        if not api_key:
            api_key = os.environ.get("OPENAI_API_KEY")
            base_url = os.environ.get("OPENAI_BASE_URL") or os.environ.get("CODEX_BASE_URL") or "https://chatgpt.com/backend-api/codex"
    
    elif provider == "openrouter":
        api_key = os.environ.get("OPENROUTER_API_KEY")
        base_url = "https://openrouter.ai/api/v1"
    
    return base_url, api_key


def _is_oauth_token(token: str) -> bool:
    """Check if token looks like an OAuth token (JWT format)."""
    return token.count(".") == 2 and len(token) > 100


def _format_snapshot(snapshot) -> dict:
    """Format an AccountUsageSnapshot into a JSON-serializable dict."""
    result = {
        "provider": snapshot.provider,
        "source": snapshot.source,
        "fetched_at": snapshot.fetched_at.isoformat() if snapshot.fetched_at else None,
        "title": snapshot.title,
        "plan": snapshot.plan,
        "available": snapshot.available,
        "identity": snapshot.identity,
        "usage_window": snapshot.usage_window,
    }
    
    if snapshot.windows:
        result["windows"] = [
            {
                "label": w.label,
                "used_percent": w.used_percent,
                "reset_at": w.reset_at.isoformat() if w.reset_at else None,
                "detail": w.detail,
                "scope": w.scope,
            }
            for w in snapshot.windows
        ]
    
    if snapshot.details:
        result["details"] = list(snapshot.details)
    
    if snapshot.unavailable_reason:
        result["unavailable_reason"] = snapshot.unavailable_reason
    
    if snapshot.raw:
        result["raw"] = snapshot.raw
    
    return result


# Register the tool
registry.register(
    name="subscription_usage",
    description="Fetch current subscription usage/limits for configured AI providers (Anthropic, Codex, OpenRouter).",
    schema={
        "type": "object",
        "properties": {
            "provider": {
                "type": ["string", "null"],
                "description": "Specific provider to check (anthropic, openai-codex, openrouter). If omitted, checks all providers with credentials."
            },
            "read_only": {
                "type": "boolean",
                "description": "If true, uses read-only fetchers that don't attempt credential refresh (default: true).",
                "default": True
            }
        },
        "required": []
    },
    handler=subscription_usage_tool,
    toolset="utility",
    emoji="📊",
)