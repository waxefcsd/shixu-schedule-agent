"""Explicit opt-in live LLM check. Uses only synthetic data in a temporary database."""
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from backend.app.config import load_settings, ROOT
from backend.app.main import create_app


def main():
    settings = load_settings()
    if not settings.ready:
        raise SystemExit('Configure the LLM before running this live check.')
    report = []
    with tempfile.TemporaryDirectory() as directory:
        settings.database_path = str(Path(directory) / 'smoke.db')
        app = create_app(settings)
        store = app.state.store
        store.clock = lambda: datetime(2026, 9, 4, 1, tzinfo=timezone.utc)
        with TestClient(app) as client:
            cid = client.post('/api/conversations').json()['id']

            def send(text):
                response = client.post(f'/api/conversations/{cid}/messages', json={'request_id': str(uuid4()), 'text': text})
                response.raise_for_status()
                result = response.json()
                report.append({'input': text, 'reply': result['reply'], 'trace': result.get('trace'), 'mutations': result['mutations']})
                print(json.dumps({'turn':len(report), 'input':text, 'tools': result.get('trace'), 'writes':len(result['mutations'])}, ensure_ascii=True), flush=True)
                return result

            send('明天下午3点和老王在会议室A开项目会')
            assert store.search()['total'] == 1, 'create failed'
            send('明天下午5点和老王在会议室B开预算会')
            assert store.search()['total'] == 2, 'second create failed'
            result = send('和老王的会，把地点改成海底捞')
            assert not result['mutations'], 'ambiguous request wrote without clarification'
            result = send('第二个，也就是预算会，地点改成海底捞')
            events = store.search()['events']
            assert events[0]['location'] == '会议室A' and events[1]['location'] == '海底捞', 'wrong target updated'
            result = send('明天下午3点写周报')
            pending = store.pending(cid)
            assert store.search()['total'] == 2 and pending and pending['conflicts'], 'conflict not paused'
            client.post(f'/api/conversations/{cid}/operations/{pending["operation_id"]}/cancel', json={}).raise_for_status()
            result = send('取消明天所有安排')
            pending = store.pending(cid)
            assert pending and pending['action'] == 'delete_many' and len(pending['targets']) == 2, 'batch delete not prepared'
            response = client.post(f'/api/operations/{pending["operation_id"]}/confirm', json={'conversation_id': cid, 'confirmation_token': pending['confirmation_token']})
            response.raise_for_status()
            assert store.search()['total'] == 0, 'batch delete failed'

            # Missing time must be clarified instead of silently choosing a slot.
            cid = client.post('/api/conversations').json()['id']
            result = send('帮我安排明天下午开会')
            assert not result['mutations'] and store.search()['total'] == 0, 'missing time guessed'
            send('后天上午10点写周报')
            assert store.search()['events'][0]['start_at'] == '2026-09-06T02:00:00+00:00', 'relative date incorrect'
            result = send('把周报从上午10点挪到下午2点')
            assert store.search()['events'][0]['start_at'] == '2026-09-06T06:00:00+00:00', 'time update incorrect'
            result = send('我后天有什么安排')
            assert not result['mutations'] and any(t['tool']=='search_events' for t in result['trace']), 'query did not use real data'
            result = send('删掉后天下午2点写周报那条')
            assert store.search()['total'] == 0, 'single deletion failed'

            # Repeat the exact cross-day relative-time case described in the task.
            cid = client.post('/api/conversations').json()['id']
            send('明天下午3点做A')
            assert store.search()['events'][0]['start_at'] == '2026-09-05T07:00:00+00:00'
            store.clock = lambda: datetime(2026, 9, 5, 1, tzinfo=timezone.utc)
            result = send('今天下午3点做B')
            pending = store.pending(cid)
            assert not result['mutations'] and pending and pending['conflicts'] and store.search()['total']==1, 'cross-day conflict missed'
            client.post(f'/api/conversations/{cid}/operations/{pending["operation_id"]}/cancel', json={}).raise_for_status()
            result = send('今天下午我忙不忙？')
            assert not result['mutations'] and result['event_cards'], 'busy query failed'

            cid = client.post('/api/conversations').json()['id']
            send('下周五晚上7点和小李吃晚饭')
            dinner = store.search(participant='小李')['events']
            assert dinner[0]['start_at'] == '2026-09-11T11:00:00+00:00', 'next natural week incorrect'
            result = send('这周我和谁有约？')
            assert not result['mutations'] and any(t['tool']=='search_events' for t in result['trace'])
    path = ROOT / 'data' / 'live-smoke-report.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({'status': 'passed', 'model': settings.llm.model, 'turns': report}, ensure_ascii=False, indent=2), encoding='utf-8')
    print('PASS: 16 live turns including missing-time clarification, relative dates, rescheduling, queries, single/batch deletion and cross-day conflict. Production database unchanged.')


if __name__ == '__main__':
    main()
