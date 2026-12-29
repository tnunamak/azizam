"""Member-facing workflow catalog.

This is a presentation adapter over the existing manifest registry,
capability policy view, and typed workflow OpenAPI helpers. It does not run
workflows or inspect backend files.
"""

from __future__ import annotations

import copy
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from typing import Any

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse, Response

from gateway import asset_types, video_grid, video_subject
from gateway.availability import FILE_MISSING
from gateway.availability_reasons import NOT_CONNECTED
from gateway.capabilities import Capability, summarize_capability
from gateway.discovery import WorkflowRecord, summarize_workflow
from gateway.manifests import choice_key
from gateway.model_metadata import asset_media_type
from gateway.model_presentation import CAPABILITY_DESCRIPTIONS
from gateway.workflow_openapi import (
    _execution,
    gateway_route,
    request_mapping,
    route_inputs,
    short_id,
    workflow_catalog,
    workflow_inputs_schema,
)

CatalogProvider = Callable[[Request], Mapping[str, Any] | Response | Awaitable[Mapping[str, Any] | Response]]


def create_workflows_catalog_router(
    catalog_provider: CatalogProvider,
    *,
    prefix: str = "/me/api",
) -> APIRouter:
    router = APIRouter(prefix=prefix, tags=["user-workflows"], include_in_schema=False)

    @router.get("/workflows", response_model=None)
    async def workflows_catalog(request: Request):
        try:
            payload = catalog_provider(request)
            if inspect.isawaitable(payload):
                payload = await payload
            if isinstance(payload, Response):
                return payload
        except Exception as exc:  # noqa: BLE001
            status_code = int(getattr(exc, "status_code", status.HTTP_500_INTERNAL_SERVER_ERROR))
            code = str(getattr(exc, "code", "workflows_catalog_unavailable"))
            message = str(
                getattr(
                    exc,
                    "message",
                    "Workflows catalog is unavailable" if status_code >= 500 else "Workflows catalog request failed",
                )
            )
            return JSONResponse(
                status_code=status_code,
                content={"error": {"code": code, "message": message}},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=payload,
            headers={"cache-control": "no-store"},
        )

    return router


