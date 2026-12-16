from app.agent import decisions
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Lock
from collections import defaultdict
from typing import Literal
import os, json, time, secrets
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, Field, ConfigDict
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from app.db.store import DB
from app.db.seed import seed
from app.db.open_data import install
from app.model import MODEL_ID
from app.domain.service import Denied, uid
from app.agent.shop import service, graph_for
from app.domain import items, memory, preferences, extraction, episodes, procedures

db = DB()
test = os.getenv("SHOP_TEST") == "1"
locks = defaultdict(Lock)


@asynccontextmanager
async def lifespan(app):
    db.migrate()
    seed(db)
    install(db.url, history=not test)
    with db.tx() as q:
        memory.setup(q)
        preferences.setup(q)
        episodes.setup(q)
        decisions.setup(q)
        q(
            "CREATE TABLE IF NOT EXISTS browser_sessions(token TEXT PRIMARY KEY,user_id TEXT NOT NULL)"
        )
        q(
            "CREATE TABLE IF NOT EXISTS dialogue(seq BIGSERIAL PRIMARY KEY,tid TEXT REFERENCES threads(id), mid TEXT, body TEXT, UNIQUE(tid,mid))"
        )
        q(
            "CREATE TABLE IF NOT EXISTS thread_titles(seq BIGSERIAL PRIMARY KEY,tid TEXT UNIQUE REFERENCES threads(id), title TEXT)"
        )
    with PostgresSaver.from_conn_string(db.url) as saver:
        saver.setup()
        from app.domain.hybrid import create_index

        app.state.kb = create_index(db, test)
        os.environ["SHOP_RAG_TOKEN"] = secrets.token_urlsafe(32)
        os.environ.setdefault(
            "SHOP_WEB_PORT",
            "8793" if test and ":55440/" in db.url else "8792" if test else "8791",
        )
        try:
            yield
        finally:
            app.state.kb.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.middleware("http")
async def local(request: Request, call_next):
    if request.method == "POST" and (
        request.headers.get("x-shop") != "local"
        or request.headers.get("origin")
        not in [None, "http://" + request.headers["host"]]
    ):
        return JSONResponse({"detail": "本机请求校验失败"}, status_code=403)
    res = await call_next(request)
    res.headers["Cache-Control"] = "no-store"
    res.headers["X-Frame-Options"] = "DENY"
    return res


@app.exception_handler(Denied)
async def denied(request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=409)


def user(req):
    with db.tx() as q:
        r = q(
            "SELECT user_id FROM browser_sessions WHERE token=?",
            req.cookies.get("sid", ""),
        ).fetchone()
        if not r:
            raise HTTPException(401, "请进入演示账号")
        return r["user_id"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Input):
    account: str = Field(pattern=r"^(?:U0[12]|R[0-9]{4})$")


class Msg(Input):
    message: str = Field(min_length=1, max_length=800)
    client_message_id: str = Field(min_length=1, max_length=80)
    fault: bool = False


class Choice(Input):
    interrupt_id: str
    proposal_id: str
    digest: str
    decision: Literal["approve", "reject"]


@app.get("/")
def home():
    return FileResponse(Path(__file__).parent / "static/index.html")


@app.get("/health")
def health():
    return {
        "ready": True,
        "test": test,
        "model": MODEL_ID,
    }


@app.post("/demo/login")
def login(body: Login, response: Response, request: Request):
    token = uid()
    with db.tx() as q:
        if not q("SELECT 1 FROM orders WHERE user_id=?", body.account).fetchone():
            raise HTTPException(404, "演示账号不存在")
        q("DELETE FROM browser_sessions WHERE token=?", request.cookies.get("sid", ""))
        q("INSERT INTO browser_sessions VALUES(?,?)", token, body.account)
    response.set_cookie(
        "sid", token, httponly=True, samesite="strict", max_age=86400 * 7
    )
    return {"account": body.account}


@app.get("/threads")
def listing(request: Request):
    u = user(request)
    with db.tx() as q:
        rows = q(
            "SELECT tid,title FROM thread_titles JOIN threads ON tid=threads.id WHERE user_id=? ORDER BY seq DESC LIMIT 60",
            u,
        ).fetchall()
        orders = q(
            "SELECT o.id,l.id AS line_id,l.sku,l.paid_cents,c.title,c.options,o.status,row_number() OVER (PARTITION BY o.id ORDER BY length(l.id),l.id) AS position,count(*) OVER (PARTITION BY o.id) AS item_count FROM orders o JOIN order_lines l ON l.order_id=o.id LEFT JOIN catalog c ON c.sku=l.sku WHERE user_id=? ORDER BY o.id,length(l.id),l.id",
            u,
        ).fetchall()
        return {
            "user": u,
            "threads": rows,
            "orders": [dict(r, label=items.label(r)) for r in orders],
            "pinned": memory.pinned(db, u),
            "preferences": preferences.active(db, u),
        }


