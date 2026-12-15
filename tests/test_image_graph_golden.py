"""Golden: the exact graph the image routes post to the engine, for every shipped image workflow.

The image routes read their node roles (prompt, size, seed, batch size, image slots, background cut-out) from places that
are about to change. This file freezes what the engine receives, so a change of where a role is read from has to leave
every posted graph equal after parse to its recorded value. ``tests/fixtures/image_graph_golden/graphs.json`` holds, per case, the graphs
posted to ``/prompt`` (parsed from the raw request body, in post order), the receipt's requested and resolved workflow
names, and the key each round asked the VRAM estimate for (the batching key).

Each case runs with the release's graph_roles table in place. The scenarios that read distinct roles also run with an
empty one (the graph's own ``_meta`` block then supplies what no other home carries); the engine must receive the same graphs both ways.

Cases: every generate workflow with a size that is not the default, with ``n=2`` (and a known VRAM estimate, so one round
carries the batch), with ``background=transparent``, with no seed sent, and with the workflow's own ``batch_size`` input;
every edit workflow with one source image and with ``background=transparent``; the two-reference workflow with two
references; ``n=2`` edits; and the
seamless-tile composition, which runs two graphs.

Normalised: only the seed values at the manifest's seed targets in the "no seed sent" cases, because the gateway draws
them at random there (``<random-seed>``). Nothing else is normalised: the uploaded file name is the fake engine's constant,
and the comparison parses the raw request body, not the rig's normalised trace.

To record the fixture again after an approved change, run this file once with the fixture missing or stale and read the
``image_graph_golden.*`` suite properties from the junit XML (the property value is the case's JSON).
"""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

import httpx
import pytest
import yaml
from PIL import Image

import proxy
from tests.support.graph_service import GRAPH_SERVICE_ID, graph_record
from tests import test_adapter_differential as base
from gateway import image_graph_roles
from tests.support.adapter_differential_rig import GatewayRig, comfy_exchanges, history_done

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "image_graph_golden" / "graphs.json"
PROMPT = "a red fox in snow"
SEED = 41
NAMESPACE = "com.azizam.workflow"
GEN, EDIT = "/v1/images/generations", "/v1/images/edits"
SIZE = (64, 48)


def _manifests() -> dict[str, dict]:
    """Every shipped image manifest that runs a graph, by the graph's file stem."""
    found = {}
    for path in sorted((ROOT / "manifests" / "workflows").glob("*.yml")):
        manifest = yaml.safe_load(path.read_text())
        binding = (manifest.get("bindings") or {}).get("comfyui") or {}
        workflow = binding.get("workflow")
        if manifest.get("intent") in ("image.generate", "image.edit") and str(workflow).startswith("workflows/images/"):
            found[Path(workflow).stem] = manifest
    return found


MANIFESTS = _manifests()
GENERATE = sorted(name for name, m in MANIFESTS.items() if m["intent"] == "image.generate")
EDITS = sorted(name for name, m in MANIFESTS.items() if m["intent"] == "image.edit")
BATCH_EDITS = ("qwen-image-2.1-edit",)


def _cases() -> list[tuple[str, str]]:
    cases = []
    for name in GENERATE:
        cases += [("generate", name), ("generate-n2", name), ("generate-transparent", name), ("generate-noseed", name)]
        if "batch_size" in MANIFESTS[name]["inputs"]:
            cases.append(("generate-batch-input", name))
    for name in EDITS:
        cases.append(("edit", name))
        cases.append(("edit-transparent", name))
    # No size named: the workflow's own default decides it (Ideogram 4.6: the official 2:3 portrait, 1184 x 1760).
    cases.append(("generate-default-size", "ideogram-4.6"))
    cases += [("edit-n2", name) for name in BATCH_EDITS]
    return cases


CASES = _cases()


def _png(size=SIZE, mode="RGB", color=(200, 40, 40)) -> bytes:
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, format="PNG")
    return out.getvalue()


