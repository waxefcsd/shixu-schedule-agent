"""Deterministic runtime boundaries, independent of model reasoning and domain SQL.

This ledger records facts about execution, never chain-of-thought, secrets or raw
user content. Inspecting a run cannot replay side effects.
"""
import hashlib
import json
from pathlib import Path
from time import perf_counter

from .store import DomainError, dumps

HARNESS_VERSION = 'schedule-harness/1'


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


# Capture the implementation when imported, matching the code actually loaded
# by this process even if files are subsequently edited before a restart.
IMPLEMENTATION_VERSION = fingerprint({name: (Path(__file__).parent / name).read_text(encoding='utf-8')
                                      for name in ['harness.py', 'agent.py', 'store.py', 'policy.py']})


def pack_history(history, max_chars, max_turns=6):
    """Evict WHOLE old turns, not arbitrary tool messages or fragments of JSON."""
    turns = []
    for message in history:
        if message['role'] == 'user':
            turns.append([])
        if turns:
            turns[-1].append({k: v for k, v in message.items()
                              if k in {'role', 'content', 'tool_calls', 'tool_call_id'}})
    # A killed process may leave an assistant tool batch without all results.
    # Supply explicit UNKNOWN outcomes; never rerun the old writes to fill gaps.
    for turn in turns:
        repaired = []
        index = 0
        while index < len(turn):
            message = turn[index]
            if message.get('tool_calls'):
                repaired.append(message)
                observed = {}
                index += 1
                while index < len(turn) and turn[index]['role'] == 'tool':
                    observed[turn[index].get('tool_call_id')] = turn[index]
                    index += 1
                for call in message['tool_calls']:
                    repaired.append(observed.get(call['id']) or {
                        'role': 'tool', 'tool_call_id': call['id'],
                        'content': dumps({'status': 'error', 'error_code': 'interrupted_unknown_outcome',
                                          'message': '进程中断，缺少工具回执。请重新读取数据库和待确认项，不得盲目重放写入。'})})
                continue
            if message['role'] != 'tool':
                repaired.append(message)
            index += 1
        turn[:] = repaired
    turns = turns[-max_turns:]
    while turns and len(dumps(turns)) > max_chars:
        turns.pop(0)
    return [message for turn in turns for message in turn]


class RunHarness:
    def __init__(self, store, rid, cid, settings, prompt, tools):
        self.store, self.rid, self.cid, self.settings = store, rid, cid, settings
        self.started = perf_counter()
        self.model_calls = self.tool_calls = 0
        self.usage = {'prompt_tokens': 0, 'completion_tokens': 0, 'reported_calls': 0}
        self.summary = {
            'request_id': rid, 'harness_version': HARNESS_VERSION,
            'prompt_version': fingerprint(prompt), 'tools_version': fingerprint(tools),
            'implementation_version': IMPLEMENTATION_VERSION,
            'model': settings.llm.model, 'limits': settings.agent.model_dump(),
            'state': 'running', 'started_at': store.clock().isoformat(),
        }
        with store.db(True) as db:
            db.execute('INSERT INTO runs VALUES (?,?,?)', (rid, cid, dumps(self.summary)))
        self.emit('run_started', {'harness_version': HARNESS_VERSION})

    def emit(self, kind, data):
        with self.store.db(True) as db:
            db.execute('INSERT INTO run_events(request_id,body) VALUES (?,?)',
                       (self.rid, dumps({'kind': kind, 'at': self.store.clock().isoformat(),
                                         'elapsed_ms': round((perf_counter() - self.started) * 1000), **data})))

    def check_context(self, messages):
        size = len(dumps(messages))
        if size > self.settings.agent.max_context_chars:
            raise DomainError('context_budget', '上下文超出本轮容量，请缩小查询范围或新建对话')
        self.emit('context_ready', {'characters': size, 'digest': fingerprint(messages)})

    def before_model(self, messages):
        if self.model_calls >= self.settings.agent.max_model_calls:
            raise DomainError('model_budget', '模型调用达到本轮上限')
        self.check_context(messages)
        self.model_calls += 1
        self.emit('model_started', {'model_call': self.model_calls})
        return perf_counter()

    def after_model(self, started, usage):
        if usage:
            for key in ['prompt_tokens', 'completion_tokens']:
                self.usage[key] += max(0, int(usage.get(key, 0)))
            self.usage['reported_calls'] += 1
        self.emit('model_finished', {'model_call': self.model_calls,
                                     'duration_ms': round((perf_counter() - started) * 1000),
                                     'usage_reported': bool(usage)})

    def before_tool(self, name, args):
        if self.tool_calls >= self.settings.agent.max_tool_calls:
            raise DomainError('tool_budget', '工具调用达到本轮上限')
        self.tool_calls += 1
        self.emit('tool_started', {'tool': name, 'arguments_digest': fingerprint(args), 'tool_call': self.tool_calls})
        return perf_counter()

    def check_write(self, oid):
        receipts = self.store.receipts(self.rid)
        if len(receipts) >= self.settings.agent.max_writes and not any(r['operation_id'] == oid for r in receipts):
            raise DomainError('write_budget', '本轮写入达到上限，已提交部分请以回执为准')

    def after_tool(self, name, started, result):
        evidence = {'tool': name, 'status': result['status'], 'error_code': result.get('error_code'),
                    'duration_ms': round((perf_counter() - started) * 1000)}
        data = result.get('data')
        if isinstance(data, dict):
            evidence.update({k: data[k] for k in ['operation_id', 'needs_confirmation', 'total', 'has_more'] if k in data})
        self.emit('tool_finished', evidence)
        return evidence

    def finish(self, reason, pending):
        receipts = self.store.receipts(self.rid)
        interrupted = reason != 'model_response'
        state = ('partial_completion' if receipts else 'interrupted') if interrupted else (
            'awaiting_choice' if pending and pending.get('options') else 'awaiting_confirmation' if pending else 'committed' if receipts else 'replied')
        self.summary.update({'state': state, 'stop_reason': reason,
                             'model_calls': self.model_calls, 'tool_calls': self.tool_calls,
                             'committed_operations': len(receipts), 'usage': self.usage,
                             'duration_ms': round((perf_counter() - self.started) * 1000),
                             'finished_at': self.store.clock().isoformat()})
        self.emit('run_finished', {'state': state, 'stop_reason': reason})
        with self.store.db(True) as db:
            db.execute('UPDATE runs SET body=? WHERE request_id=?', (dumps(self.summary), self.rid))
        return self.summary


def inspect_run(store, rid):
    with store.db() as db:
        row = db.execute('SELECT body FROM runs WHERE request_id=?', (rid,)).fetchone()
        if not row:
            return None
        events = [json.loads(r[0]) for r in db.execute('SELECT body FROM run_events WHERE request_id=? ORDER BY seq', (rid,))]
    return {'run': json.loads(row[0]), 'events': events, 'receipts': store.receipts(rid)}
