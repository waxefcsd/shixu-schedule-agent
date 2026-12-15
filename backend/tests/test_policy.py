from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.policy import TurnPolicy
from backend.app.store import Store, DomainError
from scripts.eval_harness import grade


@pytest.fixture
def db(tmp_path):
    return Store(tmp_path/'work.db', lambda:datetime(2026,9,4,1,tzinfo=timezone.utc))


def seed(db,cid,day=5):
    op=db.prepare(cid,'seed','create',fields=dict(title='项目会',start_at=f'2026-09-{day:02d}T09:00:00+08:00'))
    return db.commit(cid,op['operation_id'],rid='seed')['events'][0]


def ref(e):
    return dict(id=e['id'],version=e['version'])


def test_cancel_after_commit_and_duplicate_confirm_are_truthful(db):
    cid=db.conversation()
    event=seed(db,cid)
    op=db.prepare(cid,'r','delete_many',[ref(event)])
    token=db.pending(cid)['confirmation_token']
    for _ in range(2):
        db.commit(cid,op['operation_id'],token=token)
    with pytest.raises(DomainError,match='无法取消'):
        db.cancel(cid,op['operation_id'])
    assert len(db.messages(cid))==1 and db.search()['total']==0
    restored=db.undo(cid,op['operation_id'])
    assert db.undo(cid,op['operation_id'])==restored
    assert db.get(event['id'])['version']==3


def test_bulk_restore_rolls_back_if_later_item_conflicts(db):
    cid=db.conversation()
    first,second=seed(db,cid),seed(db,cid,6)
    op=db.prepare(cid,'r','delete_many',[ref(first),ref(second)])
    db.commit(cid,op['operation_id'],token=db.pending(cid)['confirmation_token'])
    replacement=seed(db,cid,6)
    with pytest.raises(DomainError,match='未恢复'):
        db.undo(cid,op['operation_id'])
    assert db.search()['events']==[replacement]


def test_pagination_evidence_and_scope(db):
    cid=db.conversation()
    events=[seed(db,cid,d) for d in range(5,26)]
    policy=TurnPolicy(db,cid,'r',[],'Asia/Shanghai')
    query=dict(cursor=0,limit=20)
    policy.search(query)
    with pytest.raises(DomainError,match='所有页'):
        policy.authorize('prepare_change',dict(action='delete_many',targets=list(map(ref,events[:20]))))
    policy.search(dict(cursor=20,limit=20))
    policy.authorize('prepare_change',dict(action='delete_many',targets=list(map(ref,events))))
    with pytest.raises(DomainError,match='重新检索'):
        TurnPolicy(db,cid,'r2',[],'Asia/Shanghai').authorize('prepare_change',dict(action='delete',targets=[ref(events[0])]))


def test_slot_choice_rechecks_and_rotates_token(db):
    cid=db.conversation()
    old=seed(db,cid)
    policy=TurnPolicy(db,cid,'r',[old],'Asia/Shanghai')
    op=policy.propose([ref(old)],'2026-09-07','2026-09-11',9,12,3)
    oid=op['operation_id']
    token=db.pending(cid)['confirmation_token']
    with pytest.raises(DomainError,match='先选择'):
        db.commit(cid,oid,token=token)
    seed(db,db.conversation(),7)
    with pytest.raises(DomainError,match='不可用'):
        db.choose(cid,oid,token,0)
    choice=db.choose(cid,oid,token,1)
    assert db.get(old['id'])==old
    with pytest.raises(DomainError,match='凭证'):
        db.commit(cid,oid,token=token)
    seed(db,db.conversation(),8)
    with pytest.raises(DomainError,match='冲突情况'):
        db.commit(cid,oid,token=choice['confirmation_token'])
    assert db.get(old['id'])==old


def test_read_only_blocks_even_a_misbehaving_model(tmp_path):
    class Rogue:
        async def complete(self,messages):
            return dict(role='assistant',tool_calls=[dict(id='c',type='function',function=dict(
                name='prepare_change',arguments='{"action":"create","fields":{"title":"x","start_at":"2099-01-01T10:00:00+08:00"}}'))])
    with TestClient(create_app(Settings(database_path=str(tmp_path/'readonly.db')),Rogue())) as client:
        cid=client.post('/api/conversations').json()['id']
        result=client.post(f'/api/conversations/{cid}/messages',json=dict(text='只查日程',read_only=True,request_id=str(uuid4()))).json()
        assert result['trace'][0]['error_code']=='read_only'
        assert not result['pending_operation'] and not result['mutations']


def test_non_answer_cannot_pass_clarification():
    item=dict(before=[],after=[],expect=dict(count=0,unchanged=True,clarify=['几点','时间']),
              result=dict(reply='我帮不了你',run=dict(stop_reason='model_response')))
    assert not all(grade(item).values())
    item['result']['reply']='明天下午几点开始？'
    assert all(grade(item).values())


def test_confirm_mode_stops_autocommit_even_after_reload(tmp_path):
    import json

    class Model:
        async def complete(self, messages):
            if messages[-1]['role']=='user':
                name,args='prepare_change',dict(action='create',fields=dict(title='会议',start_at='2099-01-01T10:00:00+08:00'))
            else:
                result=json.loads(messages[-1]['content'])
                if result['status']=='error':
                    return dict(role='assistant',content='已添加会议。')
                name,args='commit_change',dict(operation_id=result['data']['operation_id'])
            return dict(role='assistant',tool_calls=[dict(id=name,type='function',function=dict(name=name,arguments=json.dumps(args)))])
    with TestClient(create_app(Settings(database_path=str(tmp_path/'confirm.db')),Model())) as client:
        cid=client.post('/api/conversations').json()['id']
        url=f'/api/conversations/{cid}/messages'
        body=dict(text='安排会议',request_id=str(uuid4()),confirm_writes=True)
        result=client.post(url,json=body).json()
        assert '已添加' not in result['reply'] and not result['mutations']
        assert client.post(url,json={**body,'confirm_writes':False}).status_code==409
        op=client.get('/api/conversations/'+cid).json()['pending_operation']
        assert op['needs_confirmation'] and client.get('/api/events').json()['total']==0
        assert client.post('/api/operations/'+op['operation_id']+'/confirm',json=dict(conversation_id=cid,confirmation_token=op['confirmation_token'])).is_success
        assert client.get('/api/events').json()['total']==1