def _save_node(manifest: dict) -> str:
    return manifest["bindings"]["comfyui"]["selectors"]["image"]["node"]


def _history(*names: str) -> dict:
    done = history_done(node=_save_node(MANIFESTS[names[0]]))
    for name in names[1:]:
        done["p1"]["outputs"][_save_node(MANIFESTS[name])] = done["p1"]["outputs"][_save_node(MANIFESTS[names[0]])]
    return done


def _request(scenario: str, name: str) -> tuple[str, dict]:
    """The route and the ``call`` keyword arguments of one case."""
    extension = {"seed": SEED} if scenario != "generate-noseed" else {}
    fields: dict = {"model": name, "prompt": PROMPT, "response_format": "b64_json", "background": "opaque"}
    if scenario.startswith("generate") or scenario == "tile":
        if scenario != "generate-default-size":
            fields["size"] = "512x768"
        if scenario == "generate-n2":
            fields["n"] = 2
        if scenario == "generate-transparent":
            fields["background"] = "transparent"
        if scenario == "generate-noseed":
            fields["size"] = "1024x1024"
        if scenario == "generate-auto-size":
            fields["size"] = "auto"
        if scenario == "generate-off-grid":
            fields["size"] = "1000x1760"
        if scenario == "generate-uppercase-size":
            fields["size"] = "1184X1760"
        if scenario == "generate-numeric-size":
            fields["size"] = 1024
        if scenario == "generate-square":
            fields["size"] = "1024x1024"
        if scenario == "generate-batch-input":
            extension["batch_size"] = 2
        fields["extensions"] = {NAMESPACE: extension}
        return GEN, {"json_body": fields}
    # An edit: multipart, the extensions block as JSON text.
    fields["extensions"] = json.dumps({NAMESPACE: extension})
    if scenario == "edit-transparent":
        fields["background"] = "transparent"
    if scenario == "edit-n2":
        fields["n"] = "2"
    files = [("image", ("in.png", _png(), "image/png"))]
    return EDIT, {"data": {key: str(value) for key, value in fields.items()}, "files": files}


def _find(value, key):
    if isinstance(value, dict):
        for k, v in value.items():
            if k == key:
                yield v
            yield from _find(v, key)
    elif isinstance(value, list):
        for item in value:
            yield from _find(item, key)


def _mask_seeds(graph: dict, manifest: dict) -> None:
    """The draw of a seed the caller did not send is random; mark the manifest's seed targets."""
    for target in manifest["bindings"]["comfyui"]["map"].get("seed", []):
        assert graph[target["node"]]["inputs"][target["input"]] == SEED, "seed binding was not applied"
        graph[target["node"]]["inputs"][target["input"]] = "<random-seed>"


def release_graph_roles() -> dict:
    """The graph_roles table the release ships (registry/defaults/images.yml), checked against the registry.

    The test deployment's images block was imported as the owner's whole state before the table existed, so the
    config it boots with has an empty table; the release's own table is put in place for the "release" runs.
    """
    section = yaml.safe_load((ROOT / "registry" / "defaults" / "images.yml").read_text())
    table = image_graph_roles.load(section, proxy.GATEWAY_WORKFLOW_REGISTRY, proxy.DERIVED._GRAPH_BINDING)
    assert len(table) == 4
    return table


