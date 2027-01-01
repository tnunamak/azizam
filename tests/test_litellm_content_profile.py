"""Contract and refusal tests for the pinned substrate's no-content profile."""
from __future__ import annotations

import asyncio
import ast
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from gateway import litellm_content as content
from gateway.litellm_substrate import compile_litellm_substrate_config
from tests.support.fake_upstream import fake_upstreams  # noqa: F401 - fixture

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(('section', 'key', 'value'), [
    ('general_settings', 'disable_error_logs', False),
    ('general_settings', 'disable_spend_logs', False),
    ('general_settings', 'store_model_in_db', True),
    ('general_settings', 'store_prompts_in_spend_logs', True),
    ('litellm_settings', 'success_callback', ['log_file']),
    ('litellm_settings', 'cache', True),
    ('litellm_settings', 'turn_off_message_logging', False),
    ('router_settings', 'cache_responses', True),
])
def test_profile_mutations_are_refused(section, key, value):
    compiled = compile_litellm_substrate_config({})
    assert content.config_problem(compiled) is None
    compiled[section][key] = value
    assert content.config_problem(compiled) == f'{section}.{key}'


def test_environment_is_allowlisted_and_forces_critical():
    env = content.child_environment({'PATH': '/bin', 'DATABASE_URL': 'test-db', 'DECLARED_KEY': 'test',
        'UNRELATED_KEY': 'drop', 'LITELLM_LOG': 'DEBUG', 'DEBUG': 'true', 'STORE_MODEL_IN_DB': 'true',
        'STORE_PROMPTS_IN_SPEND_LOGS': 'true', 'LANGFUSE_PUBLIC_KEY': 'drop', 'OTEL_EXPORTER_OTLP_ENDPOINT': 'drop'},
        declared={'DECLARED_KEY', 'DEBUG', 'STORE_MODEL_IN_DB', 'LANGFUSE_PUBLIC_KEY'})
    assert env == {'PATH': '/bin', 'DATABASE_URL': 'test-db', 'DECLARED_KEY': 'test', **content.profile()['environment']}


def test_compose_has_exact_profile_without_database():
    compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text())
    service = compose['services']['litellm']
    path = '${AZIZAM_LITELLM_CONFIG_PATH:-/app/data/litellm.config.yaml}'
    assert service['environment'] == {'LITELLM_MASTER_KEY': '${AZIZAM_LITELLM_API_KEY-sk-local-litellm}',
                                      'AZIZAM_LITELLM_CONFIG_PATH': path, **content.profile()['environment']}
    assert 'python /app/azizam-litellm-launcher.py --config "$$config"' in service['entrypoint'][-1]
    # The gateway writes the file that this service reads: both get the one setting.
    assert compose['services']['gateway']['environment']['AZIZAM_LITELLM_CONFIG_PATH'] == path
    assert './gateway/litellm_launcher.py:/app/azizam-litellm-launcher.py:ro' in service['volumes']
    assert 'DATABASE_URL' not in service['environment']
    assert compose['services']['gateway']['environment']['AZIZAM_LITELLM_COMPOSE_PROFILE'] == 'true'


def test_compose_maps_the_host_name_for_every_service_that_dials_an_engine():
    # The gateway checks an engine address, then the litellm service sends the
    # chat call. An address that passes the check must also work for the chat.
    compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text())
    for name in ('gateway', 'litellm'):
        assert 'host.docker.internal:host-gateway' in compose['services'][name].get('extra_hosts', []), name


@pytest.mark.parametrize('flag', ['config_unsafe', 'key_unsafe', 'team_unsafe', None, 'malformed'])
def test_database_check_is_read_only_and_only_returns_flags(monkeypatch, flag):
    calls = []
    row = {'config_unsafe': False, 'key_unsafe': False, 'team_unsafe': False}
    if flag == 'malformed':
        row = {}
    elif flag:
        row[flag] = True

    class Client:
        def __init__(self, **kwargs): pass
        async def connect(self): calls.append('connect')
        async def disconnect(self): calls.append('disconnect')
        def tx(self): return self
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def execute_raw(self, query): calls.append(query)
        async def query_raw(self, query):
            calls.append(query)
            return [row]
    monkeypatch.setitem(sys.modules, 'prisma', SimpleNamespace(Prisma=Client))
    result = asyncio.run(content.database_problem('offline-test-only'))
    assert result == ('database_check_unavailable' if flag == 'malformed' else f'database_{flag}' if flag else None)
    assert calls == ['connect', 'SET TRANSACTION READ ONLY', "SET LOCAL statement_timeout = '5000ms'", content.DB_CHECK_SQL, 'disconnect']
    assert "metadata->'callback_settings'" in content.DB_CHECK_SQL
    assert 'callback_settings,' not in content.DB_CHECK_SQL


