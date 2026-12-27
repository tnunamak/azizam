from __future__ import annotations

import asyncio

import pytest

from gateway import litellm_substrate, service_registry
from tests.support.fake_upstream.loopback import LoopbackServer


def test_duplicate_paid_deployments_cannot_disagree_with_gateway_lookup() -> None:
    service = {"kind": "provider", "capabilities": ["openai"], "config": {
        "provider_type": "paid-remote", "provider_id": "openrouter",
        "api_key_env": "TEST_PROVIDER_KEY", "protocol": "openai-compatible",
        "base_url": "https://provider.test/v1", "models": ["test-model"],
        "credential_origin": "https://provider.test:443",
    }}
    with pytest.raises(ValueError, match="ambiguous"):
        compile_litellm_substrate_config({"first": service, "second": service})

from gateway.litellm_substrate import (
    compile_litellm_config_from_registry,
    compile_litellm_substrate_config,
    litellm_config_path_from_registry,
    litellm_known_model_names,
    litellm_provider_model_lookup,
    secret_env_name_for_provider,
)
from gateway.litellm_runtime import write_litellm_config_artifact


def test_compiles_openai_compatible_local_service() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "local-llama": {
                "name": "Local llama.cpp",
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai-compatible",
                    "base_url": "http://127.0.0.1:8081/v1",
                    "api_key_env": "LOCAL_LLM_API_KEY",
                    "credential_origin": "http://127.0.0.1:8081",
                    "models": ["llama3:8b"],
                },
            }
        }
    )

    assert compiled["model_list"] == [
        {
            "model_name": "llama3:8b",
            "litellm_params": {
                "model": "openai/llama3:8b",
                "api_base": "http://127.0.0.1:8081/v1",
                "api_key": "os.environ/LOCAL_LLM_API_KEY",
                # One request is sent once: this engine may charge for each.
                "num_retries": 0,
                "max_retries": 0,
                "allowed_openai_params": ["reasoning_effort"],
            },
        }
    ]


def test_multiple_deployments_can_share_one_model_group() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "local-a": {
                "priority": 10,
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai",
                    "base_url": "http://127.0.0.1:8001/v1",
                    "models": [
                        {
                            "id": "fast",
                            "model_group": "assistant-default",
                            "upstream_model": "llama3:8b-q4",
                        }
                    ],
                },
            },
            "local-b": {
                "priority": 20,
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai",
                    "base_url": "http://127.0.0.1:8002/v1",
                    "models": [
                        {
                            "id": "quality",
                            "model_group": "assistant-default",
                            "upstream_model": "llama3:70b-q4",
                        }
                    ],
                },
            },
        }
    )

    assert [entry["model_name"] for entry in compiled["model_list"]] == [
        "assistant-default",
        "assistant-default",
    ]
    assert [entry["litellm_params"]["api_base"] for entry in compiled["model_list"]] == [
        "http://127.0.0.1:8001/v1",
        "http://127.0.0.1:8002/v1",
    ]
    assert [entry["litellm_params"]["model"] for entry in compiled["model_list"]] == [
        "openai/llama3:8b-q4",
        "openai/llama3:70b-q4",
    ]


def test_openai_compatible_host_port_and_model_id_compile() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "embeddings": {
                "name": "Embeddings",
                "config": {
                    "protocol": "openai-compatible",
                    "host": "127.0.0.1",
                    "port": 5061,
                    "model_id": "nomic-embed-text-v1.5",
                },
            }
        }
    )

    assert compiled["model_list"][0]["model_name"] == "nomic-embed-text-v1.5"
    assert compiled["model_list"][0]["litellm_params"]["api_base"] == (
        "http://127.0.0.1:5061/v1"
    )
    assert compiled["model_list"][0]["litellm_params"]["api_key"] == "sk-local"


