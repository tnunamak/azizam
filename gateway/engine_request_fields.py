"""Service-declared body fields, outside the router's request controls."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from gateway import paid_request_fields

FIELD = "extra_request_fields"
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Reserved by the pinned router, its deployment credentials or the gateway.
# Normal inference fields continue to pass through the separate public allowlist.
_RESERVED = frozenset({
    "api_base", "api_key", "api_version", "base_url", "headers", "extra_headers", "authorization",
    "metadata", "litellm_metadata", "model", "model_id", "model_info", "model_list", "model_name", "model_alias_map",
    "model_group", "model_group_alias", "model_group_affinity_config", "specific_deployment", "deployment",
    "deployment_id", "custom_llm_provider", "provider", "custom_provider", "organization", "base_model",
    "fallback", "fallbacks", "default_fallbacks", "context_window_fallbacks", "content_policy_fallbacks", "max_fallbacks",
    "num_retries", "max_retries", "retry_policy", "model_group_retry_policy", "retry_after", "allowed_fails",
    "allowed_fails_policy", "timeout", "force_timeout", "stream_timeout", "request_timeout", "cooldown_time",
    "disable_cooldowns", "client", "shared_session", "client_ttl", "default_max_parallel_requests",
    "router", "router_settings", "router_settings_override", "router_general_settings", "routing_strategy",
    "routing_strategy_args", "routing_groups", "router_model_id", "litellm_params", "litellm_settings",
    "default_litellm_params", "configurable_clientside_auth_params", "proxy_server_request", "use_litellm_proxy",
    "litellm_credential_name", "credential", "credentials", "secret", "secret_ref", "token", "access_token",
    "bearer_token", "client_id", "client_secret", "tenant_id", "username", "password", "ssl_verify", "verify_ssl",
    "region_name", "allowed_model_region", "allowed_openai_params", "drop_params", "additional_drop_params",
    "extra_body", "extra_query", "kwargs", "params", "self", "lora",
    "tpm", "rpm", "max_budget", "budget_duration", "provider_budget_config", "priority", "default_priority",
    "cache", "caching", "cache_responses", "cache_kwargs", "caching_groups", "preset_cache_key",
    "mock_response", "mock_testing_fallbacks", "mock_testing_context_fallbacks", "mock_testing_content_policy_fallbacks",
    "logger_fn", "verbose", "set_verbose", "debug_level", "callbacks", "success_callback", "failure_callback",
    "guardrails", "guardrail_list", "tags", "tag_regex", "enable_tag_filtering", "tag_filtering_match_any",
    "enable_pre_call_checks", "optional_pre_call_checks", "ignore_invalid_deployments", "enable_health_check_routing",
    "auth", "verify", "default_headers", "default_query", "modify_params",
    "tpm_limit", "rpm_limit", "max_parallel_requests", "session_id", "team_id", "end_user_id", "engine", "endpoint",
    "url", "host", "port", "private_key", "client_email", "service_account", "project",
    "health_check_staleness_threshold", "health_check_ignore_transient_errors", "enable_weighted_failover",
    "deployment_affinity_ttl_seconds", "polling_interval", "request_id", "idempotency_key",
})
_RESERVED_PREFIXES = (
    "api_", "aws_", "azure_", "vertex_", "watsonx_", "redis_", "litellm_", "router_",
    "proxy_", "gateway_", "azizam_", "guardrail_", "input_cost_", "output_cost_",
)


def _safe_name(name: Any) -> bool:
    return (isinstance(name, str) and _NAME.fullmatch(name) is not None
            and name not in _RESERVED | paid_request_fields.REMOVED and not name.startswith(_RESERVED_PREFIXES))


def names(value: Any) -> frozenset[str]:
    """Read a service's list. An invalid entry refuses the whole declaration."""
    if value is None:
        return frozenset()
    if not isinstance(value, (list, tuple)) or not all(_safe_name(name) for name in value):
        # Only a plain word is repeated in the message; anything else could be a pasted secret.
        words = [name for name in value if isinstance(name, str) and _NAME.fullmatch(name) and not _safe_name(name)] if (
            isinstance(value, (list, tuple))) else []
        words = list(dict.fromkeys(words))
        named = f": {', '.join(words[:5])}{' and others' if len(words) > 5 else ''}" if words else ""
        raise ValueError(f"{FIELD} must list ordinary body names outside the router's reserved fields{named}")
    if len(set(value)) != len(value):
        raise ValueError(f"{FIELD} must list distinct body names")
    return frozenset(value)


def select(record: Mapping[str, Any] | None, body: Mapping[str, Any]) -> dict[str, Any]:
    config = (record or {}).get("config") or {}
    try:
        allowed = names(config.get(FIELD))
    except ValueError:
        return {}
    return {key: value for key, value in body.items() if key in allowed}


def safe_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Check again at the execution boundary, including internal callers."""
    return {key: value for key, value in values.items() if _safe_name(key)}
