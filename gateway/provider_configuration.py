"""Provider configuration helpers for the admin API."""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from copy import deepcopy

from gateway.model_routes import validate_route_fields
from typing import Any, Mapping

from fastapi import status

from gateway import protocol_family, provider_catalog, secret_store, service_registry
from gateway.litellm_substrate import secret_env_name_for_provider
from gateway.provider_listing import validate_provider_base_url, ProviderListingError


class ProviderConfigurationError(ValueError):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def provider_secret_id(provider_id: str) -> str:
    return f"provider:{service_registry.canonical_provider_id(provider_id)}:api_key"


def provider_secret_env(provider_id: str) -> str:
    return secret_env_name_for_provider(provider_id, provider_secret_id(provider_id))


def provider_service_from_body(body: Mapping[str, Any]) -> dict[str, Any]:
    preset_id = str(body.get("preset_id") or body.get("id") or "").strip()
    catalog = provider_catalog.load_provider_catalog()
    preset = catalog.get(preset_id)
    if preset is None:
        raise ProviderConfigurationError(
            status.HTTP_400_BAD_REQUEST,
            "unknown_provider_preset",
            "that provider preset was not found; choose one from the list",
        )
    provider_id = service_registry.canonical_provider_id(str(body.get("provider_id") or preset.id))
    base_url = str(body.get("base_url") or preset.base_url).strip().rstrip("/")
    if not base_url:
        raise ProviderConfigurationError(
            status.HTTP_400_BAD_REQUEST,
            "missing_provider_base_url",
            "base_url is required",
        )
    try:
        base_url = validate_provider_base_url(base_url)
    except ProviderListingError as exc:
        raise ProviderConfigurationError(400, "invalid_provider_base_url", exc.args[0]) from None
    credential_origin = secret_store.credential_origin_from_url(base_url)
    key_mode = str(body.get("key_mode") or "secret").strip()
    if key_mode not in {"env", "secret"}:
        raise ProviderConfigurationError(400, "invalid_provider_key_mode", "Choose a stored key or environment reference.")
    api_key_env = str(body.get("api_key_env") or "").strip()
    secret_id = provider_secret_id(provider_id)
    config: dict[str, Any] = {
        "remote_provider": True,
        "provider_type": "paid-remote",
        "cost_class": "paid-remote",
        "preset_id": preset.id,
        "provider_id": provider_id,
        "protocol": protocol_family.chat_protocol_id() if preset.protocol == "openai-chat" else preset.protocol,
        "protocols": [preset.protocol],
        "base_url": base_url,
        "credential_origin": credential_origin,
        "litellm_provider": preset.litellm_provider,
        "auth": dict(preset.auth),
        "auth_test": dict(preset.auth_test),
        **({"generation_stats": dict(preset.generation_stats)} if preset.generation_stats else {}),
        "model_listing": dict(preset.model_listing),
        "docs_url": preset.docs_url,
        "key_url": preset.key_url,
        "billing_dimensions": list(preset.billing_dimensions),
        "recommendations": [dict(row) for row in preset.recommendations],
        "models": model_records_from_body(body, provider_id),
    }
    if isinstance(config.get("generation_stats"), dict) and isinstance(config["generation_stats"].get("cost_path"), list):
        config["generation_stats"]["cost_path"] = list(config["generation_stats"]["cost_path"])
    if config["models"]:
        config["model_policy_schema_version"] = service_registry.MODEL_POLICY_SCHEMA_VERSION
    price = price_config_from_body(body, provider_id)
    _validate_enabled_model_prices(config["models"], price)
    if price:
        config["price"] = price
    if key_mode == "env":
        if not service_registry.ENV_VAR_NAME_RE.fullmatch(api_key_env):
            raise ProviderConfigurationError(
                status.HTTP_400_BAD_REQUEST,
                "invalid_api_key_env",
                "api_key_env must be an environment variable name",
            )
        config["api_key_env"] = api_key_env
    else:
        config["api_key_secret_id"] = secret_id
    return {
        "id": provider_id,
        "name": str(body.get("name") or preset.display_name),
        "kind": "provider",
        "enabled": bool(body.get("enabled", True)),
        "capabilities": ["openai"] if preset.protocol == "openai-chat" else [preset.protocol],
        "config": config,
        "secret_refs": ({"api_key_env": api_key_env} if key_mode == "env" else {"api_key_secret_id": secret_id}),
    }


