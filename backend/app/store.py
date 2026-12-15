"""SQLite operations: all writes use exact snapshots, versions and one transaction."""
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


def uid():
    return str(uuid4())


def dumps(value):
    return json.dumps(value, ensure_ascii=False)


def instant(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("时间必须包含时区偏移，例如 +08:00")
    return dt.astimezone(timezone.utc).isoformat()


class DomainError(Exception):
    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(message)


class EventFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    start_at: str
    end_at: str | None = None
    participants: list[str] = Field(default_factory=list, max_length=30)
    location: str = Field(default="", max_length=500)
    notes: str = Field(default="", max_length=2000)


class Store:
    def __init__(self, path, clock=None):
        self.path = str(path)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS events (
                id TEXT PRIMARY KEY, version INTEGER NOT NULL, start_at TEXT NOT NULL,
                end_at TEXT NOT NULL, body TEXT NOT NULL, deleted_at TEXT
            );
            CREATE INDEX IF NOT EXISTS events_start ON events(start_at, end_at);
            CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, created_at TEXT);
            CREATE TABLE IF NOT EXISTS messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, conversation_id TEXT NOT NULL,
                body TEXT NOT NULL, FOREIGN KEY(conversation_id) REFERENCES conversations(id)
            );
            CREATE TABLE IF NOT EXISTS operations (
                id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, request_id TEXT NOT NULL,
                body TEXT NOT NULL, token TEXT NOT NULL, expires_at TEXT NOT NULL,
                status TEXT NOT NULL, result TEXT
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, input TEXT NOT NULL,
                status TEXT NOT NULL, response TEXT
            );
            CREATE TABLE IF NOT EXISTS reversals (
                operation_id TEXT PRIMARY KEY REFERENCES operations(id), result TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS runs (
                request_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, body TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS run_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL, body TEXT NOT NULL,
                FOREIGN KEY(request_id) REFERENCES runs(request_id)
            );
            """)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def conversation(self):
        cid = uid()
        with self.db(True) as db:
            db.execute("INSERT INTO conversations VALUES (?,?)", (cid, self.clock().isoformat()))
        return cid

    def exists(self, cid):
        with self.db() as db:
            return bool(db.execute("SELECT 1 FROM conversations WHERE id=?", (cid,)).fetchone())

    def messages(self, cid):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute(
                "SELECT body FROM messages WHERE conversation_id=? ORDER BY seq", (cid,))]

    def append(self, cid, message):
        with self.db(True) as db:
            db.execute("INSERT INTO messages(conversation_id,body) VALUES (?,?)", (cid, dumps(message)))

    @staticmethod
    def event(row):
        return {**json.loads(row["body"]), "id": row["id"], "version": row["version"]}

    def get(self, event_id, db=None):
        if db is None:
            with self.db() as conn:
                return self.get(event_id, conn)
        row = db.execute("SELECT * FROM events WHERE id=? AND deleted_at IS NULL", (event_id,)).fetchone()
        if row is None:
            raise DomainError("not_found", "日程不存在或已删除")
        return self.event(row)

    def search(self, start_at=None, end_at=None, keyword=None, participant=None, cursor=0, limit=20):
        clauses, args = ["deleted_at IS NULL"], []
        if start_at:
            clauses.append("end_at > ?")
            args.append(instant(start_at))
        if end_at:
            clauses.append("start_at < ?")
            args.append(instant(end_at))
        if not 1 <= limit <= 20 or cursor < 0:
            raise ValueError("limit须为1–20，cursor不能为负")
        with self.db() as db:
            rows = db.execute("SELECT * FROM events WHERE " + " AND ".join(clauses) + " ORDER BY start_at,id", args)
            # Literal substring matching prevents SQL wildcard ambiguity.
            events = [self.event(r) for r in rows]
        if keyword:
            events = [e for e in events if keyword.casefold() in ' '.join([e['title'],e['location'],e['notes'],*e['participants']]).casefold()]
        if participant:
            events = [e for e in events if any(participant in p for p in e["participants"])]
        return {"events": events[cursor:cursor + limit], "total": len(events),
                "has_more": cursor + limit < len(events), "next_cursor": cursor + limit}

    def conflicts(self, db, event):
        rows = db.execute("SELECT * FROM events WHERE deleted_at IS NULL AND id != ? AND start_at < ? AND end_at > ? ORDER BY start_at,id",
                          (event["id"], event["end_at"], event["start_at"]))
        return [self.event(r) for r in rows]

    def prepare(self, cid, rid, action, targets=None, fields=None, *, options=None, confirm=False):
        if action not in {"create", "update", "delete", "delete_many"}:
            raise ValueError("不支持的action")
        targets = targets or []
        if (action == "create" and targets) or (action != "create" and not targets):
            raise ValueError("目标条目数量不正确")
        if action in {"update", "delete"} and len(targets) != 1:
            raise ValueError("修改或单条删除只能选择一条")
        if len({t['id'] for t in targets}) != len(targets):
            raise ValueError("目标不能重复")
        with self.db(True) as db:
            active = db.execute("SELECT body FROM operations WHERE conversation_id=? AND status='prepared' AND expires_at>?", (cid,self.clock().isoformat())).fetchone()
            if active and any(json.loads(active[0]).get(key) for key in ('options','selected')):
                raise DomainError('choice_pending','请先在卡片选择改期时间或取消本次方案')
            old = [self.get(t["id"], db) for t in targets]
            if any(e["version"] != t["version"] for e, t in zip(old, targets)):
                raise DomainError("stale_target", "日程已变化，请重新检索")
            proposed, conflicts = None, []
            if action in {"create", "update"}:
                data = ({k: v for k, v in old[0].items() if k in EventFields.model_fields} if old else {})
                data.update(fields or {})
                # Moving only the start preserves original duration.
                if old and fields and "start_at" in fields and "end_at" not in fields:
                    duration = datetime.fromisoformat(old[0]["end_at"]) - datetime.fromisoformat(old[0]["start_at"])
                    data["end_at"] = (datetime.fromisoformat(instant(data["start_at"])) + duration).isoformat()
                data = EventFields.model_validate(data).model_dump()
                data["title"] = data["title"].strip()
                if not data["title"]:
                    raise ValueError("标题不能为空")
                data["start_at"] = instant(data["start_at"])
                default_duration = not data["end_at"]
                data["end_at"] = instant(data["end_at"]) if data["end_at"] else (datetime.fromisoformat(data["start_at"]) + timedelta(hours=1)).isoformat()
                if data["end_at"] <= data["start_at"]:
                    raise ValueError("结束时间必须晚于开始时间")
                proposed = {**data, "id": old[0]["id"] if old else uid(), "version": old[0]["version"] + 1 if old else 1,
                            "default_duration": default_duration}
                conflicts = self.conflicts(db, proposed)
            historical = bool(proposed and proposed["start_at"] < self.clock().isoformat())
            op = {"action": action, "targets": old, "proposed": proposed, "conflicts": conflicts,
                  "needs_confirmation": bool(confirm or options or conflicts or historical or action == "delete_many"),
                  "historical": historical}
            if options:
                op.update(options=options, proposed=None, conflicts=[], historical=False)
            oid, token = uid(), secrets.token_urlsafe(32)
            db.execute("UPDATE operations SET status='superseded' WHERE conversation_id=? AND status='prepared'", (cid,))
            db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?,?,NULL)",
                       (oid, cid, rid, dumps(op), token, (self.clock() + timedelta(minutes=10)).isoformat(), "prepared"))
            return {**op, "operation_id": oid}

    def pending(self, cid):
        with self.db() as db:
            row = db.execute("SELECT * FROM operations WHERE conversation_id=? AND status='prepared' AND expires_at > ? ORDER BY rowid DESC LIMIT 1",
                             (cid, self.clock().isoformat())).fetchone()
            if not row:
                return None
            body = json.loads(row["body"])
            return {**body, "operation_id": row["id"], "confirmation_token": row["token"], "expires_at":row["expires_at"]}

    def decision(self, db, row, kind, reply):
        # The user-facing message, audit entry and business mutation share a commit.
        if db.execute('SELECT 1 FROM runs WHERE request_id=?',(row['request_id'],)).fetchone():
            db.execute('INSERT INTO run_events(request_id,body) VALUES (?,?)',
                       (row['request_id'], dumps(dict(kind=kind, operation_id=row['id'], at=self.clock().isoformat()))))
        db.execute('INSERT INTO messages(conversation_id,body) VALUES (?,?)',
                   (row['conversation_id'], dumps(dict(role='assistant',content=reply))))

    def cancel(self, cid, oid):
        with self.db(True) as db:
            row = db.execute('SELECT * FROM operations WHERE id=? AND conversation_id=?',(oid,cid)).fetchone()
            if not row or row['status'] != 'prepared' or row['expires_at'] <= self.clock().isoformat():
                raise DomainError('not_pending','操作已执行、已失效或不存在，无法取消。请核对当前日程。')
            db.execute("UPDATE operations SET status='cancelled' WHERE id=?", (oid,))
            self.decision(db,row,'user_cancelled','已取消待确认操作，日程未改变。')

    def choose(self, cid, oid, token, index):
        with self.db(True) as db:
            row = db.execute("SELECT * FROM operations WHERE id=? AND conversation_id=? AND status='prepared'",(oid,cid)).fetchone()
            if not row or row['expires_at'] <= self.clock().isoformat() or not secrets.compare_digest(token.encode(),row['token'].encode()):
                raise DomainError('expired','方案已失效，请重新查询')
            op = json.loads(row['body'])
            if not 0 <= index < len(op.get('options', [])):
                raise DomainError('invalid_option','请选择卡片上的时间')
            old = op['targets'][0]
            if self.get(old['id'],db)['version'] != old['version']:
                raise DomainError('stale_target','原日程已更改，请重新查询')
            proposed = {**old, **op.pop('options')[index], 'version':old['version']+1}
            if proposed['start_at'] <= self.clock().isoformat() or self.conflicts(db,proposed):
                raise DomainError('slot_taken','该时间已不可用，请选择其他时段')
            op['proposed'] = proposed
            op['selected'] = True
            db.execute('UPDATE operations SET body=?,token=? WHERE id=?',(dumps(op),secrets.token_urlsafe(32),oid))
            self.decision(db,row,'slot_selected','已选定时段，等待确认改期。')
        return self.pending(cid)

    def commit(self, cid, oid, rid=None, token=None):
        with self.db(True) as db:
            row = db.execute("SELECT * FROM operations WHERE id=? AND conversation_id=?", (oid, cid)).fetchone()
            if not row:
                raise DomainError("not_found", "操作不存在")
            if token is not None and not secrets.compare_digest(token.encode(), row['token'].encode()):
                raise DomainError("invalid_token", "确认凭证无效")
            if row["status"] == "committed":
                return json.loads(row["result"])
            if row["status"] != "prepared" or row["expires_at"] <= self.clock().isoformat():
                raise DomainError("expired", "操作已失效，请重新准备")
            op = json.loads(row["body"])
            if op.get('options'):
                raise DomainError('choice_required','请先选择改期时段')
            if op.get('selected') and op['proposed']['start_at'] <= self.clock().isoformat():
                raise DomainError('expired','时段已过，请重新选取')
            if op["needs_confirmation"] and not (token and secrets.compare_digest(token, row["token"])):
                raise DomainError("confirmation_required", "请用户在操作卡片上确认；模型不能代为确认")
            if token is None and row["request_id"] != rid:
                raise DomainError("confirmation_required", "旧轮次操作不能自动提交，请重新准备")
            for old in op["targets"]:
                if self.get(old["id"], db)["version"] != old["version"]:
                    raise DomainError("stale_target", "日程已变化，请重新检索并准备")
            proposed = op["proposed"]
            if proposed:
                actual = self.conflicts(db, proposed)
                signature = lambda items: {(e["id"], e["version"]) for e in items}
                if signature(actual) != signature(op["conflicts"]):
                    raise DomainError("needs_reconfirm", "冲突情况已变化，请重新准备并确认")
                proposed["overlap_allowed"] = bool(actual)
                db.execute("INSERT INTO events(id,version,start_at,end_at,body) VALUES (?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET version=excluded.version,start_at=excluded.start_at,end_at=excluded.end_at,body=excluded.body",
                           (proposed["id"], proposed["version"], proposed["start_at"], proposed["end_at"], dumps(proposed)))
            else:
                for old in op["targets"]:
                    db.execute("UPDATE events SET deleted_at=?,version=version+1 WHERE id=?", (self.clock().isoformat(), old["id"]))
            result = {"action": op["action"], "events": [proposed] if proposed else op["targets"], "operation_id": oid}
            db.execute("UPDATE operations SET status='committed',result=? WHERE id=?", (dumps(result), oid))
            if token is not None:
                self.decision(db,row,'user_confirmed',self.confirmation_text(result))
            return result

    @staticmethod
    def confirmation_text(result):
        label = {'delete':'已删除','delete_many':'已删除','create':'已添加','update':'已修改'}[result['action']]
        return label + '：' + '、'.join(e['title'] for e in result['events'])

    def undoable(self, cid):
        with self.db() as db:
            row = db.execute("""SELECT o.* FROM operations o LEFT JOIN reversals r ON o.id=r.operation_id
                WHERE conversation_id=? AND status='committed' AND r.operation_id IS NULL
                AND json_extract(body,'$.action') IN ('update','delete','delete_many')
                ORDER BY o.rowid DESC LIMIT 1""",(cid,)).fetchone()
            if row:
                op=json.loads(row['body'])
                return dict(operation_id=row['id'],action=op['action'],targets=op['targets'])

    def undo(self,cid,oid):
        with self.db(True) as db:
            row=db.execute("SELECT * FROM operations WHERE id=? AND conversation_id=? AND status='committed'",(oid,cid)).fetchone()
            if not row:
                raise DomainError('not_found','找不到可撤销的操作')
            replay=db.execute('SELECT result FROM reversals WHERE operation_id=?',(oid,)).fetchone()
            if replay:
                return json.loads(replay[0])
            op=json.loads(row['body'])
            if op['action']=='create':
                raise DomainError('unsupported','新增日程请通过删除操作移除')
            restored=[]
            for old in op['targets']:
                current=db.execute('SELECT * FROM events WHERE id=?',(old['id'],)).fetchone()
                if not current or current['version']!=old['version']+1 or bool(current['deleted_at'])!=(op['action']!='update'):
                    raise DomainError('stale_target','日程已有后续修改，无法覆盖')
                if self.conflicts(db,old):
                    raise DomainError('restore_conflict','原时间已有其他安排，未恢复任何日程')
                event={**old,'version':current['version']+1}
                restored.append(event)
                db.execute('UPDATE events SET deleted_at=NULL,start_at=?,end_at=?,version=?,body=? WHERE id=?',
                           (event['start_at'],event['end_at'],event['version'],dumps(event),event['id']))
            result=dict(reply='已恢复原日程：'+'、'.join(e['title'] for e in restored),events=restored)
            db.execute('INSERT INTO reversals VALUES (?,?)',(oid,dumps(result)))
            self.decision(db,row,'user_undid',result['reply'])
            return result

    def receipts(self, rid):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT result FROM operations WHERE request_id=? AND status='committed'", (rid,))]

    def free_slots(self, start_at, end_at, duration_minutes=60, limit=3):
        start, end = datetime.fromisoformat(instant(start_at)), datetime.fromisoformat(instant(end_at))
        if not 1 <= duration_minutes <= 1440 or not 1 <= limit <= 10 or end <= start or end - start > timedelta(days=31):
            raise ValueError("空闲检索范围须在31天以内，时长1–1440分钟")
        result = []
        with self.db() as db:
            while start + timedelta(minutes=duration_minutes) <= end and len(result) < limit:
                item = {"id": "", "start_at": start.isoformat(), "end_at": (start + timedelta(minutes=duration_minutes)).isoformat()}
                if not self.conflicts(db, item):
                    result.append(item)
                start += timedelta(minutes=30)
        return result
