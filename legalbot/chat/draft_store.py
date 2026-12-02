"""Draft Store (SQLite): an answer opened as a live draft the user and the model finish together.

A draft is an ordered list of blocks (heading / paragraph / list ...). Each block has a stable id and its own revision
number, so edits are addressed by block id (never by character offset) and a stale edit is detected by `base_rev`.
Every change is appended to `draft_ops` with a server-assigned `seq` (the single source of order for the draft).
See docs/CO_EDITING.md.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS drafts (
  id TEXT PRIMARY KEY, session_id TEXT, message_id TEXT, user_id TEXT, title TEXT, intent TEXT,
  word_limit INTEGER, head_seq INTEGER DEFAULT 0, created REAL, updated REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_drafts_message ON drafts(message_id, user_id);
CREATE TABLE IF NOT EXISTS draft_blocks (
  draft_id TEXT, block_id TEXT, ord INTEGER, kind TEXT, text TEXT, rev INTEGER, author TEXT,
  PRIMARY KEY (draft_id, block_id)
);
CREATE TABLE IF NOT EXISTS draft_ops (
  draft_id TEXT, seq INTEGER, kind TEXT, block_id TEXT, payload TEXT, actor TEXT, ts REAL,
  PRIMARY KEY (draft_id, seq)
);
CREATE TABLE IF NOT EXISTS draft_versions (
  draft_id TEXT, seq INTEGER, label TEXT, snapshot TEXT, ts REAL
);
CREATE TABLE IF NOT EXISTS draft_suggestions (
  id TEXT PRIMARY KEY, draft_id TEXT, block_id TEXT, base_rev INTEGER, comment TEXT, quote TEXT, new_text TEXT,
  reason TEXT, status TEXT, validation TEXT, created REAL, resolved REAL
);
CREATE INDEX IF NOT EXISTS idx_suggestions_draft ON draft_suggestions(draft_id, status);
"""
# suggestion status: streaming -> open -> accepted | rejected ; open -> stale (the block changed after the model read it)
#                    streaming -> cancelled (stopped, failed, or the server restarted mid-stream)
LIVE = ("streaming", "open", "stale")

_FENCE = re.compile(r"^\s*(```|~~~)")
_WORD = re.compile(r"\b[\w’'-]+\b")
# trailing sections the bot appends after the answer itself; not counted against the word limit
_TRAILER = re.compile(r"^\**\s*(?:Gaps in the knowledge base|Web sources|Accuracy check)", re.I)


# a short block that only explains the [background] tag, e.g. "Parts marked [background] come from general knowledge."
BACKGROUND_NOTE = re.compile(r"^\W*[^\n]{0,80}\b(?:marked|tagged|labell?ed)\s+\[background\][^\n]{0,160}$", re.I)


def kind_of(text: str) -> str:
    t = text.lstrip()
    if t.startswith("#"):
        return "heading"
    if re.match(r"(?:[-*+]|\d+[.)])\s", t):
        return "list"
    if t.startswith(">"):
        return "quote"
    if t.startswith(("```", "~~~")):
        return "code"
    if t.startswith("|"):
        return "table"
    if re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", t.strip()):
        return "rule"
    return "para"


def split_blocks(markdown: str) -> list[str]:
    """Split an answer into blocks: blank lines separate blocks, a heading line is always its own block, and fenced
    code stays in one piece."""
    blocks: list[str] = []
    cur: list[str] = []
    fenced = False

    def flush():
        if cur and "".join(cur).strip():
            blocks.append("\n".join(cur).strip("\n"))
        cur.clear()

    for line in (markdown or "").replace("\r\n", "\n").split("\n"):
        if _FENCE.match(line):
            if not fenced:
                flush()
            cur.append(line)
            fenced = not fenced
            if not fenced:
                flush()
            continue
        if fenced:
            cur.append(line)
        elif not line.strip():
            flush()
        elif line.lstrip().startswith("#"):
            flush()
            cur.append(line)
            flush()
        else:
            cur.append(line)
    flush()
    return blocks