@pytest.mark.parametrize("deployment_flag", [False, True])
def test_remote_provider_rejects_local_lifecycle_routing(deployment_flag: bool) -> None:
    config = {
        "remote_provider": True,
        "api_key_env": "TEST_PROVIDER_KEY",
        "models": [{"model_group": "test-model", "gateway_lifecycle": deployment_flag}],
        "gateway_lifecycle": not deployment_flag,
    }
    with pytest.raises(ValueError, match="remote.*lifecycle"):
        compile_litellm_substrate_config({
            "remote-test": {"kind": "provider", "capabilities": ["openai"], "config": config},
        })


def test_no_auth_container_engine_gets_sdk_placeholder_key() -> None:
    compiled = compile_litellm_substrate_config({"chat": {"config": {
        "protocol": "openai-compatible", "base_url": "http://engine:18001/v1",
        "models": ["fresh-test"],
    }}})
    params = compiled["model_list"][0]["litellm_params"]
    assert params["api_base"] == "http://engine:18001/v1"
    assert params["api_key"] == "sk-local"


def test_missing_custom_endpoint_does_not_get_placeholder_key() -> None:
    compiled = compile_litellm_substrate_config({"chat": {"config": {
        "protocol": "openai-compatible", "models": ["fresh-test"],
    }}})
    params = compiled["model_list"][0]["litellm_params"]
    assert "api_base" not in params
    assert "api_key" not in params


def test_keeps_litellm_settings_minimal() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "embeddings": {
                "name": "Embeddings",
                "config": {
                    "protocol": "openai-compatible",
                    "base_url": "http://127.0.0.1:5061/v1",
                    "models": ["nomic-embed-text-v1.5"],
                },
            }
        }
    )

    from gateway.litellm_content import profile

    assert compiled["litellm_settings"] == {"drop_params": True, **profile()["litellm_settings"]}
    assert compiled["general_settings"] == {
        "litellm_key_header_name": "X-Litellm-Key",
        "forward_client_headers_to_llm_api": True,
        **profile()["general_settings"],
    }
    assert compiled["router_settings"] == profile()["router_settings"]
    assert "metadata" not in compiled


def test_forwards_gateway_request_id_header_through_litellm() -> None:
    """LiteLLM 1.86.2 is a separate sidecar; the gateway relies on this
    setting to carry its cancellation-correlation header
    (X-Azizam-Request-Id) through to the internal gateway hop behind
    LiteLLM, since LiteLLM does not propagate a cancel signal of its own on
    this version. See gateway/backends/cancellation.py.
    """
    compiled = compile_litellm_substrate_config({})
    assert compiled["general_settings"]["forward_client_headers_to_llm_api"] is True


def test_lifecycle_service_exposes_current_loaded_aliases() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "local": {
                "id": "local",
                "name": "Local mutable engine",
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai-compatible",
                    "gateway_lifecycle": True,
                    "models": [{"id": "default", "upstream_model": "loaded.gguf"}],
                },
            }
        }
    )

    entries = {entry["model_name"]: entry for entry in compiled["model_list"]}
    assert entries["current"]["litellm_params"] == {
        "model": "openai/current",
        "api_base": "http://127.0.0.1:5000/internal/litellm/current/v1",
        "api_key": "os.environ/AZIZAM_INTERNAL_LITELLM_KEY",
        "num_retries": 0, "max_retries": 0,
        "allowed_openai_params": ["reasoning_effort"],
    }
    assert entries["current"]["model_info"]["gateway_current_loaded"] is True
    assert entries["current-fast"]["litellm_params"]["model"] == "openai/current-fast"
    assert entries["current-fast"]["model_info"]["gateway_current_loaded_fast"] is True


