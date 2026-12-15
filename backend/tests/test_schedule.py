import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.store import DomainError, Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / 'test.db', clock=lambda: datetime(2026, 9, 4, tzinfo=timezone.utc))


def create(store, cid, title='会议', start='2026-09-05T15:00:00+08:00'):
    op = store.prepare(cid, 'r', 'create', fields={'title': title, 'start_at': start, 'location': '会议室A', 'participants': ['老王']})
    store.commit(cid, op['operation_id'], rid='r')
    return store.get(op['proposed']['id'])


def test_default_duration_adjacency_and_cross_day_conflict(store):
    cid = store.conversation()
    a = create(store, cid)
    assert a['default_duration'] and a['end_at'] == '2026-09-05T08:00:00+00:00'
    store.clock = lambda: datetime(2026, 9, 5, tzinfo=timezone.utc)
    op = store.prepare(cid, 'next', 'create', fields={'title': 'B', 'start_at': '2026-09-05T15:00:00+08:00'})
    assert op['needs_confirmation'] and len(op['conflicts']) == 1
    with pytest.raises(DomainError, match='确认'):
        store.commit(cid, op['operation_id'], rid='next')
    create(store, cid, '相邻会议', '2026-09-05T16:00:00+08:00')
    assert store.search()['total'] == 2


def test_update_preserves_fields_and_duration(store):
    cid = store.conversation()
    a = create(store, cid)
    op = store.prepare(cid, 'u', 'update', targets=[{'id': a['id'], 'version': 1}], fields={'start_at': '2026-09-06T10:00:00+08:00'})
    result = store.commit(cid, op['operation_id'], rid='u')['events'][0]
    assert result['location'] == '会议室A' and result['participants'] == ['老王']
    assert result['end_at'] == '2026-09-06T03:00:00+00:00'
    assert result['version'] == 2
    with pytest.raises(DomainError, match='变化'):
        store.prepare(cid, 'x', 'delete', targets=[{'id': a['id'], 'version': 1}])


def test_confirm_overlap_idempotent_and_foreign_session(store):
    cid = store.conversation()
    create(store, cid)
    op = store.prepare(cid, 'b', 'create', fields={'title': 'B', 'start_at': '2026-09-05T15:30:00+08:00'})
    token = store.pending(cid)['confirmation_token']
    with pytest.raises(DomainError):
        store.commit(store.conversation(), op['operation_id'], token=token)
    result = store.commit(cid, op['operation_id'], token=token)
    assert result['events'][0]['overlap_allowed']
    assert store.commit(cid, op['operation_id'], token=token) == result
    assert store.search()['total'] == 2


def test_new_conflict_invalidates_prepared_change(store):
    cid, other = store.conversation(), store.conversation()
    op = store.prepare(cid, 'r', 'create', fields={'title': 'A', 'start_at': '2026-09-05T15:00:00+08:00'})
    create(store, other)
    with pytest.raises(DomainError, match='冲突情况已变化'):
        store.commit(cid, op['operation_id'], rid='r')
    assert store.search()['total'] == 1


def test_delete_many_atomic_on_stale_version(store):
    cid, other = store.conversation(), store.conversation()
    a, b = create(store, cid), create(store, cid, 'B', '2026-09-06T10:00:00+08:00')
    op = store.prepare(cid, 'd', 'delete_many', targets=[{'id': e['id'], 'version': 1} for e in [a, b]])
    token = store.pending(cid)['confirmation_token']
    update = store.prepare(other, 'u', 'update', targets=[{'id': b['id'], 'version': 1}], fields={'location': '新地点'})
    store.commit(other, update['operation_id'], rid='u')
    with pytest.raises(DomainError):
        store.commit(cid, op['operation_id'], token=token)
    assert store.search()['total'] == 2


def test_delete_confirm_cancel_expiry_and_persistence(store):
    cid = store.conversation()
    a = create(store, cid)
    op = store.prepare(cid, 'd', 'delete_many', targets=[{'id': a['id'], 'version': 1}])
    store.cancel(cid, op['operation_id'])
    with pytest.raises(DomainError):
        store.commit(cid, op['operation_id'], rid='d')
    op = store.prepare(cid, 'd', 'delete_many', targets=[{'id': a['id'], 'version': 1}])
    token = store.pending(cid)['confirmation_token']
    assert Store(store.path, clock=store.clock).pending(cid)['operation_id'] == op['operation_id']
    store.commit(cid, op['operation_id'], token=token)
    assert Store(store.path).search()['total'] == 0