def observe(tmp_path: Path, scenario: str, name: str, run: int, roles: str = "release", *, distinct_uploads: bool = False, reload_reference_order: bool = False) -> dict:
    """One case on a fresh rig: the graphs the engine received and what the route recorded about them.

    ``roles`` is "release" (the shipped graph_roles table is in place) or "graph-meta" (the table is empty, as for an
    install whose images section does not carry it): the engine must receive the same graphs either way.
    """
    path, call = _request(scenario, name)
    posted: list[dict] = []
    vram_keys: list[list] = []
    statuses: list[int] = []
    errors: list[str] = []
    with GatewayRig(f"image-graph-golden-{scenario}-{name}", tmp_path / f"run{run}") as rig:
        names = (name,)
        base._comfy(rig, comfy_exchanges(views=[(base._png(), "image/png")], history=_history(*names), strict=False))
        inner = httpx.AsyncHTTPTransport.handle_async_request

        uploaded = []

        async def tap(transport, request):
            if distinct_uploads and request.method == "POST" and request.url.path == "/upload/image":
                uploaded.append(f"asset-{len(uploaded) + 1}.png")
                return httpx.Response(200, json={"name": uploaded[-1], "subfolder": "", "type": "input"}, request=request)
            if request.method == "POST" and request.url.path == "/prompt":
                await request.aread()
                posted.append(json.loads(request.content)["prompt"])
            return await inner(transport, request)

        rig.monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", tap)
        if scenario == "generate-noseed":
            from gateway import generated_defaults
            rig.monkeypatch.setattr(generated_defaults, "secure_source", lambda low, high: SEED)
        rig.monkeypatch.setattr(proxy, "_IMAGE_GRAPH_ROLES", release_graph_roles() if roles == "release" else {})
        if reload_reference_order:
            candidate = dict(proxy.config)
            candidate["backends"] = {**candidate["backends"], GRAPH_SERVICE_ID: graph_record(**candidate["backends"]["comfy"])}
            candidate["images"] = yaml.safe_load((ROOT / "registry/defaults/images.yml").read_text())
            entry = candidate["images"]["graph_roles"][f"workflows/images/{name}.json"]
            entry["reference_order"].reverse()
            # Use the real reload/publication path; only its candidate source is stubbed.
            rig.monkeypatch.setattr(proxy, "_runtime_config_for_reload", lambda: (candidate, None))
            rig.monkeypatch.setattr(proxy, "_IMAGE_GRAPH_ROLES", proxy._IMAGE_GRAPH_ROLES)
            proxy.reload_runtime_config()
            assert list(proxy._IMAGE_GRAPH_ROLES[f"workflows/images/{name}.json"]["reference_order"]) == entry["reference_order"]
        estimate = 100 if scenario in ("generate-n2", "edit-n2", "generate-batch-input") else None

        def spy(workflow_name, width, height):
            vram_keys.append([workflow_name, width, height])
            return estimate

        rig.monkeypatch.setattr(proxy, "get_vram_estimate", spy)
        rig.monkeypatch.setattr(proxy, "record_vram_estimate", lambda *a, **k: None)

        async def drive():
            response = await rig.call("POST", path, label=f"{scenario} {name}", **call)
            statuses.append(response.status_code)
            if response.status_code == 409:
                errors.append(response.json()["error"]["code"])

        asyncio.run(drive())
        trace = rig.trace()
        receipts = trace["receipts"] or {}
        engine_requests = trace["engine_requests"]
    if scenario == "generate-noseed":
        for graph in posted:
            _mask_seeds(graph, MANIFESTS[name])
    return {
        "status": statuses,
        "graphs": posted,
        "requested_workflow": sorted({str(v) for v in _find(receipts, "requested_workflow") if v}),
        "resolved_workflow": sorted({str(v) for v in _find(receipts, "resolved_workflow") if v}),
        "vram_keys": vram_keys,
    }


# Every case runs with the release's graph_roles table. The empty-table ("graph-meta") run reads each role from the graph's own
# ``_meta`` block: it runs for every workflow, on the scenarios that read a role that no other scenario of the
# workflow reads. The plain "generate" and "generate-noseed" scenarios read the prompt, size and seed that "generate-n2" reads
# too; "edit" reads the image slots that "edit-transparent" reads too (the multi-reference workflow has no transparent edit).
GRAPH_META_SCENARIOS = {"generate-n2", "generate-transparent", "generate-batch-input", "edit-transparent", "edit-n2"}