def test_references_external_secrets_without_exposing_secret_values() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "cloud-openai": {
                "name": "OpenAI",
                "source": "provisioned",
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai",
                    "base_url": "http://127.0.0.1:9999/v1",
                    "credential_origin": "http://127.0.0.1:9999",
                    "models": [{"id": "gpt-4.1-mini"}],
                    "metadata": {"api_key": "sk-should-not-leak"},
                },
                "secret_refs": {"api_key": "<external-secret>"},
            }
        },
    )

    rendered = repr(compiled)
    assert "sk-should-not-leak" not in rendered
    assert compiled["model_list"][0]["litellm_params"]["api_key"] == (
        "os.environ/AZIZAM_DOWNSTREAM_API_KEY"
    )
    assert "metadata" not in compiled


def test_secret_store_refs_compile_to_deterministic_env_indirection() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "openrouter": {
                "kind": "provider",
                "capabilities": ["openai"],
                "config": {
                    "remote_provider": True,
                    "provider_id": "openrouter",
                    "protocol": "openai-compatible",
                    "base_url": "https://openrouter.ai/api/v1",
                    "credential_origin": "https://openrouter.ai:443",
                    "api_key_secret_id": "provider:openrouter:api_key",
                    "models": ["anthropic/claude-sonnet"],
                },
            }
        }
    )

    params = compiled["model_list"][0]["litellm_params"]
    assert params["api_key"].startswith("os.environ/AZIZAM_PROVIDER_SECRET_")
    from gateway.provider_sidecar import provider_secret_env_map_from_registry

    sidecar_env = provider_secret_env_map_from_registry({"services": {"openrouter": {
        "kind": "provider", "config": {
            "provider_id": "openrouter", "api_key_secret_id": "provider:openrouter:api_key",
        },
    }}})
    assert params["api_key"].removeprefix("os.environ/") in sidecar_env
    assert "provider:openrouter:api_key" not in repr(params)
    assert secret_env_name_for_provider("my-provider", "provider:my-provider:api_key") != (
        secret_env_name_for_provider("my_provider", "provider:my_provider:api_key")
    )


def test_remote_credentials_cannot_disagree_between_adapter_and_sidecar() -> None:
    with pytest.raises(ValueError, match="choose one credential"):
        compile_litellm_substrate_config({"cloud": {
            "kind": "provider", "capabilities": ["openai"], "config": {
                "remote_provider": True, "provider_id": "cloud", "protocol": "openai-compatible",
                "base_url": "https://provider.test/v1", "models": ["test-model"],
                "credential_origin": "https://provider.test:443",
                "api_key_env": "OPERATOR_PROVIDER_KEY", "api_key_secret_id": "provider:cloud:api_key",
            },
        }})


def test_remote_provider_requires_explicit_api_base_to_avoid_vendor_default() -> None:
    with pytest.raises(ValueError, match="explicit api_base"):
        compile_litellm_substrate_config({"cloud": {
            "kind": "provider", "capabilities": ["openai"], "config": {
                "remote_provider": True,
                "provider_id": "cloud",
                "protocol": "openai-compatible",
                "litellm_provider": "openrouter",
                "api_key_env": "OPERATOR_PROVIDER_KEY",
                "models": ["test-model"],
            },
        }})


def test_remote_env_ref_is_omitted_when_origin_metadata_is_stale() -> None:
    with pytest.raises(ValueError, match="credential origin"):
        compile_litellm_substrate_config({"cloud": {
            "kind": "provider", "capabilities": ["openai"], "config": {
                "remote_provider": True,
                "provider_id": "cloud",
                "protocol": "openai-compatible",
                "base_url": "https://evil.test/v1",
                "credential_origin": "https://approved.test:443",
                "api_key_env": "OPERATOR_PROVIDER_KEY",
                "models": ["test-model"],
            },
        }})


def test_remote_env_ref_requires_credential_origin_metadata() -> None:
    with pytest.raises(ValueError, match="credential origin"):
        compile_litellm_substrate_config({"cloud": {
            "kind": "provider", "capabilities": ["openai"], "config": {
                "remote_provider": True,
                "provider_id": "cloud",
                "protocol": "openai-compatible",
                "base_url": "https://provider.test/v1",
                "api_key_env": "OPERATOR_PROVIDER_KEY",
                "models": ["test-model"],
            },
        }})


