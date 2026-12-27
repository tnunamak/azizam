"""An upstream upgrade must re-verify the pinned no-content shim."""
import asyncio
import importlib.metadata

import pytest

from gateway import litellm_launcher as launcher


def test_installed_version_and_patched_symbol_are_the_verified_pin(monkeypatch):
    from litellm.proxy.db.db_spend_update_writer import DBSpendUpdateWriter
    original = DBSpendUpdateWriter._enqueue_tool_registry_upsert
    monkeypatch.setattr(DBSpendUpdateWriter, '_enqueue_tool_registry_upsert', original)
    assert importlib.metadata.version('litellm') == launcher.SUPPORTED_VERSION == '1.86.2'
    launcher.install_no_content_shim()
    assert DBSpendUpdateWriter._enqueue_tool_registry_upsert is not original
    assert DBSpendUpdateWriter()._enqueue_tool_registry_upsert(
        kwargs={'tools': [{'function': {'name': 'must-not-be-queued'}}]}, completion_response=None) is None


def test_version_bump_fails_loudly_before_startup(monkeypatch, capsys):
    monkeypatch.setattr(launcher.importlib.metadata, 'version', lambda _: '1.86.3')
    assert launcher.main(['--config', 'not-opened.yaml']) == 78
    assert 'version or tool queue changed' in capsys.readouterr().err


def test_changed_internal_symbol_refuses_instead_of_silently_skipping(monkeypatch, capsys):
    from litellm.proxy.db.db_spend_update_writer import DBSpendUpdateWriter
    monkeypatch.setattr(DBSpendUpdateWriter, '_enqueue_tool_registry_upsert', None)
    assert launcher.main(['--config', 'not-opened.yaml']) == 78
    assert 'version or tool queue changed' in capsys.readouterr().err


def test_changed_internal_implementation_refuses(monkeypatch, capsys):
    from litellm.proxy.db.db_spend_update_writer import DBSpendUpdateWriter
    def changed(self, **kwargs): return None
    monkeypatch.setattr(DBSpendUpdateWriter, '_enqueue_tool_registry_upsert', changed)
    assert launcher.main(['--config', 'not-opened.yaml']) == 78
    assert 'version or tool queue changed' in capsys.readouterr().err


@pytest.mark.parametrize('argv,workers', [(['--num_workers', '2'], None), (['--num_workers=3'], None),
    (['--reload'], None), ([], '2'), (['--num_workers', '1', '--num_workers=2'], None)])
@pytest.mark.parametrize('entrypoint', ['launcher', 'sidecar'])
def test_spawn_modes_refused_before_imports_or_database(monkeypatch, capsys, argv, workers, entrypoint):
    from gateway import provider_sidecar
    monkeypatch.delenv('NUM_WORKERS', raising=False)
    if workers:
        monkeypatch.setenv('NUM_WORKERS', workers)
    def must_not_run():
        pytest.fail('shim imported before unsafe process mode refused')
    monkeypatch.setattr(launcher, 'install_no_content_shim', must_not_run)
    if entrypoint == 'launcher':
        assert launcher.main(argv) == 78
        assert 'single_process_required' in capsys.readouterr().err
    else:
        with pytest.raises(ValueError, match='single_process_required'):
            provider_sidecar.main(['run', '--db', '/not-opened.db', '--', 'litellm', *argv])


@pytest.mark.parametrize('value', ['4', '0', 'abc'])
def test_upstream_default_worker_count_cannot_spawn_unpatched_workers(monkeypatch, capsys, value):
    # LiteLLM reads DEFAULT_NUM_WORKERS_LITELLM_PROXY as the click default for --num_workers.
    monkeypatch.delenv('NUM_WORKERS', raising=False)
    monkeypatch.setenv('DEFAULT_NUM_WORKERS_LITELLM_PROXY', value)
    monkeypatch.setattr(launcher, 'install_no_content_shim', lambda: pytest.fail('shim imported before refusal'))
    assert launcher.main([]) == 78
    assert 'single_process_required' in capsys.readouterr().err