@app.post("/threads")
def create(request: Request):
    tid = service(db, user(request)).thread()
    with db.tx() as q:
        q("INSERT INTO thread_titles(tid,title) VALUES(?,'新会话')", tid)
    return {"tid": tid}


def save(tid, mid, body):
    with db.tx() as q:
        q(
            "INSERT INTO dialogue(tid,mid,body) VALUES(?,?,?) ON CONFLICT DO NOTHING",
            tid,
            mid,
            json.dumps(body),
        )
        if body.get("role") == "user":
            q(
                "UPDATE thread_titles SET title=? WHERE tid=? AND title='新会话'",
                body["content"][:22],
                tid,
            )


def process(req, tid, msg=None, decision=None, action=None):
    u = user(req)
    shop = service(db, u)
    with db.tx() as q:
        shop._thread(q, tid)
    with locks[tid], PostgresSaver.from_conn_string(db.url) as saver:
        agent = graph_for(db, u, tid, saver)
        cfg = {"configurable": {"thread_id": tid}}

        def state():
            snap = agent.get_state(cfg)
            pending = [i for task in snap.tasks for i in task.interrupts]
            if len(pending) > 1:
                raise HTTPException(409, "多项操作待核对")
            return snap, pending[0] if pending else None

        def log_answer(values, mid):
            save(
                tid,
                mid,
                dict(
                    role="assistant",
                    content=values["answer"],
                    trace=values.get("trace", []),
                    receipt=values.get("result"),
                    usage=values.get("usage", {}),
                ),
            )

        def history():
            with db.tx() as q:
                return {
                    r["mid"]: json.loads(r["body"])
                    for r in q(
                        "SELECT mid,body FROM dialogue WHERE tid=? ORDER BY seq", tid
                    )
                }

        before = history()
        snap, pending = state()
        if snap.next == ("finish",) and not pending:
            pid = snap.values["card"]["proposal_id"]
            out = agent.invoke(None, cfg)
            log_answer(out, "d:" + pid)
            before = history()
            snap, pending = state()
        if action:
            focus = memory.active(snap.values.get("focus"))
            if action == "save":
                if not focus:
                    raise HTTPException(409, "请先核对当前账号的订单")
                try:
                    memory.pin(db, u, focus["order"])
                except ValueError as exc:
                    raise HTTPException(409, str(exc))
            if action == "clear":
                if pending:
                    raise HTTPException(409, "请先确认或取消当前方案")
                extraction.discard(db, u, tid)
                if snap.values:
                    agent.update_state(
                        cfg,
                        {"focus": {}, "history": [], "shopping": {}},
                        as_node="finish",
                    )
                    snap, pending = state()
        if msg and "a:" + msg.client_message_id not in before:
            if pending:
                raise HTTPException(409, "请先确认或取消当前方案")
            if msg.fault and not test:
                raise HTTPException(403, "仅测试环境允许故障注入")
            mid = msg.client_message_id
            if "u:" + mid in before and before["u:" + mid]["content"] != msg.message:
                raise HTTPException(409, "消息编号冲突")
            save(tid, "u:" + mid, dict(role="user", content=msg.message))
            result = agent.invoke({"message": msg.message, "fault": msg.fault}, cfg)
            extraction.discard(db, u, tid)
            candidate = result.get("usage", {}).pop("preference_candidate", None)
            if candidate and not result.get("card"):
                extraction.propose(db, u, tid, candidate)
            episodes.capture(db, u, tid, mid, result)
            procedures.observe(db, u, tid, mid, result)
            log_answer(result, "a:" + mid)
            snap, pending = state()
        if decision:
            key = "d:" + decision.proposal_id
            if key not in before:
                if (
                    not pending
                    or pending.id != decision.interrupt_id
                    or pending.value
                    != {"proposal_id": decision.proposal_id, "digest": decision.digest}
                ):
                    raise HTTPException(409, "确认卡已失效，请刷新")
                result = agent.invoke(Command(resume=decision.model_dump()), cfg)
                log_answer(result, key)
                snap, pending = state()
        card = None
        if pending:
            with db.tx() as q:
                row = shop._proposal(q, tid, pending.value["proposal_id"])
                card = dict(
                    json.loads(row["payload"]),
                    digest=row["digest"],
                    interrupt_id=pending.id,
                )
                if card["order_id"].startswith("W"):
                    info = q(
                        """SELECT * FROM (SELECT l.id,l.sku,c.title,c.options,
                        row_number() OVER(ORDER BY length(l.id),l.id) AS position
                        FROM order_lines l JOIN orders o ON l.order_id=o.id
                        LEFT JOIN catalog c ON c.sku=l.sku
                        WHERE o.user_id=? AND o.id=?) scoped WHERE id=?""",
                        u,
                        card["order_id"],
                        card["line_id"],
                    ).fetchone()
                    if not info:
                        raise HTTPException(409, "请重新核对订单商品")
                    card["item_label"] = f"第{info['position']}件 · {items.label(info)}"

        return dict(
            tid=tid,
            messages=list(history().values()),
            card=card,
            now=int(time.time()),
            focus=memory.visible(snap.values.get("focus")),
            shopping=preferences.current(
                db, u, memory.active(snap.values.get("shopping"))
            ),
            episodes=episodes.recent(db, u),
            lessons=procedures.lessons(db, u),
            draft=extraction.pending(db, u, tid) if not card else None,
            preferences=preferences.active(db, u),
            pinned=memory.pinned(db, u),
        )


