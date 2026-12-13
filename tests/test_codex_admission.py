import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import MCPError

import aqua.codex_delivery as cd
from aqua.delivery_clients import DeliveryError
from aqua.server import DeliveryRoute


def setup_adapter(tmp_path, monkeypatch):
    node, bridge = tmp_path / 'node.exe', tmp_path / 'bridge.mjs'
    node.touch()
    bridge.touch()
    journal = cd.AdmissionJournal(tmp_path / 'journal.db')
    adapter = cd.CodexAdmission(node, bridge, journal, 'profile-a', {
        'CODEX_APP_TOOLS_PIPE_PATH': 'never-connected-fake',
        'CODEX_APP_TOOLS_CALLER_HOST_ID': 'local',
    })
    question = {'id': 'q-a', 'session_id': 'thread-a', 'status': 'answered'}
    route = {'client': 'codex-app', 'session_id': 'thread-a', 'inbox_id': 'inbox-a', 'notification': 'saved-answer'}
    calls = []
    effects = {}

    @asynccontextmanager
    async def fake_stdio(*args, **kwargs):
        yield None, None

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def initialize(self):
            pass
        async def list_tools(self):
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in ('read_thread', 'send_message_to_thread')])
        async def call_tool(self, name, arguments, **kwargs):
            calls.append(name)
            meta = kwargs['meta']
            claim = (meta['openai/threadId'], meta['openai/turnId'], meta['openai/toolCallId'])
            claimed = effects.setdefault('claims', set())
            if claim in claimed:
                raise RuntimeError('execution identity already claimed')
            claimed.add(claim)
            if name == 'read_thread':
                value = effects.get('page', {'schemaVersion': 1, 'thread': {'id': 'thread-a', 'kind': 'codex', 'hostId': 'local'}, 'turns': []})
            else:
                assert 'model' not in arguments and 'thinking' not in arguments
                if effects.get('error'):
                    raise effects['error']
                value = effects.get('result', {'threadId': 'thread-a'})
            return SimpleNamespace(is_error=False, content=[SimpleNamespace(type='text', text=json.dumps(value))])

    monkeypatch.setattr(cd, 'stdio_client', fake_stdio)
    monkeypatch.setattr(cd, 'ClientSession', FakeSession)
    return adapter, journal, question, route, calls, effects


def test_existing_api_route_is_accepted(tmp_path, monkeypatch):
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    api_route = DeliveryRoute(consumer_id='consumer-a', client='codex-app', session_id='thread-a').model_dump()
    adapter(question, {**route, **api_route})
    assert calls == ['read_thread', 'send_message_to_thread']


def test_confirmed_admission_does_not_require_live_bridge(tmp_path, monkeypatch):
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    adapter(question, route)
    assert calls == ['read_thread', 'send_message_to_thread']
    adapter.environment = {}
    adapter(question, route)
    assert calls == ['read_thread', 'send_message_to_thread']


def test_uncertain_reservation_never_sends_again(tmp_path, monkeypatch):
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    destination = json.dumps({'profile': 'profile-a', 'host': 'local', 'thread': 'thread-a'}, sort_keys=True)
    journal.reserve('inbox-a', 'q-a', destination, 'saved-answer')
    with pytest.raises(DeliveryError, match='not resending'):
        adapter(question, route)
    assert calls == ['read_thread']


@pytest.mark.parametrize('error', [TimeoutError(), MCPError(-32001, 'private native output')])
def test_timeout_then_restart_reconciles_without_second_send(tmp_path, monkeypatch, error):
    from test_codex_delivery import page
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    effects['error'] = error
    with pytest.raises(DeliveryError, match='send_message_to_thread.*timeout') as failure:
        adapter(question, route)
    assert 'private native output' not in str(failure.value)
    restarted = cd.CodexAdmission(adapter.node, adapter.bridge, cd.AdmissionJournal(journal.path),
                                 adapter.profile, adapter.environment)
    with pytest.raises(DeliveryError, match='not resending'):
        restarted(question, route)
    effects['page'] = page('saved-answer')
    restarted(question, route)
    assert calls.count('send_message_to_thread') == 1
    assert journal.lookup('inbox-a', 'q-a', adapter.destination('thread-a'), 'saved-answer') == 'admitted'


@pytest.mark.parametrize('result', [{}, {'threadId': 'wrong-thread'}])
def test_unrecognized_native_result_remains_uncertain(tmp_path, monkeypatch, result):
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    effects['result'] = result
    with pytest.raises(DeliveryError, match='destination'):
        adapter(question, route)
    with pytest.raises(DeliveryError, match='not resending'):
        adapter(question, route)
    assert calls.count('send_message_to_thread') == 1


def test_overlapping_adapters_send_once(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    def deliver(_):
        other = cd.CodexAdmission(adapter.node, adapter.bridge, cd.AdmissionJournal(journal.path),
                                 adapter.profile, adapter.environment)
        try:
            other(question, route)
            return 'admitted'
        except DeliveryError as exc:
            return str(exc)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(deliver, range(12)))
    assert calls.count('send_message_to_thread') == 1
    assert 'admitted' in results


def test_reconciliation_reads_get_new_native_execution_ids(tmp_path, monkeypatch):
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    journal.reserve('inbox-a', 'q-a', adapter.destination('thread-a'), 'saved-answer')
    for _ in range(2):
        with pytest.raises(DeliveryError, match='not resending'):
            adapter(question, route)
    assert calls == ['read_thread', 'read_thread']
    assert len(effects['claims']) == 2


def test_task_group_preserves_content_free_native_diagnostic(tmp_path, monkeypatch):
    adapter, journal, question, route, calls, effects = setup_adapter(tmp_path, monkeypatch)
    try:
        from builtins import ExceptionGroup
    except ImportError:  # Python 3.10 uses AnyIO's compatibility dependency.
        from exceptiongroup import ExceptionGroup
    async def grouped(*args):
        raise ExceptionGroup('outer', [ExceptionGroup('inner', [
            DeliveryError('Codex native send_message_to_thread did not confirm completion: timeout')])])
    monkeypatch.setattr(adapter, '_admit', grouped)
    with pytest.raises(DeliveryError, match='send_message_to_thread.*timeout'):
        adapter(question, route)