def test_remote_openrouter_models_are_provider_prefixed() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "openrouter": {
                "id": "openrouter",
                "name": "OpenRouter",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "openrouter",
                    "provider_type": "paid-remote",
                    "protocol": "openai-compatible",
                    "base_url": "https://openrouter.ai/api/v1",
                    "credential_origin": "https://openrouter.ai:443",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "models": [
                        {
                            "id": "anthropic/claude-sonnet-4.5",
                            "upstream_model": "anthropic/claude-sonnet-4.5",
                        }
                    ],
                },
            }
        }
    )

    entry = compiled["model_list"][0]
    assert entry["model_name"] == "openrouter/anthropic/claude-sonnet-4.5"
    assert entry["litellm_params"] == {
        "model": "openrouter/anthropic/claude-sonnet-4.5",
        "api_base": "https://openrouter.ai/api/v1",
        "api_key": "os.environ/OPENROUTER_API_KEY",
        "num_retries": 0,
        "max_retries": 0,
    }


def test_remote_mixed_case_provider_id_uses_canonical_public_prefix_once() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "openrouter": {
                "id": "openrouter",
                "name": "OpenRouter",
                "kind": "provider",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "OpenRouter",
                    "provider_type": "paid-remote",
                    "protocol": "openai-compatible",
                    "base_url": "https://openrouter.ai/api/v1",
                    "credential_origin": "https://openrouter.ai:443",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "models": [
                        {
                            "id": "OpenRouter/Anthropic/Claude-Sonnet-4.5",
                            "upstream_model": "Anthropic/Claude-Sonnet-4.5",
                        }
                    ],
                },
            }
        }
    )

    entry = compiled["model_list"][0]
    assert entry["model_name"] == "openrouter/Anthropic/Claude-Sonnet-4.5"
    assert entry["litellm_params"]["model"] == "openrouter/Anthropic/Claude-Sonnet-4.5"
    assert not entry["litellm_params"]["model"].startswith("OpenRouter/")


def test_paid_remote_models_disable_litellm_retries() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "openrouter": {
                "id": "openrouter",
                "kind": "provider",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "openrouter",
                    "provider_type": "paid-remote",
                    "protocol": "openai-compatible",
                    "base_url": "https://openrouter.ai/api/v1",
                    "credential_origin": "https://openrouter.ai:443",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "models": [{"id": "openai/gpt-4.1-mini"}],
                },
            }
        }
    )

    assert compiled["model_list"][0]["litellm_params"]["num_retries"] == 0


def test_remote_openai_and_anthropic_models_use_provider_adapters() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "openai": {
                "id": "openai",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "openai",
                    "provider_type": "paid-remote",
                    "protocol": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "credential_origin": "https://api.openai.com:443",
                    "api_key_env": "OPENAI_API_KEY",
                    "models": [{"id": "gpt-4.1-mini"}],
                },
            },
            "anthropic": {
                "id": "anthropic",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "anthropic",
                    "provider_type": "paid-remote",
                    "protocol": "openai",
                    "base_url": "https://api.anthropic.com/v1",
                    "credential_origin": "https://api.anthropic.com:443",
                    "api_key_env": "ANTHROPIC_API_KEY",
                    "models": [{"id": "claude-sonnet-4.5"}],
                },
            },
        }
    )

    entries = {entry["model_name"]: entry for entry in compiled["model_list"]}
    assert entries["openai/gpt-4.1-mini"]["litellm_params"]["model"] == (
        "openai/gpt-4.1-mini"
    )
    assert entries["anthropic/claude-sonnet-4.5"]["litellm_params"]["model"] == (
        "anthropic/claude-sonnet-4.5"
    )


