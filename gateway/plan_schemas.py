"""Check references in each plan schema without expanding or retrieving documents."""
from __future__ import annotations

from collections.abc import Mapping

from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from gateway import client_errors
from gateway.provider_protocols import RequestError


def _check(schema, param: str) -> None:
    if not isinstance(schema, Mapping):
        return
    try:
        root = Resource.from_contents(schema, default_specification=DRAFT202012)
        pending = [(root, Registry().resolver_with_root(root))]
        while pending:
            resource, resolver = pending.pop()
            node = resource.contents
            if not isinstance(node, Mapping):
                continue
            if "$ref" in node:
                reference = node["$ref"]
                if not isinstance(reference, str) or not reference.startswith("#"):
                    raise ValueError
                if not isinstance(resolver.lookup(reference).contents, (Mapping, bool)):
                    raise ValueError
            # Visit schema positions only. A property named $ref or a literal in an example is data.
            pending.extend((child, resolver.in_subresource(child)) for child in resource.subresources())
    except Exception:  # malformed schema, invalid pointer or missing local definition
        code = "plan_invalid_schema_reference"
        raise RequestError(code, client_errors.CODE_REASONS[code], param=param) from None


def check_references(body: Mapping, surface: str) -> None:
    responses = surface == "responses"
    field = "text" if responses else "response_format"
    fmt = body.get(field)
    if isinstance(fmt, Mapping):
        held = fmt.get("format") if responses else fmt.get("json_schema")
        if isinstance(held, Mapping):
            _check(held.get("schema"), field)
    tools = body.get("tools")
    for index, tool in enumerate(tools if isinstance(tools, list) else []):
        if not isinstance(tool, Mapping) or tool.get("type") != "function":
            continue
        function = tool if responses else tool.get("function")
        if isinstance(function, Mapping):
            field = "parameters" if responses else "function.parameters"
            _check(function.get("parameters"), f"tools[{index}].{field}")
