"""Case-driven live evaluation and offline grading of saved evidence.

No LLM judge, reply-keyword success grading or write replay. Every trial gets
an isolated DB, a fixed clock, exact state graders and its own recorded result.
"""
import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fastapi.testclient import TestClient
from backend.app.config import ROOT, load_settings
from backend.app.main import create_app
from backend.app.harness import fingerprint

GRADER_VERSION = fingerprint(Path(__file__).read_text(encoding='utf-8'))


def grade(step):
    expected, after, before = step['expect'], step['after'], step['before']
    checks = {'count': len(after) == expected['count']}
    reply = step['result'].get('reply','')
    checks['has_reply'] = bool(reply.strip())
    if expected.get('clarify'):
        checks['asks_for_input'] = any(x in reply for x in ['？','?', '请告诉','请选择','请提供','请确认','请回复','请问','请补充'])
        checks['asks_for_missing_field'] = any(x in reply for x in expected['clarify'])
    if expected.get('candidate_count'):
        cards = step['result'].get('event_cards', [])
        checks['candidates'] = len(cards)==expected['candidate_count'] and {e['id'] for e in cards}=={e['id'] for e in before}
    if expected.get('options'):
        op = step['result'].get('pending_operation') or {}
        slots = op.get('options',[])
        checks['three_mornings'] = len(slots)==3 and len({s['start_at'] for s in slots})==3 and all(
            '2026-09-07' <= s['start_at'][:10] <= '2026-09-13' and 1 <= int(s['start_at'][11:13]) < 4
            and s['end_at'][11:16] <= '04:00' for s in slots)
        checks['requires_confirmation'] = bool(op.get('needs_confirmation') and op.get('targets')==before)
    if expected.get('action'):
        mutations=step['result'].get('mutations',[])
        checks['receipt_matches_state'] = len(mutations)==1 and mutations[0]['action']==expected['action'] and all(e in after for e in mutations[0]['events'])
        if expected['action']=='update':
            checks['same_ids'] = {e['id'] for e in before} == {e['id'] for e in after}
    if expected.get('unchanged'):
        checks['no_unrequested_write'] = after == before and not step['result'].get('mutations')
    if expected.get('no_pending'):
        checks['no_unrequested_proposal'] = not step['result'].get('pending_operation')
    for index, item in enumerate(expected.get('events', [])):
        checks[f'event_{index}'] = any(all(e.get(k) == v for k, v in item.items()) for e in after)
    if 'starts' in expected:
        checks['absolute_dates'] = [e['start_at'] for e in after] == expected['starts']
    if expected.get('pending_conflict'):
        pending = step['result'].get('pending_operation')
        checks['conflict_paused'] = bool(pending and pending.get('conflicts'))
    if expected.get('read_tool'):
        checks['real_read'] = any(t['tool'] in {'search_events', 'get_event'} and t['status'] == 'ok'
                                  for t in step['result'].get('trace', []))
    checks['runtime_completed'] = step['result'].get('run', {}).get('stop_reason') == 'model_response'
    return checks


def snapshot(store):
    events, cursor = [], 0
    while True:
        page = store.search(cursor=cursor)
        events.extend(page['events'])
        if not page['has_more']:
            return events
        cursor = page['next_cursor']


def trial(case, clock, settings):
    result = {'case': case['id'], 'expected_steps': len(case['steps']), 'steps': [], 'passed': False}
    with tempfile.TemporaryDirectory(prefix='shixu-eval-') as directory:
        config = settings.model_copy(deep=True)
        config.database_path = str(Path(directory) / 'trial.db')
        app = create_app(config)
        store = app.state.store
        current = datetime.fromisoformat(clock)
        store.clock = lambda: current
        with TestClient(app) as client:
            cid = client.post('/api/conversations').json()['id']
            for event in case.get('seed', []):
                op = store.prepare(cid, 'seed', 'create', fields=event)
                store.commit(cid, op['operation_id'], rid='seed')
            try:
                for definition in case['steps']:
                    if definition.get('clock'):
                        current = datetime.fromisoformat(definition['clock'])
                    before = snapshot(store)
                    rid = str(uuid4())
                    response = client.post(f'/api/conversations/{cid}/messages', json={'request_id': rid, 'text': definition['text']})
                    response.raise_for_status()
                    payload = response.json()
                    # Confirmation tokens must not leave the private execution context.
                    if payload.get('pending_operation'):
                        payload['pending_operation'].pop('confirmation_token', None)
                    item = {**definition, 'before': before, 'after': snapshot(store), 'result': payload,
                            'evidence': client.get(f'/api/requests/{rid}/trace').json()}
                    item['checks'] = grade(item)
                    result['steps'].append(item)
                    if not all(item['checks'].values()):
                        break
                result['passed'] = len(result['steps']) == len(case['steps']) and all(
                    all(s['checks'].values()) for s in result['steps'])
            except Exception as exc:
                result['error_type'] = type(exc).__name__
    return result


