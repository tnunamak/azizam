"""A workflow says which models it is the edit or mask partner of; the ending of a name never picks one."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

import proxy
from gateway import workflow_openapi
from gateway.frontend_shapes.shapes import OpenAIImagesMultipart, OpenAIImagesVariations
from gateway.workflow_identity import compatibility_name, declared_variant

GRAPH = {"_meta": {"image_node": "1"}}


def record(name, *, shipped=False, **fields):
    manifest = {"id": f"image.edit.{name}", "intent": "image.edit", **fields}
    return SimpleNamespace(id=manifest["id"], manifest=manifest, contract=manifest, intent="image.edit",
                           identity=SimpleNamespace(trusted=shipped))


@pytest.fixture
def workflows(monkeypatch):
    def install(*records):
        names = {compatibility_name(r.manifest) for r in records}
        monkeypatch.setattr(proxy, "GATEWAY_WORKFLOW_REGISTRY", SimpleNamespace(records=lambda: list(records)))
        monkeypatch.setattr(proxy, "load_graph_workflow", lambda name, intent=None: GRAPH if name in names else None)
        monkeypatch.setattr(proxy, "graph_workflow_refused", lambda name, intent=None: False)
    return install


def _refined(records, model, *, mask=False):
    """What the row shapes run for ``model`` over ``records``."""
    contracts = [r.manifest for r in records]

    def variant(field, name):
        found = declared_variant([(r.manifest, r.identity.trusted) for r in records], field, name)
        return compatibility_name(found) if found else None

    call = {"named": True, "exists": lambda name: any(name == compatibility_name(c) for c in contracts), "variant": variant}
    return (OpenAIImagesMultipart().refine_target(model, uploads=[("mask", None)] if mask else [], **call),
            OpenAIImagesVariations().refine_target(model, uploads=[], **call))


def test_a_declared_variant_runs_whatever_it_is_called(workflows):
    records = (record("retouch", edit_of=["painter"]), record("patch", inpaint_of=["painter"]))
    workflows(*records)
    assert proxy._select_edit_workflow("painter", image_count=1, has_mask=False) == "retouch"
    assert proxy._select_edit_workflow("painter", image_count=1, has_mask=True) == "patch"
    assert proxy._select_variations_workflow("painter") == "retouch"
    assert _refined(records, "painter") == ("retouch", "retouch")
    assert _refined(records, "painter", mask=True)[0] == "patch"


def test_the_ending_of_a_name_never_picks_a_partner(workflows):
    records = (record("painter-edit"), record("painter-inpaint"))
    workflows(*records)
    assert proxy._select_edit_workflow("painter", image_count=1, has_mask=False) == "painter"
    assert proxy._select_edit_workflow("painter-edit", image_count=1, has_mask=True) == "painter-edit"
    assert proxy._select_variations_workflow("painter") == "painter"
    assert _refined(records, "painter") == ("painter", "painter")
    assert _refined(records, "painter-edit", mask=True)[0] == "painter-edit"


def test_the_owners_partner_goes_before_a_shipped_one_then_the_first_by_id(workflows):
    # The shipped partners are first by id, so only their origin can put them last.
    records = (record("a-shipped", shipped=True, edit_of=["painter"]), record("b-shipped", shipped=True, inpaint_of=["painter"]),
               record("retouch", edit_of=["painter"]), record("sharpen", edit_of=["painter"]),
               record("patch", inpaint_of=["painter"]), record("stitch", inpaint_of=["painter"]))
    aliases = {"image_edits": {"stable": [{"alias": "preferred", "resolves_to": "painter"}]}}
    for order in (records, records[::-1]):
        workflows(*order)
        assert proxy._select_edit_workflow("painter", image_count=1, has_mask=False) == "retouch"
        assert proxy._select_edit_workflow("painter", image_count=1, has_mask=True) == "patch"
        assert proxy._select_variations_workflow("painter") == "retouch"
        assert _refined(order, "painter") == ("retouch", "retouch")
        assert _refined(order, "painter", mask=True)[0] == "patch"
        assert workflow_openapi.aliases_by_workflow(order, aliases) == {"image.edit.retouch": ["preferred"]}


def test_a_workflow_named_itself_runs_itself(workflows):
    records = (record("retouch"), record("painter-edit"), record("painter-inpaint"))
    workflows(*records)
    for name in ("retouch", "painter-edit", "painter-inpaint"):
        assert proxy._select_edit_workflow(name, image_count=1, has_mask=False) == name
        assert proxy._select_variations_workflow(name) == name
        assert _refined(records, name) == (name, name)


# What an edit, an edit with a mask and a variation of each model ran in release 176, by name or by itself. The models are the
# four shipped picture workflows and the one bare name whose edits worked only through the ending of a workflow's name.
SHIPPED = {
    "ideogram-4.6": None, "krea2-turbo": None,
    "qwen-image-2.1": "qwen-image-2.1-edit", "qwen-image-2.1-edit": "qwen-image-2.1-edit",
    "seedvr2-upscale": "seedvr2-upscale",
}


def test_every_shipped_picture_workflow_keeps_the_partner_it_had():
    pictures = {compatibility_name(r.manifest) for r in proxy.GATEWAY_WORKFLOW_REGISTRY.records()
                if r.manifest["intent"] in ("image.generate", "image.edit")}
    assert pictures == SHIPPED.keys() - {"qwen-image-2.1"}
    edits = [r for r in proxy.GATEWAY_WORKFLOW_REGISTRY.records() if r.manifest["intent"] == "image.edit"]
    for model, partner in SHIPPED.items():
        ran = {proxy._select_edit_workflow(model, image_count=1, has_mask=False),
               proxy._select_edit_workflow(model, image_count=1, has_mask=True),
               proxy._select_variations_workflow(model), *_refined(edits, model), _refined(edits, model, mask=True)[0]}
        found = {name for name in ran if proxy.load_graph_workflow(name, intent="image.edit")
                 and proxy._find_image_manifest("image.edit", name)}
        assert found == ({partner} if partner else set()), model


def test_the_api_reference_maps_an_alias_target_through_the_declaration():
    assert workflow_openapi.match_alias_target("painter", "image.edit", ["retouch"], {"painter": "retouch"}) == "retouch"
