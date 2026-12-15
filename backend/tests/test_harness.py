import asyncio
import json
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.app.config import Settings, AgentConfig
from backend.app.harness import pack_history, RunHarness
from backend.app.agent import PROMPT, TOOLS
from backend.app.main import create_app
from scripts.eval_harness import grade, summarize


def call(name, args, number=1):
    return {'role': 'assistant', 'tool_calls': [{'id': f'c{number}', 'type': 'function',
            'function': {'name': name, 'arguments': json.dumps(args)}}]}


def execute(tmp_path, provider, limits=None, text='测试请求'):
    app = create_app(Settings(database_path=str(tmp_path/'harness.db'), agent=limits or AgentConfig()), provider)
    with TestClient(app) as client:
        cid = client.post('/api/conversations').json()['id']
        rid = str(uuid4())
        response = client.post(f'/api/conversations/{cid}/messages', json={'request_id': rid, 'text': text})
        assert response.status_code == 200
        result = response.json()
        evidence = client.get(f'/api/requests/{rid}/trace').json()
        events = client.get('/api/events').json()
    return result, evidence, events


def test_model_loop_is_bounded_and_audited_without_raw_content(tmp_path):
    class Loop:
        async def complete(self, messages):
            return call('search_events', {})
    result, evidence, events = execute(tmp_path, Loop(), AgentConfig(max_model_calls=2), 'PRIVATE_SENTINEL')
    assert result['run']['stop_reason'] == 'model_budget'
    assert result['run']['model_calls'] == 2
    assert events['total'] == 0
    assert evidence['events'][-1]['kind'] == 'run_finished'
    assert 'PRIVATE_SENTINEL' not in json.dumps(evidence)


def test_unregistered_tool_never_executes_and_repeated_error_stops(tmp_path):
    class Rogue:
        async def complete(self, messages):
            return call('execute_sql', {'sql': 'delete from events'})
    result, evidence, events = execute(tmp_path, Rogue())
    assert result['run']['stop_reason'] == 'repeated_error'
    assert events['total'] == 0
    assert all(t['error_code'] == 'unknown_tool' for t in result['trace'])


def test_tool_batch_over_budget_is_rejected_before_any_effect(tmp_path):
    class Batch:
        async def complete(self, messages):
            message = call('search_events', {})
            message['tool_calls'] += call('search_events', {}, 2)['tool_calls']
            return message
    result, evidence, events = execute(tmp_path, Batch(), AgentConfig(max_tool_calls=1))
    assert result['run']['stop_reason'] == 'tool_budget'
    assert result['run']['tool_calls'] == 0
    assert events['total'] == 0


def test_context_limit_fails_before_provider_and_preserves_zero_writes(tmp_path):
    class Never:
        async def complete(self, messages):
            raise AssertionError('provider must not be called')
    result, evidence, events = execute(tmp_path, Never(), AgentConfig(max_context_chars=4000), text='长消息'*2000)
    assert result['run']['stop_reason'] == 'context_budget'
    assert result['run']['model_calls'] == 0
    assert events['total'] == 0


def test_timeout_records_explicit_stop_and_no_success(tmp_path):
    class Slow:
        async def complete(self, messages):
            await asyncio.sleep(1)
            return {'role': 'assistant', 'content': '不应运行到这里'}
    result, evidence, events = execute(tmp_path, Slow(), AgentConfig(turn_timeout_seconds=.02))
    assert result['run']['stop_reason'] == 'turn_timeout'
    assert result['run']['state'] == 'interrupted'
    assert not result['mutations'] and events['total'] == 0


def test_write_budget_keeps_first_receipt_and_blocks_second_commit(tmp_path):
    class Writes:
        step = 0
        async def complete(self, messages):
            self.step += 1
            if self.step in [1, 3]:
                return call('prepare_change', {'action': 'create', 'fields': {
                    'title': str(self.step), 'start_at': f'2099-01-0{self.step}T15:00:00+08:00'}}, self.step)
            op = json.loads(messages[-1]['content'])['data']['operation_id']
            return call('commit_change', {'operation_id': op}, self.step)
    result, evidence, events = execute(tmp_path, Writes(), AgentConfig(max_writes=1))
    assert result['run']['stop_reason'] == 'write_budget'
    assert result['run']['state'] == 'partial_completion'
    assert len(result['mutations']) == 1 and events['total'] == 1
    assert evidence['receipts'] == result['mutations']


