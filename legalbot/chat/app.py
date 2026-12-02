"""Chat Service: WebSocket for the token pipeline + small REST API + static frontend."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .. import config
from ..obs import improve
from ..kb import load_manifests
from ..obs import trace as obs
from .conversation_store import ConversationStore
from .draft_store import DraftStore, word_count
from .orchestrator import Orchestrator
from .reviser import Reviser

log = logging.getLogger("legalbot.chat")
FRONTEND = config.ROOT / "frontend"
SECRETS = config.ROOT / "data" / "secrets.json"

app = FastAPI(title="Legal bot")
store = ConversationStore(config.path("db"))
drafts = DraftStore(config.path("db"))
DRAFT_SUBS: dict[str, set] = {}   # draft_id -> send() of every socket that has the draft open
MAX_BLOCK_CHARS = 20000
orch: Orchestrator | None = None
reviser: Reviser | None = None
REVISE_TASKS: dict[str, asyncio.Task] = {}   # draft_id -> the model's revision in progress (one at a time)
SETTINGS: dict = {"provider": config.load()["llm"]["default_provider"], "strict": False, "models": {}, "api_keys": {}}
# Public mode (a shared website): every visitor brings their own API key, kept in their browser; chats are per visitor;
# no server-wide settings, no Claude/Codex logins, no gap-fixing jobs, logs only of your own questions.
PUBLIC = os.environ.get("LEGALBOT_PUBLIC", "") == "1" or bool(config.load()["chat"].get("public"))
PUBLIC_PROVIDERS = ["anthropic", "mock"]
RATE = {"per_hour": int(os.environ.get("LEGALBOT_RATE_PER_HOUR", "30")), "log": {}}


def uid_of(request_or_ws) -> str:
    """Anonymous per-browser id (localStorage) sent as X-Legalbot-User; 'local' for the single-user desktop setup."""
    u = request_or_ws.headers.get("x-legalbot-user") or request_or_ws.query_params.get("uid") or ""
    u = re.sub(r"[^a-zA-Z0-9_-]", "", u)[:64]
    return u if (u and PUBLIC) else ("local" if not PUBLIC else (u or "anon"))


def _rate_ok(uid: str) -> bool:
    import time as _t
    now = _t.time()
    log_ = [t for t in RATE["log"].get(uid, []) if now - t < 3600]
    RATE["log"][uid] = log_
    if len(log_) >= RATE["per_hour"]:
        return False
    log_.append(now)
    return True


def turn_settings(msg: dict) -> dict:
    """Settings for one question. Public: provider + key come from the visitor's browser, never stored."""
    if not PUBLIC:
        return SETTINGS
    opts = msg.get("options") or {}
    prov = opts.get("provider") if opts.get("provider") in PUBLIC_PROVIDERS else "anthropic"
    key = str(msg.get("api_key") or "")[:300]
    return {"provider": prov, "strict": bool(opts.get("strict", False)), "models": {},
            "api_keys": {prov: key} if key else {}}


def _load_secrets():
    if SECRETS.exists():
        try:
            SETTINGS["api_keys"].update(json.loads(SECRETS.read_text()))
        except Exception:
            pass


_load_secrets()


@app.on_event("startup")
async def _startup():
    global orch, reviser
    orch = Orchestrator(store)
    reviser = Reviser(orch, drafts, store)