def _stated_model_facts(item: Mapping[str, Any], stored: Mapping[str, Any]) -> dict[str, Any]:
    """The input limit and release date a decision model shows (docs/ops/DECISIONS.md).

    A body that does not name one keeps the stored value, because the Providers page edits names and prices only.
    ``null`` removes it.
    """
    facts = {key: item[key] if key in item else stored.get(key) for key in ("max_state_tokens", "release_date")}
    limit, released = facts["max_state_tokens"], facts["release_date"]
    if limit is not None and (type(limit) is not int or limit <= 0):
        raise ProviderConfigurationError(
            status.HTTP_400_BAD_REQUEST, "invalid_model_limit", "max_state_tokens must be a positive whole number")
    if released is not None:
        try:
            valid = isinstance(released, str) and date.fromisoformat(released).isoformat() == released
        except ValueError:
            valid = False
        if not valid:
            raise ProviderConfigurationError(
                status.HTTP_400_BAD_REQUEST, "invalid_release_date", "release_date must be a date as YYYY-MM-DD")
    return {key: value for key, value in facts.items() if value is not None}


def model_records_from_body(
    body: Mapping[str, Any], provider_id: str, *, stored: Any = None,
) -> list[dict[str, Any]]:
    """The model rows a body describes. ``stored`` is the provider's current list, for what the body leaves out."""
    stored_rows = {row.get("id"): row for row in stored if isinstance(row, Mapping)} if isinstance(stored, list) else {}
    records: list[dict[str, Any]] = []
    raw_models = body.get("models") or []
    if not isinstance(raw_models, list):
        raise ProviderConfigurationError(
            status.HTTP_400_BAD_REQUEST,
            "invalid_provider_models",
            "models must be a list",
        )
    for item in raw_models:
        if not isinstance(item, Mapping):
            continue
        validate_route_fields(item)
        upstream = str(item.get("upstream_model") or item.get("id") or "").strip()
        if not upstream:
            continue
        public_id = str(item.get("model_group") or item.get("id") or upstream).strip()
        if "routes" not in item and not public_id.startswith(f"{provider_id}/"):
            public_id = f"{provider_id}/{public_id}"
        row = {"id": public_id, "model_group": public_id, "upstream_model": upstream}
        for key in ("routes", "execution_only"):
            if key in item:
                row[key] = deepcopy(item[key])
        if isinstance(item.get("name"), str) and item["name"].strip():
            row["name"] = item["name"].strip()
        enabled = item.get("enabled")
        if enabled is not None:
            row["enabled"] = bool(enabled)
        row.update(_stated_model_facts(item, stored_rows.get(public_id, {})))
        records.append(row)
    return records


def price_config_from_body(body: Mapping[str, Any], provider_id: str) -> dict[str, Any]:
    models: dict[str, dict[str, Any]] = {}
    raw_models = body.get("models") or []
    if not isinstance(raw_models, list):
        return {}
    for item in raw_models:
        if not isinstance(item, Mapping) or not isinstance(item.get("price"), Mapping):
            continue
        public_id = str(item.get("model_group") or item.get("id") or item.get("upstream_model") or "").strip()
        if not public_id:
            continue
        if "routes" not in item and not public_id.startswith(f"{provider_id}/"):
            public_id = f"{provider_id}/{public_id}"
        models[public_id] = dict(item["price"])
    return {"models": models} if models else {}


def _validate_enabled_model_prices(models: list[dict[str, Any]], price: Mapping[str, Any]) -> None:
    prices = price.get("models") if isinstance(price.get("models"), Mapping) else {}
    for model in models:
        if model.get("enabled") is False:
            continue
        model_id = str(model.get("model_group") or model.get("id") or "").strip()
        row = prices.get(model_id) if isinstance(prices, Mapping) else None
        if not isinstance(row, Mapping):
            raise ProviderConfigurationError(
                status.HTTP_400_BAD_REQUEST,
                "missing_model_price",
                f"enabled paid model {model_id!r} requires editable input and output prices",
            )
        input_price = _finite_non_negative_price(
            row.get("input_usd_per_million_tokens", row.get("input_per_million_usd"))
        )
        output_price = _finite_non_negative_price(
            row.get("output_usd_per_million_tokens", row.get("output_per_million_usd"))
        )
        if input_price is None or output_price is None:
            raise ProviderConfigurationError(
                status.HTTP_400_BAD_REQUEST,
                "missing_model_price",
                f"enabled paid model {model_id!r} requires finite non-negative input and output prices",
            )


def _finite_non_negative_price(value: Any) -> Decimal | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not price.is_finite() or price < 0:
        return None
    return price


def expected_generation(body: Mapping[str, Any]) -> int | None:
    raw = body.get("expected_generation", None)
    if raw in (None, ""):
        return None
    return int(raw)
