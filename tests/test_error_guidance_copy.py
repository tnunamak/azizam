"""Synthetic display and retry-advice checks; no service or account actions."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from gateway.availability_reasons import override_retry_after_s
from gateway.gateway_messages import GATEWAY_MESSAGES, transitioning_message
from gateway.media_inputs import MediaInputError, MediaInputResolver, TOO_LARGE
from gateway.resource_admission_http import _public_denial_reason, admission_protocol_body
from gateway.resource_decisions import project_decision


def test_transition_copy_uses_only_a_real_delay():
    assert transitioning_message(17) == "This engine is starting or stopping. Try again in 17 seconds."
    for unknown in (None, 0, -1, True):
        assert transitioning_message(unknown) == "This engine is starting or stopping. Try again later."
    assert GATEWAY_MESSAGES["transition_unsupported"] == (
        "This engine can't do this kind of request yet. Retrying won't help."
    )


def test_disabled_delay_is_conservative_and_short_pause_unchanged():
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    assert override_retry_after_s({"state": "disabled"}) == 300
    assert override_retry_after_s({"state": "disabled", "retry_after_seconds": 10}) == 300
    assert override_retry_after_s({"state": "disabled", "retry_after_seconds": 700}) == 700
    assert override_retry_after_s({"state": "maintenance", "retry_after_seconds": 33}) == 33
    assert override_retry_after_s({"state": "draining"}) == 10
    mark = {"state": "disabled", "resumes_at": "2026-01-01T00:01:00Z"}
    assert override_retry_after_s(mark, now=now) == 300
    assert override_retry_after_s({**mark, "public": True}, now=now) == 60


@pytest.mark.parametrize(
    "code, resource, reason, retryable",
    [
        ("queue_full", "queue", "queue_full", True),
        ("queue_full", "gpu", "gpu_busy", True),
        ("required_resource_reserved", "resource", "reserved_for_other_work", True),
        ("app_concurrency_full", "app", "app_limit_reached", True),
        ("intent_disabled", "policy", "blocked_by_owner_rule", False),
    ],
)
def test_denial_fields_preserve_old_code(code, resource, reason, retryable):
    evidence = {"outcome": "denied", "reasons": [
        {"code": code, "resource_class": resource, "effect": "rejection"}
    ]}
    projected = project_decision(evidence)
    fields = _public_denial_reason(projected)
    assert fields == {"reason": reason, "retryable": retryable}
    body = {"error": {"code": "resource_admission_denied", "message": "Refused",
                      "decision": projected, **fields}}
    for protocol in ("openai", "anthropic"):
        assert admission_protocol_body(body, protocol)["error"]["code"] == "resource_admission_denied"
    other = admission_protocol_body(body, "ollama")
    assert other["code"] == "resource_admission_denied"
    assert other["reason"] == reason and other["retryable"] is retryable


def test_wait_copy_does_not_invent_duration():
    evidence = {"outcome": "denied", "reasons": [
        {"code": "queue_full", "resource_class": "queue", "effect": "rejection"}
    ], "wait_deadline": 456}
    action = project_decision(evidence)["next_actions"][0]
    assert action["deadline"] == 456
    assert action["message"] == "Try again later, until the deadline. We don't know when it will be free."
    action = project_decision({**evidence, "retry_after": 11})["next_actions"][0]
    assert action["message"] == "Try again after 11 s until the deadline. We don't know when it will be free."


def test_a_file_over_the_limit_is_refused_with_its_size_and_the_limit():
    resolver = SimpleNamespace(_max_bytes=2**20)
    with pytest.raises(MediaInputError) as caught:
        MediaInputResolver._check_bytes(resolver, b"x" * (2**20 + 1), ())
    assert caught.value.code == TOO_LARGE
    assert caught.value.message == "This file is 1.1 MB. The limit is 1 MB."