# ------------------------------------------------------------------ WebSocket
@app.websocket("/ws")
async def ws_chat(ws: WebSocket):
    await ws.accept()
    lock = asyncio.Lock()
    task: asyncio.Task | None = None

    async def send(ev: dict):
        async with lock:
            await ws.send_text(json.dumps(ev, default=str))

    user_id = uid_of(ws)
    opened: set[str] = set()

    async def run(msg):
        try:
            msg = {**msg, "user_id": user_id}
            st = turn_settings(msg)
            if PUBLIC:
                if st["provider"] == "anthropic" and not st["api_keys"].get("anthropic"):
                    await send({"type": "error", "message": "Add your Claude API key in ☰ → Model settings (it stays in your browser)."})
                    await send({"type": "done", "fallback": "error", "answer": "⚠️ No API key set: open ☰ → Model settings and paste your Claude API key.",
                                "validation": {"verdict": "n/a"}})
                    return
                if not _rate_ok(user_id):
                    await send({"type": "done", "fallback": "error", "answer": "⚠️ Hourly limit reached on this public site; try again later.",
                                "validation": {"verdict": "n/a"}})
                    return
            msg["options"] = {**(msg.get("options") or {}), "provider": st["provider"]}
            await orch.handle(msg, st, send)
        except asyncio.CancelledError:
            await send({"type": "stopped"})
        except Exception as e:
            log.exception("turn failed")
            await send({"type": "error", "message": f"{type(e).__name__}: {e}"})
            await send({"type": "done", "fallback": "error", "answer": f"⚠️ {e}", "validation": {"verdict": "n/a"}})

    try:
        while True:
            msg = json.loads(await ws.receive_text())
            kind = msg.get("type")
            if kind == "ping":
                await send({"type": "pong"})
            elif kind == "ask":
                if task and not task.done():
                    await send({"type": "error", "message": "still answering — press Stop first"})
                    continue
                task = asyncio.create_task(run(msg))
            elif kind == "stop" and task and not task.done():
                task.cancel()
            elif kind and kind.startswith(("draft_", "block_", "suggestion_")):
                # draft edits never wait for an answer that is still streaming
                await handle_draft(msg, user_id, send, opened)
    except WebSocketDisconnect:
        if task and not task.done():
            task.cancel()
    finally:
        for did in opened:
            DRAFT_SUBS.get(did, set()).discard(send)


# ------------------------------------------------------------------ drafts (live co-editing, docs/CO_EDITING.md)
async def broadcast(draft_id: str, ev: dict):
    for s in list(DRAFT_SUBS.get(draft_id, ())):
        try:
            await s(ev)
        except Exception:
            DRAFT_SUBS[draft_id].discard(s)


