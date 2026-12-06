"""The weekly workflow: feedback -> learn, knowledge gaps -> fill, retrieval quality -> eval, website questions -> mark.

  python -m legalbot.weekly                     run up to the step set in config.yaml (weekly.until, default report)
  python -m legalbot.weekly --until learn       steps 1-2: report, then learn from your feedback
  python -m legalbot.weekly --until gaps        steps 1-3: ... then fill knowledge gaps
  python -m legalbot.weekly --until site        steps 1-4: ... then mark the questions asked on the website
  python -m legalbot.weekly --only gaps         one step on its own
  python -m legalbot.weekly promote <trace_id> --source <section id> [--category paraphrase]
  python -m legalbot.weekly out-of-scope <trace_id>
                                                a question from the logs becomes a retrieval test case (eval/evalset.yaml)

Each run writes weekly_workflow/weeks/<date>-<time>/ (summary.md links everything it did):
  1. report  no Claude  the week in numbers: questions, fallbacks, weak answers, grounding warn/fail, missing law,
                        your 👍/👎, co-editing outcomes, retrieval quality (eval/evalset.yaml) against last week.
  2. learn   Claude     open 👎 comments and co-editing rejections / rewrites become answer-style rules (kb/style/).
                        Then the questions they came from are answered again and both answers marked: a file whose
                        answers got worse is restored (apply, test, auto-undo).
  3. gaps    Claude     legalbot.fix_gaps: official copies of the missing cases / Acts are downloaded and indexed.
  4. site    Claude     questions people asked on the website are marked (Opus); errors fix notes, rules are added
                        and re-tested the same way as step 2.
Nothing is committed. The guide: weekly_workflow/README.md.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import time
from collections import Counter
from pathlib import Path

import yaml

from . import config, train
from .obs import improve
from .obs.trace import find_trace

STEPS = ("report", "learn", "gaps", "site")
ROOT = config.ROOT


def weeks_dir() -> Path:
    return config.path("workflow") / "weeks"


# ------------------------------------------------------------------ 1. report (no Claude)
def _traces(cutoff: float) -> list[dict]:
    out = []
    for f in sorted((config.path("debug") / "logs").glob("*.jsonl")):
        if f.stem < dt.date.fromtimestamp(cutoff).isoformat():
            continue
        for line in f.read_text(errors="ignore").splitlines():
            try:
                t = json.loads(line)
            except ValueError:
                continue
            if float(t.get("ts", 0)) >= cutoff:
                out.append(t)
    return out


def report(days: int, out_dir: Path | None = None, metrics: dict | None = None) -> Path:
    """The week in numbers. metrics: retrieval quality now (eval/evalset.yaml); compared with the last week's run."""
    cutoff = time.time() - days * 86400
    traces = _traces(cutoff)
    site = [t for t in traces if t.get("user_id") != "auto-tester"]
    fb = [t for t in site if t.get("fallback")]
    low = [t for t in site if not t.get("fallback") and (t.get("confidence") or 1) < 0.6]
    bad = [t for t in site if t.get("validation_verdict") in ("warn", "fail")]
    missing_auth, missing_tok = Counter(), Counter()
    for t in site:
        ans = t.get("answer") or ""
        for m in improve.missing_authorities(ans):
            missing_auth[m] += 1
        for tok in ((t.get("retrieval_debug") or {}).get("bm25") or {}).get("missing_tokens", []):
            missing_tok[tok] += 1
    by_topic = Counter(tp for t in site for tp in (t.get("topics") or ["(unrouted)"]))
    since = dt.date.fromtimestamp(cutoff).isoformat()
    feedback = [x for x in improve.items("user_feedback") if x["path"].parent.name >= since]
    ups = sum("-up-" in x["path"].name for x in feedback)
    downs = [x for x in feedback if "-down-" in x["path"].name]
    gaps = improve.items("knowledge_gaps")
    gap_status = Counter(x["status"] for x in gaps)
    new_gaps = sum(x["path"].parent.name >= since for x in gaps)

    L = [f"# Weekly report: last {days} days (to {dt.date.today()})", "",
         f"{len(site)} questions on the site ({len(traces) - len(site)} more from the auto-tester) · {len(fb)} not "
         f"answered · {len(low)} low-confidence · {len(bad)} grounding warn/fail", "",
         f"Your feedback: {ups} 👍 · {len(downs)} 👎 · knowledge gaps: {new_gaps} new this week, "
         f"{gap_status['open']} open, {gap_status['needs-manual']} need a manual download", ""]
    L += _metrics_section(metrics)
    L += ["## Questions by topic", ""] + [f"- {k}: {v}" for k, v in by_topic.most_common()] + [""]

    def rows(title, items, extra):
        L.extend([f"## {title} ({len(items)})", ""])
        L.extend(f"- `{t['trace_id']}` {extra(t)} — {(t.get('question') or '')[:140]}" for t in items[-40:])
        L.append("")
    rows("Not answered (fallback)", fb, lambda t: f"**{t.get('fallback')}**")
    rows("Low-confidence answers", low, lambda t: f"conf {t.get('confidence')}")
    rows("Grounding warn / fail", bad, lambda t: f"**{t.get('validation_verdict')}**")
    L += ["## Your 👎 (with comments)", ""]
    L += [f"- [{x['status']}] {_section(x['text'], 'Your comment')[:160]} — {x['question'][:80]} "
          f"([file]({x['path'].relative_to(config.path('workflow')).as_posix()}))" for x in downs[::-1][:25]] or ["- none"]
    L += ["", "## Authorities the answers needed but the knowledge base lacks", ""]
    L += [f"- {k} ({v}×)" for k, v in missing_auth.most_common(40)] or ["- none recorded"]
    L += ["", "## Search words not found anywhere in the knowledge base", ""]
    L += [f"- {k} ({v}×)" for k, v in missing_tok.most_common(30)] or ["- none"]
    L += [""] + draft_feedback_section(cutoff)
    L += ["## What the next steps do with this", "",
          "- **learn** turns the open 👎 comments and co-editing rejections into rules, re-tests, undoes what hurt.",
          "- **gaps** downloads the missing authorities above (official sources) and re-indexes.",
          "- **site** marks the website answers above for legal accuracy and fixes the notes behind errors.",
          "- A question that should have been answered from a known section: "
          "`python -m legalbot.weekly promote <trace_id> --source <section id>` (then it is tested every week).", ""]
    out = (out_dir or config.path("workflow")) / "report.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L) + "\n")
    return out


