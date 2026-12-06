"""The weekly workflow's inbox: one file per item, filed by date (weekly_workflow/README.md).

weekly_workflow/
  user_feedback/<date>/<time>-<up|down>-<trace>.md     your 👍 / 👎 + comment on a specific answer
  user_feedback/<date>/<time>-draft-<outcome>-<id>.md   co-editing: a suggested revision accepted / rejected (+ why)
  draft_feedback.jsonl                                   the same co-editing outcomes, one JSON line each
  knowledge_gaps/<date>/<time>-<reason>-<trace>.md      found by the system: authorities the answer needed but the
                                                         knowledge base lacks, web sources used, invalid citations
  inbox.md                                               every item still open, rewritten whenever one arrives

Items with something to act on start as `status: open` (a 👎 with a comment, a rejection with a reason, a rewrite
after accepting, a knowledge gap); the rest are `noted`. The weekly run sets `learned` (feedback) or `fixed` /
`needs-manual` / `wontfix` (gaps); set `fixed` or `wontfix` yourself when you deal with one by hand.
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from .. import config

GAP_SECTION = re.compile(r"(?:Gaps in the knowledge base|not in the (?:knowledge base|documents))", re.I)
ITALIC = re.compile(r"\*([A-Z][^*\n]{2,80}?)\*")
NOT_IN_KB = re.compile(r"([^.\n]{0,90})\[authority not in knowledge base\]")


def root() -> Path:
    return config.path("workflow")


def _day(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts or dt.datetime.now().timestamp()).date().isoformat()


def _write(kind: str, trace: dict, tag: str, body: list[str], status: str = "open") -> Path:
    day = _day(float(trace.get("ts") or 0) or None)
    d = root() / kind / day
    d.mkdir(parents=True, exist_ok=True)
    t = dt.datetime.now().strftime("%H%M%S")
    p = d / f"{t}-{tag}-{trace.get('trace_id', 'x')}.md"
    head = [f"status: {status}", f"trace: {trace.get('trace_id')}", f"topics: {', '.join(trace.get('topics') or []) or '-'}",
            f"intent: {trace.get('intent')}", f"confidence: {trace.get('confidence')}", "",
            "## Question", "", (trace.get("question") or "").strip(), ""]
    p.write_text("\n".join(head + body) + "\n")
    write_inbox()
    return p


def missing_authorities(answer: str) -> list[str]:
    """Authorities the model said it needed but could not find in the sources."""
    found = []
    m = GAP_SECTION.search(answer or "")
    if m:
        tail = answer[m.start():].replace("**", "")
        for x in ITALIC.findall(tail):
            x = x.strip()
            if not x.endswith(".") and len(x.split()) <= 8 and x not in found:
                found.append(x)
    for x in NOT_IN_KB.findall(answer or ""):
        x = x.strip(" -*\t")[-90:]
        if x and x not in found:
            found.append(x)
    return found


def record_gap(trace: dict, reason: str, details: list[str] | None = None) -> Path:
    src = [f"- [{s.get('label')}] {s.get('id')}" for s in (trace.get("sources") or [])][:8]
    body = [f"## Reason: {reason}", ""] + [f"- {d}" for d in (details or [])] + \
           ["", "## Sources it had", ""] + (src or ["- none"]) + \
           ["", "## Fix", "", "Add the missing law (Law folder, or download into kb/topics/<topic>/raw/ with "
            "`original: 'downloaded: <url>'`), or write a note; then ingest + index build; then set status: fixed."]
    return _write("knowledge_gaps", trace, re.sub(r"\W+", "-", reason)[:30], body)


def record_feedback(trace: dict, rating: int, comment: str = "", category: str = "") -> Path:
    ans = (trace.get("answer") or "").strip()
    body = [f"## Rating: {'👍 helpful' if rating > 0 else '👎 not helpful'}" + (f" ({category})" if category else ""), "",
            "## Your comment", "", comment.strip() or "(none)", "",
            "## Answer given", "", ans[:6000] + ("\n\n[…truncated]" if len(ans) > 6000 else "")]
    # only a 👎 with a comment says what to change; the rest is kept as a record ("noted")
    learnable = rating < 0 and comment.strip()
    return _write("user_feedback", trace, "up" if rating > 0 else "down", body, "open" if learnable else "noted")


DRAFT_OUTCOMES = {"accepted": "✅ accepted", "rejected": "❌ rejected", "dismissed": "⚠︎ dismissed (paragraph had changed)",
                  "edited_after_accept": "✎ accepted, then changed by you"}


def record_draft_feedback(item: dict) -> Path:
    """Co-editing: what happened to one of the model's suggested revisions. Written next to the 👍/👎 feedback (so the
    inbox lists it) and appended to draft_feedback.jsonl (counted and learned from by `python -m legalbot.weekly`).
    item: outcome, suggestion_id, trace_id, question, intent, topics, request, quote, original, suggestion, reason,
          why_rejected, after (the user's text after editing an accepted suggestion), attempt."""
    import json
    trace = {"trace_id": item.get("suggestion_id", "x"), "question": item.get("question", ""),
             "topics": item.get("topics") or [], "intent": item.get("intent"), "confidence": "-"}
    sec = lambda title, text: [f"## {title}", "", (text or "").strip()[:4000] or "(none)", ""]
    body = [f"## Co-editing: {DRAFT_OUTCOMES.get(item['outcome'], item['outcome'])}" +
            (f" (attempt {item['attempt']})" if item.get("attempt", 1) > 1 else ""), ""]
    body += sec("What you asked the AI", item.get("request"))
    if item.get("quote"):
        body += sec("Passage you selected", item["quote"])
    if item.get("why_rejected"):
        body += sec("Why you rejected it", item["why_rejected"])
    body += sec("Paragraph before", item.get("original"))
    body += sec("AI suggestion", item.get("suggestion"))
    body += sec("AI's reason", item.get("reason"))
    if item.get("after") is not None:
        body += sec("What you changed it to", item["after"])
    body += ["## Use", "", "Patterns here (what gets rejected, what you rewrite after accepting) show where the answer style "
             "in kb/style/ should change. This is style feedback only, never evidence for the knowledge base.", ""]
    learnable = item.get("why_rejected") or item["outcome"] == "edited_after_accept"
    path = _write("user_feedback", trace, "draft-" + item["outcome"].replace("_", "-"), body, "open" if learnable else "noted")
    with (root() / "draft_feedback.jsonl").open("a") as f:
        f.write(json.dumps({**{k: v for k, v in item.items() if k != "original"}, "ts": dt.datetime.now().timestamp(),
                            "file": path.relative_to(root()).as_posix()}) + "\n")
    return path


def items(kind: str) -> list[dict]:
    """Every item of one kind (user_feedback / knowledge_gaps), oldest first: path, status, question, text."""
    out = []
    for p in sorted((root() / kind).glob("*/*.md")):
        text = p.read_text(errors="ignore")
        lines = text.splitlines()
        status = lines[0].split(":", 1)[1].strip() if lines and lines[0].startswith("status:") else "open"
        q = next((lines[i + 2] for i, l in enumerate(lines) if l == "## Question" and i + 2 < len(lines)), "")
        out.append({"path": p, "status": status, "question": q, "text": text})
    return out


def set_status(path: Path, status: str, note: str = "") -> None:
    t = path.read_text()
    path.write_text(re.sub(r"^status: [\w-]+", f"status: {status}", t, count=1)
                    + (f"\n## {dt.date.today()}: {status}\n\n{note}\n" if note else ""))


def open_counts() -> dict:
    return {k: sum(x["status"] == "open" for x in items(k)) for k in ("user_feedback", "knowledge_gaps")}


def write_inbox() -> Path:
    """inbox.md: everything still open, newest first. The weekly run works through it; you can too."""
    def line(x):
        rel = x["path"].relative_to(root()).as_posix()
        return f"- [{x['path'].parent.name}] [{x['path'].stem.split('-', 1)[1][:40]}]({rel}) {x['question'][:110]}"
    fb = [x for x in items("user_feedback") if x["status"] == "open"][::-1]
    gaps = items("knowledge_gaps")
    open_gaps = [x for x in gaps if x["status"] == "open"][::-1]
    manual = sum(x["status"] == "needs-manual" for x in gaps)
    L = ["# Inbox: open items", "",
         f"{len(fb)} feedback · {len(open_gaps)} knowledge gaps open · {manual} gaps need a manual download "
         "(see logging/gap_fixes/ and logging/LOG.md)", "",
         "`python -m legalbot.weekly --until learn` learns from the feedback; `--until gaps` also fixes the gaps.", "",
         "## Your feedback (👍 / 👎 with comments, co-editing)", ""] + ([line(x) for x in fb[:60]] or ["- none"]) + \
        ["", "## Knowledge gaps", ""] + ([line(x) for x in open_gaps[:60]] or ["- none"]) + \
        ([f"- … and {len(open_gaps) - 60} more"] if len(open_gaps) > 60 else [])
    out = root() / "inbox.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L) + "\n")
    return out