def word_count(blocks: list[dict]) -> int:
    """Words in the answer itself: stops at the bot's trailing lists, ignores citation labels and headings' #."""
    n = 0
    for b in blocks:
        t = b["text"]
        if _TRAILER.match(t.lstrip("# ")):
            break
        if b["kind"] in ("rule", "code"):
            continue
        t = re.sub(r"\[(?:S|W)\d+\]|\[background\]", "", t).lstrip("#")
        n += len(_WORD.findall(t))
    return n


class DraftStore:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)
            if "sources" not in {r[1] for r in self._db.execute("PRAGMA table_info(drafts)")}:
                self._db.execute("ALTER TABLE drafts ADD COLUMN sources TEXT DEFAULT '[]'")
            have = {r[1] for r in self._db.execute("PRAGMA table_info(draft_suggestions)")}
            for col, typ in (("original", "TEXT DEFAULT ''"), ("feedback", "TEXT DEFAULT ''"),
                             ("parent_id", "TEXT DEFAULT ''"), ("edited_after", "INTEGER DEFAULT 0")):
                if col not in have:   # original: the block as the model read it; feedback: why it was rejected;
                    # parent_id: the rejected suggestion this one retries; edited_after: user changed it after accepting
                    self._db.execute(f"ALTER TABLE draft_suggestions ADD COLUMN {col} {typ}")
            # a revision cannot survive a restart: its stream is gone
            self._db.execute("UPDATE draft_suggestions SET status='cancelled' WHERE status='streaming'")
            self._db.commit()

    # ---- create / read -------------------------------------------------------
    def create_from_message(self, message: dict, user_id: str, question: str = "") -> str:
        """Open an assistant answer as a draft (one draft per answer per user; opening again returns the same one).
        The draft is titled after the question; the note explaining [background] tags is left out (the draft is the
        student's own text, and the tags are hidden on screen anyway)."""
        row = self._db.execute("SELECT id FROM drafts WHERE message_id=? AND user_id=?",
                               (message["id"], user_id)).fetchone()
        if row:
            return row["id"]
        meta = message.get("meta") or {}
        validation = meta.get("validation") or {}
        texts = [t for t in split_blocks(message.get("content") or "") if not BACKGROUND_NOTE.search(t)] or [""]
        first = question or next((t for t in texts if kind_of(t) == "heading"), texts[0])
        title = re.sub(r"[*_`]+|\[(?:S|W)\d+\]", "", re.sub(r"^#+\s*", "", first.strip().split("\n")[0])).strip()
        title = (title[:77] + "…" if len(title) > 80 else title) or "Draft"
        did, now = uuid.uuid4().hex[:12], time.time()
        with self._lock:
            self._db.execute("INSERT INTO drafts (id, session_id, message_id, user_id, title, intent, word_limit, "
                             "head_seq, created, updated) VALUES (?,?,?,?,?,?,?,0,?,?)",
                             (did, message["session_id"], message["id"], user_id, title, meta.get("intent") or "",
                              validation.get("word_limit"), now, now))
            srcs = [{k: x.get(k, "") for k in ("label", "id", "title", "authority", "original_path")}
                    for x in meta.get("sources") or []]
            self._db.execute("UPDATE drafts SET sources=? WHERE id=?", (json.dumps(srcs), did))
            for i, t in enumerate(texts):
                self._db.execute("INSERT INTO draft_blocks VALUES (?,?,?,?,?,?,?)",
                                 (did, _bid(), i, kind_of(t), t, 1, "ai"))
            self._db.commit()
            self.save_version(did, "AI draft")
        return did

    def owns(self, draft_id: str, user_id: str) -> bool:
        return bool(self._db.execute("SELECT 1 FROM drafts WHERE id=? AND user_id=?", (draft_id, user_id)).fetchone())

    def blocks(self, draft_id: str) -> list[dict]:
        rows = self._db.execute("SELECT block_id, kind, text, rev, author FROM draft_blocks WHERE draft_id=? "
                                "ORDER BY ord", (draft_id,)).fetchall()
        return [dict(r) for r in rows]

    def state(self, draft_id: str) -> dict:
        d = dict(self._db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone())
        blocks = self.blocks(draft_id)
        return {"draft_id": d["id"], "session_id": d["session_id"], "message_id": d["message_id"],
                "title": d["title"], "intent": d["intent"], "word_limit": d["word_limit"],
                "head_seq": d["head_seq"], "words": word_count(blocks), "blocks": blocks,
                "sources": json.loads(d.get("sources") or "[]"), "suggestions": self.suggestions(draft_id)}

    def meta(self, draft_id: str) -> dict:
        d = dict(self._db.execute("SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone())
        d["sources"] = json.loads(d.get("sources") or "[]")
        return d

    def add_sources(self, draft_id: str, new: list[dict]) -> list[dict]:
        """Remember sources a revision brought in (labels continue after the draft's own), so [S#] stays resolvable."""
        with self._lock:
            cur = self.meta(draft_id)["sources"]
            have = {x["id"] for x in cur}
            add = [{k: x.get(k, "") for k in ("label", "id", "title", "authority", "original_path")}
                   for x in new if x["id"] not in have]
            if add:
                self._db.execute("UPDATE drafts SET sources=? WHERE id=?", (json.dumps(cur + add), draft_id))
                self._db.commit()
            return add

    def for_session(self, session_id: str, user_id: str) -> dict[str, str]:
        """message_id -> draft_id, so the chat can show which answers already have a draft."""
        rows = self._db.execute("SELECT message_id, id FROM drafts WHERE session_id=? AND user_id=?",
                                (session_id, user_id)).fetchall()
        return {r["message_id"]: r["id"] for r in rows}

    def to_markdown(self, draft_id: str) -> str:
        return "\n\n".join(b["text"] for b in self.blocks(draft_id) if b["text"].strip()) + "\n"

    # ---- edits ---------------------------------------------------------------
    def edit_block(self, draft_id: str, block_id: str, base_rev: int, text: str, actor: str = "user") -> tuple[str, dict | None, int]:
        """Replace one block's text. Returns ("ok", block, seq), ("conflict", current_block, head_seq) when base_rev is
        not the block's current revision, or ("missing", None, head_seq) when the block was deleted."""
        with self._lock:
            b = self._block(draft_id, block_id)
            if b is None:
                return "missing", None, self._head(draft_id)
            if b["rev"] != base_rev:
                return "conflict", b, self._head(draft_id)
            if text == b["text"]:
                return "ok", b, self._head(draft_id)
            author = actor if b["author"] == actor else "mixed"
            rev = b["rev"] + 1
            self._db.execute("UPDATE draft_blocks SET text=?, kind=?, rev=?, author=? WHERE draft_id=? AND block_id=?",
                             (text, kind_of(text), rev, author, draft_id, block_id))
            seq = self._op(draft_id, "edit", block_id, {"text": text, "rev": rev}, actor)
            self._db.commit()
            return "ok", self._block(draft_id, block_id), seq

    def insert_block(self, draft_id: str, after_block_id: str | None, text: str = "", actor: str = "user") -> tuple[dict, int]:
        """Insert a new block after `after_block_id` (None = at the top)."""
        with self._lock:
            after = self._block(draft_id, after_block_id) if after_block_id else None
            pos = (self._ord(draft_id, after_block_id) + 1) if after else 0
            self._db.execute("UPDATE draft_blocks SET ord=ord+1 WHERE draft_id=? AND ord>=?", (draft_id, pos))
            bid = _bid()
            self._db.execute("INSERT INTO draft_blocks VALUES (?,?,?,?,?,?,?)",
                             (draft_id, bid, pos, kind_of(text), text, 1, actor))
            seq = self._op(draft_id, "insert_block", bid, {"after": after_block_id if after else None, "text": text}, actor)
            self._db.commit()
            return self._block(draft_id, bid), seq

    def delete_block(self, draft_id: str, block_id: str, actor: str = "user") -> int | None:
        with self._lock:
            pos = self._ord(draft_id, block_id)
            if pos is None:
                return None
            self._db.execute("DELETE FROM draft_blocks WHERE draft_id=? AND block_id=?", (draft_id, block_id))
            self._db.execute("UPDATE draft_blocks SET ord=ord-1 WHERE draft_id=? AND ord>?", (draft_id, pos))
            seq = self._op(draft_id, "delete_block", block_id, {}, actor)
            self._db.commit()
            return seq

    def ops_since(self, draft_id: str, seq: int) -> list[dict]:
        rows = self._db.execute("SELECT seq, kind, block_id, payload, actor, ts FROM draft_ops WHERE draft_id=? AND "
                                "seq>? ORDER BY seq", (draft_id, seq)).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    # ---- suggestions (the model's proposed replacement for one block) ---------
    def create_suggestion(self, draft_id: str, block_id: str, comment: str, quote: str = "", parent_id: str = "") -> dict | None:
        with self._lock:
            b = self._block(draft_id, block_id)
            if b is None:
                return None
            sid = "s" + uuid.uuid4().hex[:10]
            self._db.execute("INSERT INTO draft_suggestions (id, draft_id, block_id, base_rev, comment, quote, new_text, "
                             "reason, status, validation, created, original, parent_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             (sid, draft_id, block_id, b["rev"], comment, quote, "", "", "streaming", "{}", time.time(),
                              b["text"], parent_id))
            self._db.commit()
            return self.suggestion(sid)

    def suggestion(self, sid: str) -> dict | None:
        r = self._db.execute("SELECT * FROM draft_suggestions WHERE id=?", (sid,)).fetchone()
        return {**dict(r), "validation": json.loads(r["validation"] or "{}")} if r else None

    def suggestions(self, draft_id: str) -> list[dict]:
        rows = self._db.execute("SELECT id FROM draft_suggestions WHERE draft_id=? AND status IN (?,?,?) ORDER BY created",
                                (draft_id, *LIVE)).fetchall()
        return [self.suggestion(r[0]) for r in rows]

    def finish_suggestion(self, sid: str, new_text: str, reason: str, validation: dict) -> dict:
        """Streaming finished: open for review, or stale if the user changed the block meanwhile."""
        with self._lock:
            s = self.suggestion(sid)
            b = self._block(s["draft_id"], s["block_id"])
            status = "open" if b and b["rev"] == s["base_rev"] else "stale"
            self._db.execute("UPDATE draft_suggestions SET new_text=?, reason=?, validation=?, status=? WHERE id=?",
                             (new_text, reason, json.dumps(validation), status, sid))
            self._db.commit()
            return self.suggestion(sid)

    def cancel_suggestion(self, sid: str) -> None:
        self._resolve(sid, "cancelled", only=("streaming",))

    def mark_stale(self, draft_id: str, block_id: str) -> list[dict]:
        """The user edited or deleted a block: its open suggestions no longer fit the text."""
        with self._lock:
            ids = [r[0] for r in self._db.execute("SELECT id FROM draft_suggestions WHERE draft_id=? AND block_id=? "
                                                  "AND status='open'", (draft_id, block_id))]
            for i in ids:
                self._db.execute("UPDATE draft_suggestions SET status='stale' WHERE id=?", (i,))
            self._db.commit()
            return [self.suggestion(i) for i in ids]

    def reject_suggestion(self, sid: str, reason: str = "") -> dict | None:
        if reason:
            with self._lock:
                self._db.execute("UPDATE draft_suggestions SET feedback=? WHERE id=?", (reason[:2000], sid))
        return self._resolve(sid, "rejected", only=LIVE)

    def claim_edit_after_accept(self, draft_id: str, block_id: str) -> dict | None:
        """The user edited a block whose text came from an accepted suggestion: return that suggestion once
        (so the follow-up edit is logged once), else None."""
        with self._lock:
            r = self._db.execute("SELECT id FROM draft_suggestions WHERE draft_id=? AND block_id=? AND status='accepted' "
                                 "AND edited_after=0 ORDER BY resolved DESC LIMIT 1", (draft_id, block_id)).fetchone()
            if not r:
                return None
            self._db.execute("UPDATE draft_suggestions SET edited_after=1 WHERE id=?", (r[0],))
            self._db.commit()
            return self.suggestion(r[0])

    def recent_feedback(self, user_id: str, limit: int = 6) -> list[dict]:
        """This user's latest reasons for rejecting the model's revisions (style preferences for the next prompt)."""
        rows = self._db.execute("SELECT s.comment, s.feedback FROM draft_suggestions s JOIN drafts d ON d.id=s.draft_id "
                                "WHERE d.user_id=? AND s.status='rejected' AND s.feedback<>'' ORDER BY s.resolved DESC "
                                "LIMIT ?", (user_id, limit)).fetchall()
        return [{"request": r[0], "why_rejected": r[1]} for r in rows]

    def accept_suggestion(self, sid: str, force: bool = False) -> tuple[str, list[tuple]]:
        """Apply a suggestion. Returns (result, events): result is ok | stale | gone; events are
        ("updated", block, seq), ("inserted", block, after_id, seq), ("deleted", block_id, seq).
        `force` applies a stale suggestion anyway (the user chose "apply anyway")."""
        with self._lock:
            s = self.suggestion(sid)
            if not s or s["status"] not in ("open", "stale"):
                return "gone", []
            did, bid = s["draft_id"], s["block_id"]
            b = self._block(did, bid)
            if b is None:
                self._resolve(sid, "rejected")
                return "gone", []
            if b["rev"] != s["base_rev"] and not force:
                self._db.execute("UPDATE draft_suggestions SET status='stale' WHERE id=?", (sid,))
                self._db.commit()
                return "stale", []
            parts = split_blocks(s["new_text"])
            events: list[tuple] = []
            if not parts:   # the model proposed removing the paragraph
                events.append(("deleted", bid, self.delete_block(did, bid, actor="ai")))
            else:
                res, blk, seq = self.edit_block(did, bid, b["rev"], parts[0], actor="ai")
                events.append(("updated", blk, seq))
                after = bid
                for extra in parts[1:]:
                    nb, seq = self.insert_block(did, after, extra, actor="ai")
                    events.append(("inserted", nb, after, seq))
                    after = nb["block_id"]
            self._resolve(sid, "accepted")
            # other suggestions on the same block were written against the old text
            for other in self.mark_stale(did, bid):
                events.append(("stale", other))
            return "ok", events

    def _resolve(self, sid, status, only=None) -> dict | None:
        with self._lock:
            s = self.suggestion(sid)
            if not s or (only and s["status"] not in only):
                return None
            self._db.execute("UPDATE draft_suggestions SET status=?, resolved=? WHERE id=?", (status, time.time(), sid))
            self._db.commit()
            return self.suggestion(sid)

    # ---- versions ------------------------------------------------------------
    def save_version(self, draft_id: str, label: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO draft_versions VALUES (?,?,?,?,?)",
                             (draft_id, self._head(draft_id), label, self.to_markdown(draft_id), time.time()))
            self._db.commit()

    def versions(self, draft_id: str) -> list[dict]:
        rows = self._db.execute("SELECT seq, label, snapshot, ts FROM draft_versions WHERE draft_id=? ORDER BY ts",
                                (draft_id,)).fetchall()
        return [dict(r) for r in rows]

    def delete_for_session(self, session_id: str) -> None:
        with self._lock:
            ids = [r[0] for r in self._db.execute("SELECT id FROM drafts WHERE session_id=?", (session_id,))]
            for t in ("draft_blocks", "draft_ops", "draft_versions", "draft_suggestions"):
                self._db.executemany(f"DELETE FROM {t} WHERE draft_id=?", [(i,) for i in ids])
            self._db.execute("DELETE FROM drafts WHERE session_id=?", (session_id,))
            self._db.commit()

    # ---- internals -----------------------------------------------------------
    def _block(self, draft_id, block_id) -> dict | None:
        r = self._db.execute("SELECT block_id, kind, text, rev, author FROM draft_blocks WHERE draft_id=? AND "
                             "block_id=?", (draft_id, block_id)).fetchone()
        return dict(r) if r else None

    def _ord(self, draft_id, block_id) -> int | None:
        r = self._db.execute("SELECT ord FROM draft_blocks WHERE draft_id=? AND block_id=?", (draft_id, block_id)).fetchone()
        return r[0] if r else None

    def _head(self, draft_id) -> int:
        r = self._db.execute("SELECT head_seq FROM drafts WHERE id=?", (draft_id,)).fetchone()
        return r[0] if r else 0

    def _op(self, draft_id, kind, block_id, payload, actor) -> int:
        seq = self._head(draft_id) + 1
        now = time.time()
        self._db.execute("INSERT INTO draft_ops VALUES (?,?,?,?,?,?,?)",
                         (draft_id, seq, kind, block_id, json.dumps(payload), actor, now))
        self._db.execute("UPDATE drafts SET head_seq=?, updated=? WHERE id=?", (seq, now, draft_id))
        return seq


def _bid() -> str:
    return "b" + uuid.uuid4().hex[:8]
