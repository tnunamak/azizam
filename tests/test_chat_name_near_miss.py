"""A chat name written almost like a listed one is refused with the right name, not answered by the household's default."""
import pytest

import proxy
from gateway import stable_aliases
from tests.support.config_snapshot import section_published
from tests.support.fake_upstream import fake_upstreams  # noqa: F401 - fixture
from tests.support.gateway import register_litellm
from tests.test_model_fallbacks_http import ROUTES, router, send  # noqa: F401 - fixture

RULES = {"chat": {"stable": {"fast": "model-a"}, "openai": [{"match": "acme-*", "to": "fast"}]}}
CHAT = [path for path in ROUTES if path != "/v1/completions"]


@pytest.fixture
def listed(router, monkeypatch):  # noqa: F811
    def publish(*names):
        register_litellm(monkeypatch, proxy.ADMIN_STORE.path, "http://litellm.fk.test", models=[{"id": name} for name in names])
        proxy.reload_runtime_config()
    publish("acme-large-5-6")
    with section_published("model_aliases", RULES):
        router.publish = publish
        yield router


@pytest.mark.parametrize("name", ["acme-large-5.6", "ACME-Large 5_6"])
@pytest.mark.parametrize("path", CHAT)
def test_it_is_refused_and_no_model_answers(listed, path, name):
    response, text = send(path, model=name)
    assert response.status_code == 404, text
    if path == "/v1/chat/completions":      # the other forms say in their own standard words that the model is not there
        assert "Did you mean 'acme-large-5-6'?" in text
    assert listed.models == []


@pytest.mark.parametrize("name", ["acme-large-5-5", "acme-large", "acme-small-5.6"])
def test_any_other_unknown_name_still_gets_the_households_model(listed, name):
    response, text = send("/v1/chat/completions", model=name)
    assert response.status_code == 200 and listed.models == ["model-a"], text


def test_a_model_that_the_caller_may_not_see_is_not_named(listed, monkeypatch):
    seen = proxy._category_entry_visible
    monkeypatch.setattr(proxy, "_category_entry_visible", lambda auth, entry: entry["id"] != "acme-large-5-6" and seen(auth, entry))
    response, text = send("/v1/chat/completions", model="acme-large-5.6")
    assert response.status_code == 200 and "5-6" not in text and listed.models == ["model-a"]


def test_only_signs_between_the_parts_may_differ():
    same = stable_aliases.same_name_written_differently
    assert same("a.b_5", ["a-b-5", "A.B_5", "a-b-6", "ab-5", None]) == ["a-b-5"]
    assert len(same("a.b", ["a-b", "a_b"])) == 2        # the registry refuses such a pair; with two, nothing is named