def build_workflows_catalog(
    *,
    records: Iterable[WorkflowRecord],
    capabilities: Iterable[Capability],
    aliases: Mapping[str, Any] | None = None,
    recent_receipts: Iterable[Mapping[str, Any]] = (),
    recent_jobs: Iterable[Mapping[str, Any]] = (),
    base_url: str = "",
    adapter_inputs: Mapping[str, Mapping[str, Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build the policy-filtered member workflow catalog. ``adapter_inputs`` maps a workflow id to its adapter inputs with
    the choices on offer now put in (``adapter_choices.offered``); a workflow absent from it lists no choices."""

    records_by_id = {record.id: record for record in records}
    allowed_caps = [cap for cap in capabilities if cap.workflow and cap.policy_available is not False]
    allowed_ids = {str(cap.workflow) for cap in allowed_caps}
    caps_by_workflow: dict[str, list[Capability]] = {}
    for cap in allowed_caps:
        caps_by_workflow.setdefault(str(cap.workflow), []).append(cap)

    openapi_rows = {row["id"]: row for row in workflow_catalog(records_by_id.values(), aliases)}
    receipt_rows = _recent_by_workflow(recent_receipts, "request_id")
    job_rows = _recent_by_workflow(recent_jobs, "job_id")

    workflows: list[dict[str, Any]] = []
    for workflow_id in sorted(allowed_ids):
        record = records_by_id.get(workflow_id)
        if record is None:
            continue
        workflow = _workflow_row(
            record,
            capability_rows=caps_by_workflow.get(workflow_id, []),
            openapi_row=openapi_rows[workflow_id],
            receipts=receipt_rows.get(workflow_id, []),
            jobs=job_rows.get(workflow_id, []),
            base_url=base_url,
            adapter_inputs=(adapter_inputs or {}).get(workflow_id),
        )
        workflows.append(workflow)

    groups = [
        {
            "capability": capability,
            "title": capability.replace("_", " ").title(),
            "count": len(items),
            "workflow_ids": [str(item["id"]) for item in items],
        }
        for capability, items in sorted(_group_by_capability(workflows).items())
    ]

    return {
        "schema_version": 1,
        "object": "workflow.catalog",
        "discovery_url": _join_url(base_url, "/gateway/v1/workflows"),
        "workflows": workflows,
        "groups": groups,
        "counts": {
            "workflows": len(workflows),
            "capabilities": len(allowed_caps),
        },
        "links": {
            "self": "/me/api/workflows",
            "gateway_discovery": "/gateway/v1/workflows",
            "openapi": "/openapi.json",
        },
    }


def _workflow_row(
    record: WorkflowRecord,
    *,
    capability_rows: list[Capability],
    openapi_row: Mapping[str, Any],
    receipts: list[dict[str, Any]],
    jobs: list[dict[str, Any]],
    base_url: str,
    adapter_inputs: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    summary = summarize_workflow(record, "client")
    routes = _execution(record, _typical_seconds(openapi_row))
    sync_route = routes.get("sync")
    async_route = routes.get("async")
    preferred = routes.get(str(routes.get("recommended") or "sync"))
    native_route = gateway_route(record)
    short = short_id(record)
    # The OpenAPI projection owns alias resolution; an empty list there is a decision, not a gap.
    stable_aliases = list(openapi_row["aliases"])
    effective_inputs = _input_rows(record, routes)
    no_person_pick = video_subject.pick_unserved(record.contract)      # the video routes refuse these inputs here
    for input_row in effective_inputs:
        if no_person_pick and input_row["name"] in video_subject.PERSON_INPUTS:
            input_row["accepted"] = False
        shown = (adapter_inputs or {}).get(input_row["name"])
        if shown is None:
            continue
        # The overlaid manifest input is what a request is checked against: its item fields and limit, and for an
        # encoder its list, are shown as they are.
        for key in ("items", "max_items", "enum"):
            if key in shown:
                input_row[key] = copy.deepcopy(shown[key])
    example = _example_request(record, effective_inputs, preferred or sync_route or async_route, base_url)
    engine_binding = _engine_binding_label(summary.get("supported_backends") or [], capability_rows)
    availability = _availability(capability_rows)
    capability = str(record.contract["capability"])
    manifest_purpose = summary.get("purpose")
    purpose = manifest_purpose.strip() if isinstance(manifest_purpose, str) else ""
    member_summary = record.contract.get("summary")
    member_summary = " ".join(member_summary.split()) if isinstance(member_summary, str) else ""
    description = member_summary or purpose or _workflow_description(summary.get("description"), capability)
    technical_notes = None if member_summary else _workflow_technical_notes(summary.get("description"), description)

    row = {
        "id": record.id,
        "short_id": short,
        "capability": capability,
        "intent": record.intent,
        "title": summary.get("display_name") or record.id,
        "purpose": purpose or None,
        "description": description,
        "inputs": effective_inputs,
        "outputs": summary.get("outputs") or [],
        "engine_binding": engine_binding,
        "engine_binding_detail": {
            "backends": summary.get("supported_backends") or [],
            "available": any(cap.available for cap in capability_rows),
            "status": availability["status"],
            "measured": availability["measured"],
            "reason_code": availability["reason_code"],
        },
        "availability": availability,
        "typical_seconds": summary.get("typical_seconds"),
        "aliases": stable_aliases,
        "example_request": example,
        "examples": {
            "curl": example["curl"],
            "python": example["python"],
            "javascript": example["javascript"],
        },
        "native_route": native_route,
        "native_passthrough_route": native_route,
        "discovery_url": _join_url(base_url, f"/gateway/v1/workflows/{record.id}"),
        "machine_readable_discovery_url": _join_url(base_url, f"/openapi.json#x-azizam-workflows"),
        "recent_jobs_url": f"/me/api/media?workflow={record.id}",
        "try_url": f"/try/?workflow={record.id}",
        "capabilities": [summarize_capability(cap, "client") for cap in capability_rows],
        "recent_jobs": jobs[:5],
        "recent_receipts": receipts[:5],
        "openapi": {
            "inputs_schema": openapi_row.get("inputs_schema"),
            "route_inputs": openapi_row.get("route_inputs") or route_inputs(record),
            "execution": openapi_row.get("execution") or routes,
        },
    }
    if "license" in record.contract:
        row["license"] = record.contract["license"]
    # The data's place among rival workflows for one route (lower is first), so a page lists the route's default first.
    if record.facts is not None and record.facts.selection_rank is not None:
        row["selection_rank"] = record.facts.selection_rank
    if technical_notes:
        row["technical_notes"] = technical_notes
    return row


def _workflow_description(value: Any, capability: str) -> str:
    # Free-form descriptions are technical notes; public copy is summary/purpose.
    return CAPABILITY_DESCRIPTIONS.get(capability, "Run this configured workflow.")


def _workflow_technical_notes(value: Any, public_description: str) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    return raw if raw != public_description else None


def _input_rows(record: WorkflowRecord, routes: Mapping[str, Any]) -> list[dict[str, Any]]:
    schema = workflow_inputs_schema(record)
    props = schema.get("properties") if isinstance(schema.get("properties"), Mapping) else {}
    manifest_inputs = record.contract.get("inputs") if isinstance(record.contract.get("inputs"), Mapping) else {}
    required = set(schema.get("required") or [])
    preferred = routes.get(str(routes.get("recommended") or "sync")) or routes.get("sync") or routes.get("async") or {}
    mode = "async" if preferred == routes.get("async") else "sync"
    mapping = request_mapping(record, mode)
    rows: list[dict[str, Any]] = []
    facts = video_grid.video_facts(record.contract)
    paired_size = None
    size_names = set()
    if facts and facts.size:
        width = facts.roles.get("width", "width")
        height = facts.roles.get("height", "height")
        if width in props and height in props:
            max_width, max_height = video_grid.parse_size(facts.size.max)
            size_names = {width, height}
            paired_size = {
                "width_input": width, "height_input": height,
                "max_width": max_width, "max_height": max_height,
                "may_turn": facts.size.may_turn,
            }
    for name, spec in props.items():
        if not isinstance(spec, Mapping):
            continue
        mapped = mapping.get(str(name), {})
        location = str(mapped.get("in") or "extension")
        row = {
            "name": str(name),
            "type": str(spec.get("type") or "string"),
            "required": str(name) in required,
            "accepted": location != "none",
            "ignored": location == "none",
            "applies": _applies_label(location),
            "request_field": mapped.get("field"),
        }
        for optional in ("default", "minimum", "maximum", "enum", "description"):
            if optional in spec:
                row[optional] = spec[optional]
        if name in size_names and paired_size is not None:
            row["paired_size"] = paired_size
        declared = manifest_inputs.get(name) if isinstance(manifest_inputs.get(name), Mapping) else {}
        # Plain words for people: the manifest's one-sentence `help` line.
        if isinstance(declared.get("help"), str) and declared["help"].strip():
            row["help"] = " ".join(declared["help"].split())
        # The JSON schema calls an asset "string" (and flags it x-azizam-asset);
        # keep what it really is, so a page can tell a picture input from a text one.
        if declared.get("type") == "asset" or spec.get("x-azizam-asset"):
            row["asset"] = True
            media_type = asset_media_type(declared)
            if media_type:
                row["media_type"] = media_type
        if isinstance(declared.get("label"), str) and declared["label"].strip():
            row["label"] = declared["label"].strip()
        # Readable names for the choices this row offers (an engine list can differ from the manifest's);
        # a choice without a name shows as its value.
        labels = declared.get("choice_labels")
        if isinstance(labels, Mapping) and isinstance(row.get("enum"), list):
            offered = {choice_key(option) for option in row["enum"]}
            named = {str(key): str(name) for key, name in labels.items() if str(key) in offered}
            if named:
                row["choice_labels"] = named
        rows.append(row)
    for extra in route_inputs(record):
        row = {
            "name": extra["name"],
            "type": extra.get("type", "string"),
            "required": False,
            "accepted": True,
            "ignored": False,
            "applies": "Route option",
            "request_field": extra.get("field", extra["name"]),
        }
        for optional in ("default", "minimum", "maximum", "enum", "description", "label"):
            if optional in extra:
                row[optional] = extra[optional]
        rows.append(row)
    return rows


def _example_request(
    record: WorkflowRecord,
    inputs: list[Mapping[str, Any]],
    route: Mapping[str, Any] | None,
    base_url: str,
) -> dict[str, Any]:
    path = _route_path(route) or f"/gateway/v1/workflows/{record.id}/run"
    # The wire of the request: a route that names its ``submit`` is sent as that submit says.
    wire = {**(route or {}), **((route or {}).get("submit") or {})}
    method = str(wire.get("method") or "POST")
    content_type = str(wire.get("content_type") or "application/json")
    url = _join_url(base_url, path)
    # The route owns placement; an async response does not imply async inputs.
    mapping = (route or {}).get("fields")
    if mapping is None:
        mapping = request_mapping(record, "sync")
    selected_model = _route_model(route)
    body = _example_body(record, inputs, mapping=mapping, model=selected_model)
    form: dict[str, Any] = {}
    files: dict[str, dict[str, Any]] = {}
    if (route or {}).get("kind") == "media_job":
        submit = route.get("submit") if isinstance(route, Mapping) else {}
        wrapped_intent = _nested(submit or {}, "body", "intent") or record.intent
        body = {
            "intent": wrapped_intent,
            "request": _example_body(
                record, inputs, mapping=request_mapping(record, "sync"), model=_route_model(submit),
            ),
        }
        content_type = "application/json"
    elif content_type == "multipart/form-data":
        form, files = _example_multipart_parts(record, inputs, mapping=mapping, model=selected_model)
        body = {}
    # Response semantics are independent of the upload format. In particular,
    # the generic video-edit run remains multipart even though it returns a job.
    response = wire.get("response")
    job_urls = (
        (_join_url(base_url, response["poll"]), _join_url(base_url, response["content"]))
        if isinstance(response, Mapping) and response.get("kind") == "media_job"
        else None
    )
    answers_job = job_urls is not None or (route or {}).get("kind") in {"media_job", "respond_async"}
    response_kind = response.get("kind") if isinstance(response, Mapping) else None
    binary_response = response_kind == "binary" and not answers_job
    # Made-up local paths belong in the code examples only. The catalog's
    # `files` says which input each file part carries, never a path, so no
    # screen can show "./source-image.bin" as if it were helper text.
    paths = [
        (str(part.get("field") or name), _example_file_for(part["input"], part.get("media_type")))
        for name, part in files.items()
    ]
    extra_headers = wire.get("headers")
    curl = _curl_example(
        url, method=method, content_type=content_type, body=body, form=form, files=paths,
        binary_response=binary_response, headers=extra_headers, job_urls=job_urls,
    )
    return {
        "method": method,
        "path": path,
        "content_type": content_type,
        "body": body,
        "form": form,
        "files": files,
        "curl": curl,
        "python": _python_example(
            method, url, content_type=content_type, body=body, form=form, files=paths,
            binary_response=binary_response, headers=extra_headers, job_urls=job_urls,
        ),
        "javascript": _javascript_example(
            method, url, content_type=content_type, body=body, form=form, files=paths,
            binary_response=binary_response, headers=extra_headers, job_urls=job_urls,
            json_response=response_kind == "json" and not answers_job,
        ),
    }


def _example_values(inputs: list[Mapping[str, Any]]) -> dict[str, Any]:
    """One example value for each input a request can set. An optional list or object has no honest one-word example, so
    an example leaves it out."""
    return {str(item.get("name")): _example_value(item) for item in inputs
            if item.get("accepted") and (item.get("required") or "default" in item or item.get("type") not in ("array", "object"))}


def _example_body(
    record: WorkflowRecord,
    inputs: list[Mapping[str, Any]],
    *,
    mapping: Mapping[str, Mapping[str, Any]],
    model: str | None = None,
) -> dict[str, Any]:
    # A preview supplies real intermediate values. Dummy text in their place can
    # disable generation or be unparseable. Show the ordinary first request.
    if any(block.get("preview_inputs") for block in record.contract.get("bindings", {}).values()):
        inputs = [item for item in inputs if item.get("required") or "default" in item
                  or mapping.get(item.get("name"), {}).get("in") != "extension"]
    values = _example_values(inputs)
    body: dict[str, Any] = {}
    if model:
        body["model"] = model
    extension: dict[str, Any] = {}
    combined: dict[str, list[str]] = {}
    for name, placement in mapping.items():
        if name not in values or placement.get("in") == "none":
            continue
        location = str(placement.get("in") or "")
        field = str(placement.get("field") or name)
        if location == "body":
            if placement.get("combine"):
                combined[field] = [str(part) for part in placement["combine"]]
            else:
                body[field] = values[name]
        elif location == "extension":
            extension[field] = values[name]
    for field, parts in combined.items():
        if field == "size" and all(part in values for part in parts):
            body[field] = f"{values[parts[0]]}x{values[parts[1]]}"
    for item in route_inputs(record):
        name = str(item.get("name") or "")
        field = str(item.get("field") or name)
        if name and field not in body:
            body[field] = _example_value(item)
    if extension:
        body.setdefault("extensions", {})["com.azizam.workflow"] = extension
    return body


def _example_multipart_parts(
    record: WorkflowRecord,
    inputs: list[Mapping[str, Any]],
    *,
    mapping: Mapping[str, Mapping[str, Any]],
    model: str | None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The form fields and file parts the example request carries.

    ``files`` is keyed by input name, and each part names the multipart field
    it travels in. Fields can repeat (the edit route takes every picture as an
    ``image[]`` part), so the ordering is the manifest's and the key is the
    input, never the wire field.
    """
    rows = {str(item.get("name")): item for item in inputs}
    values = _example_values(inputs)
    form: dict[str, Any] = {}
    if model:
        form["model"] = model
    files: dict[str, dict[str, Any]] = {}
    extension: dict[str, Any] = {}
    combined: dict[str, list[str]] = {}
    for name, placement in mapping.items():
        if name not in values or placement.get("in") == "none":
            continue
        location = str(placement.get("in") or "")
        field = str(placement.get("field") or name)
        if location == "form":
            if placement.get("combine"):
                combined[field] = [str(part) for part in placement["combine"]]
            else:
                form[field] = values[name]
        elif location == "file":
            files[name] = {**_file_part(name, rows.get(name) or {}), "field": field}
        elif location == "file+extension":
            files[name] = {**_file_part(name, rows.get(name) or {}), "field": field}
            extension[name] = {"multipart_field": field}
        elif location == "extension":
            extension[field] = values[name]
    for field, parts in combined.items():
        if field == "size" and all(part in values for part in parts):
            form[field] = f"{values[parts[0]]}x{values[parts[1]]}"
    if extension:
        form["extensions"] = json.dumps({"com.azizam.workflow": extension}, separators=(",", ":"))
    return form, files


def _file_part(name: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """One multipart file part: the input it carries and what kind of file it is."""
    part: dict[str, Any] = {"input": name, "required": bool(row.get("required"))}
    if row.get("media_type"):
        part["media_type"] = row["media_type"]
    return part


def _example_file_for(name: str, media_type: str | None = None) -> str:
    """A made-up local path for the curl, Python and JavaScript examples only.

    It is never a catalog value a screen could render as helper text.
    """
    family = str(media_type or "").split("/", 1)[0]
    suffix = next(iter(asset_types.suffix_types(family)), ".bin")  # the kind's first listed suffix
    return f"./{name.replace('_', '-')}{suffix}"


def _route_model(route: Mapping[str, Any] | None) -> str | None:
    if not isinstance(route, Mapping):
        return None
    value = route.get("model") or _nested(route, "submit", "model")
    return str(value) if value else None


def _example_value(item: Mapping[str, Any]) -> Any:
    if item.get("default") is not None:
        return item["default"]
    if item.get("enum"):
        return list(item["enum"])[0]
    paired = item.get("paired_size")
    if item.get("type") == "integer":
        if item.get("minimum") is not None:
            return int(item["minimum"])
        if isinstance(paired, Mapping):
            if item.get("name") == paired.get("width_input"):
                return int(paired["max_width"])
            if item.get("name") == paired.get("height_input"):
                return int(paired["max_height"])
        return 1
    if item.get("type") == "number":
        return float(item["minimum"] if item.get("minimum") is not None else 1)
    if item.get("type") == "boolean":
        return False
    if item.get("type") == "asset" or item.get("asset"):
        media = str(item.get("media_type") or "application/octet-stream")
        if media.endswith("/*"):
            family = media.split("/", 1)[0]
            media = next(iter(asset_types.suffix_types(family).values()), media)
        return f"data:{media};base64,..."
    if item.get("name") == "prompt":
        return "A small teal fish mark on a clean white card."
    if item.get("name") == "size":
        if isinstance(paired, Mapping) and paired.get("max_width") and paired.get("max_height"):
            return f"{paired['max_width']}x{paired['max_height']}"
        maximum = item.get("maximum")
        if isinstance(maximum, str) and re.fullmatch(r"[1-9][0-9]*[xX][1-9][0-9]*", maximum):
            return maximum
        return "WIDTHxHEIGHT"
    return "value"


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def _curl_example(
    url: str,
    *,
    method: str = "POST",
    content_type: str,
    body: Mapping[str, Any],
    form: Mapping[str, Any],
    files: Sequence[tuple[str, str]],
    binary_response: bool,
    headers: Mapping[str, str] | None = None,
    job_urls: tuple[str, str] | None = None,
) -> str:
    if job_urls is not None:
        submit = _curl_example(
            url, method=method, content_type=content_type, body=body, form=form, files=files,
            binary_response=False, headers=headers,
        )
        return _curl_job_example(submit, *job_urls)
    lines = [
        f"curl {_shell_single_quote(url)} \\",
        *([f"  --request {_shell_single_quote(method)} \\"] if method != "POST" or (
            content_type == "multipart/form-data" and not form and not files
        ) else []),
        "  -H 'Authorization: Bearer '$AZIZAM_API_KEY \\",
        *[f"  -H {_shell_single_quote(f'{name}: {value}')} \\" for name, value in (headers or {}).items()],
    ]
    if content_type == "multipart/form-data":
        for key, value in form.items():
            lines.append(f"  -F {_shell_single_quote(f'{key}={value}')} \\")
        for key, path in files:
            lines.append(f"  -F {_shell_single_quote(f'{key}=@{path}')} \\")
        if binary_response:
            lines.append("  --output workflow-output.bin \\")
        return "\n".join(lines).rstrip(" \\")
    lines.append("  -H 'Content-Type: application/json' \\")
    lines.append(f"  -d {_shell_single_quote(json.dumps(body, separators=(',', ':')))}" + (" \\" if binary_response else ""))
    if binary_response:
        lines.append("  --output workflow-output.bin")
    return "\n".join(lines)


def _python_example(
    method: str,
    url: str,
    *,
    content_type: str,
    body: Mapping[str, Any],
    form: Mapping[str, Any],
    files: Sequence[tuple[str, str]],
    binary_response: bool,
    headers: Mapping[str, str] | None = None,
    job_urls: tuple[str, str] | None = None,
) -> str:
    if job_urls is not None:
        submit = _python_example(
            method, url, content_type=content_type, body=body, form=form, files=files,
            binary_response=False, headers=headers,
        ).rsplit("\n", 1)[0]
        return submit + "\n" + _python_job_followup(*job_urls)
    if content_type == "multipart/form-data":
        extra = "".join(f", {name!r}: {value!r}" for name, value in (headers or {}).items())
        file_lines = "\n".join(
            f"        ({key!r}, stack.enter_context(open({path!r}, 'rb'))),"
            for key, path in files
        )
        return (
            "import os\nfrom contextlib import ExitStack\nimport requests\n\n"
            "with ExitStack() as stack:\n"
            f"    files = [\n{file_lines}\n    ]\n"
            f"    response = requests.request({method!r}, {url!r},\n"
            "        headers={'Authorization': f\"Bearer {os.environ.get('AZIZAM_API_KEY') or ''}\""
            + extra + "},\n"
            f"        data={dict(form)!r}, files=files, timeout=300)\n"
            "response.raise_for_status()\n"
            + (
                "open('workflow-output.bin', 'wb').write(response.content)\n"
                if binary_response else
                "print(response.json() if response.headers.get('content-type', '').startswith('application/json') else response.content[:80])"
            )
        )
    extra = "".join(f", {name!r}: {value!r}" for name, value in (headers or {}).items())
    return (
        "import os\nimport requests\n\n"
        f"response = requests.request({method!r}, {url!r},\n"
        "    headers={'Authorization': f\"Bearer {os.environ.get('AZIZAM_API_KEY') or ''}\""
        + extra + "},\n"
        f"    json={dict(body)!r}, timeout=300)\n"
        "response.raise_for_status()\n"
        + (
            "open('workflow-output.bin', 'wb').write(response.content)\n"
            if binary_response else
            "print(response.json())"
        )
    )


def _javascript_example(
    method: str,
    url: str,
    *,
    content_type: str,
    body: Mapping[str, Any],
    form: Mapping[str, Any],
    files: Sequence[tuple[str, str]],
    binary_response: bool,
    headers: Mapping[str, str] | None = None,
    job_urls: tuple[str, str] | None = None,
    json_response: bool = False,
) -> str:
    if job_urls is not None:
        submit = _javascript_example(
            method, url, content_type=content_type, body=body, form=form, files=files,
            binary_response=False, headers=headers,
        ).rsplit("\n", 1)[0]
        if content_type != "multipart/form-data":
            submit = "import { writeFile } from 'node:fs/promises';\n" + submit
        submit = submit.replace("  body:", "  signal: AbortSignal.timeout(300000),\n  body:", 1)
        return submit + "\n" + _javascript_job_followup(*job_urls)
    if content_type == "multipart/form-data":
        extra = "".join(f", {json.dumps(name)}: {json.dumps(value)}" for name, value in (headers or {}).items())
        lines = [
            "import { readFile, writeFile } from 'node:fs/promises';",
            "const form = new FormData();",
            *[f"form.append({json.dumps(key)}, {json.dumps(str(value))});" for key, value in form.items()],
            *[
                (
                    f"form.append({json.dumps(key)}, "
                    f"new Blob([await readFile({json.dumps(path)})]), "
                    f"{json.dumps(path.rsplit('/', 1)[-1])});"
                )
                for key, path in files
            ],
            f"const response = await fetch({json.dumps(url)}, {{",
            f"  method: {json.dumps(method)},",
            "  headers: { authorization: `Bearer ${process.env.AZIZAM_API_KEY}`" + extra + " },",
            "  body: form",
            "});",
            "if (!response.ok) throw new Error(await response.text());",
            (
                "await writeFile('workflow-output.bin', Buffer.from(await response.arrayBuffer()));"
                if binary_response else
                "console.log(await response.json());" if json_response else
                "console.log(await response.text());"
            ),
        ]
        return "\n".join(lines)
    result_line = (
        "await writeFile('workflow-output.bin', Buffer.from(await response.arrayBuffer()));"
        if binary_response else
        "console.log(await response.json());"
    )
    import_line = "import { writeFile } from 'node:fs/promises';\n" if binary_response else ""
    extra = "".join(f", {json.dumps(name)}: {json.dumps(value)}" for name, value in (headers or {}).items())
    return (
        f"{import_line}const response = await fetch({json.dumps(url)}, {{\n"
        f"  method: {json.dumps(method)},\n"
        "  headers: { authorization: `Bearer ${process.env.AZIZAM_API_KEY}`, 'content-type': 'application/json'"
        + extra + " },\n"
        f"  body: JSON.stringify({json.dumps(dict(body), indent=2)}),\n"
        f"}});\nif (!response.ok) throw new Error(await response.text());\n{result_line}"
    )


def _curl_job_example(submit: str, poll_url: str, content_url: str) -> str:
    def job_url(template: str) -> str:
        before, after = template.split("{job_id}", 1)
        return f'{_shell_single_quote(before)}"$job_id"{_shell_single_quote(after)}'

    decode = (
        "import json, sys\nvalue = json.load(sys.stdin)\n"
        "for key in sys.argv[1].split('.'):\n"
        "    value = value[int(key)] if isinstance(value, list) else value[key]\n"
        "if not isinstance(value, str) or not value: raise SystemExit('Missing ' + sys.argv[1])\n"
        "print(value)"
    )
    submit = submit.replace("curl ", "curl --fail --silent --show-error --globoff --max-time 300 ", 1)
    return "\n".join([
        "# Bash, curl and Python 3. A 200 or 202 submit response is still a job.",
        "set -euo pipefail",
        "json_field() {",
        f"  python3 -c {_shell_single_quote(decode)} \"$1\"",
        "}",
        f"job=$({submit})",
        "job_id=$(printf '%s' \"$job\" | json_field job_id)",
        "job_id=$(python3 -c 'import sys; from urllib.parse import quote; print(quote(sys.argv[1], safe=\"\"))' \"$job_id\")",
        f"poll_url={job_url(poll_url)}",
        f"content_url={job_url(content_url)}",
        "deadline=$((SECONDS + 600))",
        "while true; do",
        "  state=$(printf '%s' \"$job\" | json_field status)",
        "  case \"$state\" in",
        "    succeeded) break ;;",
        "    failed|canceled) printf 'Job %s %s: %s\\n' \"$job_id\" \"$state\" \"$job\" >&2; exit 1 ;;",
        "    queued|running) ;;",
        "    *) printf 'Unexpected job status: %s\\n' \"$state\" >&2; exit 1 ;;",
        "  esac",
        "  remaining=$((deadline - SECONDS))",
        "  if (( remaining <= 0 )); then echo \"Job $job_id deadline exceeded\" >&2; exit 1; fi",
        "  job=$(curl --fail --silent --show-error --globoff --max-time \"$remaining\" \"$poll_url\" \\",
        "    -H \"Authorization: Bearer $AZIZAM_API_KEY\")",
        "  sleep 2",
        "done",
        "# The deadline covers the whole run, downloads included.",
        "remaining=$((deadline - SECONDS))",
        "if (( remaining <= 0 )); then echo \"Job $job_id deadline exceeded\" >&2; exit 1; fi",
        "content=$(curl --fail --silent --show-error --globoff --max-time \"$(( remaining < 60 ? remaining : 60 ))\" \"$content_url\" \\",
        "  -H \"Authorization: Bearer $AZIZAM_API_KEY\")",
        "asset_url=$(printf '%s' \"$content\" | json_field data.0.url)",
        "remaining=$((deadline - SECONDS))",
        "if (( remaining <= 0 )); then echo \"Job $job_id deadline exceeded\" >&2; exit 1; fi",
        "# Signed asset URLs are fetched without the API bearer token.",
        "curl --fail --silent --show-error --globoff --location --max-time \"$(( remaining < 300 ? remaining : 300 ))\" --url \"$asset_url\" --output workflow-output.bin.part",
        "# Only a complete download takes the output name.",
        "mv workflow-output.bin.part workflow-output.bin",
    ])


def _python_job_followup(poll_url: str, content_url: str) -> str:
    return "\n".join([
        "import time",
        "from urllib.parse import quote",
        "",
        "job = response.json()  # Both 200 and 202 carry a job, never media bytes.",
        "if not isinstance(job.get('job_id'), str) or not job['job_id']:",
        "    raise RuntimeError('Submit response has no job_id')",
        "job_id = quote(job['job_id'], safe='')",
        f"poll_url = {poll_url!r}.replace('{{job_id}}', job_id)",
        f"content_url = {content_url!r}.replace('{{job_id}}', job_id)",
        "headers = {'Authorization': f\"Bearer {os.environ.get('AZIZAM_API_KEY') or ''}\"}",
        "deadline = time.monotonic() + 600",
        "while job.get('status') != 'succeeded':",
        "    if job.get('status') in ('failed', 'canceled'):",
        "        raise RuntimeError(f\"Job {job_id} {job['status']}: {job.get('failure') or job.get('error')}\")",
        "    if job.get('status') not in ('queued', 'running'):",
        "        raise RuntimeError(f\"Unexpected job status: {job.get('status')}\")",
        "    remaining = deadline - time.monotonic()",
        "    if remaining <= 0:",
        "        raise TimeoutError(f'Job {job_id} deadline exceeded')",
        "    poll = requests.get(poll_url, headers=headers, timeout=min(60, remaining))",
        "    poll.raise_for_status()",
        "    job = poll.json()",
        "    if time.monotonic() >= deadline:",
        "        raise TimeoutError(f'Job {job_id} deadline exceeded')",
        "    time.sleep(2)",
        "# The deadline covers the whole run, downloads included.",
        "def time_left():",
        "    left = deadline - time.monotonic()",
        "    if left <= 0:",
        "        raise TimeoutError(f'Job {job_id} deadline exceeded')",
        "    return left",
        "content = requests.get(content_url, headers=headers, timeout=min(60, time_left()))",
        "content.raise_for_status()",
        "assets = content.json().get('data') or []",
        "if not assets or not assets[0].get('url'):",
        "    raise RuntimeError('Job content has no signed asset URL')",
        "# Do not forward the API bearer token to the signed asset URL.",
        "asset = requests.get(assets[0]['url'], timeout=min(300, time_left()))",
        "asset.raise_for_status()",
        "time_left()",
        "with open('workflow-output.bin', 'wb') as output:",
        "    output.write(asset.content)",
    ])


def _javascript_job_followup(poll_url: str, content_url: str) -> str:
    return "\n".join([
        "let job = await response.json(); // Both 200 and 202 carry a job.",
        "if (typeof job.job_id !== 'string' || !job.job_id) throw new Error('Submit response has no job_id');",
        "const job_id = encodeURIComponent(job.job_id);",
        f"const pollUrl = {json.dumps(poll_url)}.replace('{{job_id}}', job_id);",
        f"const contentUrl = {json.dumps(content_url)}.replace('{{job_id}}', job_id);",
        "const jobHeaders = { authorization: 'Bearer ' + (process.env.AZIZAM_API_KEY || '') };",
        "const checkedGet = async (url, headers = {}, timeout = 300000) => {",
        "  const result = await fetch(url, { headers, signal: AbortSignal.timeout(Math.ceil(timeout)) });",
        "  if (!result.ok) throw new Error('HTTP ' + result.status + ': ' + await result.text());",
        "  return result;",
        "};",
        "const deadline = Date.now() + 600000;",
        "while (job.status !== 'succeeded') {",
        "  if (['failed', 'canceled'].includes(job.status)) throw new Error('Job ' + job_id + ' ' + job.status + ': ' + JSON.stringify(job.failure ?? job.error));",
        "  if (!['queued', 'running'].includes(job.status)) throw new Error('Unexpected job status: ' + job.status);",
        "  const remaining = deadline - Date.now();",
        "  if (remaining <= 0) throw new Error('Job ' + job_id + ' deadline exceeded');",
        "  job = await (await checkedGet(pollUrl, jobHeaders, Math.min(60000, remaining))).json();",
        "  await new Promise(resolve => setTimeout(resolve, 2000));",
        "}",
        "// The deadline covers the whole run, downloads included.",
        "const timeLeft = () => { const left = deadline - Date.now(); if (left <= 0) throw new Error('Job ' + job_id + ' deadline exceeded'); return left; };",
        "const content = await (await checkedGet(contentUrl, jobHeaders, Math.min(60000, timeLeft()))).json();",
        "const assetUrl = content.data?.[0]?.url;",
        "if (!assetUrl) throw new Error('Job content has no signed asset URL');",
        "// Signed asset URLs need no API bearer token.",
        "const asset = await checkedGet(assetUrl, {}, Math.min(300000, timeLeft()));",
        "const bytes = Buffer.from(await asset.arrayBuffer());",
        "timeLeft();",
        "await writeFile('workflow-output.bin', bytes);",
    ])


def _recent_by_workflow(rows: Iterable[Mapping[str, Any]], id_field: str) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        keys = [
            row.get("workflow"),
            row.get("requested_workflow"),
            row.get("resolved_workflow"),
            _nested(row, "metadata", "workflow"),
            _nested(row, "metadata", "workflow_id"),
        ]
        for value in keys:
            if not value:
                continue
            item = {
                id_field: row.get(id_field) or row.get("id"),
                "status": row.get("status"),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
                "latency_ms": row.get("latency_ms"),
            }
            out.setdefault(str(value), []).append({k: v for k, v in item.items() if v is not None})
    return out


def _group_by_capability(workflows: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for workflow in workflows:
        out.setdefault(str(workflow.get("capability") or "workflow"), []).append(workflow)
    return out


def _route_path(route: Any) -> str | None:
    if not isinstance(route, Mapping):
        return None
    if route.get("path"):
        return str(route["path"])
    submit = route.get("submit")
    if isinstance(submit, Mapping) and submit.get("path"):
        return str(submit["path"])
    return None


def _nested(row: Mapping[str, Any], *path: str) -> Any:
    value: Any = row
    for part in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _availability_reason_code(capabilities: list[Capability]) -> str:
    if not capabilities:
        return "not_available"
    if any(cap.available for cap in capabilities):
        return "configured"
    caveats = [caveat for cap in capabilities for caveat in cap.caveats]
    return "policy_denied" if caveats else "unavailable"


def _availability(capabilities: list[Capability]) -> dict[str, Any]:
    projected = [cap for cap in capabilities if isinstance(cap.availability, Mapping) and cap.policy_available]
    if projected:
        rank = {"ready": 6, "idle": 5, "starting": 4, "busy": 3, "degraded": 2, "unknown": 1, "unavailable": 0}
        selected = max(projected, key=lambda cap: (
            rank.get(str(cap.availability.get("status")), 0),
            cap.availability.get("reason_code") == FILE_MISSING,
        ))
        result = dict(selected.availability)
        status = str(result.get("status") or "unknown")
        evidence = result.get("evidence") or {}
        # Only a gateway-composed workflow's reason is product copy: it names
        # the engine it waits on in plain language. Other reasons are raw.
        if evidence.get("source") != "dependencies":
            result.pop("reason", None)
            result.pop("engine", None)
        result["reason_code"] = {
            ("unavailable", "disabled"): "unavailable_disabled",
            ("unavailable", "unconfigured"): "unavailable_unconfigured",
            ("unavailable", "maintenance"): "unavailable_held",
            ("unavailable", NOT_CONNECTED): NOT_CONNECTED,
        }.get((status, evidence.get("kind")), status)
        if evidence.get("source") == "dependencies":
            # A composed workflow carries its own code: an engine it needs
            # that is turned off or not set up is Off, not Down.
            result["reason_code"] = str(selected.availability.get("reason_code") or status)
        if result.get("missing"):
            result["reason_code"] = FILE_MISSING
        return result
    measured_caps = [cap for cap in capabilities if cap.health != "unknown" or cap.lifecycle != "unknown"]
    ready_caps = [
        cap for cap in measured_caps
        if cap.available and (
            cap.health == "healthy"
            or cap.lifecycle == "warm"
        )
    ]
    if ready_caps:
        return {
            "status": "ready",
            "available": True,
            "measured": True,
            "reason_code": "ready",
        }
    starting_caps = [
        cap for cap in measured_caps
        if cap.available and cap.lifecycle == "warming"
    ]
    if starting_caps:
        return {
            "status": "starting",
            "available": True,
            "measured": True,
            "reason_code": "starting",
        }
    if capabilities:
        unknown_eligible = [
            cap for cap in capabilities
            if cap.available and cap.health == "unknown" and cap.lifecycle == "unknown"
        ]
        if unknown_eligible:
            return {
                "status": "configured",
                "available": True,
                "measured": False,
                "reason_code": "configured",
            }
        measured_available = [cap for cap in measured_caps if cap.available]
        if measured_available:
            return {
                "status": "configured",
                "available": True,
                "measured": True,
                "reason_code": "configured",
            }
        if measured_caps:
            return {
                "status": "unavailable",
                "available": False,
                "measured": True,
                "reason_code": _availability_reason_code(capabilities),
            }
    return {
        "status": "not_available",
        "available": False,
        "measured": False,
        "reason_code": _availability_reason_code(capabilities),
    }


def _engine_binding_label(backends: Iterable[Any], capabilities: list[Capability]) -> str | None:
    names = [str(name) for name in backends if name]
    if not names:
        names = sorted({str(cap.backend) for cap in capabilities if cap.backend})
    return ", ".join(names) if names else None


def _applies_label(location: str) -> str:
    return {
        "body": "Request body",
        "form": "Multipart form",
        "file": "File upload",
        "file+extension": "File upload and workflow extension",
        "extension": "Workflow extension",
        "none": "Managed by gateway",
    }.get(location, location or "Workflow input")


def _typical_seconds(row: Mapping[str, Any]) -> float | int | None:
    value = row.get("typical_seconds")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _join_url(base_url: str, path: str) -> str:
    if not base_url:
        return path
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"
