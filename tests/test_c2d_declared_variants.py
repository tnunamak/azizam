"""A workflow says which names it is the edit or mask variant of; the ``-edit`` / ``-inpaint`` name rule stays for
workflows that say nothing (owner imports)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import proxy
from gateway import workflow_openapi
from gateway.frontend_shapes.shapes import OpenAIImagesMultipart, OpenAIImagesVariations


def record(name, **fields):
    manifest = {"id": f"image.edit.{name}", "intent": "image.edit", **fields}
    return SimpleNamespace(id=manifest["id"], manifest=manifest, contract=manifest, intent="image.edit")


@pytest.fixture
def workflows(monkeypatch):
    def install(*records):
        monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", SimpleNamespace(records=lambda: list(records)))
        monkeypatch.setattr(proxy, "load_graph_workflow", lambda name, intent=None: None)
        monkeypatch.setattr(proxy, "graph_workflow_refused", lambda name, intent=None: False)
    return install


def test_a_declared_variant_runs_whatever_it_is_called(workflows):
    workflows(record("retouch", edit_of=["painter"]), record("patch", inpaint_of=["painter"]))
    assert proxy._select_edit_workflow("painter", image_count=1, has_mask=False) == "retouch"
    assert proxy._select_edit_workflow("painter", image_count=1, has_mask=True) == "patch"
    assert proxy._select_variations_workflow("painter") == "retouch"


def test_the_name_rule_stays_where_nothing_is_declared(workflows):
    workflows(record("painter-edit"))
    assert proxy._select_edit_workflow("painter", image_count=1, has_mask=False) == "painter-edit"
    assert proxy._select_variations_workflow("painter") == "painter-edit"
    assert proxy._select_variations_workflow("painter-edit") == "painter-edit"


def test_variations_takes_an_edit_workflow_named_without_the_suffix(workflows, monkeypatch):
    workflows(record("retouch"))
    graph = {"_meta": {"image_node": "1"}}
    monkeypatch.setattr(proxy, "load_graph_workflow", lambda name, intent=None: graph if name == "retouch" else None)
    assert proxy._select_variations_workflow("retouch") == "retouch"


def test_the_row_shapes_follow_the_same_declaration():
    declared = {("edit_of", "painter"): "retouch", ("inpaint_of", "painter"): "patch"}
    variant = lambda kind, name: declared.get((kind, name))  # noqa: E731
    exists = lambda name: False  # noqa: E731
    edits = OpenAIImagesMultipart()
    assert edits.refine_target("painter", named=True, uploads=[], exists=exists, variant=variant) == "retouch"
    assert edits.refine_target("painter", named=True, uploads=[("mask", None)], exists=exists, variant=variant) == "patch"
    assert OpenAIImagesVariations().refine_target("painter", named=True, uploads=[], exists=exists,
                                                  variant=variant) == "retouch"


def test_the_api_reference_maps_an_alias_target_through_the_declaration():
    assert workflow_openapi.match_alias_target("painter", "image.edit", ["retouch"], {"painter": "retouch"}) == "retouch"