def _metrics_section(m: dict | None) -> list[str]:
    if not m:
        return []
    prev = _last_metrics()
    L = ["## Retrieval quality (eval/evalset.yaml)", ""]
    if m.get("error"):
        return L + [f"- could not run: {m['error']}", ""]
    for k, v in m.items():
        if isinstance(v, (int, float)):
            was = prev.get(k) if prev else None
            delta = f" (last run {was:.3f}, {'+' if v - was >= 0 else ''}{v - was:.3f})" if isinstance(was, (int, float)) else ""
            L.append(f"- {k}: {v:.3f}{delta}" if isinstance(v, float) else f"- {k}: {v}{delta}")
    return L + ["", "A drop means retrieval got worse since the last run: check the latest changes to notes, aliases "
                    "or synonyms ([playbook](../../debug/playbook.md)).", ""]


def _last_metrics() -> dict | None:
    for d in sorted(weeks_dir().glob("*"), reverse=True)[1:]:   # [0] is this run
        f = d / "metrics.json"
        if f.exists():
            return json.loads(f.read_text())
    return None


def draft_feedback_section(cutoff: float) -> list[str]:
    """Co-editing: how the model's suggested revisions fared (weekly_workflow/draft_feedback.jsonl)."""
    f = config.path("workflow") / "draft_feedback.jsonl"
    items = []
    for line in (f.read_text().splitlines() if f.exists() else []):
        try:
            x = json.loads(line)
        except ValueError:
            continue
        if float(x.get("ts", 0)) >= cutoff:
            items.append(x)
    c = Counter(x["outcome"] for x in items)
    decided = c["accepted"] + c["rejected"]
    L = ["## Co-editing: the AI's suggested revisions", "",
         f"{len(items)} outcomes · {c['accepted']} accepted · {c['rejected']} rejected · {c['dismissed']} dismissed after "
         f"you changed the paragraph · {c['edited_after_accept']} accepted then rewritten by you"
         + (f" · acceptance rate {round(100 * c['accepted'] / decided)}%" if decided else ""), ""]
    reasons = [x for x in items if x.get("why_rejected")]
    if reasons:
        L += ["### Why suggestions were rejected (most recent first)", ""]
        L += [f"- “{x['why_rejected'][:160]}” — asked: {x.get('request', '')[:80]} ([file]({x.get('file', '')}))"
              for x in reasons[::-1][:25]] + [""]
    # each request once: its first attempt (retries and later edits repeat the same request)
    asks = Counter(x.get("request", "").strip().lower()[:60] for x in items
                   if x.get("request") and x.get("attempt", 1) == 1 and x["outcome"] != "edited_after_accept")
    if asks:
        L += ["### Most common requests (what first drafts keep needing)", ""]
        L += [f"- {k} ({v}×)" for k, v in asks.most_common(10)] + [""]
    return L