async def handle_draft(msg: dict, user_id: str, send, opened: set[str]):   # noqa: C901 (one branch per message type)
    kind, did = msg.get("type"), str(msg.get("draft_id") or "")
    if not drafts.owns(did, user_id):
        return await send({"type": "draft_error", "draft_id": did, "message": "draft not found"})
    req = msg.get("req_id")
    if kind == "draft_open":
        DRAFT_SUBS.setdefault(did, set()).add(send)
        opened.add(did)
        return await send({"type": "draft_state", **drafts.state(did)})
    if kind == "draft_close":
        DRAFT_SUBS.get(did, set()).discard(send)
        opened.discard(did)
        return
    words = lambda: word_count(drafts.blocks(did))
    if kind == "block_edit":
        text = str(msg.get("text") or "")[:MAX_BLOCK_CHARS]
        res, block, seq = drafts.edit_block(did, str(msg.get("block_id")), int(msg.get("base_rev") or 0), text)
        if res == "ok":
            await broadcast(did, {"type": "block_updated", "draft_id": did, "block": block, "seq": seq,
                                  "words": words(), "req_id": req})
            for sg in drafts.mark_stale(did, block["block_id"]):   # the model's suggestion was for the old text
                await broadcast(did, {"type": "suggestion", "draft_id": did, "suggestion": sg})
            accepted = drafts.claim_edit_after_accept(did, block["block_id"])
            if accepted:   # you rewrote text you had accepted: log what you ended up with, once you have finished typing
                asyncio.create_task(_log_after_edit(accepted))
            return
        if res == "conflict":
            return await send({"type": "edit_conflict", "draft_id": did, "block": block, "req_id": req})
        return await send({"type": "draft_state", **drafts.state(did)})
    if kind == "block_insert":
        block, seq = drafts.insert_block(did, msg.get("after_block_id"), str(msg.get("text") or "")[:MAX_BLOCK_CHARS])
        return await broadcast(did, {"type": "block_inserted", "draft_id": did, "block": block, "seq": seq,
                                     "after_block_id": msg.get("after_block_id"), "words": words(), "req_id": req})
    if kind == "block_delete":
        bid = str(msg.get("block_id"))
        seq = drafts.delete_block(did, bid)
        if seq is not None:
            for sg in drafts.mark_stale(did, bid):
                drafts.reject_suggestion(sg["id"])
                await broadcast(did, {"type": "suggestion", "draft_id": did, "suggestion": drafts.suggestion(sg["id"])})
            return await broadcast(did, {"type": "block_deleted", "draft_id": did, "block_id": bid,
                                         "seq": seq, "words": words(), "req_id": req})
        return
    if kind == "draft_revise":
        comment = str(msg.get("comment") or "").strip()[:2000]
        if not comment:
            return await send({"type": "draft_error", "draft_id": did, "message": "Say what the AI should change."})
        return await start_revise(did, msg, user_id, send, [str(x) for x in (msg.get("block_ids") or [])], comment,
                                  str(msg.get("quote") or "")[:2000])
    if kind == "draft_revise_stop":
        t = REVISE_TASKS.get(did)
        if t and not t.done():
            t.cancel()
        return
    if kind in ("suggestion_accept", "suggestion_reject"):
        sid = str(msg.get("suggestion_id") or "")
        sg = drafts.suggestion(sid)
        if not sg or sg["draft_id"] != did:
            return await send({"type": "draft_error", "draft_id": did, "message": "suggestion not found"})
        if kind == "suggestion_reject":
            reason = str(msg.get("reason") or "").strip()[:2000]
            was_stale = sg["status"] == "stale"
            if not drafts.reject_suggestion(sid, reason):
                return
            await broadcast(did, {"type": "suggestion", "draft_id": did, "suggestion": drafts.suggestion(sid)})
            if sg["status"] != "streaming":
                await log_outcome(drafts.suggestion(sid), "dismissed" if was_stale else "rejected")
            if msg.get("retry"):   # try again: same request, plus the rejected text and why
                await start_revise(did, msg, user_id, send, [sg["block_id"]], sg["comment"], sg["quote"] or "",
                                   # a stale one was not wrong, only outdated: retry on the new text without it
                                   previous={"id": sid, "text": "" if was_stale and not reason else sg["new_text"], "reason": reason})
            return
        res, events = drafts.accept_suggestion(sid, force=bool(msg.get("force")))
        for ev in events:
            if ev[0] == "updated":
                await broadcast(did, {"type": "block_updated", "draft_id": did, "block": ev[1], "seq": ev[2]})
            elif ev[0] == "inserted":
                await broadcast(did, {"type": "block_inserted", "draft_id": did, "block": ev[1], "after_block_id": ev[2], "seq": ev[3]})
            elif ev[0] == "deleted":
                await broadcast(did, {"type": "block_deleted", "draft_id": did, "block_id": sg["block_id"], "seq": ev[2]})
            elif ev[0] == "stale":
                await broadcast(did, {"type": "suggestion", "draft_id": did, "suggestion": ev[1]})
        await broadcast(did, {"type": "suggestion", "draft_id": did, "suggestion": drafts.suggestion(sid), "words": words()})
        if res == "ok":
            await log_outcome(drafts.suggestion(sid), "accepted")


async def start_revise(did: str, msg: dict, user_id: str, send, block_ids: list[str], comment: str, quote: str,
                       previous: dict | None = None):
    """The model revises the given block(s); its text arrives as suggestions, never straight into the draft."""
    t = REVISE_TASKS.get(did)
    if t and not t.done():
        return await send({"type": "draft_error", "draft_id": did, "message": "The AI is still revising: wait or press Stop."})
    st = turn_settings(msg)
    if PUBLIC:
        if st["provider"] == "anthropic" and not st["api_keys"].get("anthropic"):
            return await send({"type": "draft_error", "draft_id": did, "message": "Add your Claude API key in ☰ → Model settings."})
        if not _rate_ok(user_id):
            return await send({"type": "draft_error", "draft_id": did, "message": "Hourly limit reached on this public site."})
    opts = {**(msg.get("options") or {}), "provider": st["provider"]}
    REVISE_TASKS[did] = asyncio.create_task(reviser.revise(
        did, block_ids, comment, quote, st, opts, lambda ev: broadcast(did, ev), previous=previous))


EDIT_SETTLE_SEC = 45


