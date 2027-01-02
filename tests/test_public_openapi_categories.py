"""The API description needs no key, so it names no workflow that a category keeps from people without a plan for it."""

import json
import re

import proxy
from gateway.workflow_openapi import ROOT_EXTENSION
from tests.test_category_visibility import _service, activate, gate, rules  # noqa: F401 - gate is a fixture

HIDDEN, SHOWN = "image.edit.seedvr2-upscale", "image.generate.krea2-turbo"


def named(document: dict) -> set[str]:
    return {name for name in (HIDDEN, SHOWN) if re.search(re.escape(name), json.dumps(document))}


def test_the_public_description_follows_the_category_rules(gate):  # noqa: F811
    before = proxy.app.openapi()
    assert named(before) == {HIDDEN, SHOWN}
    activate(gate, rules((_service(HIDDEN, "adult"),)))
    after = proxy.app.openapi()
    assert named(after) == {SHOWN}
    # Not by its short name either, in no schema, path, list or alias.
    assert HIDDEN.split(".")[-1] not in json.dumps(after)
    assert len(after[ROOT_EXTENSION]) < len(before[ROOT_EXTENSION])
    activate(gate, rules())
    assert named(proxy.app.openapi()) == {HIDDEN, SHOWN}


def test_category_rules_that_cannot_be_read_name_no_workflow(gate):  # noqa: F811
    activate(gate, rules())
    proxy.app.openapi()
    gate.unlink()
    assert named(proxy.app.openapi()) == set()