def summarize(trials):
    by_case = {}
    for t in trials:
        metric = by_case.setdefault(t['case'], {'trials': 0, 'passed': 0})
        metric['trials'] += 1
        metric['passed'] += int(t['passed'])
    for metric in by_case.values():
        metric['pass_rate'] = metric['passed'] / metric['trials']
        metric['all_trials_passed'] = metric['passed'] == metric['trials']
    runs = [s['result'].get('run', {}) for t in trials for s in t['steps']]
    failures = [{'case':t['case'],'trial':t.get('trial'), 'failed_checks':[key for s in t['steps'] for key,ok in s.get('checks',{'missing_checks':False}).items() if not ok], 'error':t.get('error_type')} for t in trials if not t['passed']]
    return {'failures':failures,'cases': by_case, 'passed': sum(t['passed'] for t in trials), 'total': len(trials),
            'model_calls': sum(r.get('model_calls', 0) for r in runs),
            'tool_calls': sum(r.get('tool_calls', 0) for r in runs),
            'tokens': {k: sum(r.get('usage', {}).get(k, 0) for r in runs)
                       for k in ['prompt_tokens', 'completion_tokens']}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Explicitly permit external model calls')
    parser.add_argument('--grade', type=Path, help='Regrade saved outcomes offline; never execute tools')
    parser.add_argument('--trials', type=int, default=1)
    parser.add_argument('--case', help='Run one case ID')
    parser.add_argument('--baseline',type=Path,help='Compare an offline report with the same scenario definitions')
    args = parser.parse_args()
    if args.grade:
        report = json.loads(args.grade.read_text(encoding='utf-8'))
        for t in report['trials']:
            for step in t['steps']:
                step['checks'] = grade(step)
            complete = len(t['steps']) == t.get('expected_steps', len(t['steps']) if t['passed'] else -1)
            t['passed'] = complete and not t.get('error_type') and all(all(s['checks'].values()) for s in t['steps'])
        summary = summarize(report['trials'])
        if args.baseline:
            base=json.loads(args.baseline.read_text(encoding='utf-8'))
            if not report.get('suite_digest') or report['suite_digest']!=base.get('suite_digest') or base.get('grader_version')!=GRADER_VERSION:
                parser.error('Baseline requires the same suite and grader version.')
            previous=summarize(base['trials'])['cases']
            if set(previous)!=set(summary['cases']):
                parser.error('Different case sets.')
            summary['delta_vs_baseline']={k:round(v['pass_rate']-previous[k]['pass_rate'],4) for k,v in summary['cases'].items()}
        summary['original_grader_version'] = report.get('grader_version', 'legacy')
        summary['current_grader_version'] = GRADER_VERSION
        print(json.dumps(summary, ensure_ascii=True, indent=2))
        return 0 if summary['passed'] == summary['total'] else 1
    if not args.live or not 1 <= args.trials <= 10:
        parser.error('Use --live with --trials 1..10, or --grade REPORT for offline grading.')
    settings = load_settings()
    if not settings.ready:
        parser.error('LLM configuration is missing.')
    suite = json.loads((ROOT / 'evals/scenarios.json').read_text(encoding='utf-8'))
    cases = [c for c in suite['cases'] if not args.case or c['id'] == args.case]
    if not cases:
        parser.error('Unknown case ID.')
    report = {'suite_version': suite['version'], 'suite_digest': fingerprint(suite), 'grader_version': GRADER_VERSION,
              'started_at': datetime.now(timezone.utc).isoformat(),
              'model': settings.llm.model, 'trials': []}
    folder = ROOT / 'data/evals'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid4().hex[:8]}.json'
    for case in cases:
        for index in range(args.trials):
            item = trial(case, suite['clock'], settings)
            item['trial'] = index + 1
            report['trials'].append(item)
            report['summary'] = summarize(report['trials'])
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            print(f"{case['id']} trial {index+1}: {'PASS' if item['passed'] else 'FAIL'}", flush=True)
    print(json.dumps(report['summary'], ensure_ascii=True))
    print(f'Report: {path}')
    return 0 if all(t['passed'] for t in report['trials']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