async def _log_after_edit(sg: dict):
    await asyncio.sleep(EDIT_SETTLE_SEC)
    b = next((x for x in drafts.blocks(sg["draft_id"]) if x["block_id"] == sg["block_id"]), None)
    await log_outcome(sg, "edited_after_accept", after=b["text"] if b else "(paragraph deleted)")


async def log_outcome(sg: dict, outcome: str, after: str | None = None):
    """Co-editing feedback -> weekly_workflow/ (inbox + weekly learn step). Never breaks the editing itself."""
    try:
        meta = drafts.meta(sg["draft_id"])
        attempt, parent = 1, sg.get("parent_id")
        while parent and attempt < 20:
            attempt += 1
            parent = (drafts.suggestion(parent) or {}).get("parent_id")
        msg = store.get_message(meta["message_id"]) or {"meta": {}}
        item = {"outcome": outcome, "suggestion_id": sg["id"], "draft_id": sg["draft_id"],
                "trace_id": msg["meta"].get("trace_id", ""),
                "question": reviser.question(meta["session_id"], meta["message_id"]), "intent": meta.get("intent"),
                "topics": sorted({x["id"].split("/")[0] for x in meta["sources"] if "/" in x["id"]}),
                "request": sg["comment"], "quote": sg.get("quote") or "", "original": sg.get("original") or "",
                "suggestion": sg["new_text"], "reason": sg["reason"], "why_rejected": sg.get("feedback") or "",
                "after": after, "attempt": attempt}
        await asyncio.to_thread(improve.record_draft_feedback, item)
    except Exception:
        log.exception("could not log co-editing feedback")


class DraftIn(BaseModel):
    message_id: str


@app.post("/api/drafts")
def create_draft(body: DraftIn, request: Request):
    """Open an answer as a live draft (returns the existing draft if it was opened before)."""
    uid = uid_of(request)
    m = store.get_message(body.message_id)
    if not m or m["role"] != "assistant" or not store.owns(m["session_id"], uid):
        raise HTTPException(404)
    return drafts.state(drafts.create_from_message(m, uid, reviser.question(m["session_id"], m["id"])))


@app.get("/api/drafts/{did}/markdown")
def draft_markdown(did: str, request: Request):
    if not drafts.owns(did, uid_of(request)):
        raise HTTPException(404)
    return PlainTextResponse(drafts.to_markdown(did), media_type="text/markdown")


@app.get("/api/sessions/{sid}/drafts")
def session_drafts(sid: str, request: Request):
    uid = uid_of(request)
    if not store.owns(sid, uid):
        raise HTTPException(404)
    return drafts.for_session(sid, uid)


# ------------------------------------------------------------------ REST
@app.get("/api/sessions")
def sessions(request: Request):
    return store.list_sessions(uid_of(request))


@app.get("/api/sessions/{sid}")
def session(sid: str, request: Request):
    if not store.owns(sid, uid_of(request)):
        raise HTTPException(404)
    return store.messages(sid)


@app.delete("/api/sessions/{sid}")
def delete_session(sid: str, request: Request):
    if store.owns(sid, uid_of(request)):
        drafts.delete_for_session(sid)
    store.delete_session(sid, uid_of(request))
    return {"ok": True}


class Rename(BaseModel):
    title: str


@app.patch("/api/sessions/{sid}")
def rename(sid: str, body: Rename, request: Request):
    store.rename_session(sid, body.title, uid_of(request))
    return {"ok": True}


class Feedback(BaseModel):
    message_id: str
    session_id: str
    rating: int               # 1 / -1
    category: str = ""        # FM code if negative
    comment: str = ""


@app.post("/api/feedback")
def feedback(fb: Feedback, request: Request):
    if not store.owns(fb.session_id, uid_of(request)):
        raise HTTPException(404)
    store.add_feedback(fb.message_id, fb.session_id, fb.rating, fb.category, fb.comment)
    m = store.get_message(fb.message_id)
    tid = (m or {}).get("meta", {}).get("trace_id")
    t = obs.find_trace(tid) if tid else None
    path = None
    if t:
        path = improve.record_feedback(t, fb.rating, fb.comment or "", fb.category or "")
    return {"ok": True, "saved": str(path.relative_to(config.ROOT)) if path else None}