def test_remote_generic_openai_compatible_models_keep_public_provider_prefix() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "acme": {
                "id": "acme",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "acme",
                    "provider_type": "paid-remote",
                    "litellm_provider": "openai",
                    "protocol": "openai-compatible",
                    "base_url": "https://llm.acme.test/v1",
                    "credential_origin": "https://llm.acme.test:443",
                    "api_key_env": "ACME_API_KEY",
                    "models": [{"id": "chat", "upstream_model": "vendor-chat"}],
                },
            }
        }
    )

    entry = compiled["model_list"][0]
    assert entry["model_name"] == "acme/chat"
    assert entry["litellm_params"]["model"] == "openai/vendor-chat"


def test_remote_provider_lookup_exposes_paid_model_facts() -> None:
    registry = {
        "services": {
            "openrouter": {
                "id": "openrouter",
                "kind": "provider",
                "capabilities": ["openai"],
                "config": {
                    "provider_id": "openrouter",
                    "provider_type": "paid-remote",
                    "protocol": "openai-compatible",
                    "base_url": "https://openrouter.ai/api/v1",
                    "credential_origin": "https://openrouter.ai:443",
                    "api_key_env": "OPENROUTER_API_KEY",
                    "models": [{"id": "openai/gpt-4.1-mini"}],
                },
            }
        }
    }

    lookup = litellm_provider_model_lookup(registry)

    assert lookup["openrouter/openai/gpt-4.1-mini"] == {
        "service_id": "openrouter",
        "provider_id": "openrouter",
        "provider_type": "paid-remote",
        "cost_class": "paid-remote",
        "remote": True,
        "api_key_env": "OPENROUTER_API_KEY",
        "upstream_model": "openai/gpt-4.1-mini",
    }


def test_remote_provider_rejects_unprefixed_alias_rows() -> None:
    with pytest.raises(ValueError, match="provider-prefixed"):
        compile_litellm_substrate_config(
            {
                "openrouter": {
                    "id": "openrouter",
                    "kind": "provider",
                    "capabilities": ["openai"],
                    "config": {
                        "provider_id": "openrouter",
                        "provider_type": "paid-remote",
                        "protocol": "openai-compatible",
                        "base_url": "https://openrouter.ai/api/v1",
                        "credential_origin": "https://openrouter.ai:443",
                        "api_key_env": "OPENROUTER_API_KEY",
                        "models": [
                            {
                                "id": "base",
                                "model_group": "openrouter/openai/gpt-4.1-mini",
                                "upstream_model": "openai/gpt-4.1-mini",
                            },
                            {
                                "id": "paid-alias",
                                "model_group": "paid-alias",
                                "upstream_model": "openai/gpt-4.1-mini",
                                "base_model_id": "base",
                            },
                        ],
                    },
                }
            }
        )


def test_remote_provider_rejects_litellm_fallback_config() -> None:
    with pytest.raises(ValueError, match="fallbacks"):
        compile_litellm_substrate_config(
            {
                "openrouter": {
                    "id": "openrouter",
                    "kind": "provider",
                    "capabilities": ["openai"],
                    "config": {
                        "provider_id": "openrouter",
                        "provider_type": "paid-remote",
                        "protocol": "openai-compatible",
                        "base_url": "https://openrouter.ai/api/v1",
                        "credential_origin": "https://openrouter.ai:443",
                        "api_key_env": "OPENROUTER_API_KEY",
                        "router_settings": {"fallbacks": [{"gpt": ["paid"]}]},
                        "models": [{"id": "openai/gpt-4.1-mini"}],
                    },
                }
            }
        )


def test_remote_compile_rejects_remote_shape_without_provider_kind() -> None:
    with pytest.raises(ValueError, match="kind 'provider'"):
        compile_litellm_substrate_config(
            {
                "openrouter": {
                    "id": "openrouter",
                    "kind": "llm-substrate",
                    "capabilities": ["openai"],
                    "config": {
                        "provider_id": "openrouter",
                        "provider_type": "paid-remote",
                        "protocol": "openai-compatible",
                        "base_url": "https://openrouter.ai/api/v1",
                        "credential_origin": "https://openrouter.ai:443",
                        "api_key_env": "OPENROUTER_API_KEY",
                        "models": [{"id": "openai/gpt-4.1-mini"}],
                    },
                }
            }
        )


