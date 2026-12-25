"""Which settings a picture-to-3D request may carry: those of the workflow it runs, and a request that names none runs the
first-ranked one. Try's form follows this, so it offers a setting only when the workflow it opens has it."""

from __future__ import annotations

import asyncio
import copy

import pytest

import proxy
from gateway import registry_snapshot
from gateway.discovery import WorkflowRegistry
from tests.support.gateway import gateway_client
from tests.support.mesh_harness import GLB, OWNER_MESH_MANIFEST, PNG, add_mesh_manifest
from tests.test_adapter_differential_s7_mesh_rows import rig  # noqa: F401

FIRST_ID = "mesh.generate.plain-demo"


def plain_manifest() -> dict:
    """The owner's workflow without the background setting."""
    document = {**copy.deepcopy(OWNER_MESH_MANIFEST), "id": FIRST_ID, "display_name": "Plain image to 3D"}
    del document["inputs"]["bg_removal"]
    del document["bindings"]["http-multipart"]["map"]["bg_removal"]
    return document


@pytest.fixture
def two_workflows(rig):  # noqa: F811
    """The owner's workflow (rank 2) behind a first choice (rank 1) that has no background setting."""
    saved = proxy.GATEWAY_WORKFLOW_REGISTRY.contents()
    changed = WorkflowRegistry()
    changed.restore((dict(saved[0]), list(saved[1])))
    add_mesh_manifest(changed, plain_manifest(), selection_rank=1)
    proxy.GATEWAY_WORKFLOW_REGISTRY.adopt(changed)
    release = registry_snapshot.BundledRelease({record.id: record for record in changed.records()}, registry_snapshot.load_frontend_rows())
    previous = proxy.GATEWAY_REGISTRY_PROVIDER.swap(registry_snapshot.build({}, release, generation=1))
    yield rig
    proxy.GATEWAY_REGISTRY_PROVIDER.swap(previous)
    proxy.GATEWAY_WORKFLOW_REGISTRY.restore(saved)


def send(**fields: str):
    async def scenario():
        async with gateway_client() as client:
            return await client.post("/v1/3d/generations/glb", data=fields, files={"image": ("photo.png", PNG, "image/png")})

    return asyncio.run(scenario())


def test_a_setting_the_first_choice_lacks_is_refused_unless_the_request_names_its_workflow(two_workflows) -> None:
    refused = send(resolution="1024", bg_removal="threshold")
    assert refused.status_code == 400, refused.text
    assert "bg_removal" in refused.text
    assert two_workflows.downstream == []

    named = send(resolution="1024", bg_removal="threshold", model=OWNER_MESH_MANIFEST["id"])
    assert named.status_code == 200, named.text
    assert named.content == GLB
    assert b"threshold" in two_workflows.downstream[0].content


def test_the_first_choice_runs_with_its_own_settings(two_workflows) -> None:
    response = send(resolution="1024", seed="7")
    assert response.status_code == 200, response.text
    assert response.content == GLB
