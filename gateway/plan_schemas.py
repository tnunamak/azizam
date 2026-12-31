"""Check local references and validate plan results without retrieving other documents."""
from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping

import jsonschema
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

_PATTERN_TIMEOUT_SECONDS = 3


def validate(validator, value) -> None:
    """A Python regex can hold the interpreter lock. Only a separate process can stop a slow match."""
    encoded = json.dumps(validator.schema)
    if '"pattern"' not in encoded and '"patternProperties"' not in encoded:
        validator.validate(value)
        return
    # No app data on the command line, inherited credentials or untrusted diagnostics.
    try:
        subprocess.run([sys.executable, "-I", __file__], env={}, input=f"[{encoded},{json.dumps(value)}]".encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_PATTERN_TIMEOUT_SECONDS, check=True)
    except subprocess.TimeoutExpired:
        raise TimeoutError from None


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
        from gateway import client_errors
        from gateway.provider_protocols import RequestError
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


if __name__ == "__main__":
    schema, value = json.load(sys.stdin)
    jsonschema.validators.validator_for(schema)(schema, registry=Registry()).validate(value)