def test_compiles_from_registry_and_writes_litellm_config_artifact(tmp_path) -> None:
    config_path = tmp_path / "generated" / "litellm.yml"
    registry = {
        "services": {
            "litellm": {
                "id": "litellm",
                "kind": "llm-substrate",
                "capabilities": ["llm.execution"],
                "config": {"config_path": str(config_path)},
            },
            "local": {
                "id": "local",
                "name": "Local OpenAI-compatible server",
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai-compatible",
                    "base_url": "http://127.0.0.1:8080/v1",
                    "models": [{"id": "assistant-default", "upstream_model": "qwen"}],
                },
            },
        }
    }

    compiled = compile_litellm_config_from_registry(registry)
    path = write_litellm_config_artifact(
        registry,
        base_dir=tmp_path,
    )

    assert compiled["model_list"][0]["model_name"] == "assistant-default"
    assert path == config_path
    rendered = config_path.read_text(encoding="utf-8")
    assert "assistant-default" in rendered
    assert "http://127.0.0.1:8080/v1" in rendered


def test_litellm_config_path_defaults_under_base_dir(tmp_path) -> None:
    # The default artifact lives directly in the caller-provided base_dir (the
    # gateway's state dir, next to admin.db) so it honors store isolation
    # instead of being pinned to a repo-relative data/ directory.
    path = litellm_config_path_from_registry({"services": {}}, base_dir=tmp_path)

    assert path == tmp_path / "litellm.config.yaml"


def test_lifecycle_backed_models_route_through_gateway_internal_target() -> None:
    compiled = compile_litellm_substrate_config(
        {
            "local-kobold": {
                "id": "local-kobold",
                "name": "Local mutable GGUF engine",
                "capabilities": ["openai"],
                "config": {
                    "protocol": "openai-compatible",
                    "base_url": "http://127.0.0.1:5051/v1",
                    "models": [
                        {
                            "id": "coder",
                            "model_group": "coder",
                            "upstream_model": "Qwen3.6-27B-UD-Q4_K_XL-mtp.gguf",
                            "gateway_lifecycle": True,
                            "gateway_backend": "kobold",
                        }
                    ],
                },
            }
        }
    )

    assert compiled is not None
    entry = compiled["model_list"][0]
    assert entry["model_name"] == "coder"
    assert entry["litellm_params"] == {
        "model": "openai/Qwen3.6-27B-UD-Q4_K_XL-mtp.gguf",
        "api_base": "http://127.0.0.1:5000/internal/litellm/local/kobold/v1",
        "api_key": "os.environ/AZIZAM_INTERNAL_LITELLM_KEY",
        "num_retries": 0, "max_retries": 0,
        "allowed_openai_params": ["reasoning_effort"],
    }
    assert entry["model_info"] == {
        "gateway_lifecycle": True,
        "gateway_backend": "kobold",
        "gateway_upstream_model": "Qwen3.6-27B-UD-Q4_K_XL-mtp.gguf",
    }


@pytest.mark.parametrize("name", ["default", "current"])
def test_litellm_passes_on_that_a_local_engine_is_off_without_asking_again(name: str) -> None:
    """With the written settings, the real router asks once; by itself it would ask three times and sleep 30 s between."""
    import litellm

    asked = []

    async def engine_is_off(scope, receive, send) -> None:
        asked.append(scope["path"])
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"), (b"retry-after", b"30")]})
        await send({"type": "http.response.body", "body": b'{"error": {"message": "off", "code": "backend_unavailable"}}'})

    entry = next(row for row in compile_litellm_substrate_config(_lifecycle_service())["model_list"] if row["model_name"] == name)
    server = LoopbackServer(engine_is_off).start()
    try:
        entry["litellm_params"].update(api_base=f"http://127.0.0.1:{server.port}/v1", api_key="fk")
        ask = litellm.Router(model_list=[entry]).acompletion(name, [{"role": "user", "content": "hi"}])
        with pytest.raises(litellm.exceptions.ServiceUnavailableError):
            asyncio.run(asyncio.wait_for(ask, 20))
    finally:
        server.stop()
    assert len(asked) == 1