def test_unmanaged_is_disclosed_and_never_refused(monkeypatch):
    monkeypatch.delenv('AZIZAM_MANAGE_LITELLM', raising=False)
    gate = content.ContentGate()
    assert asyncio.run(gate.check('http://127.0.0.1:4011')) is None
    assert gate.status('http://127.0.0.1:4011')['status'] == 'unmanaged'
    assert 'cannot confirm' in gate.status('http://127.0.0.1:4011')['detail']


def test_gate_rechecks_restart_database_mutation_and_failure(monkeypatch):
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    gate = content.ContentGate()
    generation = [1]
    calls = []
    problem = [None]
    monkeypatch.setattr(gate, 'generation', lambda _: tuple(generation))
    async def check(_):
        calls.append(tuple(generation))
        return problem[0]
    monkeypatch.setattr(content, 'database_problem', check)
    async def run():
        assert await gate.check('http://localhost:4011') is None
        assert await gate.check('http://localhost:4011') is None
        assert len(calls) == 1
        generation[0] = 2
        problem[0] = 'database_team_unsafe'
        assert await gate.check('http://localhost:4011') == problem[0]
        problem[0] = None
        assert await gate.check('http://localhost:4011', force=True) is None
        async def unavailable(_): raise OSError('private failure')
        monkeypatch.setattr(content, 'database_problem', unavailable)
        assert await gate.check('http://localhost:4011', force=True) == 'profile_check_unavailable'
        assert 'private failure' not in str(gate.status('http://localhost:4011'))
    asyncio.run(run())


def test_unverified_managed_refuses_before_content_leaves(monkeypatch, tmp_path):
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    monkeypatch.setenv('AZIZAM_LITELLM_PID_FILE', str(tmp_path / 'absent.pid'))
    monkeypatch.setattr(content, 'gate', content.ContentGate())
    response = asyncio.run(content.execution_refusal('http://localhost:4011'))
    assert response.status_code == 503
    assert json.loads(response.body)['error']['code'] == 'litellm_content_unverified'


def _verified_managed_gate(monkeypatch):
    gate = content.ContentGate()
    monkeypatch.setattr(content, 'gate', gate)
    monkeypatch.setattr(gate, 'mode', lambda _: 'managed')
    monkeypatch.setattr(gate, 'generation', lambda _: ('child',))
    async def verified(_): return None
    monkeypatch.setattr(content, 'database_problem', verified)
    return gate


def _starting_child() -> socket.socket:
    """A bound port that is not listening yet: connections are refused, as while LiteLLM starts."""
    child = socket.socket()
    child.bind(('127.0.0.1', 0))
    return child


def test_verified_child_that_is_still_starting_is_awaited(monkeypatch):
    gate = _verified_managed_gate(monkeypatch)
    with _starting_child() as child:
        base = f'http://127.0.0.1:{child.getsockname()[1]}'
        async def run():
            assert await content.execution_refusal(base) is None
            asyncio.get_running_loop().call_later(0.5, child.listen)
            started = time.monotonic()
            await content.wait_while_starting(base)
            return time.monotonic() - started
        assert asyncio.run(run()) >= 0.5
        assert gate.listening == ('child',)


def test_child_that_never_listens_is_awaited_only_to_the_bound(monkeypatch):
    gate = _verified_managed_gate(monkeypatch)
    monkeypatch.setattr(content, 'LISTEN_WAIT_SECONDS', 0.3)
    with _starting_child() as child:
        started = time.monotonic()
        base = f'http://127.0.0.1:{child.getsockname()[1]}'
        async def run():
            assert await content.execution_refusal(base) is None
            await content.wait_while_starting(base)
        asyncio.run(run())
        assert 0.3 <= time.monotonic() - started < 5
    assert gate.listening is None