# ------------------------------------------------------------------ 2. learn from feedback (Claude)
def _section(text: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\n\n(.*?)(?=\n## |\Z)", text, re.S | re.M)
    return m.group(1).strip() if m else ""


def _field(text: str, name: str) -> str:
    m = re.search(rf"^{name}: (.*)$", text, re.M)
    return m.group(1).strip() if m else ""


def collect_feedback() -> list[dict]:
    """Open items that say what to change: a 👎 with a comment, a co-editing rejection with a reason, a paragraph the
    user rewrote after accepting the AI's version."""
    wf = config.path("workflow")
    drafts = {}
    f = wf / "draft_feedback.jsonl"
    for line in (f.read_text().splitlines() if f.exists() else []):
        try:
            x = json.loads(line)
            drafts[x["file"]] = x
        except (ValueError, KeyError):
            continue
    out = []
    for x in improve.items("user_feedback"):
        if x["status"] != "open":
            continue
        text, rel = x["text"], x["path"].relative_to(wf).as_posix()
        base = {"path": x["path"], "question": x["question"], "intent": _field(text, "intent"),
                "topics": [t.strip() for t in _field(text, "topics").split(",") if t.strip() not in ("", "-")]}
        if "-down-" in x["path"].name:
            comment = _section(text, "Your comment")
            if comment and comment != "(none)":
                out.append({**base, "trace_id": _field(text, "trace"), "complaint": comment,
                            "problem": f"The student marked an answer 👎 and wrote: {comment}"})
        elif rel in drafts:
            d = drafts[rel]
            if d.get("why_rejected"):
                out.append({**base, "trace_id": d.get("trace_id", ""), "complaint": d["why_rejected"],
                            "problem": f"Co-editing: asked to “{d.get('request', '')[:200]}”, the student rejected the "
                                       f"AI's revision because: {d['why_rejected']}"})
            elif d["outcome"] == "edited_after_accept":
                out.append({**base, "trace_id": d.get("trace_id", ""), "complaint": "",
                            "problem": f"Co-editing: asked to “{d.get('request', '')[:200]}”, the student accepted the "
                                       f"AI's paragraph but then rewrote it. AI: “{(d.get('suggestion') or '')[:500]}” → "
                                       f"student: “{(d.get('after') or '')[:500]}”. Infer the style preference."})
    return out


def _style_file(intent: str) -> Path:
    return config.path("kb") / "style" / train.TYPE_FILE.get(intent, "common.md")


def learn(out: Path, say) -> tuple[dict, list[dict]]:
    """Feedback -> rules. Returns ({file: {"added", "items"}}, the feedback items the rule writer read)."""
    fb = collect_feedback()
    if not fb:
        say("  no open feedback with a comment")
        return {}, []
    read: list[dict] = []
    backup = out / "backup"
    buckets: dict[Path, list[dict]] = {}
    for x in fb:
        buckets.setdefault(_style_file(x["intent"]), []).append(x)
    changes: dict[str, dict] = {}
    train.RULE_REF[0] = f"weekly {out.name}"
    for path, xs in buckets.items():
        try:
            added, area_rules = train.write_rules(path, [{"problem": x["problem"], "rule": ""} for x in xs], backup)
        except Exception as e:
            say(f"  rule writer failed for {path.name}: {e}")   # these items stay open for next time
            if train.hit_limit(e):
                break
            continue
        read += xs
        if added:
            changes[str(path.relative_to(ROOT))] = {"added": added, "items": xs}
            say(f"  {path.relative_to(ROOT)}: +{len(added)} rule(s)")
        areas = sorted({t for x in xs for t in x["topics"]})
        if area_rules and len(areas) == 1:   # about one area's law: that area's style file
            af = config.path("kb") / "topics" / areas[0] / "style.md"
            if af.parent.exists():
                train.append_rules(af, area_rules, backup)
                changes[str(af.relative_to(ROOT))] = {"added": area_rules, "items": xs}
                say(f"  {af.relative_to(ROOT)}: +{len(area_rules)} rule(s)")
    return changes, read


async def retest(changes: dict, cases: dict, backup: Path, limit: int, say) -> list[dict]:
    """Apply, test, auto-undo. changes: {file: {"qids": [...]}}; cases: {qid: {"q", "trace", "before"}} (before may be
    None: the old answer is marked first). Each changed file's questions are answered again with the new rules and
    marked; if their total got worse, the file is restored from backup."""
    want = []   # round-robin over the files, so every file gets a test within the limit
    pending = {f: [q for q in c["qids"] if q in cases] for f, c in changes.items()}
    while len(want) < limit and any(pending.values()):
        for f in pending:
            if pending[f] and len(want) < limit:
                q = pending[f].pop(0)
                if q not in want:
                    want.append(q)
    if not want:
        return []
    from .chat.conversation_store import ConversationStore
    from .chat.orchestrator import Orchestrator
    server = None
    if not train.grpc_up():
        say("  starting search services (about a minute)…")
        from .grpc_server import serve
        server, _ = serve(block=False)
    orch = Orchestrator(ConversationStore(config.path("db")))
    results = {}
    try:
        for qid in want:
            c = cases[qid]
            say(f"  re-testing {qid}: {c['q']['question'][:80]}")
            try:
                before = c["before"] if c["before"] is not None else \
                    train.grade(c["q"], {"answer": c["trace"].get("answer", ""), "trace": c["trace"]})["overall"]
                res = await train.ask_bot(orch, c["q"], _model_of(c["trace"]))   # same model as the old answer
                after = train.grade(c["q"], res)["overall"]
            except Exception as e:
                say(f"    failed: {e}")
                if train.hit_limit(e):
                    break
                continue
            results[qid] = (before, after)
            say(f"    {before:.0f} → {after:.0f}")
    finally:
        if server:
            server.stop(0)
    for f, c in changes.items():
        pairs = [results[q] for q in c["qids"] if q in results]
        c["tested"] = pairs
        if pairs and sum(a for _, a in pairs) < sum(b for b, _ in pairs):
            train.restore(ROOT / f, backup)
            c["reverted"] = True
            say(f"  {f}: answers got worse, change undone")
    return [{"id": q, "before": b, "after": a} for q, (b, a) in results.items()]


def _model_of(trace: dict) -> str:
    return (trace.get("provider_info") or {}).get("model") or config.load()["llm"]["providers"]["claude_cli"]["model"]


def _cases_from_feedback(changes: dict) -> dict:
    cases, n = {}, 0
    for c in changes.values():
        c["qids"] = []
        for x in c["items"]:
            t = find_trace(x["trace_id"]) if x.get("trace_id") else None
            if not t or not t.get("answer"):
                continue
            qid = next((k for k, v in cases.items() if v["trace"].get("trace_id") == t["trace_id"]), None)
            if not qid:
                n += 1
                qid = f"f{n:02d}"
                cases[qid] = {"before": None, "trace": t, "q": {
                    "id": qid, "areas": x["topics"][:1] or ["general-law"],
                    "type": t.get("intent") if t.get("intent") in train.TYPES else "general", "difficulty": "user",
                    "question": t.get("question", x["question"]),
                    "expected": [f"Deals with the student's complaint: {x['complaint']}"] if x["complaint"] else []}}
            c["qids"].append(qid)
    return cases


def _changes_md(title: str, changes: dict, rechecks: list[dict], extra: list[str] = ()) -> list[str]:
    L = [f"## {title}", ""]
    for f, c in changes.items():
        tested = c.get("tested") or []
        verdict = ("**undone** (re-tested answers got worse)" if c.get("reverted") else
                   f"kept (re-tested: {', '.join(f'{b:.0f}→{a:.0f}' for b, a in tested)})" if tested else
                   "kept (not re-tested: no logged answer to compare)")
        L += [f"- `{f}`: {verdict}"] + [f"  - {r}" for r in c["added"]]
    if not changes:
        L.append("- no rules changed")
    if rechecks:
        L += ["", "Re-tested: " + ", ".join(f"{r['id']} {r['before']:.0f}→{r['after']:.0f}" for r in rechecks)]
    return L + list(extra) + [""]


async def step_learn(out: Path, cfg: dict, say) -> list[str]:
    changes, fb = learn(out, say)
    if not fb:
        return ["## Learn from feedback", "", "- nothing learned (no open feedback with a comment, or the rule "
                "writer failed: see log.txt)", ""]
    cases = _cases_from_feedback(changes)
    rechecks = await retest(changes, cases, out / "backup", cfg["max_rechecks"], say) if changes else []
    kept = sorted({ROOT / f for f, c in changes.items() if not c.get("reverted")})
    tidied = train.tidy_rules(kept, out / "backup") if kept and not train.LIMIT_HIT else []
    if not train.LIMIT_HIT:   # stopped by the usage limit: the items stay open and are learned next time
        for x in fb:
            where = [f for f, c in changes.items() if x in c["items"]]
            improve.set_status(x["path"], "learned", f"weekly run {out.name}: " + (
                "; ".join(f"{f} ({'undone' if changes[f].get('reverted') else 'kept'})" for f in where) or "no new rule needed"))
        improve.write_inbox()
    return _changes_md("Learn from feedback", changes, rechecks,
                       [f"", f"{len(fb)} feedback item(s) read."] + [f"- tidied: {t}" for t in tidied])


# ------------------------------------------------------------------ 3. knowledge gaps (Claude)
def step_gaps(say) -> list[str]:
    from . import fix_gaps
    n = len(fix_gaps.open_gaps())
    if not n:
        return ["## Fill knowledge gaps", "", "- no open gaps", ""]
    say(f"  {n} open gap item(s)")
    try:
        rep = fix_gaps.run()
    except Exception as e:
        fix_gaps._status(state="error", step=str(e)[:300])
        return ["## Fill knowledge gaps", "", f"- failed: {e}", ""]
    text = rep.read_text()
    added = len(re.findall(r"^- \*\*.+\*\* \(.*\) → ", text, re.M))
    manual = text.split("## Needs you", 1)[1] if "## Needs you" in text else ""
    return ["## Fill knowledge gaps", "", f"- {n} open item(s): {added} source(s) added, "
            f"{len(re.findall(r'^- \*\*', manual, re.M))} need you", f"- report: [{rep.name}](../../../logging/gap_fixes/{rep.name})",
            "- restart the chat server to use the new sources", ""]


# ------------------------------------------------------------------ 4. website questions (Claude)
async def step_site(out: Path, cfg: dict, say) -> list[str]:
    run = train.learn_site(cfg["site_questions"], learn=False)
    if not run:
        return ["## Mark website questions", "", "- no new website questions", ""]
    rows = [json.loads(l) for l in (run / "grades.jsonl").read_text().splitlines() if l.strip()]
    say(f"  marked {len(rows)} question(s); learning…")
    if train.LIMIT_HIT or not rows:
        return ["## Mark website questions", "", f"- marked {len(rows)}; stopped: {train.LIMIT_HIT}", ""]
    rep, changes = train.learn_from(str(run))
    cases = {}
    for r in rows:
        t = find_trace(r["trace_id"]) or {}
        cases[r["q"]["id"]] = {"q": r["q"], "trace": t, "before": r["grade"]["overall"]}
    rechecks = await retest(changes, cases, run / "backup_learn", cfg["max_rechecks"], say) if changes else []
    avg = sum(r["grade"]["overall"] for r in rows) / len(rows)
    rel = lambda p: Path("../../training_runs") / p.relative_to(run.parent)   # noqa: E731
    return _changes_md("Mark website questions", changes, rechecks,
                       ["", f"- {len(rows)} question(s) marked, average {avg:.2f}/5; notes corrected and every "
                            f"error logged: [{rep.name}]({rel(rep).as_posix()})"])


# ------------------------------------------------------------------ the run
async def run_week(steps: list[str], cfg: dict) -> Path:
    out = weeks_dir() / dt.datetime.now().strftime("%Y-%m-%d-%H%M")
    out.mkdir(parents=True, exist_ok=True)
    log = (out / "log.txt").open("a")

    def say(s):
        print(s, flush=True)
        log.write(s + "\n")
        log.flush()

    S = [f"# Weekly run {out.name}", "", f"Steps: {', '.join(steps)} (of {', '.join(STEPS)}). Nothing is committed.", ""]
    for step in steps:
        if train.LIMIT_HIT:
            S += [f"## {step}", "", f"- skipped: {train.LIMIT_HIT}", ""]
            continue
        say(f"[{step}]")
        if step == "report":
            say("  measuring retrieval quality (eval/evalset.yaml)…")
            m = train.retrieval_metrics()
            (out / "metrics.json").write_text(json.dumps(m, indent=1))
            rep = report(cfg["days"], out, m)
            S += ["## Report", "", f"- [report.md](report.md): the last {cfg['days']} days", ""]
            say(f"  {rep.relative_to(ROOT)}")
        elif step == "learn":
            S += await step_learn(out, cfg, say)
        elif step == "gaps":
            S += step_gaps(say)
        elif step == "site":
            S += await step_site(out, cfg, say)
    if train.LIMIT_HIT:
        S += [f"Stopped early: {train.LIMIT_HIT}. Run the same command after the reset; finished work is kept."]
    S += ["", "Undo anything by hand: the original of every changed file is in `backup/` (learn) or the site run's "
              "`backup_learn/`. Review with `git diff kb/`, then commit what you want to keep."]
    (out / "summary.md").write_text("\n".join(S) + "\n")
    say(f"summary: {(out / 'summary.md').relative_to(ROOT)}")
    return out / "summary.md"


# ------------------------------------------------------------------ retrieval test cases from the logs
def add_eval(case: dict):
    p = config.path("eval") / "evalset.yaml"
    cases = (yaml.safe_load(p.read_text()) or []) if p.exists() else []
    cases.append(case)
    p.write_text(yaml.safe_dump(cases, sort_keys=False, allow_unicode=True))


def promote(trace_id: str, source: str | None, category: str = "paraphrase") -> None:
    t = find_trace(trace_id)
    if not t:
        raise SystemExit(f"trace {trace_id} not found in {config.path('debug') / 'logs'}")
    neg = source is None
    add_eval({"id": f"log-{trace_id}", "category": "negative" if neg else category, "query": t["question"],
              "expected_sources": [] if neg else [source], "expected_behavior": "fallback" if neg else "answer"})
    print("added to eval/evalset.yaml" + ("" if neg else ": the weekly report measures it from now on"))


def settings() -> dict:
    return {"until": "report", "days": 7, "max_rechecks": 3, "site_questions": 30, **(config.load().get("weekly") or {})}


def main():
    cfg = settings()
    ap = argparse.ArgumentParser(description="The weekly workflow (weekly_workflow/README.md).")
    ap.add_argument("--until", choices=STEPS, default=cfg["until"], help=f"run steps 1..this (default {cfg['until']})")
    ap.add_argument("--only", choices=STEPS, help="run just this step")
    ap.add_argument("--days", type=int, default=cfg["days"], help="days the report covers")
    ap.add_argument("--max-rechecks", type=int, default=cfg["max_rechecks"], help="questions re-tested after new rules")
    sub = ap.add_subparsers(dest="cmd")
    pr = sub.add_parser("promote", help="a logged question becomes a retrieval test case")
    pr.add_argument("trace_id")
    pr.add_argument("--source", required=True, help="the section id it should retrieve")
    pr.add_argument("--category", default="paraphrase")
    oo = sub.add_parser("out-of-scope", help="a logged question becomes a 'should not answer' test case")
    oo.add_argument("trace_id")
    a = ap.parse_args()
    if a.cmd == "promote":
        return promote(a.trace_id, a.source, a.category)
    if a.cmd == "out-of-scope":
        return promote(a.trace_id, None)
    cfg.update(days=a.days, max_rechecks=a.max_rechecks)
    steps = [a.only] if a.only else list(STEPS[: STEPS.index(a.until) + 1])
    asyncio.run(run_week(steps, cfg))


if __name__ == "__main__":
    main()
