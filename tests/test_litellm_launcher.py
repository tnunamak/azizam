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
    for shim in ('install_no_content_shim', 'install_broken_stream_shim', 'install_refusal_shim',
                 'install_single_try_shim', 'install_next_engine_shim'):
        monkeypatch.setattr(launcher, shim, lambda: None)
    def start():
        assert all(logging.getLogger(name).getEffectiveLevel() == logging.CRITICAL for name in names)
    monkeypatch.setitem(sys.modules, 'litellm', SimpleNamespace(run_server=start))
    assert launcher.main([]) == 0


DONE = '[DONE]'


@pytest.fixture
def sidecar(monkeypatch):
    """Ask an engine that gives ``body`` through the patched sidecar library: (text, refusal, reason)."""
    import httpx
    import litellm
    from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    from litellm.types.utils import Message
    from openai import AsyncOpenAI, AsyncStream
    from tests.support.fake_upstream import FakeUpstream, VirtualClock, scenario_from_data

    for owner, name in ((AsyncStream, '_iter_events'), (CustomStreamWrapper, 'finish_reason_handler'),
                        (CustomStreamWrapper, 'is_chunk_non_empty'), (Message, '__init__')):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    launcher.install_broken_stream_shim()
    launcher.install_refusal_shim()

    async def run(body, stream):
        engine = FakeUpstream(scenario_from_data({
            'protocol': 'openai-compatible', 'name': 'answers',
            'provenance': {'source': 'hand-written', 'reference': 'backlog 486, 487'},
            'exchanges': [{'id': 'answer', 'match': {'method': 'POST', 'path': '/v1/chat/completions'},
                           'response': {'status': 200, 'body' if stream else 'json': body}}],
        }), VirtualClock(), 'engine')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=engine)) as http:
            client = AsyncOpenAI(api_key='fixture', base_url='http://engine.test/v1', http_client=http, max_retries=0)
            answer = await litellm.acompletion(
                model='openai/fixture', messages=[{'role': 'user', 'content': 'x'}], stream=stream, client=client)
            if not stream:
                return answer.model_dump()['choices'][0]
            text, refusal, reason = '', '', None
            try:
                async for chunk in answer:
                    for choice in chunk.model_dump()['choices']:
                        text += choice['delta'].get('content') or ''
                        refusal += choice['delta'].get('refusal') or ''
                        reason = choice.get('finish_reason') or reason
            except litellm.exceptions.APIConnectionError:
                reason = 'broke off'
            return text, refusal, reason

    return lambda body, stream=True: asyncio.run(run(body, stream))


def _piece(text=None, reason=None, **delta):
    return {'id': 'c', 'object': 'chat.completion.chunk', 'created': 1, 'model': 'fixture',
            'choices': [{'index': 0, 'delta': {'content': text} if text else delta, 'finish_reason': reason}]}


def test_a_streamed_answer_arrives_whole_or_says_that_it_broke_off(sidecar):
    cases = {
        'broke off': ([_piece('A partial')], ('A partial', '', 'broke off')),
        'nothing came': ([], ('', '', 'broke off')),
        'whole': ([_piece('Whole'), _piece(reason='stop'), DONE], ('Whole', '', 'stop')),
        'whole without [DONE]': ([_piece('Whole'), _piece(reason='stop')], ('Whole', '', 'stop')),
        'cut by the limit': ([_piece('Cut'), _piece(reason='length'), DONE], ('Cut', '', 'length')),
        # Some engines give no reason. Their [DONE] still says that the answer is whole.
        'no reason given': ([_piece('Whole'), DONE], ('Whole', '', 'stop')),
        'refusal': ([_piece(role='assistant', content=None, refusal='I '), _piece(refusal='cannot '),
                     _piece(refusal='do that.'), _piece(reason='stop'), DONE], ('', 'I cannot do that.', 'stop')),
    }
    got = {name: sidecar([{'done': True} if event == DONE else {'event': event} for event in events])
           for name, (events, _) in cases.items()}
    assert got == {name: expected for name, (_, expected) in cases.items()}


def test_the_refusal_of_a_whole_answer_is_where_apps_look(sidecar):
    def message(**fields):
        choice = sidecar({'id': 'c', 'object': 'chat.completion', 'created': 1, 'model': 'fixture', 'choices': [
            {'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', **fields}}]}, stream=False)
        return choice['message']

    refused = message(content=None, refusal='I cannot do that.', mood='firm')
    assert (refused['content'], refused['refusal']) == (None, 'I cannot do that.')
    assert refused['provider_specific_fields'] == {'mood': 'firm'}
    assert 'refusal' not in message(content='Yes.', refusal=None)


def test_an_embeddings_request_to_a_failing_engine_is_sent_once(monkeypatch):
    # LiteLLM reads "no repeats" (0) as "not set" for embeddings, so the compiled settings alone do not prove this.
    import httpx
    import litellm
    from tests.support.fake_upstream import FakeUpstream, VirtualClock, scenario_from_data

    monkeypatch.setattr(litellm, 'DEFAULT_MAX_RETRIES', 2)
    launcher.install_single_try_shim()
    engine = FakeUpstream(scenario_from_data({
        'protocol': 'openai-compatible', 'name': 'failing-embeddings',
        'provenance': {'source': 'hand-written', 'reference': 'backlog 518'},
        'exchanges': [{'id': 'embed', 'repeat': True, 'match': {'method': 'POST', 'path': '/v1/embeddings'},
                       'response': {'status': 500, 'json': {'error': {'message': 'broken'}}}}],
    }), VirtualClock(), 'engine')

    async def ask():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=engine)) as http:
            monkeypatch.setattr(litellm, 'aclient_session', http)
            with pytest.raises(litellm.exceptions.InternalServerError):
                await litellm.aembedding(model='openai/fixture', input=['x'], api_key='fixture',
                                         api_base='http://single-try.test/v1', num_retries=0, max_retries=0)

    asyncio.run(ask())
    assert len(engine.calls('embed')) == 1