def test_chat_sent_while_the_managed_child_starts_waits_and_succeeds(monkeypatch, tmp_path, fake_upstreams):
    from tests.support.fake_upstream import load_scenario
    from tests.support.gateway import gateway_client, register_litellm, use_admin_db
    _verified_managed_gate(monkeypatch)
    served = []
    child = _starting_child()
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), f'http://127.0.0.1:{child.getsockname()[1]}')
    scenario = load_scenario('openai-compatible/chat-text', model='fk-model', content='ok')
    async def run():
        # The fake takes over the socket and closes it at teardown.
        asyncio.get_running_loop().call_later(0.5, lambda: served.append(fake_upstreams.loopback(scenario, sock=child)))
        async with gateway_client() as client:
            body = {'model': 'fk-model', 'messages': [{'role': 'user', 'content': 'hello'}]}
            return await client.post('/v1/chat/completions', json=body)
    try:
        response = asyncio.run(run())
    finally:
        if not served:
            child.close()
    assert response.status_code == 200, response.text
    assert len(served[0].requests) == 1


def test_launch_proof_is_bound_to_process_and_config(monkeypatch, tmp_path):
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump(compile_litellm_substrate_config({})))
    pid = tmp_path / 'litellm.pid'
    pid.write_text(str(os.getpid()))
    proof = Path(str(pid) + '.retention.json')
    content.write_launch_proof(proof, config, content.profile()['environment'])
    assert json.loads(proof.read_text())['generation'] == list(content.process_generation(os.getpid()))
    assert proof.stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv('AZIZAM_LITELLM_PID_FILE', str(pid))
    # This pytest process is not a LiteLLM command, even with a valid proof.
    with pytest.raises(ValueError, match='command'):
        content.ContentGate().generation('http://localhost:4011')
    with pytest.raises(ValueError, match='environment'):
        content.write_launch_proof(proof, config, {'LITELLM_LOG': 'DEBUG'})