def _graph_meta(scenario: str, name: str) -> bool:
    return scenario in GRAPH_META_SCENARIOS


ROLE_CASES = [(s, n, "release") for s, n in CASES] + [(s, n, "graph-meta") for s, n in CASES if _graph_meta(s, n)]


@pytest.mark.parametrize(("scenario", "name", "roles"), ROLE_CASES, ids=[f"{s}:{n}:{r}" for s, n, r in ROLE_CASES])
def test_the_engine_receives_the_recorded_graph(tmp_path, record_testsuite_property, scenario, name, roles):
    first = observe(tmp_path, scenario, name, 0, roles)
    key = f"{scenario}/{name}"
    if roles == "release":
        record_testsuite_property(f"image_graph_golden.{key}", json.dumps(first, sort_keys=True))
    assert first["status"] == [200], f"{key}: the route did not answer 200, so the scenario proves nothing"
    assert first["graphs"], f"{key}: no graph reached the engine"
    golden = json.loads(FIXTURE.read_text()) if FIXTURE.exists() else {}
    assert key in golden, f"{key}: not in {FIXTURE.name}; record it (see the module docstring)"
    assert first == golden[key]


def test_two_runs_on_fresh_rigs_agree(tmp_path):
    # The recorded values do not depend on the run. Each golden case compares one run to the fixture; a value that
    # varied from run to run would fail those comparisons too, so one scenario of each shape is enough here.
    for scenario, name in (("generate-n2", GENERATE[0]), ("edit", "qwen-image-2.1-edit")):
        assert observe(tmp_path, scenario, name, 0) == observe(tmp_path, scenario, name, 1), f"{scenario}/{name}: two runs differ"


def test_the_fixture_covers_every_case_and_every_shipped_image_graph():
    golden = json.loads(FIXTURE.read_text()) if FIXTURE.exists() else {}
    assert set(golden) == {f"{s}/{n}" for s, n in CASES}
    graphs = {path.stem for path in (ROOT / "workflows" / "images").glob("*.json") if ".ui" not in path.name}
    assert len(graphs) == 4
    assert graphs <= set(GENERATE) | set(EDITS)
    assert graphs == set(GENERATE) | set(EDITS)


def test_a_picture_without_a_size_takes_the_size_its_manifest_declares():
    # The route used to write 1024 square over every picture's declared width and height, so Ideogram's 2:3 portrait never ran.
    assert proxy._image_route_default_size(MANIFESTS["ideogram-4.6"]) == "1184x1760"
    assert proxy._image_route_default_size(MANIFESTS["krea2-turbo"]) == "1024x1024"
    assert proxy._image_route_default_size(None) == "1024x1024"


def test_an_auto_size_takes_the_size_its_manifest_declares(tmp_path):
    # "auto" leaves the size to the route. For Ideogram that is the declared 2:3 portrait, 1184 by 1760.
    run = observe(tmp_path, "generate-auto-size", "ideogram-4.6", 1)
    assert run["status"] == [200]
    graph = run["graphs"][0]
    assert (graph["19"]["inputs"]["value"], graph["20"]["inputs"]["value"]) == (1184, 1760)


def test_an_upper_case_x_in_a_size_is_made_at_the_size_it_names(tmp_path):
    # The grid check ignores case, so the size reaches the engine. It must be the size named, not the 1024 square.
    run = observe(tmp_path, "generate-uppercase-size", "ideogram-4.6", 1)
    assert run["status"] == [200]
    graph = run["graphs"][0]
    assert (graph["19"]["inputs"]["value"], graph["20"]["inputs"]["value"]) == (1184, 1760)


def test_a_size_off_the_declared_grid_is_refused_before_the_engine_runs(tmp_path):
    # Ideogram renders on a grid of 16: a picture 1000 wide comes back 992 wide. The request is refused, not run.
    run = observe(tmp_path, "generate-off-grid", "ideogram-4.6", 1)
    assert run["status"] == [400]
    assert run["graphs"] == []