FIX_JOB: dict = {"proc": None}


@app.post("/api/fix-gaps")
def fix_gaps_start():
    if PUBLIC:
        raise HTTPException(403, "not available on the public site")
    """Start the 'fix knowledge gaps with Claude' job in the background (uses your Claude login, Sonnet)."""
    import subprocess
    import sys
    p = FIX_JOB["proc"]
    if p is not None and p.poll() is None:
        return {"started": False, "message": "already running"}
    log = config.path("workflow") / "gap_fixes" / "last_run.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    FIX_JOB["proc"] = subprocess.Popen([sys.executable, "-m", "legalbot.fix_gaps"], cwd=config.ROOT,
                                       stdout=open(log, "w"), stderr=subprocess.STDOUT)
    return {"started": True}


@app.get("/api/fix-gaps")
def fix_gaps_status():
    from ..obs.improve import root
    st = root() / "gap_fixes" / "status.json"
    data = json.loads(st.read_text()) if st.exists() else {"state": "never run"}
    p = FIX_JOB["proc"]
    data["running"] = p is not None and p.poll() is None
    from ..fix_gaps import open_gaps
    data["open_gaps"] = len(open_gaps())
    return data


class Issue(BaseModel):
    trace_id: str
    failure_mode: str
    note: str = ""
    expected_source: str = ""


@app.post("/api/issues")
def issue(body: Issue):
    folder = obs.file_issue(body.trace_id, body.failure_mode, body.note, body.expected_source)
    return {"ok": True, "folder": str(folder.relative_to(config.ROOT))}


@app.get("/api/failure-modes")
def failure_modes():
    return obs.FAILURE_MODES


@app.get("/api/traces")
def traces(request: Request, limit: int = 50):
    mine = store.session_ids(uid_of(request))
    return [t for t in obs.recent_traces(limit * 4) if t.get("session_id") in mine][:limit]


@app.get("/api/traces/{trace_id}")
def trace(trace_id: str, request: Request):
    t = obs.find_trace(trace_id)
    if not t or t.get("session_id") not in store.session_ids(uid_of(request)):
        raise HTTPException(404)
    return t


@app.get("/api/status")
def status():
    idx = config.path("indexes") / "build.json"
    manifests = load_manifests(config.path("kb"))
    return {
        "index": json.loads(idx.read_text()) if idx.exists() else None,
        "topics": [{"slug": s, "name": m.get("name", s), "last_updated": str(m.get("last_updated", "")),
                    "last_indexed": str(m.get("last_indexed", ""))} for s, m in manifests.items()],
        "providers": PUBLIC_PROVIDERS if PUBLIC else list(config.load()["llm"]["providers"]) + ["mock"],
        "public": PUBLIC,
        "settings": ({"provider": "anthropic", "strict": False, "models": {}, "keys_set": []} if PUBLIC else
                     {**{k: v for k, v in SETTINGS.items() if k != "api_keys"},
                      "keys_set": [k for k, v in SETTINGS["api_keys"].items() if v]}),
        "open_items": improve.open_counts(),
    }


class SettingsIn(BaseModel):
    provider: str | None = None
    strict: bool | None = None
    model: str | None = None
    api_key: str | None = None      # for the selected provider; "" clears
    remember_key: bool = False


@app.post("/api/settings")
def set_settings(s: SettingsIn):
    if PUBLIC:   # nothing is stored server-side on the public site
        return {"ok": True, "public": True}
    if s.provider:
        SETTINGS["provider"] = s.provider
    if s.strict is not None:
        SETTINGS["strict"] = s.strict
    prov = SETTINGS["provider"]
    if s.model is not None:
        SETTINGS["models"][prov] = s.model
    if s.api_key is not None:
        SETTINGS["api_keys"][prov] = s.api_key
        if s.remember_key:
            SECRETS.parent.mkdir(parents=True, exist_ok=True)
            SECRETS.write_text(json.dumps({k: v for k, v in SETTINGS["api_keys"].items() if v}))
            os.chmod(SECRETS, 0o600)
    return {"ok": True}


app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")