def test_rehearsal_is_offline_and_reports_missing_database_evidence(tmp_path):
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump(compile_litellm_substrate_config({})))
    command = [sys.executable, str(ROOT / 'scripts/rehearse-litellm-content'), '--config', str(config)]
    result = subprocess.run(command, capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
    assert result.returncode == 2
    assert 'database_unchecked' in result.stdout
    result = subprocess.run(command + ['--no-database'], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
    assert result.returncode == 0
    flags = tmp_path / 'flags.json'
    flags.write_text(json.dumps({'config_unsafe': False, 'key_unsafe': False, 'team_unsafe': True}))
    result = subprocess.run(command + ['--database-check', str(flags)], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
    assert result.returncode == 1


def test_every_substrate_url_caller_is_classified():
    expected = {
        'proxy.py': {'_litellm_models_payload', '_forward_litellm_proxy_request'},
        'gateway/provider_execution.py': {'execute_paid_litellm'},
        'gateway/backends/litellm_admin.py': {'_request'},
    }
    found = {}
    for path in [ROOT / 'proxy.py', *sorted((ROOT / 'gateway').rglob('*.py'))]:
        tree = ast.parse(path.read_text())
        parents = {}
        for node in ast.walk(tree):
            for child in ast.iter_child_nodes(node): parents[child] = node
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'litellm_url':
                parent = node
                while not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    parent = parents[parent]
                found.setdefault(str(path.relative_to(ROOT)), set()).add(parent.name)
    # Model listing and key CRUD carry no request content. Both execution
    # callers must await execution_refusal, then wait while the gateway's own
    # child starts, before they build the URL.
    assert found == expected
    for filename, name in [('proxy.py', '_forward_litellm_proxy_request'), ('gateway/provider_execution.py', 'execute_paid_litellm')]:
        tree = ast.parse((ROOT / filename).read_text())
        function = next(node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
        source = ast.unparse(function)
        assert source.index('await execution_refusal(') < source.index('await wait_while_starting(') < source.index('litellm_url(')


def test_a_missing_query_engine_is_named_as_such(monkeypatch, caplog):
    """1 January 2027: a cleanup removed the engine, and the refusal told the owner to look at the database."""
    class BinaryNotFoundError(Exception): ...
    async def check(_):
        raise BinaryNotFoundError('/private/path')
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    gate = content.ContentGate()
    monkeypatch.setattr(gate, 'generation', lambda _: (1,))
    monkeypatch.setattr(content, 'database_problem', check)
    with caplog.at_level('WARNING'):
        assert asyncio.run(gate.check('http://localhost:4011')) == 'database_helper_missing'
    assert [r.getMessage() for r in caplog.records] == ['litellm_content_state=database_helper_missing cause=BinaryNotFoundError']
    assert content.PROBLEM_FIXES['database_helper_missing'] in gate.status('http://localhost:4011')['detail']


def test_restart_during_check_cannot_reuse_approval(monkeypatch):
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    gate = content.ContentGate()
    generation = [1]
    monkeypatch.setattr(gate, 'generation', lambda _: tuple(generation))
    async def check(_):
        generation[0] = 2
        return None
    monkeypatch.setattr(content, 'database_problem', check)
    assert asyncio.run(gate.check('http://localhost:4011')) == 'profile_check_unavailable'
    assert gate.checked is None


def _restartable_gate(monkeypatch, database_problem):
    """A managed gate whose child the test replaces: None is the gap after the old child dies, before the new proof."""
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    gate = content.ContentGate()
    monkeypatch.setattr(content, 'gate', gate)
    child = [('old-child',)]
    def generation(_):
        if child[0] is None:
            raise FileNotFoundError('the old child is gone and the new one has no proof yet')
        return child[0]
    monkeypatch.setattr(gate, 'generation', generation)
    calls = []
    async def check(_):
        calls.append(child[0])
        return await database_problem()
    monkeypatch.setattr(content, 'database_problem', check)
    return gate, child, calls


def test_restarted_child_is_checked_at_once_not_after_the_backoff(monkeypatch):
    async def verified(): return None
    _gate, child, calls = _restartable_gate(monkeypatch, verified)
    base = 'http://127.0.0.1:4011'
    async def run():
        assert await content.execution_refusal(base) is None
        child[0] = None  # a config edit: the watcher stopped the old child
        refusal = await content.execution_refusal(base)
        assert json.loads(refusal.body)['error']['code'] == 'litellm_content_unverified'
        child[0] = ('new-child',)  # the new child wrote its proof
        assert await content.execution_refusal(base) is None, 'the new child waited out the backoff'
    asyncio.run(run())
    assert calls == [('old-child',), ('new-child',)]


def test_backoff_still_holds_while_the_same_child_cannot_be_checked(monkeypatch):
    async def unreadable(): raise RuntimeError('database unreachable')
    _gate, _child, calls = _restartable_gate(monkeypatch, unreadable)
    base = 'http://127.0.0.1:4011'
    async def run():
        for _ in range(3):
            refusal = await content.execution_refusal(base)
            assert json.loads(refusal.body)['error']['code'] == 'litellm_content_unverified'
    asyncio.run(run())
    assert calls == [('old-child',)], 'a request during the backoff checked the same child again'


def test_hourly_recheck_catches_new_callbacks(monkeypatch):
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    gate = content.ContentGate()
    monkeypatch.setattr(gate, 'generation', lambda _: ('same-process',))
    clock = [1.0]
    monkeypatch.setattr(content.time, 'monotonic', lambda: clock[0])
    calls = []
    async def check(_):
        calls.append(1)
        return None if len(calls) == 1 else 'database_key_unsafe'
    monkeypatch.setattr(content, 'database_problem', check)
    async def run():
        assert await gate.check('http://localhost:4011') is None
        clock[0] += 3601
        assert await gate.check('http://localhost:4011') == 'database_key_unsafe'
    asyncio.run(run())


@pytest.mark.parametrize('unseen', [True, False])
def test_compose_database_visibility_is_disclosed(monkeypatch, unseen):
    monkeypatch.setenv('AZIZAM_LITELLM_COMPOSE_PROFILE', 'true')
    monkeypatch.delenv('DATABASE_URL', raising=False)
    gate = content.ContentGate()
    async def visibility(_): return unseen
    monkeypatch.setattr(content, 'compose_database_unseen', visibility)
    assert asyncio.run(gate.check('http://litellm:4000')) is None
    assert gate.status('http://litellm:4000')['status'] == ('unmanaged' if unseen else 'verified')


def test_unexpected_profile_sections_cannot_load_callbacks():
    config = compile_litellm_substrate_config({})
    config['environment_variables'] = {'STORE_MODEL_IN_DB': 'true'}
    assert content.config_problem(config) == 'unexpected_section'


@pytest.mark.parametrize('callbacks', [[], ['sync_deployment_callback_on_success'], ['log_file']])
def test_compose_checks_authenticated_effective_diagnostics(monkeypatch, fake_upstreams, callbacks):
    from tests.support.fake_upstream import scenario_from_data
    fake = fake_upstreams.asgi(scenario_from_data({'protocol': 'litellm-admin', 'name': 'no-content-readiness',
        'provenance': {'source': 'hand-written', 'reference': 'LiteLLM 1.86.2 readiness/details'},
        'exchanges': [{'id': 'readiness', 'match': {'method': 'GET', 'path': '/health/readiness/details'},
            'response': {'json': {'db': 'Not connected', 'log_level': 'CRITICAL', 'cache': None, 'success_callbacks': callbacks}}}]}),
        host='readiness.fk.test')
    if callbacks == ['log_file']:
        with pytest.raises(ValueError, match='differs from profile'):
            asyncio.run(content.compose_database_unseen(fake.base_url))
    else:
        assert asyncio.run(content.compose_database_unseen(fake.base_url)) is False


def test_real_gateway_refuses_and_recovers_without_dispatching_content(monkeypatch, tmp_path, fake_upstreams):
    from tests.support.fake_upstream import load_scenario
    from tests.support.gateway import gateway_client, register_litellm, use_admin_db
    fake = fake_upstreams.asgi(load_scenario('openai-compatible/chat-text', model='fk-model', content='ok'), host='retention.fk.test')
    register_litellm(monkeypatch, use_admin_db(monkeypatch, tmp_path), fake.base_url)
    gate = content.ContentGate()
    monkeypatch.setattr(content, 'gate', gate)
    monkeypatch.setattr(gate, 'mode', lambda _: 'managed')
    monkeypatch.setattr(gate, 'generation', lambda _: ('fixture-generation',))
    problem = ['database_team_unsafe']
    async def check(_): return problem[0]
    monkeypatch.setattr(content, 'database_problem', check)
    async def run():
        async with gateway_client() as client:
            body = {'model': 'fk-model', 'messages': [{'role': 'user', 'content': 'private-test-content'}]}
            refused = await client.post('/v1/chat/completions', json=body)
            assert refused.status_code == 503
            assert refused.json()['error']['code'] == 'litellm_content_unverified'
            assert fake.requests == []
            problem[0] = None
            await gate.check(fake.base_url, force=True)
            accepted = await client.post('/v1/chat/completions', json=body)
            assert accepted.status_code == 200
    asyncio.run(run())


def test_endpoint_changes_are_disclosed_from_the_effective_registry(monkeypatch):
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    monkeypatch.setenv('AZIZAM_LITELLM_BASE_URL', 'http://127.0.0.1:4011')
    gate = content.ContentGate()
    gate.problem = None
    monkeypatch.setattr(content, 'gate', gate)
    def registry(address):
        return {'services': {'router': {'id': 'router', 'kind': 'llm-substrate', 'enabled': True,
            'config': {'base_url': address}}}}
    assert content.deployment_status(registry('http://127.0.0.1:4011'))['status'] == 'verified'
    assert content.deployment_status(registry('https://owner-run.example'))['status'] == 'unmanaged'


def test_compiled_callback_lists_cannot_mutate_the_expected_profile():
    compiled = compile_litellm_substrate_config({})
    compiled['litellm_settings']['callbacks'].append('log_file')
    assert content.config_problem(compiled) == 'litellm_settings.callbacks'
    assert compile_litellm_substrate_config({})['litellm_settings']['callbacks'] == []


def test_refusal_clears_after_row_deleted_and_logs_only_state_slugs(monkeypatch, caplog):
    gate = content.ContentGate()
    monkeypatch.setattr(content, 'gate', gate)
    monkeypatch.setattr(gate, 'mode', lambda _: 'managed')
    monkeypatch.setattr(gate, 'generation', lambda _: ('same-process',))
    clock = [100.0]
    monkeypatch.setattr(content.time, 'monotonic', lambda: clock[0])
    rows = [{'logging': 'private-row-content'}]
    calls = []
    async def check(_):
        calls.append(1)
        return 'database_key_unsafe' if rows else None
    monkeypatch.setattr(content, 'database_problem', check)
    async def run():
        refusal = await content.execution_refusal('fixture')
        assert refusal.status_code == 503
        status = gate.status('fixture')
        assert status['problem'] == 'database_key_unsafe'
        assert 'metadata.logging' in status['fix']
        assert 'database_key_unsafe' in refusal.body.decode()
        assert status['fix'] in refusal.body.decode()
        clock[0] += 29
        await gate.check('fixture')
        assert len(calls) == 1
        rows.clear()
        clock[0] += 1
        assert await content.execution_refusal('fixture') is None
        clock[0] += 3599
        assert await gate.check('fixture') is None
        assert len(calls) == 2
    with caplog.at_level('WARNING'):
        asyncio.run(run())
    assert [record.getMessage() for record in caplog.records] == [
        'litellm_content_state=database_key_unsafe', 'litellm_content_state=verified']
    assert 'private-row-content' not in caplog.text


def test_failed_database_checks_back_off_without_exception_contents(monkeypatch, caplog):
    gate = content.ContentGate()
    monkeypatch.setattr(gate, 'mode', lambda _: 'managed')
    monkeypatch.setattr(gate, 'generation', lambda _: ('same-process',))
    clock = [100.0]
    monkeypatch.setattr(content.time, 'monotonic', lambda: clock[0])
    calls = []
    async def check(_):
        calls.append(1)
        raise OSError('private-connection-string')
    monkeypatch.setattr(content, 'database_problem', check)
    async def run():
        for elapsed, count in [(0, 1), (29, 1), (30, 2), (89, 2), (90, 3), (149, 3), (150, 4)]:
            clock[0] = 100 + elapsed
            assert await gate.check('fixture') == 'profile_check_unavailable'
            assert len(calls) == count
    with caplog.at_level('WARNING'):
        asyncio.run(run())
    assert [r.getMessage() for r in caplog.records] == ['litellm_content_state=profile_check_unavailable cause=OSError']
    assert 'private-connection-string' not in str(gate.status('fixture')) + caplog.text


@pytest.mark.parametrize('name', ['LITELLM_LOCAL_MODEL_COST_MAP', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY',
                                  'http_proxy', 'https_proxy', 'no_proxy', 'all_proxy', 'REQUESTS_CA_BUNDLE', 'CURL_CA_BUNDLE'])
def test_operational_environment_survives_without_declaration(name):
    assert content.child_environment({name: 'fixture-value'}, declared=set())[name] == 'fixture-value'


@pytest.mark.parametrize('name', ['STORE_MODEL_IN_DB', 'STORE_PROMPTS_IN_SPEND_LOGS', 'DEBUG', 'DETAILED_DEBUG'])
def test_content_environment_cannot_be_declared(name):
    assert name not in content.child_environment({name: 'true'}, declared={name})


def test_database_rehearsal_uses_real_checker_and_never_prints_url(tmp_path, monkeypatch, capsys):
    import runpy
    script = runpy.run_path(str(ROOT / 'scripts/rehearse-litellm-content'))
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump(compile_litellm_substrate_config({})))
    monkeypatch.setenv('REHEARSAL_TEST_URL', 'private-url-never-print')
    calls = []
    async def check(url):
        calls.append(url)
        return 'database_team_unsafe'
    script['main'].__globals__['database_problem'] = check
    monkeypatch.setattr(sys, 'argv', ['rehearse', '--config', str(config), '--database-url-env', 'REHEARSAL_TEST_URL'])
    assert script['main']() == 1
    output = capsys.readouterr().out
    assert json.loads(output)['setting'] == 'database_team_unsafe'
    assert calls == ['private-url-never-print']
    assert 'private-url' not in output


def test_accounting_facts_disclose_legacy_rows_and_daily_identifiers():
    facts = {f['id']: f for f in yaml.safe_load((ROOT / 'registry/retention.yml').read_text())['system_facts']['litellm']['facts']}
    for name in ('litellm-error-rows', 'litellm-spend-content'):
        assert 'rows written before this change remain until purged' in facts[name]['how_long']
    fact = facts['litellm-spend-cost-metadata']
    assert '/blob/main/' in fact['evidence_url']
    for term in ('User-Agent', 'model', 'endpoint', 'per-day request_id', 'client-supplied user'):
        assert term in fact['holds']


def test_database_check_runs_import_spawn_and_queries_off_the_gateway_loop(monkeypatch):
    """The first check imports Prisma and starts its query engine; neither may run on the gateway loop."""
    import importlib.abc
    import importlib.machinery
    import subprocess
    import threading
    from tests.test_event_loop_guard import _loop_thread_work

    seen = {}
    def note(kind):
        seen[kind] = threading.get_ident()

    class Client:
        def __init__(self, **kwargs): note('construct')
        async def connect(self):
            note('connect')
            subprocess.Popen([sys.executable, '-c', 'pass']).wait()  # stands in for the query-engine spawn
        async def disconnect(self): pass
        def tx(self): return self
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def execute_raw(self, query): pass
        async def query_raw(self, query): return [{'config_unsafe': False, 'key_unsafe': False, 'team_unsafe': False}]

    class FakePrismaFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
        def find_spec(self, name, path=None, target=None):
            if name != 'prisma':
                return None
            note('import')
            return importlib.machinery.ModuleSpec(name, self)
        def create_module(self, spec): return SimpleNamespace(Prisma=Client, __spec__=spec)
        def exec_module(self, module): pass

    monkeypatch.delitem(sys.modules, 'prisma', raising=False)
    monkeypatch.setattr(sys, 'meta_path', [FakePrismaFinder(), *sys.meta_path])
    loop_calls = []
    async def run():
        seen['loop'] = threading.get_ident()
        with _loop_thread_work(loop_calls):
            return await content.database_problem('offline-test-only')
    try:
        assert asyncio.run(run()) is None
    finally:
        sys.modules.pop('prisma', None)
    assert {'import', 'construct', 'connect'} <= set(seen)
    assert all(seen[kind] != seen['loop'] for kind in ('import', 'construct', 'connect'))
    assert not loop_calls, 'the content check ran blocking work on the gateway loop:\n' + '\n'.join(loop_calls)


def _warming_gate(monkeypatch, verdict):
    """A managed gate whose database check waits on an event, so a test holds the check in progress."""
    monkeypatch.setenv('AZIZAM_MANAGE_LITELLM', 'true')
    gate = content.ContentGate()
    monkeypatch.setattr(gate, 'generation', lambda _: ('same-process',))
    calls = []
    async def check(_):
        calls.append(1)
        await verdict['release'].wait()
        return verdict['problem']
    monkeypatch.setattr(content, 'database_problem', check)
    monkeypatch.setattr(content, 'gate', gate)
    return gate, calls


@pytest.mark.parametrize(('problem', 'refused'), [(None, False), ('database_key_unsafe', True)])
def test_request_during_the_first_check_waits_for_its_verdict(monkeypatch, problem, refused):
    base = 'http://127.0.0.1:4011'
    async def run():
        verdict = {'release': asyncio.Event(), 'problem': problem}
        gate, calls = _warming_gate(monkeypatch, verdict)
        warm = gate.start_warming(base, poll_seconds=0.01)
        request = asyncio.create_task(content.execution_refusal(base))
        for _ in range(20):
            await asyncio.sleep(0)
        assert not request.done(), 'the request was refused while the first check was still running'
        verdict['release'].set()
        refusal = await asyncio.wait_for(request, 5)
        await warm
        assert len(calls) == 1
        assert (refusal is not None) is refused
        if refused:
            assert refusal.status_code == 503
            assert json.loads(refusal.body)['error']['code'] == 'litellm_content_unverified'
        return gate
    asyncio.run(run())


def test_warming_waits_for_the_process_proof_and_later_requests_find_the_verdict(monkeypatch):
    base = 'http://127.0.0.1:4011'
    async def run():
        verdict = {'release': asyncio.Event(), 'problem': None}
        verdict['release'].set()
        gate, calls = _warming_gate(monkeypatch, verdict)
        ready = [False]
        def generation(_):
            if not ready[0]:
                raise FileNotFoundError('no process proof yet')
            return ('same-process',)
        monkeypatch.setattr(gate, 'generation', generation)
        warm = gate.start_warming(base, poll_seconds=0.01)
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert not warm.done() and calls == []
        ready[0] = True
        await asyncio.wait_for(warm, 5)
        assert calls == [1]
        assert await content.execution_refusal(base) is None
        assert calls == [1]
    asyncio.run(run())


def test_request_while_warming_sleeps_between_checks_waits_for_the_next_check(monkeypatch):
    """The first check found no process proof and set its backoff; a request in the gap waits for the next check."""
    base = 'http://127.0.0.1:4011'
    async def run():
        verdict = {'release': asyncio.Event(), 'problem': None}
        verdict['release'].set()
        gate, calls = _warming_gate(monkeypatch, verdict)
        ready = [False]
        def generation(_):
            if not ready[0]:
                raise FileNotFoundError('no process proof yet')
            return ('same-process',)
        monkeypatch.setattr(gate, 'generation', generation)
        warm = gate.start_warming(base, poll_seconds=0.2)
        await asyncio.sleep(0.05)
        assert gate.problem == 'profile_check_unavailable' and not warm.done(), 'warming sleeps between checks'
        request = asyncio.create_task(content.execution_refusal(base))
        await asyncio.sleep(0.05)
        assert not request.done(), 'the request was refused on the backoff instead of waiting for warming'
        ready[0] = True
        assert await asyncio.wait_for(request, 5) is None
        await asyncio.wait_for(warm, 5)
        assert calls == [1]
    asyncio.run(run())


def test_warming_retries_a_database_that_could_not_be_read_yet(monkeypatch):
    base = 'http://127.0.0.1:4011'
    async def run():
        verdict = {'release': asyncio.Event(), 'problem': 'database_check_unavailable'}
        verdict['release'].set()
        gate, calls = _warming_gate(monkeypatch, verdict)
        warm = gate.start_warming(base, poll_seconds=0.01)
        while len(calls) < 2:
            await asyncio.sleep(0.01)
        verdict['problem'] = None
        await asyncio.wait_for(warm, 5)
        assert gate.problem is None
        with pytest.raises(RuntimeError):
            gate.warm_settled = asyncio.Event()
            gate.start_warming(base)
    asyncio.run(run())


def test_request_is_refused_when_the_first_check_does_not_finish_in_time(monkeypatch):
    base = 'http://127.0.0.1:4011'
    monkeypatch.setattr(content, 'CHECK_TIMEOUT_SECONDS', 0.05)
    async def run():
        verdict = {'release': asyncio.Event(), 'problem': None}
        gate, _ = _warming_gate(monkeypatch, verdict)
        warm = gate.start_warming(base, poll_seconds=0.01)
        refusal = await content.execution_refusal(base)
        assert refusal is not None and refusal.status_code == 503
        warm.cancel()
        await asyncio.gather(warm, return_exceptions=True)
        assert gate.warm_settled.is_set()
    asyncio.run(run())


def test_failed_first_check_window_ends_refused(monkeypatch):
    base = 'http://127.0.0.1:4011'
    async def run():
        verdict = {'release': asyncio.Event(), 'problem': None}
        gate, calls = _warming_gate(monkeypatch, verdict)
        monkeypatch.setattr(gate, 'generation', lambda _: (_ for _ in ()).throw(OSError('private')))
        await gate.start_warming(base, window_seconds=0.05, poll_seconds=0.01)
        assert calls == []
        refusal = await content.execution_refusal(base)
        assert refusal is not None and 'profile_check_unavailable' in refusal.body.decode()
    asyncio.run(run())


def _profile_file(tmp_path, text):
    path = tmp_path / "litellm_no_content.yml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_shipped_profile_loads_through_the_checked_loader():
    assert content.load_profile() == content.profile()


@pytest.mark.parametrize("change, where", [
    (lambda d: d.pop("router_settings"), "missing sections: router_settings"),
    (lambda d: d.update(extra={}), "unknown sections: extra"),
    (lambda d: d.update(general_settings={}), "general_settings: must be a nonempty mapping"),
    (lambda d: d["litellm_settings"].update({"turn off": True}), "setting name must be a word"),
    (lambda d: d["litellm_settings"].update(cache=None), "litellm_settings.cache: must be"),
    (lambda d: d["environment"].update(LITELLM_LOG=" "), "environment.LITELLM_LOG: must be a nonblank string"),
    (lambda d: d["environment"].update(litellm_log="CRITICAL"), "variable name must be an upper-case word"),
    (lambda d: d["environment"].update(NO_DOCS=True), "environment.NO_DOCS: must be a nonblank string"),
])
def test_a_malformed_profile_is_refused_naming_the_field(tmp_path, change, where):
    document = yaml.safe_load(content.PROFILE_PATH.read_text(encoding="utf-8"))
    change(document)
    path = _profile_file(tmp_path, yaml.safe_dump(document, sort_keys=False))
    with pytest.raises(ValueError) as error:
        content.load_profile(path)
    assert str(path) in str(error.value)
    assert where in str(error.value)


def test_a_repeated_profile_key_is_refused_instead_of_the_last_one_winning(tmp_path):
    text = content.PROFILE_PATH.read_text(encoding="utf-8").replace(
        "  disable_spend_logs: true\n", "  disable_spend_logs: true\n  disable_spend_logs: false\n", 1)
    assert "disable_spend_logs: false" in text
    with pytest.raises(ValueError, match="(?s)could not read the profile.*duplicate key 'disable_spend_logs'"):
        content.load_profile(_profile_file(tmp_path, text))