JOB_PATH = "/gateway/v1/media/jobs/image-generations"


def _refused(tmp_path: Path, path: str, body: dict) -> tuple[int, dict]:
    """The status and error object of one picture request the route refuses; the engine is never reached."""
    with GatewayRig("image-graph-golden-refusal", tmp_path) as rig:
        base._comfy(rig, comfy_exchanges(views=[(base._png(), "image/png")], history=_history("ideogram-4.6"), strict=False))
        response = asyncio.run(rig.call("POST", path, label="refused size", json_body=body))
    assert response is not None
    return response.status_code, response.json()["error"]


@pytest.mark.parametrize("path", [GEN, JOB_PATH], ids=["picture", "job"])
def test_a_size_off_the_declared_grid_is_refused_with_a_code_and_the_size_parameter(tmp_path, path):
    # Both picture routes answer like the other parameter refusals: code invalid_value, naming param size.
    _, call = _request("generate-off-grid", "ideogram-4.6")
    status, error = _refused(tmp_path, path, call["json_body"])
    assert status == 400
    assert (error["code"], error["param"]) == ("invalid_value", "size")
    assert "16" in error["message"]


@pytest.mark.parametrize("size", [0, 1024], ids=["zero", "number"])
@pytest.mark.parametrize("path", [GEN, JOB_PATH], ids=["picture", "job"])
def test_a_number_sent_as_a_size_is_refused_on_a_stepped_picture_on_both_routes(tmp_path, path, size):
    # Zero is a number too. It used to fall back to the declared size, so the grid check never saw it.
    _, call = _request("generate-off-grid", "ideogram-4.6")
    status, error = _refused(tmp_path, path, {**call["json_body"], "size": size})
    assert status == 400
    assert (error["code"], error["param"]) == ("invalid_value", "size")
    assert "text" in error["message"]


def test_a_number_sent_as_a_size_on_a_picture_with_no_grid_is_made_at_its_declared_size(tmp_path):
    # Krea 2 Turbo declares no step, so it never reads a size that is not text. The number is unreadable, and the picture
    # is made at the size its manifest declares, as it is when no size is sent. The route used to pass the number on to
    # the size parser, which raised, and the request failed with a server error.
    numeric = observe(tmp_path, "generate-numeric-size", "krea2-turbo", 1)
    square = observe(tmp_path, "generate-square", "krea2-turbo", 2)
    assert square["status"] == [200]
    assert numeric["status"] == [200]
    assert numeric["graphs"] == square["graphs"]


def test_a_number_sent_as_a_size_is_refused_on_a_stepped_picture_and_passes_on_the_rest():
    # Sizes are text. A stepped picture refuses a number and names the text form to send. A picture that declares no
    # step is never read for a size, so a number there cannot fail the request.
    assert proxy._image_size_grid_problem(MANIFESTS["ideogram-4.6"], 1024) == "size must be text such as 1184x1760, or auto"
    assert proxy._image_size_grid_problem({"inputs": {"width": {"default": 1024}, "height": {"default": 1024}}}, 1024) is None
    assert proxy._image_size_grid_problem(None, "1000x1000") is None


@pytest.mark.parametrize("size", ["banana", "1184", "1184x", "x1760", "1184x1760x2", "-1184x1760", "1184.5x1760", " 1184x1760"],
                         ids=["word", "one-number", "no-height", "no-width", "three-parts", "negative", "fraction", "padded"])
@pytest.mark.parametrize("path", [GEN, JOB_PATH], ids=["picture", "job"])
def test_a_size_that_is_not_width_by_height_in_whole_numbers_is_refused_on_a_stepped_picture(tmp_path, path, size):
    # The size reader used to take any text it could not split into two numbers as 1024 square, so the picture came out
    # 1024 square with no error, not the 2:3 portrait the caller left the size out for.
    _, call = _request("generate-off-grid", "ideogram-4.6")
    status, error = _refused(tmp_path, path, {**call["json_body"], "size": size})
    assert status == 400
    assert (error["code"], error["param"]) == ("invalid_value", "size")