@pytest.mark.parametrize('fields', [
    {'title': 'A', 'start_at': '2026-09-05T15:00:00'},
    {'title': 'A', 'start_at': '2026-09-05T15:00:00+08:00', 'end_at': '2026-09-05T14:00:00+08:00'},
    {'title': ' ', 'start_at': '2026-09-05T15:00:00+08:00'},
    {'title': 'A', 'start_at': '2026-09-05T15:00:00+08:00', 'sql': 'DROP TABLE events'},
])
def test_bad_fields_never_write(store, fields):
    with pytest.raises(ValueError):
        store.prepare(store.conversation(), 'r', 'create', fields=fields)
    assert store.search()['total'] == 0


def test_search_pagination_and_free_slots(store):
    cid = store.conversation()
    for i in range(21):
        create(store, cid, f'会议{i}', f'2026-10-{i+1:02d}T15:00:00+08:00')
    page = store.search(participant='老王')
    assert page['total'] == 21 and page['has_more']
    assert len(store.search(cursor=20)['events']) == 1
    assert store.search(keyword='会议0')['total'] == 1
    assert store.search(keyword='%')['total'] == 0
    slots = store.free_slots('2026-10-01T15:00:00+08:00', '2026-10-01T18:00:00+08:00')
    assert slots[0]['start_at'] == '2026-10-01T08:00:00+00:00'


