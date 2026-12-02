"""Co-editing: the model revises blocks of a draft as live suggestions (docs/CO_EDITING.md, step 2).

The model never writes into the draft directly. Each target block gets a suggestion that streams in while the model
writes; when it finishes it is checked (citations, authorities) and left for the user to accept or reject. If the user
edits the block meanwhile, the suggestion becomes stale instead of overwriting their text.
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Awaitable, Callable

from .. import config
from ..guard.validation import validate
from ..llm.prompts import REVISE_RULES, build_revise_user, build_system
from ..llm.providers import RESET
from ..rpc import legalbot_pb2 as pb
from .conversation_store import ConversationStore
from .draft_store import DraftStore, kind_of, word_count

Emit = Callable[[dict], Awaitable[None]]
MAX_TARGETS = 5
NEW_SOURCES = 6
_MARK = re.compile(r"<<<(BLOCK [^>\n]+|REASON|END)>>>")


def parse_revision(buf: str, ids: list[str]) -> dict[str, dict]:
    """Parse (possibly partial) model output into {block_id: {"text", "reason", "done"}}.
    Tolerates a marker cut off at the end of a streaming buffer, and a single-target answer with no markers."""
    out: dict[str, dict] = {}
    tail = re.search(r"<{1,3}(?:[A-Z]+(?: [\w-]*)?>{0,2})?$", buf)   # a marker still arriving: hide it
    if tail and not _MARK.match(buf[tail.start():]):
        buf = buf[:tail.start()]
    marks = list(_MARK.finditer(buf))
    if not marks:
        if len(ids) == 1 and buf.strip():
            out[ids[0]] = {"text": buf.strip("\n"), "reason": "", "done": False}
        return out
    cur, field = None, None
    for n, m in enumerate(marks):
        seg = buf[m.end(): marks[n + 1].start() if n + 1 < len(marks) else len(buf)].strip("\n")
        tag = m.group(1)
        if tag.startswith("BLOCK "):
            cur = tag[6:].strip()
            if cur in ids:
                out[cur] = {"text": seg, "reason": "", "done": False}
            field = "text"
        elif tag == "REASON" and cur in out:
            out[cur]["reason"] = seg.strip()
            field = "reason"
        elif tag == "END" and cur in out:
            out[cur]["done"] = True
            cur = field = None
    return out


class Reviser:
    def __init__(self, orch, drafts: DraftStore, store: ConversationStore):
        self.orch, self.drafts, self.store = orch, drafts, store

    async def revise(self, did: str, block_ids: list[str], comment: str, quote: str, settings: dict,
                     opts: dict, emit: Emit, previous: dict | None = None) -> None:
        """previous: {"id", "text", "reason"} of a rejected suggestion this one retries (one target block)."""
        meta = self.drafts.meta(did)
        blocks = self.drafts.blocks(did)
        pos = {b["block_id"]: i for i, b in enumerate(blocks)}
        targets = sorted([blocks[pos[i]] for i in dict.fromkeys(block_ids) if i in pos], key=lambda b: pos[b["block_id"]])[:MAX_TARGETS]
        if not targets:
            return await emit({"type": "draft_error", "draft_id": did, "message": "that paragraph no longer exists"})
        ids = [b["block_id"] for b in targets]
        sugg = {b["block_id"]: self.drafts.create_suggestion(did, b["block_id"], comment, quote,
                                                             (previous or {}).get("id", "")) for b in targets}
        for s in sugg.values():
            await emit({"type": "suggestion", "draft_id": did, "suggestion": s})
        await emit({"type": "ai_presence", "draft_id": did, "block_ids": ids, "stage": "reading sources"})
        try:
            await self._run(did, meta, blocks, pos, targets, ids, sugg, comment, quote, settings, opts, emit, previous)
        except asyncio.CancelledError:
            await self._cancel_open(did, sugg, emit)
            raise
        except Exception as e:
            await self._cancel_open(did, sugg, emit)
            await emit({"type": "draft_error", "draft_id": did, "message": f"AI revision failed: {e}"})
        finally:
            await emit({"type": "ai_presence", "draft_id": did, "block_ids": [], "stage": ""})

    async def _run(self, did, meta, blocks, pos, targets, ids, sugg, comment, quote, settings, opts, emit, previous=None):
        cfg = config.load()
        orch = self.orch
        # ---- sources: the draft's own (same labels, so existing [S#] stay valid) + new ones for this feedback
        known = meta["sources"]
        r = await orch.retrieval.Retrieve(pb.RetrieveRequest(ids=[x["id"] for x in known]))
        content = {s.id: s for s in r.sources}
        sources = [{**x, "kind": content[x["id"]].kind, "content": content[x["id"]].content, "topic": content[x["id"]].topic}
                   for x in known if x["id"] in content]
        topics = list(dict.fromkeys(x["id"].split("/")[0] for x in known if "/" in x["id"]))
        query = " ".join([comment, quote, *(b["text"][:400] for b in targets)])[:1500]
        r = await orch.retrieval.Retrieve(pb.RetrieveRequest(query=query, topics=topics, top_k=NEW_SOURCES))
        n = max([int(x["label"][1:]) for x in known if re.fullmatch(r"S\d+", x.get("label", ""))] or [0])
        have = {x["id"] for x in known}
        new = []
        for s in r.sources:
            if s.id in have or len(new) >= NEW_SOURCES:
                continue
            n += 1
            have.add(s.id)
            new.append({"label": f"S{n}", "id": s.id, "title": s.title, "authority": s.authority, "kind": s.kind,
                        "content": s.content, "topic": s.topic, "original_path": s.original_path})
        sources += new

        # ---- prompt
        msg = self.store.get_message(meta["message_id"]) or {"meta": {}}
        question = self.question(meta["session_id"], meta["message_id"])
        mode = (msg["meta"].get("mode") or "kb")
        mode = {"web": "hybrid", "kb_web": "kb", "chat": "kb"}.get(mode, mode)
        strict = bool(opts.get("strict", settings.get("strict", False)))
        provider = opts.get("provider") or settings.get("provider") or cfg["llm"]["default_provider"]
        model = opts.get("model") or settings.get("models", {}).get(provider, "")
        intent = meta.get("intent") or "essay"
        system = build_system(config.path("kb"), intent, topics[:3], strict, mode) + REVISE_RULES
        first, last = pos[ids[0]], pos[ids[-1]]
        user, _ = build_revise_user(
            question, intent, [b["text"] for b in blocks if kind_of(b["text"]) == "heading"],
            word_count(blocks), meta.get("word_limit"),
            blocks[first - 1]["text"] if first > 0 else "", targets,
            blocks[last + 1]["text"] if last + 1 < len(blocks) else "", comment, quote, sources,
            previous=previous, preferences=self.drafts.recent_feedback(meta["user_id"]))

        # ---- stream into the suggestions
        await emit({"type": "ai_presence", "draft_id": did, "block_ids": ids, "stage": "writing"})
        buf, last_emit, sent = "", 0.0, {}
        call = orch.llm.Generate(pb.GenerateRequest(provider=provider, system_prompt=system, user_prompt=user,
                                                    model=model, api_key=settings.get("api_keys", {}).get(provider, "")))
        error = ""
        try:
            async for tok in call:
                if tok.error:
                    error = tok.error
                    break
                if tok.text == RESET:
                    buf = ""
                    continue
                buf += tok.text or ""
                if time.time() - last_emit > 0.08:
                    last_emit = time.time()
                    await self._emit_text(did, sugg, parse_revision(buf, ids), sent, emit)
        finally:
            call.cancel()
        if error:
            raise RuntimeError(error)
        parsed = parse_revision(buf, ids)
        await self._emit_text(did, sugg, parsed, sent, emit)

        # ---- check and open for review
        cited = set()
        for bid in ids:
            s = sugg[bid]
            p = parsed.get(bid)
            if p is None:
                self.drafts.cancel_suggestion(s["id"])
                await emit({"type": "suggestion", "draft_id": did, "suggestion": self.drafts.suggestion(s["id"])})
                continue
            text = p["text"].strip()
            v = validate(text, sources, mode) if text else {"verdict": "n/a"}
            if v.get("unsupported_authorities"):
                in_kb, unverified = await orch.check_authorities(v["unsupported_authorities"])
                v.update(unsupported_authorities=unverified, verified_elsewhere_in_kb=in_kb)
                if v["verdict"] in ("warn", "fail") and not v.get("invalid_labels") and not unverified:
                    v["verdict"] = "pass"
            if v.get("verdict") == "fail" and v.get("no_citation") and not re.search(r"\[S\d+\]", targets[ids.index(bid)]["text"]):
                v["verdict"] = "pass"   # the block had no citation before either (e.g. a heading or a link sentence)
            cited |= set(re.findall(r"\[(S\d+)\]", text))
            done = self.drafts.finish_suggestion(s["id"], text, p["reason"] or "Revised as you asked.", v)
            await emit({"type": "suggestion", "draft_id": did, "suggestion": done})
        added = self.drafts.add_sources(did, [x for x in new if x["label"] in cited])
        if added:
            await emit({"type": "draft_sources", "draft_id": did,
                        "sources": [{**a, "snippet": next(x["content"][:400] for x in new if x["id"] == a["id"])} for a in added]})

    async def _emit_text(self, did, sugg, parsed, sent, emit):
        for bid, p in parsed.items():
            if sent.get(bid) != p["text"]:
                sent[bid] = p["text"]
                await emit({"type": "suggestion_text", "draft_id": did, "suggestion_id": sugg[bid]["id"], "text": p["text"]})

    async def _cancel_open(self, did, sugg, emit):
        for s in sugg.values():
            cur = self.drafts.suggestion(s["id"])
            if cur and cur["status"] == "streaming":
                self.drafts.cancel_suggestion(s["id"])
                await emit({"type": "suggestion", "draft_id": did, "suggestion": self.drafts.suggestion(s["id"])})

    def question(self, session_id: str, message_id: str) -> str:
        q = ""
        for m in self.store.messages(session_id):
            if m["id"] == message_id:
                return q
            if m["role"] == "user":
                q = m["content"]
        return q