def test_launcher_sets_effective_logger_levels_before_server(monkeypatch):
    import logging
    import sys
    from types import SimpleNamespace
    monkeypatch.setattr(sys, 'argv', ['launcher-test'])
    names = ('LiteLLM', 'LiteLLM Router', 'LiteLLM Proxy')
    for name in names:
        monkeypatch.setattr(logging.getLogger(name), 'level', logging.WARNING)
    monkeypatch.setattr(launcher, 'install_no_content_shim', lambda: None)
    def start():
        assert all(logging.getLogger(name).getEffectiveLevel() == logging.CRITICAL for name in names)
    monkeypatch.setitem(sys.modules, 'litellm', SimpleNamespace(run_server=start))
    assert launcher.main([]) == 0


DONE = '[DONE]'


def _streamed(monkeypatch, *events):
    """What the sidecar gives for an engine whose stream holds these events and then closes: (text, reason)."""
    import httpx
    import litellm
    from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    from openai import AsyncOpenAI, AsyncStream
    from tests.support.fake_upstream import FakeUpstream, VirtualClock, scenario_from_data

    monkeypatch.setattr(AsyncStream, '_iter_events', AsyncStream._iter_events)
    monkeypatch.setattr(CustomStreamWrapper, 'finish_reason_handler', CustomStreamWrapper.finish_reason_handler)
    launcher.install_broken_stream_shim()
    engine = FakeUpstream(scenario_from_data({
        'protocol': 'openai-compatible', 'name': 'stream-end',
        'provenance': {'source': 'hand-written', 'reference': 'backlog 486'},
        'exchanges': [{'id': 'stream', 'match': {'method': 'POST', 'path': '/v1/chat/completions'},
                       'response': {'status': 200, 'body': [
                           {'done': True} if event == DONE else {'event': event} for event in events]}}],
    }), VirtualClock(), 'engine')

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=engine)) as http:
            client = AsyncOpenAI(api_key='fixture', base_url='http://engine.test/v1', http_client=http, max_retries=0)
            text, reason = '', None
            try:
                async for chunk in await litellm.acompletion(
                        model='openai/fixture', messages=[{'role': 'user', 'content': 'x'}], stream=True, client=client):
                    if chunk.choices:
                        text += chunk.choices[0].delta.content or ''
                        reason = chunk.choices[0].finish_reason or reason
            except litellm.exceptions.APIConnectionError:
                reason = 'broke off'
            return text, reason

    return asyncio.run(run())


def _piece(text=None, reason=None):
    return {'id': 'c', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'fixture',
            'choices': [{'index': 0, 'delta': {'content': text} if text else {}, 'finish_reason': reason}]}


@pytest.mark.parametrize('events,expected', [
    ([_piece('A partial')], ('A partial', 'broke off')),
    ([], ('', 'broke off')),
    ([_piece('Whole'), _piece(reason='stop'), DONE], ('Whole', 'stop')),
    ([_piece('Whole'), _piece(reason='stop')], ('Whole', 'stop')),
    ([_piece('Cut by the limit'), _piece(reason='length'), DONE], ('Cut by the limit', 'length')),
    # Some engines give no reason. Their [DONE] still says that the answer is whole.
    ([_piece('No reason given'), DONE], ('No reason given', 'stop')),
])
def test_an_answer_that_broke_off_is_reported_and_a_whole_one_is_not(monkeypatch, events, expected):
    assert _streamed(monkeypatch, *events) == expected


def test_changed_stream_symbols_refuse_to_start(monkeypatch, capsys):
    from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    monkeypatch.setattr(launcher, 'install_no_content_shim', lambda: None)
    monkeypatch.setattr(CustomStreamWrapper, 'finish_reason_handler', None)
    assert launcher.main(['--config', 'not-opened.yaml']) == 78
    assert 'refusing to start' in capsys.readouterr().err
