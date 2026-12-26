"""Describe a person's own routes (``/me/api``) in the API reference, so a tool that reads it can call them.

A management key acts as the person who made it on every one of these routes, except the few in ``BROWSER_ONLY``.
The list comes from the running routes: a new account route is described without a second list to edit.
tests/test_management_key_coverage.py sends a key to every route and proves both sides of the split.
This is schema data. It changes no authorization.
"""
from __future__ import annotations

import copy
import re

from fastapi.openapi.utils import get_openapi
from fastapi.routing import APIRoute

from gateway import operation_security
from gateway.owner_openapi import OPEN_JSON_BODY, describe_path_parameters, walk_routes

PREFIX = "/me/api/"
TAG = "Your account"
NOTE = "Your own account: needs a management key, made under Account, or your sign-in."
WRITE_NOTE = ("A read-only key is refused with 403 `read_only_key`. A browser sign-in must also send the CSRF token and "
              "the action header; a key needs neither.")

# A key must never do these: they are the browser sign-in itself, or tied to it. Each says why.
BROWSER_ONLY = {
    ("POST", "/me/api/management-keys"): "a key never makes a key: only a fresh browser sign-in does (answers key_cannot_make_keys)",
    ("PATCH", "/me/api/management-keys/{credential_id}"): "a key that could move its own end would have none: only a fresh browser sign-in does it (answers key_cannot_make_keys)",
    ("POST", "/me/api/try-key"): "the Try page's key lives and ends with the browser sign-in that asked for it",
    ("GET", "/me/api/session"): "reports the browser sign-in; a key has none, so it answers an unauthenticated view",
    ("GET", "/me/api/session/end-token"): "the token that ends a browser sign-in; a key may not end or read one",
    ("GET", "/me/api/mcp/requests/{request_id}"): "an MCP consent screen is bound to the browser that asked, by cookie",
    ("POST", "/me/api/mcp/requests/{request_id}"): "an MCP consent decision is bound to the browser that asked, by cookie",
}

# The routes whose body is not a JSON object.
_FILE_BODY = {("POST", "/me/api/adapters"): {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["file"], "properties": {"file": {"type": "string", "format": "binary"}}}}}}}


def _summary(name: str) -> str:
    return name.removeprefix("user_portal_").replace("_", " ").capitalize()


def augment_account_openapi(schema: dict, routes: list) -> None:
    selected = []
    for path, route in walk_routes(routes):
        if not path.startswith(PREFIX) or not isinstance(route, APIRoute):
            continue
        methods = {method for method in route.methods if (method, path) not in BROWSER_ONLY} - {"HEAD", "OPTIONS"}
        if not methods:
            continue
        described = copy.copy(route)  # the running route keeps its own fields
        described.path = described.path_format = re.sub(r"\{([^}:]+):[^}]+\}", r"{\1}", path)
        described.methods, described.include_in_schema = methods, True
        selected.append(described)
    account = get_openapi(title="Account API", version="1", routes=selected)
    components = schema.setdefault("components", {})
    components.setdefault("schemas", {}).update(account.get("components", {}).get("schemas", {}))
    components.setdefault("securitySchemes", {})["ManagementKey"] = {
        "type": "http", "scheme": "bearer",
        "description": "A management key, made in the browser under Account. It acts as the person who made it. App keys are rejected.",
    }
    for route in selected:
        for method in sorted(route.methods):
            operation = account["paths"][route.path][method.lower()]
            operation["summary"] = _summary(route.name)
            operation["operationId"] = "_".join(
                ["account", method.lower(), re.sub(r"[^a-zA-Z0-9]+", "_", route.path.removeprefix(PREFIX)).strip("_")])
            operation["tags"] = [TAG]
            operation["security"] = operation_security.security_for(operation_security.PERSON)
            note = NOTE if method == "GET" else f"{NOTE} {WRITE_NOTE}"
            operation["description"] = f"{note}\n\n{operation.get('description', '')}".strip()
            describe_path_parameters(operation, route.path)
            if "requestBody" not in operation and method in {"POST", "PUT", "PATCH"}:
                operation["requestBody"] = copy.deepcopy(_FILE_BODY.get((method, route.path), OPEN_JSON_BODY))
            operation["responses"].setdefault("401", {"description": "No valid management key or sign-in"})
            schema["paths"].setdefault(route.path, {})[method.lower()] = operation