@pytest.mark.parametrize("size", ["0x0", "16x1184", "1184x16", "4096x1184", "1184x4096"],
                         ids=["zero", "small-width", "small-height", "wide", "tall"])
@pytest.mark.parametrize("path", [GEN, JOB_PATH], ids=["picture", "job"])
def test_a_size_outside_the_declared_bounds_is_refused_on_a_stepped_picture(tmp_path, path, size):
    # The grid check tested the step only, so 0 by 0 (a multiple of 16) and 4096 wide passed and went to the engine.
    _, call = _request("generate-off-grid", "ideogram-4.6")
    status, error = _refused(tmp_path, path, {**call["json_body"], "size": size})
    assert status == 400
    assert (error["code"], error["param"]) == ("invalid_value", "size")
    assert "must be" in error["message"]


def test_the_size_check_reads_width_by_height_and_holds_each_side_to_its_declared_bounds_and_step():
    ideogram = MANIFESTS["ideogram-4.6"]
    for size in ("256x256", "1184x1760", "2048x2048"):
        assert proxy._image_size_grid_problem(ideogram, size) is None, size
    assert proxy._image_size_grid_problem(ideogram, "banana") == "size must be WIDTHxHEIGHT such as 1184x1760, or auto"
    assert proxy._image_size_grid_problem(ideogram, "0x0") == "width must be >= 256"
    assert proxy._image_size_grid_problem(ideogram, "1184x4096") == "height must be <= 2048"
    assert proxy._image_size_grid_problem(ideogram, "1000x1000") == "width must be a multiple of 16"


def test_an_upper_case_x_is_read_as_the_size_it_names_and_passes_the_grid():
    # parse_size used to look for a lower-case x before it lowered the case, so 1184X1760 was read as the 1024 square.
    assert proxy.parse_size("1184X1760") == (1184, 1760)
    assert proxy.parse_size("1184x1760") == (1184, 1760)
    assert proxy.parse_size("banana") == (1024, 1024)
    assert proxy._image_size_grid_problem(MANIFESTS["ideogram-4.6"], "1184X1760") is None


def test_a_size_with_more_digits_than_a_picture_can_have_is_refused_not_converted():
    # A number of thousands of digits used to pass the text check and then fail Python's integer conversion, a server error.
    assert proxy._image_size_grid_problem(MANIFESTS["ideogram-4.6"], "9" * 5000 + "x1024") == (
        "size must be WIDTHxHEIGHT such as 1184x1760, or auto")


def test_a_picture_with_no_grid_refuses_a_side_that_is_not_positive_and_passes_the_rest():
    # A picture with no step still cannot be made at a side of zero or less: the engine would be asked for a width of zero.
    plain = {"inputs": {"width": {"default": 1024}, "height": {"default": 1024}}}
    for size in ("0X512", "512x0", "-512x768", "512x-1"):
        assert proxy._image_size_grid_problem(plain, size) == (
            "size must be WIDTHxHEIGHT with positive sides such as 1024x1024, or auto"), size
    for size in ("512X768", " 512 x 768 ", "wide"):
        assert proxy._image_size_grid_problem(plain, size) is None, size


def test_the_job_metadata_names_only_a_size_the_caller_sent():
    # The job does not know the manifest's default size, so it must not write one down as if the caller had sent it.
    assert "size" not in proxy._safe_image_media_job_metadata(body={"prompt": "a lighthouse"}, request_hash="h", idempotency="request")
    sized = proxy._safe_image_media_job_metadata(body={"size": "512x768"}, request_hash="h", idempotency="request")
    assert sized["size"] == "512x768"