@app.get("/threads/{tid}")
def info(tid: str, request: Request):
    return process(request, tid)


@app.post("/threads/{tid}/messages")
def message(tid: str, request: Request, body: Msg):
    return process(request, tid, msg=body)


@app.post("/threads/{tid}/decision")
def decide(tid: str, request: Request, body: Choice):
    return process(request, tid, decision=body)


@app.get("/data")
def explorer():
    return FileResponse(Path(__file__).parent / "static/data.html")


@app.get("/data/query")
def lookup(scope: Literal["history", "catalog", "reference"] = "catalog", q: str = ""):
    retrieval = None

    term = q.strip()
    if len(term) > 80:
        raise HTTPException(422, "检索词过长")
    with db.tx() as run:
        run("SET TRANSACTION READ ONLY")
        stats = run("""SELECT (SELECT count(*) FROM orders) AS orders,
                    (SELECT count(*) FROM order_lines) AS lines,
                    (SELECT count(*) FROM knowledge WHERE scope='catalog') AS catalog,
                    (SELECT count(*) FROM knowledge WHERE scope='reference') AS refs,
                    (SELECT count(*) FROM archive_uci) AS history""").fetchone()
        if scope == "history":
            key = term.upper() or "536365"
            columns = """SELECT invoice,sku,title,units,invoiced_at,round(gbp,4)::text AS price,country
                         FROM archive_uci WHERE """
            items = run(
                columns + "invoice=? OR sku=? ORDER BY row_no LIMIT 30", key, key
            ).fetchall()
            if not items and len(key) >= 3:
                items = run(
                    columns + "strpos(upper(title),?)>0 ORDER BY row_no LIMIT 30", key
                ).fetchall()
    if scope != "history":
        items, retrieval = app.state.kb.search(term, scope, limit=12)
    return {
        "stats": stats,
        "items": items,
        "retrieval": retrieval,
        "index": app.state.kb.status(),
    }


@app.post("/threads/{tid}/memory/{action}")
def manage_memory(tid: str, action: Literal["save", "clear"], request: Request):
    return process(request, tid, action=action)


@app.post("/memory/forget")
def forget(request: Request):
    memory.pin(db, user(request), None)
    return {"pinned": None}


class RetrievalRequest(Input):
    text: str = Field(max_length=300)
    scope: str = Field(max_length=80)
    limit: int = Field(ge=1, le=16)


@app.get("/rag/status")
def rag_status():
    return app.state.kb.status()


@app.post("/internal/retrieval")
def rag_search(body: RetrievalRequest, request: Request):
    if not secrets.compare_digest(
        request.headers.get("x-rag-token", ""), os.environ["SHOP_RAG_TOKEN"]
    ):
        raise HTTPException(403, "内部检索仅限工具进程")
    if body.scope not in app.state.kb.groups:
        raise HTTPException(404, "未知分区")
    rows, meta = app.state.kb.search(body.text, body.scope, body.limit)
    return dict(items=rows, retrieval=meta)


class RemovePreference(Input):
    category: str = Field(max_length=60)
    attr: Literal["color", "hours", "ip"]
    entry_id: str = Field(pattern="^[0-9a-f]{24}$")
    revision: int = Field(ge=1)


@app.post("/memory/preference/remove")
def remove_preference(body: RemovePreference, request: Request):
    u = user(request)
    if not preferences.remove(db, u, **body.model_dump()):
        raise HTTPException(409, "偏好已更新，请刷新后核对")
    return {"preferences": preferences.active(db, u)}


class DraftChoice(Input):
    token: str = Field(pattern="^[0-9a-f]{32}$")
    choice: Literal["accept", "dismiss"]


@app.post("/threads/{tid}/preference")
def choose(tid: str, request: Request, body: DraftChoice):
    u = user(request)
    with locks[tid]:
        with db.tx() as q:
            service(db, u)._thread(q, tid)
        try:
            extraction.decide(db, u, tid, body.token, body.choice == "accept")
        except extraction.Stale:
            raise HTTPException(409, "候选已过期或偏好已变更，请刷新后重试")
    return process(request, tid)


@app.post("/memory/episodes/{eid}/remove")
def remove_episode(eid: str, request: Request):
    u = user(request)
    episodes.remove(db, u, eid)
    return {"episodes": episodes.recent(db, u)}


@app.post("/memory/lessons/clear")
def clear_lessons(request: Request):
    procedures.clear(db, user(request))
    decisions.clear(db, user(request))
    return {"ok": True}