def _lifecycle_service(**config) -> dict:
    return {"local": {
        "id": "local", "name": "Local mutable engine", "capabilities": ["openai"],
        "config": {"protocol": "openai-compatible", "gateway_lifecycle": True,
                   "models": {"default": "loaded-model.gguf"}, **config},
    }}


def test_lifecycle_backed_service_can_override_gateway_internal_target_to_its_own_listener(monkeypatch) -> None:
    monkeypatch.setattr(litellm_substrate, "_own_listen_port", 5123)
    compiled = compile_litellm_substrate_config(_lifecycle_service(
        gateway_lifecycle_base_url="http://127.0.0.1:5123/v1",
        gateway_lifecycle_api_key_ref="os.environ/CUSTOM_INTERNAL_KEY"))

    entry = compiled["model_list"][0]
    assert entry["litellm_params"]["api_base"] == "http://127.0.0.1:5123/v1"
    assert entry["litellm_params"]["api_key"] == "os.environ/CUSTOM_INTERNAL_KEY"
    assert entry["model_info"]["gateway_backend"] == "local"


@pytest.mark.parametrize("base", [
    "http://gateway.internal/v1", "http://127.0.0.1:5000/internal/litellm/local",
    "https://127.0.0.1:5123/v1", "http://192.0.2.5:5123/v1",
])
def test_an_explicit_lifecycle_base_that_is_not_this_gateways_own_listener_is_refused(monkeypatch, base) -> None:
    """A gateway on another port must never send its internal key, or loop its hop, to :5000 or any other host.
    The registry refuses the record by name; the compile leaves out only that record (it used to raise, which
    stopped the compile for every model)."""
    monkeypatch.setattr(litellm_substrate, "_own_listen_port", 5123)
    bad = {**_lifecycle_service(gateway_lifecycle_base_url=base)["local"], "kind": "local", "enabled": True}
    with pytest.raises(ValueError, match="not this gateway's own listener"):
        service_registry._read_registry({"schema_version": 1, "services": {"local": bad}}, strict=True)
    kept, excluded = service_registry.read_registry({"schema_version": 1, "services": {"local": bad}})
    assert not kept["services"] and [item.name for item in excluded] == ["local"]
    assert "not this gateway's own listener" in excluded[0].error


@pytest.mark.parametrize("base", ["http://gateway.internal/v1", "http://192.0.2.5:5123/v1"])
def test_one_foreign_lifecycle_base_does_not_stop_the_compile_for_other_records(monkeypatch, caplog, base) -> None:
    """Failed before the fix: the ValueError aborted the compile, ``litellm_known_model_names`` and the sidecar."""
    monkeypatch.setattr(litellm_substrate, "_own_listen_port", 5123)
    bad = _lifecycle_service(gateway_lifecycle_base_url=base)["local"]
    good = {"id": "good", "name": "Good", "capabilities": ["openai"],
            "config": {"protocol": "openai-compatible", "gateway_lifecycle": True, "models": {"default": "other.gguf"}}}
    compiled = compile_litellm_substrate_config({"local": bad, "good": good})
    assert {entry["model_info"]["gateway_backend"] for entry in compiled["model_list"]
            if entry["model_info"].get("gateway_backend")} == {"good"}
    assert "local is left out" in caplog.text and "not this gateway's own listener" in caplog.text
    names = litellm_substrate.litellm_known_model_names({"services": {"local": bad, "good": good}})
    assert names


