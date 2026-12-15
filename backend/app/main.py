import asyncio
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from contextlib import asynccontextmanager
from uuid import UUID
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import Agent
from .config import ROOT, load_settings
from .store import DomainError, Store, dumps
from .harness import inspect_run


class Message(BaseModel):
    request_id: UUID
    read_only: bool = False
    confirm_writes: bool = False
    preferred_window: Literal['any','morning','afternoon','evening'] = 'any'
    text: str = Field(min_length=1, max_length=8000)


class Confirm(BaseModel):
    conversation_id: UUID
    confirmation_token: str


class Choice(Confirm):
    index: int = Field(ge=0, le=2)


def create_app(settings=None, provider=None):
    settings = settings or load_settings()
    store = Store(settings.database_path)
    agent = Agent(store, settings, provider)
    locks = {}

    @asynccontextmanager
    async def lifespan(app):
        # A crashed process cannot safely replay a partially completed multi-step turn.
        with store.db(True) as db:
            for row in db.execute("SELECT id FROM requests WHERE status='running'").fetchall():
                response = {"reply": "服务重启中断了本轮操作。请检查操作回执及日程后发送新消息。", "mutations": store.receipts(row['id']), "event_cards": []}
                db.execute("UPDATE requests SET status='done',response=? WHERE id=?", (dumps(response), row['id']))
            for row in db.execute('SELECT request_id,body FROM runs').fetchall():
                run = json.loads(row['body'])
                if run['state'] == 'running':
                    count = len(store.receipts(row['request_id']))
                    run.update(state='partial_completion' if count else 'interrupted', committed_operations=count, stop_reason='process_restart')
                    db.execute('UPDATE runs SET body=? WHERE request_id=?', (dumps(run), row['request_id']))
                    db.execute('INSERT INTO run_events(request_id,body) VALUES (?,?)',
                               (row['request_id'], dumps({'kind': 'process_restart', 'at': store.clock().isoformat()})))
        yield

    app = FastAPI(title="时序 Schedule Agent", lifespan=lifespan)
    app.state.store = store

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=409, content={"detail": exc.message, "error_code": exc.code})

    def require(cid):
        if not store.exists(cid):
            raise HTTPException(404, "会话不存在，请新建会话")

    @app.get("/api/health")
    def health():
        return {"status": "ok", "llm_configured": settings.ready, "timezone": settings.timezone}

    @app.post("/api/conversations")
    def conversation():
        return {"id": store.conversation()}

    @app.get("/api/conversations/{cid}")
    def history(cid: str):
        require(cid)
        with store.db() as db:
            active = db.execute("SELECT id FROM requests WHERE conversation_id=? AND status='running'",(cid,)).fetchone()
        return {"running":active[0] if active else None, "undoable":store.undoable(cid), "messages": [{"role": m['role'], "content": m['content'], "cards": m.get('event_cards', []), "trace": m.get('trace', []), "run": m.get('run')}
                             for m in store.messages(cid) if m["role"] in {"user", "assistant"} and m.get("content") and not m.get("tool_calls")],
                "pending_operation": store.pending(cid)}

    @app.get("/api/events")
    def events(start_at: str | None = None, end_at: str | None = None, day: str | None = None, cursor: int = Query(0, ge=0)):
        try:
            if day:
                start = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=ZoneInfo(settings.timezone))
                start_at, end_at = start.isoformat(), (start + timedelta(days=1)).isoformat()
            return store.search(start_at=start_at, end_at=end_at, cursor=cursor)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.get("/api/requests/{rid}")
    def request_status(rid: str):
        with store.db() as db:
            row = db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
        if not row:
            raise HTTPException(404, "请求不存在")
        return {"status": row["status"], "response": json.loads(row["response"]) if row["response"] else None}

    @app.get('/api/requests/{rid}/trace')
    def run_trace(rid: str):
        result = inspect_run(store, rid)
        if result is None:
            raise HTTPException(404, '执行记录不存在')
        return result

    @app.post("/api/conversations/{cid}/messages")
    async def message(cid: str, body: Message):
        require(cid)
        rid = str(body.request_id)
        identity = dumps(body.model_dump(exclude={"request_id"}))
        if not body.text.strip():
            raise HTTPException(422, "请输入日程需求")
        lock = locks.setdefault(cid, asyncio.Lock())
        # No await between lookup and acquire: serializes within this single-worker app.
        if lock.locked():
            raise HTTPException(409, "当前会话正在处理消息")
        async with lock:
            with store.db(True) as db:
                old = db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
                if old:
                    legacy = (not body.read_only and not body.confirm_writes and body.preferred_window=='any' and old["input"]==body.text)
                    if old["conversation_id"] != cid or (old["input"] != identity and not legacy):
                        raise HTTPException(409, "request_id已被不同输入使用")
                    if old["response"]:
                        return json.loads(old["response"])
                    raise HTTPException(409, "请求正在处理，请查询状态")
                if not settings.ready and provider is None:
                    raise HTTPException(503, "尚未配置 LLM。请设置 LLM_API_KEY、LLM_MODEL，可选 LLM_ENDPOINT，然后重启后端。")
                db.execute("INSERT INTO requests VALUES (?,?,?,'running',NULL)", (rid, cid, identity))
            try:
                result = await agent.run(cid, rid, body.text, body.read_only, body.confirm_writes, body.preferred_window)
            except Exception:
                # Recover receipts even on an unexpected provider/storage error; never expose secrets.
                result = {"reply": "本轮处理异常。请先核对日程与操作回执，再发送新消息。", "event_cards": [],
                          "mutations": store.receipts(rid), "pending_operation": store.pending(cid)}
            with store.db(True) as db:
                db.execute("UPDATE requests SET status='done',response=? WHERE id=?", (dumps(result), rid))
            return result

    @app.post("/api/operations/{oid}/confirm")
    async def confirm(oid: str, body: Confirm):
        cid = str(body.conversation_id)
        require(cid)
        lock = locks.setdefault(cid, asyncio.Lock())
        if lock.locked():
            raise HTTPException(409, "请等待当前消息处理完成")
        async with lock:
            result = store.commit(cid, oid, token=body.confirmation_token)
            reply = store.confirmation_text(result)
            return {"reply": reply, "mutations": [result], "pending_operation": store.pending(cid)}

    @app.post("/api/conversations/{cid}/operations/{oid}/cancel")
    async def cancel(cid: str, oid: str):
        require(cid)
        lock = locks.setdefault(cid, asyncio.Lock())
        if lock.locked():
            raise HTTPException(409, "请等待当前消息处理完成")
        async with lock:
            store.cancel(cid, oid)
        return {"status":"cancelled"}

    @app.post('/api/operations/{oid}/choose')
    async def choose(oid: str, body: Choice):
        cid = str(body.conversation_id)
        require(cid)
        if locks.setdefault(cid, asyncio.Lock()).locked():
            raise HTTPException(409, '请等待本轮结束')
        return store.choose(cid,oid,body.confirmation_token,body.index)

    @app.post('/api/conversations/{cid}/operations/{oid}/undo')
    async def undo(cid: str,oid: str):
        require(cid)
        if locks.setdefault(cid, asyncio.Lock()).locked() or store.pending(cid):
            raise HTTPException(409, '请先结束当前操作')
        return store.undo(cid,oid)

    @app.get('/api/conversations/{cid}/undoable')
    def undoable(cid: str):
        require(cid)
        return store.undoable(cid)

    dist = ROOT / "frontend" / "dist"
    if dist.exists():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")

    @app.get("/")
    def index():
        if (dist / "index.html").exists():
            return FileResponse(dist / "index.html")
        return {"message": "后端已启动；请先构建frontend，或使用Vite开发服务器。"}

    return app


app = create_app()
