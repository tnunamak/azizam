"""Run the frozen fd30cbfca video handler against a test's current I/O ports."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from types import FunctionType
from functools import lru_cache

import yaml

import proxy
from tests.fixtures.video_main_fd30cbfca.gateway import video_grid as video_grid_fd30cbfca

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
SOURCE = ROOT / "video_fd30cbfca.py"


def release_rows():
    """The video rows main's release shipped, a fresh copy: the manifests hold these facts now."""
    return yaml.safe_load((ROOT / "video_rows_cc607f3d5.yml").read_text())["workflows"]


def owner_videos():
    """Video settings of an owner who keeps every one of main's rows as a row of their own."""
    return {**proxy.config["videos"], "workflows": release_rows()}


@lru_cache(maxsize=1)
def checked_helpers():
    source = Path(proxy.__file__).read_text()
    lines = source.splitlines(keepends=True)
    found = {node.name: hashlib.sha256("".join(lines[node.lineno - 1:node.end_lineno]).rstrip("\n").encode()).hexdigest()
             for node in ast.parse(source).body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    pinned = json.loads(SOURCE.with_suffix(".json").read_text())["unchanged_proxy_helpers"]
    assert {name: found.get(name) for name in pinned} == pinned, "a main-oracle helper changed; freeze its main body"


def checked_source():
    checked_helpers()
    source = SOURCE.read_text()
    pinned = json.loads(SOURCE.with_suffix(".json").read_text())
    lines = source.splitlines(keepends=True)
    found = {node.name: hashlib.sha256("".join(lines[node.lineno - 1:node.end_lineno]).rstrip("\n").encode()).hexdigest()
             for node in ast.parse(source).body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert found == pinned["functions"], "the main handler oracle was edited"
    assert hashlib.sha256((ROOT / "video_main_fd30cbfca/gateway/video_grid.py").read_bytes()).hexdigest() == pinned["grid_sha256"]
    for name, digest in pinned["registry"].items():
        assert hashlib.sha256((ROOT / "video_main_fd30cbfca/registry" / name).read_bytes()).hexdigest() == digest
    return source


def namespace(*, absent=()):
    # Bind unchanged proxy functions to this namespace too: their calls to
    # _video_workflow_table must reach main's reader, never the branch reader.
    values = dict(vars(proxy))
    for name, value in tuple(values.items()):
        if isinstance(value, FunctionType) and value.__module__ == "proxy":
            frozen = FunctionType(value.__code__, values, value.__name__, value.__defaults__, value.__closure__)
            frozen.__kwdefaults__ = value.__kwdefaults__
            frozen.__dict__.update(value.__dict__)
            values[name] = frozen
    values["video_grid"] = video_grid_fd30cbfca
    values["_seconds_to_length"] = video_grid_fd30cbfca.seconds_to_length
    exec(compile(checked_source(), str(SOURCE), "exec"), values)
    configured = values["_video_workflow_table"]
    values["_video_workflow_table"] = lambda: {
        name: row for name, row in {**release_rows(), **configured()}.items() if name not in absent}
    return values


async def create(request, caller, *, body_override, absent=()):
    return await namespace(absent=absent)["proxy_graph_video_create"](request, caller, body_override=body_override)


async def chain_route(request, caller, body):
    """Main's public chain hand-off, including route policy before the receipt."""
    return await namespace()["_legacy_video_create"](request, caller, body)


async def status(video_id, caller):
    return await namespace()["proxy_graph_video_status"](video_id, caller)