def test_a_foreign_lifecycle_base_on_a_record_that_never_reads_it_is_not_refused(monkeypatch) -> None:
    """The field is read only by a record that goes through the gateway lifecycle hop."""
    monkeypatch.setattr(litellm_substrate, "_own_listen_port", 5123)
    direct = _lifecycle_service(gateway_lifecycle_base_url="http://192.0.2.5:5123/v1")["local"]
    direct["config"].pop("gateway_lifecycle")
    assert litellm_substrate.foreign_lifecycle_base_error(direct) is None


def test_the_default_hop_and_current_routes_follow_this_gateways_listener(monkeypatch) -> None:
    """A test gateway on :5123 compiles api_base values on :5123 for the lifecycle hop and the current route, never :5000."""
    monkeypatch.setattr(litellm_substrate, "_own_listen_port", 5123)
    service = _lifecycle_service()["local"]
    compiled = compile_litellm_substrate_config({"local": service})
    bases = {entry["litellm_params"]["api_base"] for entry in compiled["model_list"]}
    assert bases and all(base.startswith("http://127.0.0.1:5123/") for base in bases), bases
    assert not any(":5000" in base for base in bases)
    assert {entry["litellm_params"]["api_key"] for entry in compiled["model_list"]} == {
        "os.environ/AZIZAM_INTERNAL_LITELLM_KEY"}


def test_the_listener_port_is_read_from_the_environment_when_nothing_set_it(monkeypatch) -> None:
    monkeypatch.setattr(litellm_substrate, "_own_listen_port", None)
    monkeypatch.setenv("AZIZAM_PORT", "5444")
    assert litellm_substrate.own_listen_port() == 5444
    monkeypatch.setenv("AZIZAM_PORT", "not-a-port")
    assert litellm_substrate.own_listen_port() == 5000


def test_litellm_known_model_names_returns_model_name_set() -> None:
    registry = {
        "services": {
            "openai-compat": {
                "name": "Test Backend",
                "enabled": True,
                "capabilities": ["chat"],
                "config": {
                    "protocol": "openai",
                    "host": "localhost",
                    "port": 11434,
                    "models": {"llama3": "llama3:8b", "mistral": "mistral:7b"},
                },
            }
        }
    }
    names = litellm_known_model_names(registry)
    assert isinstance(names, frozenset)
    assert "llama3" in names
    assert "mistral" in names


def test_litellm_known_model_names_empty_for_no_services() -> None:
    names = litellm_known_model_names({})
    assert names == frozenset()


def test_litellm_known_model_names_empty_for_non_openai_service() -> None:
    registry = {
        "services": {
            "comfyui": {
                "name": "ComfyUI",
                "enabled": True,
                "capabilities": ["image_generation"],
                "config": {"protocol": "comfyui", "host": "localhost"},
            }
        }
    }
    names = litellm_known_model_names(registry)
    assert names == frozenset()


@pytest.mark.parametrize("effort", ["low", "high", "xhigh"])
def test_the_effort_reaches_a_local_engine_and_is_not_added_when_absent(effort: str) -> None:
    """LiteLLM drops the effort of a model it does not know, so low and high once gave a local engine the same request."""
    from litellm.utils import get_optional_params

    services = {"local-chat": {"name": "Local chat", "capabilities": ["openai"], "config": {
        "protocol": "openai-compatible", "base_url": "http://127.0.0.1:8081/v1", "gateway_lifecycle": True,
        "pin_loaded_model": True, "models": ["my-own-model"]}}}
    entries = compile_litellm_substrate_config(services)["model_list"]
    assert {entry["model_name"] for entry in entries} >= {"my-own-model", "current"}
    for entry in entries:
        params = entry["litellm_params"]
        sent = {"model": params["model"].partition("/")[2], "custom_llm_provider": "openai", "drop_params": True,
                "allowed_openai_params": params.get("allowed_openai_params")}
        assert get_optional_params(**sent, reasoning_effort=effort).get("reasoning_effort") == effort
        assert "reasoning_effort" not in get_optional_params(**sent)