class ScriptedProvider:
    """Test-only model; never used by the running application."""
    def __init__(self):
        self.calls = 0

    async def complete(self, messages):
        self.calls += 1
        if self.calls == 1:
            name, args = 'prepare_change', {'action': 'create', 'fields': {'title': '测试会议', 'start_at': '2027-01-01T15:00:00+08:00'}}
        elif self.calls == 2:
            op = json.loads(messages[-1]['content'])['data']
            name, args = 'commit_change', {'operation_id': op['operation_id']}
        else:
            return {'role': 'assistant', 'content': '已安排好测试会议，默认时长60分钟。'}
        return {'role': 'assistant', 'content': None, 'tool_calls': [{'id': f'call{self.calls}', 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}


def test_http_agent_tools_idempotency_and_restart(tmp_path):
    settings = Settings(database_path=str(tmp_path/'http.db'))
    model = ScriptedProvider()
    with TestClient(create_app(settings, model)) as client:
        cid = client.post('/api/conversations').json()['id']
        body = {'request_id': str(uuid4()), 'text': '明天下午三点安排测试会议'}
        response = client.post(f'/api/conversations/{cid}/messages', json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['mutations'][0]['action'] == 'create'
        assert model.calls == 3
        assert client.post(f'/api/conversations/{cid}/messages', json=body).json() == result
        assert model.calls == 3
        assert client.post(f'/api/conversations/{cid}/messages', json={**body, 'text': '其他输入'}).status_code == 409
        assert client.get('/api/events').json()['total'] == 1
        assert client.get('/api/requests/'+body['request_id']).json()['status'] == 'done'
    with TestClient(create_app(settings, model)) as client:
        assert client.get('/api/events').json()['total'] == 1
        assert len(client.get('/api/conversations/'+cid).json()['messages']) == 2


def test_model_failure_after_commit_preserves_receipt(tmp_path):
    class Failing(ScriptedProvider):
        async def complete(self, messages):
            if self.calls == 2:
                raise ValueError('服务故障')
            return await super().complete(messages)
    with TestClient(create_app(Settings(database_path=str(tmp_path/'fail.db')), Failing())) as client:
        cid = client.post('/api/conversations').json()['id']
        result = client.post(f'/api/conversations/{cid}/messages', json={'request_id': str(uuid4()), 'text': '安排测试'}).json()
        assert '操作回执' in result['reply'] and result['mutations']
        assert client.get('/api/events').json()['total'] == 1


def test_missing_config_fails_without_write(tmp_path):
    with TestClient(create_app(Settings(database_path=str(tmp_path/'empty.db')))) as client:
        cid = client.post('/api/conversations').json()['id']
        assert client.post(f'/api/conversations/{cid}/messages', json={'request_id': str(uuid4()), 'text': '测试'}).status_code == 503
        assert client.get('/api/events').json()['total'] == 0


def test_expired_confirmation_never_writes(store):
    cid = store.conversation()
    a = create(store, cid)
    op = store.prepare(cid, 'd', 'delete_many', targets=[{'id': a['id'], 'version': 1}])
    token = store.pending(cid)['confirmation_token']
    store.clock = lambda: datetime(2026, 9, 4, 0, 11, tzinfo=timezone.utc)
    assert store.pending(cid) is None
    with pytest.raises(DomainError, match='失效'):
        store.commit(cid, op['operation_id'], token=token)
    assert store.search()['total'] == 1


def test_confirm_http_rechecks_token_and_persists(tmp_path):
    app = create_app(Settings(database_path=str(tmp_path/'confirm.db')))
    with TestClient(app) as client:
        cid = client.post('/api/conversations').json()['id']
        store = app.state.store
        a = create(store, cid, start='2027-01-01T15:00:00+08:00')
        op = store.prepare(cid, 'd', 'delete_many', targets=[{'id': a['id'], 'version': 1}])
        body = {'conversation_id': cid, 'confirmation_token': store.pending(cid)['confirmation_token']}
        url = '/api/operations/'+op['operation_id']+'/confirm'
        assert client.post(url, json={**body, 'confirmation_token': 'wrong'}).status_code == 409
        assert client.post(url, json=body).status_code == 200
        assert client.post(url, json=body).status_code == 200
        assert client.get('/api/events').json()['total'] == 0


def test_date_filter_includes_overnight_excludes_adjacent(tmp_path):
    app = create_app(Settings(database_path=str(tmp_path/'day.db')))
    with TestClient(app) as client:
        store = app.state.store
        cid = store.conversation()
        op = store.prepare(cid, 'r', 'create', fields={'title': '跨日', 'start_at': '2027-01-01T23:30:00+08:00', 'end_at': '2027-01-02T00:30:00+08:00'})
        store.commit(cid, op['operation_id'], rid='r')
        assert client.get('/api/events?day=2027-01-01').json()['total'] == 1
        assert client.get('/api/events?day=2027-01-02').json()['total'] == 1
        assert client.get('/api/events?day=2027-01-03').json()['total'] == 0
        assert client.get('/api/events?day=invalid').status_code == 422


def test_agent_asks_ambiguity_then_updates_selected_id(tmp_path):
    class Clarifying:
        step = 0
        selected = None

        async def complete(self, messages):
            self.step += 1
            if self.step == 1:
                name, args = 'search_events', {'participant': '老王'}
            elif self.step == 2:
                found = json.loads(messages[-1]['content'])['data']['events']
                self.selected = found[1]
                return {'role': 'assistant', 'content': '找到两条会议，请选择：① 第一条；② 第二条。'}
            elif self.step == 3:
                name, args = 'prepare_change', {'action': 'update', 'targets': [{'id': self.selected['id'], 'version': 1}], 'fields': {'location': '海底捞'}}
            elif self.step == 4:
                op = json.loads(messages[-1]['content'])['data']
                name, args = 'commit_change', {'operation_id': op['operation_id']}
            else:
                return {'role': 'assistant', 'content': '第二条会议地点已修改。'}
            return {'role': 'assistant', 'tool_calls': [{'id': str(self.step), 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(args)}}]}

    model = Clarifying()
    app = create_app(Settings(database_path=str(tmp_path/'multi.db')), model)
    with TestClient(app) as client:
        cid = client.post('/api/conversations').json()['id']
        first = create(app.state.store, cid, start='2027-01-01T15:00:00+08:00')
        second = create(app.state.store, cid, start='2027-01-02T15:00:00+08:00')
        url = f'/api/conversations/{cid}/messages'
        query = client.post(url, json={'request_id': str(uuid4()), 'text': '把和老王的会地点改成海底捞'}).json()
        assert len(query['event_cards']) == 2 and not query['mutations']
        restored = client.get('/api/conversations/'+cid).json()['messages'][-1]
        assert [e['id'] for e in restored['cards']] == [first['id'], second['id']]
        result = client.post(url, json={'request_id': str(uuid4()), 'text': '第二个'}).json()
        assert result['mutations'][0]['events'][0]['id'] == second['id']
        assert app.state.store.get(first['id'])['location'] == '会议室A'
        assert app.state.store.get(second['id'])['location'] == '海底捞'


def test_server_supplies_fresh_absolute_date_anchors_across_days(tmp_path):
    class Capture:
        contexts = []
        async def complete(self, messages):
            context = json.loads(messages[0]['content'].split('可信服务端上下文：', 1)[1])
            self.contexts.append(context)
            return {'role': 'assistant', 'content': '请告诉我具体安排。'}
    model = Capture()
    app = create_app(Settings(database_path=str(tmp_path/'anchors.db')), model)
    with TestClient(app) as client:
        cid = client.post('/api/conversations').json()['id']
        for day in [4, 5]:
            app.state.store.clock = lambda day=day: datetime(2026, 9, day, 1, tzinfo=timezone.utc)
            client.post(f'/api/conversations/{cid}/messages', json={'request_id': str(uuid4()), 'text': '把明天的会改到后天'})
    assert model.contexts[0]['relative_dates']['后天'] == '2026-09-06'
    assert model.contexts[1]['relative_dates']['后天'] == '2026-09-07'
    assert model.contexts[0]['relative_dates']['下周五'] == '2026-09-11'