def test_interrupted_history_gets_unknown_result_without_replaying_write():
    history = [{'role': 'user', 'content': '安排开会'}, call('commit_change', {'operation_id': 'old'})]
    repaired = pack_history(history, 10000)
    assert repaired[-1]['role'] == 'tool'
    assert json.loads(repaired[-1]['content'])['error_code'] == 'interrupted_unknown_outcome'
    assert repaired[-1]['tool_call_id'] == 'c1'


def test_state_grader_rejects_claimed_success_and_aggregates_all_failures():
    item = {'expect': {'count': 1}, 'before': [], 'after': [],
            'result': {'reply': '已成功添加！', 'run': {'stop_reason': 'model_response'}}}
    assert grade(item)['count'] is False
    result = summarize([{'case': 'create', 'passed': False, 'steps': [item]},
                        {'case': 'create', 'passed': True, 'steps': [item]}])
    assert result['cases']['create']['pass_rate'] == .5
    assert result['cases']['create']['all_trials_passed'] is False


def test_restart_recovers_committed_receipt_and_never_replays_old_write(tmp_path):
    class Verify:
        async def complete(self, messages):
            tool_results = [json.loads(m['content']) for m in messages if m['role'] == 'tool']
            assert any(r.get('error_code') == 'interrupted_unknown_outcome' for r in tool_results)
            return {'role': 'assistant', 'content': '已核对数据库，原安排仍然存在。'}
    settings = Settings(database_path=str(tmp_path/'recovery.db'))
    app = create_app(settings, Verify())
    store = app.state.store
    cid, rid = store.conversation(), str(uuid4())
    with store.db(True) as db:
        db.execute("INSERT INTO requests VALUES (?,?,?,'running',NULL)", (rid,cid,'安排会议'))
    RunHarness(store, rid, cid, settings, PROMPT, TOOLS)
    store.append(cid, {'role': 'user', 'content': '安排会议'})
    op = store.prepare(cid, rid, 'create', fields={'title':'原会议','start_at':'2099-01-01T15:00:00+08:00'})
    store.append(cid, call('commit_change', {'operation_id':op['operation_id']}))
    store.commit(cid, op['operation_id'], rid=rid)
    # Crash point: effect committed, but tool response/run finish never persisted.
    with TestClient(create_app(settings, Verify())) as client:
        recovered = client.get('/api/requests/'+rid).json()
        assert recovered['status'] == 'done' and len(recovered['response']['mutations']) == 1
        evidence = client.get('/api/requests/'+rid+'/trace').json()
        assert evidence['run']['stop_reason'] == 'process_restart'
        followup = client.post(f'/api/conversations/{cid}/messages', json={'request_id':str(uuid4()),'text':'继续核对'})
        assert followup.json()['run']['stop_reason'] == 'model_response'
        assert client.get('/api/events').json()['total'] == 1


def test_human_confirmation_is_recorded_separately_from_model_stop(tmp_path):
    class Deleter:
        step=0
        async def complete(self, messages):
            self.step+=1
            if self.step==1:
                return call('search_events',{})
            if self.step==2:
                event=json.loads(messages[-1]['content'])['data']['events'][0]
                return call('prepare_change',{'action':'delete_many','targets':[{'id':event['id'],'version':event['version']}]},2)
            return {'role':'assistant','content':'请核对卡片后确认删除。'}
    app=create_app(Settings(database_path=str(tmp_path/'decision.db')),Deleter())
    with TestClient(app) as client:
        cid=client.post('/api/conversations').json()['id']
        store=app.state.store
        op=store.prepare(cid,'seed','create',fields={'title':'会议','start_at':'2099-01-01T15:00:00+08:00'})
        store.commit(cid,op['operation_id'],rid='seed')
        rid=str(uuid4())
        result=client.post(f'/api/conversations/{cid}/messages',json={'request_id':rid,'text':'删除全部会议'}).json()
        assert result['run']['state']=='awaiting_confirmation'
        pending=result['pending_operation']
        confirmed=client.post(f"/api/operations/{pending['operation_id']}/confirm",json={'conversation_id':cid,'confirmation_token':pending['confirmation_token']})
        assert confirmed.status_code==200
        evidence=client.get(f'/api/requests/{rid}/trace').json()
        assert evidence['events'][-1]['kind']=='user_confirmed'
        assert evidence['run']['state']=='awaiting_confirmation'
        assert evidence['receipts'][0]['action']=='delete_many'
        assert client.get('/api/events').json()['total']==0
