"""Web channel: the live dashboard, a small REST API, an SSE stream and POST /hooks/{name}.

It runs inside the same asyncio loop as everything else and talks to the rest of the harness only
through SQLite, like every other channel. People post chat messages to the inbox (source=web);
replies come back as outbox rows addressed to "web", which the dashboard simply reads, so
WebChannel.send() has nothing to deliver. The dashboard never asks the worker anything: the SSE
stream re-reads the tables twice a second and pushes whichever ones changed.
Two kinds of credentials: the dashboard and API need AOH_WEB_TOKEN (a cookie after /?token=, or a
Bearer header); webhooks need AOH_WEBHOOK_TOKEN in the X-AOH-Token header, because callers such as
GitHub cannot hold a browser cookie. Approvals decided here go straight to approvals.resolve.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from .. import approvals, inbox, memory, scheduler
from ..config import Settings
from ..store import kv_get, kv_set, now, parse_ts

STATIC = Path(__file__).resolve().parent.parent / "web" / "static"
STATIC_FILES = {"app.js": "text/javascript", "style.css": "text/css"}
COOKIE = "aoh_token"
HOOK_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
HOOK_MAX_BYTES = 1_000_000  # refuse bigger bodies outright
HOOK_KEEP = 4096  # what is stored and shown to the agent
DELIVERY_HEADERS = ("x-delivery-id", "x-github-delivery", "idempotency-key")
CHAT_MAX_CHARS = 4000
WORKER_ALIVE_S = 15  # the worker writes a heartbeat every half second
SSE_INTERVAL_S = 0.5
SSE_KEEPALIVE_S = 15


class WebChannel:
    """The outbox channel for "web". The dashboard reads outbox rows itself, so delivery is a no-op."""

    async def send(self, row: sqlite3.Row) -> str | None:
        return None


# --- what the dashboard shows --------------------------------------------------------------------


def _rows(db: sqlite3.Connection, sql: str, params: tuple = (), clip: dict[str, int] | None = None) -> list[dict]:
    """Run a query and return plain dicts, shortening the long text columns named in `clip`."""
    out = []
    for row in db.execute(sql, params):
        item = dict(row)
        for column, width in (clip or {}).items():
            if isinstance(item.get(column), str) and len(item[column]) > width:
                item[column] = item[column][:width] + "…"
        out.append(item)
    return out


def _chat(db: sqlite3.Connection) -> list[dict]:
    """The chat panel: what was typed in the dashboard, and everything the harness addressed to it."""
    said = _rows(db, "SELECT id, body, status, created_at FROM inbox WHERE source='web' ORDER BY id DESC LIMIT 30",
                 clip={"body": 2000})
    heard = _rows(
        db,
        "SELECT o.id, o.kind, o.body, o.status, o.approval_id, o.created_at, a.status AS approval_status "
        "FROM outbox o LEFT JOIN approvals a ON a.id = o.approval_id WHERE o.channel='web' "
        "ORDER BY o.id DESC LIMIT 30",
        clip={"body": 2000},
    )
    items = [{"who": "you", "key": f"i{r['id']}", **r} for r in said]
    items += [{"who": "agent", "key": f"o{r['id']}", **r} for r in heard]
    items.sort(key=lambda r: (r["created_at"], r["who"] != "you", r["id"]))  # same second: the question first
    return items[-40:]


def _memory(settings: Settings) -> dict:
    notes_dir = settings.memory_dir / "notes"
    notes = sorted(p.name for p in notes_dir.glob("*.md")) if notes_dir.is_dir() else []
    return {
        "core": memory.read_text(memory.core_path(settings))[:6000],
        "index": memory.read_text(memory.index_path(settings))[:4000],
        "notes": notes,
        "core_cap": memory.CORE_CAP,
        "index_cap": memory.INDEX_CAP,
    }


def _status(db: sqlite3.Connection, settings: Settings, engine_name: str) -> dict:
    from ..commands import today_start
    from ..outbox import quiet_until

    count = lambda sql, *p: db.execute(sql, p).fetchone()[0]  # noqa: E731
    ledger = db.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(input_tokens),0) i, COALESCE(SUM(output_tokens),0) o, "
        "COALESCE(SUM(cost_estimate_usd),0) c FROM turns WHERE started_at>=?",
        (today_start(settings),),
    ).fetchone()
    return {
        "engine": engine_name,
        "model": settings.model,
        "started_at": kv_get(db, "started_at"),
        "paused": kv_get(db, "paused") == "1",
        "worker_alive": _worker_alive(db),
        "queued": count("SELECT COUNT(*) FROM inbox WHERE status='queued'"),
        "claimed": count("SELECT COUNT(*) FROM inbox WHERE status='claimed'"),
        "outbox_pending": count("SELECT COUNT(*) FROM outbox WHERE status='pending'"),
        "outbox_held": count("SELECT COUNT(*) FROM outbox WHERE status='held'"),
        "outbox_dead": count("SELECT COUNT(*) FROM outbox WHERE status='dead'"),
        "pending_approvals": count("SELECT COUNT(*) FROM approvals WHERE status='pending'"),
        "running_turns": _rows(db, "SELECT id, lane, started_at FROM turns WHERE status='running' ORDER BY id"),
        "turns_today": ledger["n"],
        "turn_cap": settings.max_turns_per_day,
        "tokens_in": ledger["i"],
        "tokens_out": ledger["o"],
        "cost_usd": round(ledger["c"], 4),
        "quiet_hours": settings.quiet_hours,
        "quiet_now": bool(settings.quiet_hours and quiet_until(settings.quiet_hours, settings.zone)),
        "tz": settings.tz,
        "primary_channel": settings.primary_channel,
        "webhooks_enabled": bool(settings.webhook_token),
    }


def _worker_alive(db: sqlite3.Connection) -> bool:
    tick = kv_get(db, "worker_last_tick")
    if not tick:
        return False
    return (datetime.now(timezone.utc) - parse_ts(tick)).total_seconds() < WORKER_ALIVE_S


def snapshot(db: sqlite3.Connection, settings: Settings, engine_name: str) -> dict[str, object]:
    """Everything the dashboard draws, as one dict of named parts (the SSE stream sends changed parts)."""
    return {
        "status": _status(db, settings, engine_name),
        "chat": _chat(db),
        "inbox": _rows(
            db, "SELECT id, source, lane, reply_to, body, status, error, turn_id, created_at, claimed_at, finished_at "
            "FROM inbox ORDER BY id DESC LIMIT 40", clip={"body": 400}),
        "outbox": _rows(
            db, "SELECT id, channel, kind, urgent, body, status, attempts, last_error, approval_id, next_attempt_at, "
            "created_at, sent_at FROM outbox ORDER BY id DESC LIMIT 40", clip={"body": 400}),
        "timers": _rows(
            db, "SELECT id, kind, spec, prompt, owner, next_fire_at, last_fired_at, fire_count, status FROM timers "
            "ORDER BY status != 'active', CASE WHEN status = 'active' THEN next_fire_at END, id DESC LIMIT 40",
            clip={"prompt": 300}),
        "approvals": _rows(
            db, "SELECT id, turn_id, tool, summary, rule, channel, status, decided_via, created_at, expires_at, "
            "decided_at FROM approvals ORDER BY id DESC LIMIT 20", clip={"summary": 600}),
        "tool_calls": _rows(
            db, "SELECT id, turn_id, tool, input_json, decision, rule, approval_id, created_at FROM tool_calls "
            "ORDER BY id DESC LIMIT 50", clip={"input_json": 300}),
        "turns": _rows(
            db, "SELECT id, lane, engine, model, session_id, resumed, status, error, input_tokens, output_tokens, "
            "cost_estimate_usd, tool_calls, started_at, ended_at, reply FROM turns ORDER BY id DESC LIMIT 30",
            clip={"reply": 200}),
        "memory": _memory(settings),
    }


def _sse(event: str, data: object) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str, ensure_ascii=False)}\n\n"


async def event_stream(
    db: sqlite3.Connection, settings: Settings, engine_name: str, request: Request | None = None,
    interval: float = SSE_INTERVAL_S,
):
    """Yield SSE messages: the whole snapshot first, then only the parts that changed.

    "Changed" means the part's JSON differs from the last one sent. That also catches rows updated
    in place (a status going queued -> done), which a max(id) marker would miss.
    """
    last: dict[str, str] = {}
    quiet_for = 0.0
    while True:
        changed = {}
        for name, part in snapshot(db, settings, engine_name).items():
            blob = json.dumps(part, sort_keys=True, default=str)
            if last.get(name) != blob:
                last[name], changed[name] = blob, part
        if changed:
            yield _sse("update", {"server_time": now(), "parts": changed})
            quiet_for = 0.0
        elif quiet_for >= SSE_KEEPALIVE_S:
            yield ": keepalive\n\n"  # keeps proxies from closing an idle connection
            quiet_for = 0.0
        if request is not None and await request.is_disconnected():
            return
        await asyncio.sleep(interval)
        quiet_for += interval


# --- the app -------------------------------------------------------------------------------------


class ChatBody(BaseModel):
    text: str


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def hook_dedup_key(name: str, headers, body: bytes, at: float | None = None) -> str:
    """The idempotency key for a webhook delivery.

    A sender that names its delivery (X-Delivery-Id, X-GitHub-Delivery, Idempotency-Key) gets exact
    dedup. Otherwise the key is a hash of the body plus the current minute: a sender's immediate
    retry is ignored, but the same alert body arriving later is a new event, not a duplicate.
    """
    for header in DELIVERY_HEADERS:
        if value := headers.get(header):
            return f"hook:{name}:{value[:100]}"
    minute = int((at if at is not None else time.time()) // 60)
    return f"hook:{name}:{hashlib.sha256(body).hexdigest()[:16]}:{minute}"


def build_app(settings: Settings, db: sqlite3.Connection, engine_name: str = "scripted") -> FastAPI:
    """The FastAPI app. `db` is used from the event loop only, so one connection is enough."""
    app = FastAPI(title="aoh", docs_url=None, redoc_url=None, openapi_url=None)

    def is_authorized(request: Request) -> bool:
        bearer = request.headers.get("authorization", "")
        bearer = bearer[7:].strip() if bearer.lower().startswith("bearer ") else ""
        return _same(request.cookies.get(COOKIE, ""), settings.web_token) or _same(bearer, settings.web_token)

    def require_auth(request: Request) -> None:
        if not is_authorized(request):
            raise HTTPException(status_code=401, detail="missing or wrong token")

    # Public: the Docker healthcheck, the page itself (it explains how to log in) and webhooks
    # (which carry their own token).

    @app.get("/healthz")
    async def healthz():
        alive = _worker_alive(db)
        body = {"ok": alive, "worker_alive": alive, "last_tick": kv_get(db, "worker_last_tick")}
        return JSONResponse(body, status_code=200 if alive else 503)

    @app.get("/")
    async def index(request: Request, token: str = ""):
        if _same(token, settings.web_token):  # /?token=... logs in, then drops the token from the URL
            reply = RedirectResponse("/", status_code=303)
            reply.set_cookie(COOKIE, token, httponly=True, samesite="strict", max_age=60 * 60 * 24 * 365)
            return reply
        if not is_authorized(request):
            return PlainTextResponse(
                "aoh dashboard: open /?token=<AOH_WEB_TOKEN>. The token is in your .env, or printed when aoh started.",
                status_code=401,
            )
        return FileResponse(STATIC / "index.html", media_type="text/html", headers={"Cache-Control": "no-cache"})

    @app.post("/hooks/{name}")
    async def hook(name: str, request: Request):
        if not settings.webhook_token:
            raise HTTPException(status_code=404, detail="webhooks are disabled (AOH_WEBHOOK_TOKEN is not set)")
        if not _same(request.headers.get("x-aoh-token", ""), settings.webhook_token):
            raise HTTPException(status_code=403, detail="bad or missing X-AOH-Token")
        if not HOOK_NAME.match(name):
            raise HTTPException(status_code=400, detail="webhook names are 1-40 letters, digits, '.', '_' or '-'")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > HOOK_MAX_BYTES:
            raise HTTPException(status_code=413, detail="body too large")
        raw = await request.body()
        if len(raw) > HOOK_MAX_BYTES:
            raise HTTPException(status_code=413, detail="body too large")
        text = raw.decode("utf-8", errors="replace").strip()
        with contextlib.suppress(ValueError):
            text = json.dumps(json.loads(text), ensure_ascii=False)  # one compact line for JSON payloads
        row_id = inbox.submit(
            db, "webhook", text[:HOOK_KEEP] or "(empty body)", lane="background", meta={"webhook": name},
            dedup_key=hook_dedup_key(name, request.headers, raw),
        )
        return {"ok": True, "queued": row_id is not None, "id": row_id, "duplicate": row_id is None}

    @app.get("/static/{name}")
    async def static_file(name: str, request: Request):
        require_auth(request)
        if name not in STATIC_FILES:
            raise HTTPException(status_code=404)
        return FileResponse(STATIC / name, media_type=STATIC_FILES[name], headers={"Cache-Control": "no-cache"})

    api = APIRouter(dependencies=[Depends(require_auth)])

    @api.get("/api/state")
    async def state():
        return {"server_time": now(), "parts": snapshot(db, settings, engine_name)}

    @api.get("/api/events")
    async def events(request: Request):
        return StreamingResponse(
            event_stream(db, settings, engine_name, request),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @api.post("/api/chat")
    async def chat(body: ChatBody):
        text = body.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="empty message")
        if len(text) > CHAT_MAX_CHARS:
            raise HTTPException(status_code=413, detail=f"message too long (max {CHAT_MAX_CHARS} characters)")
        if approvals.handle_text(db, text, "web", "web"):  # /approve and /deny never wait in the inbox
            return {"ok": True, "approval_command": True}
        return {"ok": True, "id": inbox.submit(db, "web", text, reply_to="web")}

    @api.post("/api/approvals/{approval_id}/{decision}")
    async def decide(approval_id: int, decision: str):
        if decision not in ("approve", "deny"):
            raise HTTPException(status_code=404)
        status = approvals.resolve(db, approval_id, decision, "web")
        if status is None:
            current = approvals.status_of(db, approval_id)
            if current is None:
                raise HTTPException(status_code=404, detail=f"no approval #{approval_id}")
            raise HTTPException(status_code=409, detail=f"approval #{approval_id} was already {current}")
        return {"ok": True, "status": status}

    @api.post("/api/timers/{timer_id}/cancel")
    async def cancel_timer(timer_id: int):
        message = scheduler.cancel_timer(db, timer_id)
        return {"ok": message.startswith("Cancelled"), "message": message}

    @api.post("/api/pause")
    async def pause():
        kv_set(db, "paused", "1")
        return {"ok": True, "paused": True}

    @api.post("/api/resume")
    async def resume():
        kv_set(db, "paused", "0")
        return {"ok": True, "paused": False}

    app.include_router(api)
    return app


async def serve(app: FastAPI, settings: Settings) -> None:
    """Run uvicorn as a task in the current event loop (the 'one process' design)."""
    import uvicorn

    class Server(uvicorn.Server):
        # Leave Ctrl+C to asyncio.run, so one KeyboardInterrupt stops the whole harness as before.
        @contextlib.contextmanager
        def capture_signals(self):
            yield

    config = uvicorn.Config(app, host=settings.web_host, port=settings.web_port, log_level="warning", lifespan="off")
    await Server(config).serve()
