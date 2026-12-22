"""Route facts have one home: the rows. The API reference, the rerank policy and the model-family table read them."""
import copy
import dataclasses

import proxy
from gateway import domain_rows, openai_model_families, workflow_openapi, workflow_request_maps


def _json_post():
    return {"post": {"requestBody": {"content": {"application/json": {"schema": {"type": "object", "properties": {}}}}}}}


def test_a_route_named_only_by_a_map_row_gets_typed_workflow_fields():
    maps = workflow_request_maps._MAPS
    row = maps.execution.intents["audio.generate"]
    moved = dataclasses.replace(row, sync={**row.sync, "path": "/v1/audio/another"})
    object.__setattr__(maps.execution, "intents", {**maps.execution.intents, "audio.generate": moved})   # frozen
    try:
        records = [r for r in proxy.GATEWAY_WORKFLOW_REGISTRY.records() if r.intent == "audio.generate"]
        spec = {"paths": {"/v1/audio/another": _json_post(), "/openai/v1/audio/another": _json_post()}}
        workflow_openapi.augment_openapi(spec, records)
        for operation in (spec["paths"]["/v1/audio/another"], spec["paths"]["/openai/v1/audio/another"]):
            assert "extensions" in operation["post"]["requestBody"]["content"]["application/json"]["schema"]["properties"]
    finally:
        object.__setattr__(maps.execution, "intents", {**maps.execution.intents, "audio.generate": row})


def test_the_rerank_policy_and_model_families_are_read_from_their_rows(monkeypatch):
    assert proxy._RERANK_DEFAULT_POLICY == domain_rows.route_runtime_policy("/v1/rerank")
    assert proxy._RERANK_DEFAULT_POLICY["intent"] == "text.embeddings"
    shipped = openai_model_families.FAMILIES.operations
    assert {name: set(categories) for name, categories in shipped.items()} == {
        "chat": {"chat"}, "completions": {"chat"}, "embeddings": {"embeddings"}, "speech": {"speech"},
        "transcriptions": {"transcriptions"}, "translations": {"transcriptions", "translations"},
        "images": {"images"}, "image_edits": {"images"}, "videos": {"video"}}
    changed = dataclasses.replace(openai_model_families.FAMILIES, operations={**copy.copy(shipped), "speech": ("chat",)})
    monkeypatch.setattr(openai_model_families, "FAMILIES", changed)
    assert openai_model_families.operation_categories()["speech"] == {"chat", "unknown"}
    assert proxy.OPERATION_COMPATIBLE_CATEGORIES["speech"] == {"speech", "unknown"}   # read once, at start
