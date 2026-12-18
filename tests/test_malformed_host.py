"""A malformed Host header must not change who the gateway thinks is calling.

Starlette builds request.url from the Host header. A Host such as "h?" leaves request.url.path empty while the
router still serves the real path, so the App key check, which reads request.url.path, skipped the request.
"""
from __future__ import annotations

import pytest

from gateway.host_header import host_is_valid
from tests.test_signin_who_can_enter import gateway  # noqa: F401  (fixture)

PATHS = ["/gateway/v1/requests", "/gateway/v1/media/jobs/mj_missing", "/gateway/v1/capabilities"]


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("host", ["h?", "h#", "h/x", "user@h"], ids=["query", "fragment", "slash", "userinfo"])
def test_a_malformed_host_is_refused_before_the_key_check(gateway, path, host):  # noqa: F811
    response = gateway.client().get(path, headers={"Host": host})
    assert response.status_code == 400, (response.status_code, response.text[:300])
    assert response.json()["error"]["code"] == "bad_host"


@pytest.mark.parametrize("host", ["ai.example", "localhost:5000", "198.51.100.4", "[::1]:5000", "open_webui:8080"])
def test_a_plain_host_still_reaches_the_key_check(gateway, host):  # noqa: F811
    assert gateway.client().get("/gateway/v1/capabilities", headers={"Host": host}).status_code == 401


def test_two_host_headers_are_refused_and_none_is_allowed():
    assert not host_is_valid({"headers": [(b"host", b"a"), (b"host", b"b")]})
    assert host_is_valid({"headers": []})
    assert not host_is_valid({"headers": [(b"host", b"")]})