ANSWER = b'{"id":"a","object":"chat.completion","created":1,"model":"m","choices":[{"index":0,"finish_reason":"stop",' \
         b'"message":{"role":"assistant","content":"here"}}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}'
STREAM = (b'data: {"id":"a","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":'
          b'{"role":"assistant","content":"here"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
VECTORS = b'{"object":"list","model":"m","data":[{"object":"embedding","index":0,"embedding":[0.5]}],"usage":{"prompt_tokens":1,"total_tokens":1}}'


async def _ask_engines(monkeypatch, second, *, times=1):
    """One model name on an engine that is off and on two that do as ``second`` says: how each request ended, and what they got."""
    import litellm
    from litellm import Router

    monkeypatch.setattr(litellm, 'DEFAULT_MAX_RETRIES', litellm.DEFAULT_MAX_RETRIES)
    monkeypatch.setattr(Router, 'make_call', Router.make_call)
    launcher.install_single_try_shim()
    launcher.install_next_engine_shim()
    got = []

    async def serve(reader, writer):
        head = (await reader.readuntil(b'\r\n\r\n')).decode().lower()
        body = await reader.readexactly(int(head.split('content-length: ')[1].split('\r\n')[0]))
        got.append(head.split(' ')[1])
        if second == 'breaks':
            writer.transport.abort()  # the engine had the whole request and may have charged for it
            return
        streamed = b'"stream":true' in body.replace(b' ', b'')
        text = STREAM if streamed else VECTORS if 'embeddings' in got[-1] else ANSWER
        status = {'fails': b'500 Broken', 'refuses': b'400 Refused'}.get(second, b'200 OK')
        kind = b'text/event-stream' if streamed else b'application/json'
        writer.write(b'HTTP/1.1 ' + status + b'\r\ncontent-type: ' + kind + b'\r\ncontent-length: ' + str(len(text)).encode()
                     + b'\r\nconnection: close\r\n\r\n' + text)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    closed = await asyncio.start_server(serve, '127.0.0.1', 0)
    ports = [closed.sockets[0].getsockname()[1], *[server.sockets[0].getsockname()[1]] * 2]
    closed.close()
    await closed.wait_closed()
    router = Router(num_retries=0, disable_cooldowns=True, model_list=[
        {'model_name': 'shared', 'model_info': {'id': f'engine-{at}'}, 'litellm_params': {
            'model': 'openai/m', 'api_key': 'fixture', 'api_base': f'http://127.0.0.1:{port}/v1', 'num_retries': 0, 'max_retries': 0}}
        for at, port in enumerate(ports if second != 'off' else ports[:1] * 2)])
    said = [{'role': 'user', 'content': 'x'}]
    ended = []
    try:
        for _ in range(times):
            for ask in ('whole', 'streamed', 'embeddings'):
                try:
                    if ask == 'embeddings':
                        ended.append((await router.aembedding(model='shared', input=['x'])).data[0]['embedding'])
                    elif ask == 'whole':
                        ended.append((await router.acompletion(model='shared', messages=said)).choices[0].message.content)
                    else:
                        chunks = [c async for c in await router.acompletion(model='shared', messages=said, stream=True)]
                        ended.append(''.join(c.choices[0].delta.content or '' for c in chunks if c.choices))
                except Exception as error:
                    ended.append(type(error).__name__)
    finally:
        server.close()
    return ended, got


def test_a_model_on_several_engines_is_answered_while_one_of_them_is_off(monkeypatch):
    ended, got = asyncio.run(_ask_engines(monkeypatch, 'answers', times=8))
    assert ended == ['here', 'here', [0.5]] * 8
    assert len(got) == 24


@pytest.mark.parametrize('second,error', [
    ('fails', 'InternalServerError'), ('breaks', 'InternalServerError'), ('refuses', 'BadRequestError')])
def test_an_engine_that_was_reached_gets_each_request_once_and_its_own_error_arrives(monkeypatch, second, error):
    ended, got = asyncio.run(_ask_engines(monkeypatch, second, times=8))
    assert len(ended) == len(got) == 24
    assert set(ended) == {error}


def test_a_refused_connection_from_before_says_nothing_about_this_engine(monkeypatch):
    async def ask_while_another_error_is_handled():
        try:
            await asyncio.open_connection('127.0.0.1', 1)
        except OSError:
            import aiohttp
            try:
                raise aiohttp.ClientConnectorError(None, OSError('an earlier engine'))
            except aiohttp.ClientConnectorError:
                return await _ask_engines(monkeypatch, 'breaks', times=8)

    ended, got = asyncio.run(ask_while_another_error_is_handled())
    assert set(ended) == {'InternalServerError'} and len(got) == len(ended) == 24


def test_a_model_whose_engines_are_all_off_says_so(monkeypatch):
    ended, got = asyncio.run(_ask_engines(monkeypatch, 'off'))
    assert got == [] and len(ended) == 3 and 'here' not in ended


def test_changed_stream_symbols_refuse_to_start(monkeypatch, capsys):
    from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
    monkeypatch.setattr(launcher, 'install_no_content_shim', lambda: None)
    monkeypatch.setattr(CustomStreamWrapper, 'finish_reason_handler', None)
    assert launcher.main(['--config', 'not-opened.yaml']) == 78
    assert 'refusing to start' in capsys.readouterr().err
