"""Draft store: block split, revisions, conflicts, ordering, word count (no models, no server)."""
from legalbot.chat.conversation_store import ConversationStore
from legalbot.chat.draft_store import DraftStore, split_blocks, word_count

ANSWER = """# Duty of care

Introduction with a thesis [S1].

## Part 1

- first point
- second point

```
code stays together

even with a blank line
```

Conclusion paragraph.

---
**Accuracy check:** ⚠︎ marks authorities that were not found."""


def _setup(tmp_path):
    db = tmp_path / "c.sqlite3"
    cs, ds = ConversationStore(db), DraftStore(db)
    sid = cs.create_session("t", "u1")
    mid = cs.add_message(sid, "assistant", ANSWER, {"intent": "essay", "validation": {"word_limit": 1500}})
    return cs, ds, sid, cs.get_message(mid)


def test_split_blocks():
    b = split_blocks(ANSWER)
    assert b[0] == "# Duty of care" and b[2] == "## Part 1"
    assert b[3] == "- first point\n- second point"
    assert b[4].startswith("```") and "even with a blank line" in b[4] and b[4].endswith("```")
    assert split_blocks("# A\ntext right under\n") == ["# A", "text right under"]


def test_word_count_stops_at_trailer_and_ignores_labels():
    blocks = [{"text": t, "kind": k} for t, k in [("# Duty of care", "heading"), ("Thesis here [S1].", "para"),
                                                    ("---", "rule"), ("**Accuracy check:** x y z", "para")]]
    assert word_count(blocks) == 5   # Duty of care + Thesis here


def test_create_is_idempotent_and_owned(tmp_path):
    cs, ds, sid, m = _setup(tmp_path)
    did = ds.create_from_message(m, "u1")
    assert ds.create_from_message(m, "u1") == did
    assert ds.owns(did, "u1") and not ds.owns(did, "u2")
    st = ds.state(did)
    assert st["title"] == "Duty of care" and st["intent"] == "essay" and st["word_limit"] == 1500
    assert all(b["rev"] == 1 and b["author"] == "ai" for b in st["blocks"])
    assert ds.for_session(sid, "u1") == {m["id"]: did}
    assert ds.versions(did)[0]["label"] == "AI draft"


def test_draft_titled_by_question_without_background_note(tmp_path):
    cs, ds, sid, m = _setup(tmp_path)
    m = {**m, "id": "m-bg", "content": "*Parts marked [background] come from general legal knowledge, not from my sources.*"
                                       "\n\n**Partly.** After 30 days the shop may repair first [S1]."}
    st = ds.state(ds.create_from_message(m, "u1", "Can the shop insist on a repair?"))
    assert st["title"] == "Can the shop insist on a repair?"
    assert [b["text"] for b in st["blocks"]] == ["**Partly.** After 30 days the shop may repair first [S1]."]


def test_edit_revisions_and_conflict(tmp_path):
    _, ds, _, m = _setup(tmp_path)
    did = ds.create_from_message(m, "u1")
    b = ds.blocks(did)[1]
    res, blk, seq = ds.edit_block(did, b["block_id"], 1, "New thesis.")
    assert res == "ok" and blk["rev"] == 2 and blk["author"] == "mixed" and seq == 1
    res, blk, _ = ds.edit_block(did, b["block_id"], 1, "stale edit")   # based on rev 1, now rev 2
    assert res == "conflict" and blk["text"] == "New thesis."
    res, blk, _ = ds.edit_block(did, b["block_id"], 2, "# Now a heading")
    assert res == "ok" and blk["kind"] == "heading"
    assert ds.edit_block(did, "nope", 1, "x")[0] == "missing"
    assert [o["seq"] for o in ds.ops_since(did, 0)] == [1, 2]


def test_insert_delete_keep_order(tmp_path):
    _, ds, _, m = _setup(tmp_path)
    did = ds.create_from_message(m, "u1")
    ids = [b["block_id"] for b in ds.blocks(did)]
    new, _ = ds.insert_block(did, ids[0], "Inserted.")
    top, _ = ds.insert_block(did, None, "Top.")
    order = [b["block_id"] for b in ds.blocks(did)]
    assert order[:3] == [top["block_id"], ids[0], new["block_id"]] and new["author"] == "user"
    ds.delete_block(did, ids[0])
    assert [b["block_id"] for b in ds.blocks(did)][:2] == [top["block_id"], new["block_id"]]
    assert ds.to_markdown(did).startswith("Top.\n\nInserted.\n\n")
    assert ds.delete_block(did, ids[0]) is None


def test_delete_for_session(tmp_path):
    _, ds, sid, m = _setup(tmp_path)
    did = ds.create_from_message(m, "u1")
    ds.delete_for_session(sid)
    assert not ds.owns(did, "u1") and ds.blocks(did) == []


# ---------------------------------------------------------------- step 2: the model's suggestions
from legalbot.chat.reviser import parse_revision  # noqa: E402


def test_parse_revision_streaming_and_final():
    full = ("<<<BLOCK b1>>>\nNew one [S1].\n<<<REASON>>>\nTighter.\n<<<END>>>\n"
            "<<<BLOCK b2>>>\nTwo\n\nThree\n<<<REASON>>>\nSplit.\n<<<END>>>\n")
    assert parse_revision(full, ["b1", "b2"]) == {
        "b1": {"text": "New one [S1].", "reason": "Tighter.", "done": True},
        "b2": {"text": "Two\n\nThree", "reason": "Split.", "done": True}}
    assert parse_revision(full[:33], ["b1", "b2"])["b1"]["text"] == "New one [S1]."   # half-written marker hidden
    assert parse_revision("<<<BLOCK zz>>>\nx\n<<<END>>>", ["b1"]) == {}               # unknown ids ignored
    assert parse_revision("if a < b then", ["b1"])["b1"]["text"] == "if a < b then"  # a plain "<" is kept


def _with_suggestion(tmp_path):
    _, ds, _, m = _setup(tmp_path)
    did = ds.create_from_message(m, "u1")
    b = ds.blocks(did)[1]
    s = ds.create_suggestion(did, b["block_id"], "more critical", "thesis")
    return ds, did, b, s


def test_suggestion_accept_splits_paragraphs(tmp_path):
    ds, did, b, s = _with_suggestion(tmp_path)
    assert s["status"] == "streaming" and s["base_rev"] == 1 and ds.state(did)["suggestions"][0]["id"] == s["id"]
    s = ds.finish_suggestion(s["id"], "Sharper thesis [S1].\n\nA second paragraph.", "Sharper.", {"verdict": "pass"})
    assert s["status"] == "open"
    res, events = ds.accept_suggestion(s["id"])
    assert res == "ok" and [e[0] for e in events] == ["updated", "inserted"]
    texts = [x["text"] for x in ds.blocks(did)]
    assert texts[1:3] == ["Sharper thesis [S1].", "A second paragraph."]
    assert ds.blocks(did)[1]["author"] == "ai" and ds.suggestion(s["id"])["status"] == "accepted"
    assert ds.state(did)["suggestions"] == []
    assert ds.accept_suggestion(s["id"])[0] == "gone"


def test_user_edit_makes_suggestion_stale(tmp_path):
    ds, did, b, s = _with_suggestion(tmp_path)
    ds.edit_block(did, b["block_id"], 1, "The student rewrote this.")
    s = ds.finish_suggestion(s["id"], "AI text.", "r", {})   # finished after the user's edit
    assert s["status"] == "stale"
    assert ds.accept_suggestion(s["id"]) == ("stale", [])
    assert ds.blocks(did)[1]["text"] == "The student rewrote this."     # nothing overwritten
    res, _ = ds.accept_suggestion(s["id"], force=True)                  # "apply anyway"
    assert res == "ok" and ds.blocks(did)[1]["text"] == "AI text." and ds.blocks(did)[1]["author"] == "mixed"


def test_open_suggestion_goes_stale_on_edit_and_reject(tmp_path):
    ds, did, b, s = _with_suggestion(tmp_path)
    ds.finish_suggestion(s["id"], "AI text.", "r", {})
    ds.edit_block(did, b["block_id"], 1, "changed")
    assert [x["status"] for x in ds.mark_stale(did, b["block_id"])] == ["stale"]
    assert ds.reject_suggestion(s["id"])["status"] == "rejected"
    s2 = ds.create_suggestion(did, b["block_id"], "x")
    ds.cancel_suggestion(s2["id"])
    assert ds.suggestion(s2["id"])["status"] == "cancelled" and ds.state(did)["suggestions"] == []


def test_empty_suggestion_removes_block_and_sources_kept(tmp_path):
    ds, did, b, s = _with_suggestion(tmp_path)
    ds.finish_suggestion(s["id"], "", "Not needed.", {})
    res, events = ds.accept_suggestion(s["id"])
    assert res == "ok" and events[0][0] == "deleted" and b["block_id"] not in [x["block_id"] for x in ds.blocks(did)]
    added = ds.add_sources(did, [{"label": "S9", "id": "tort/notes/x.md#a", "title": "X"}])
    assert added and ds.add_sources(did, [{"label": "S9", "id": "tort/notes/x.md#a", "title": "X"}]) == []
    assert ds.state(did)["sources"][-1]["label"] == "S9"


# ---------------------------------------------------------------- the revise pipeline with fake gRPC stubs
import asyncio  # noqa: E402
from types import SimpleNamespace as NS  # noqa: E402

from legalbot.chat.reviser import Reviser  # noqa: E402


class _Call:
    def __init__(self, chunks, delay):
        self.chunks, self.delay = chunks, delay

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for c in self.chunks:
            await asyncio.sleep(self.delay)
            yield NS(text=c, error="")

    def cancel(self):
        pass


def _fake_orch(chunks, delay=0.0):
    sec = lambda i, t: NS(id=i, title=t, topic="tort", kind="raw", authority="case_law", content=f"{t} text", original_path="")

    async def retrieve(req):
        if req.ids:
            return NS(sources=[sec(i, "Old") for i in req.ids])
        return NS(sources=[sec("tort/a.md#x", "Old"), sec("tort/new.md#y", "Caparo")])

    async def check(names):
        return [], list(names)
    prompts = []

    def generate(req):
        prompts.append(req.user_prompt)
        return _Call(chunks, delay)
    return NS(retrieval=NS(Retrieve=retrieve), llm=NS(Generate=generate), check_authorities=check), prompts


def _draft_with_source(tmp_path):
    cs, ds, sid, m = _setup(tmp_path)
    cs.add_message(sid, "user", "The question")   # (after the answer: not used as the question)
    m["meta"]["sources"] = [{"label": "S1", "id": "tort/a.md#x", "title": "Old"}]
    did = ds.create_from_message(m, "u1")
    return cs, ds, did


def test_reviser_streams_new_labels_and_opens(tmp_path):
    cs, ds, did = _draft_with_source(tmp_path)
    b = ds.blocks(did)[1]
    out = f"<<<BLOCK {b['block_id']}>>>\nSharper [S1], see Caparo [S2].\n<<<REASON>>>\nAdded Caparo.\n<<<END>>>"
    orch, prompts = _fake_orch([out[:20], out[20:]])
    events = []

    async def emit(ev):
        events.append(ev)
    asyncio.run(Reviser(orch, ds, cs).revise(did, [b["block_id"]], "add an authority", "", {"provider": "mock"}, {}, emit))
    final = [e for e in events if e["type"] == "suggestion"][-1]["suggestion"]
    assert final["status"] == "open" and final["new_text"] == "Sharper [S1], see Caparo [S2]." and final["reason"] == "Added Caparo."
    assert '<document label="S2" id="tort/new.md#y"' in prompts[0]            # new source numbered after the draft's own
    assert [s["label"] for s in ds.state(did)["sources"]] == ["S1", "S2"]       # kept, because the suggestion cites it
    assert any(e["type"] == "suggestion_text" for e in events) and events[-1] == {"type": "ai_presence", "draft_id": did, "block_ids": [], "stage": ""}


def test_reviser_stop_cancels_suggestion(tmp_path):
    cs, ds, did = _draft_with_source(tmp_path)
    b = ds.blocks(did)[1]
    orch, _ = _fake_orch([f"<<<BLOCK {b['block_id']}>>>\n"] + ["word "] * 50, delay=0.02)

    async def run():
        t = asyncio.create_task(Reviser(orch, ds, cs).revise(did, [b["block_id"]], "x", "", {}, {}, _noop))
        await asyncio.sleep(0.15)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
    asyncio.run(run())
    assert ds.state(did)["suggestions"] == [] and ds.blocks(did)[1]["text"] == b["text"]


async def _noop(ev):
    pass


def test_check_authorities_needs_the_whole_name_in_one_passage():
    from legalbot.chat.orchestrator import Orchestrator
    sec = lambda t, c: NS(title=t, content=c)

    async def retrieve(req):
        return NS(sources=[sec("AG of the British Virgin Islands v Hartwell", "police negligence"),
                           sec("Notes", "Pemberton was mentioned elsewhere"),
                           sec("Caparo Industries plc v Dickman [1990]", "three-stage test")])
    o = NS(retrieval=NS(Retrieve=retrieve))
    in_kb, unverified = asyncio.run(Orchestrator.check_authorities(o, ["Hartwell v Pemberton", "Caparo Industries v Dickman",
                                                                         "Attorney General of the British Virgin Islands v Hartwell"]))
    assert unverified == ["Hartwell v Pemberton"]
    assert in_kb == ["Caparo Industries v Dickman", "Attorney General of the British Virgin Islands v Hartwell"]
    from legalbot.chat.orchestrator import _names_match
    assert _names_match("Montgomery v Lanarkshire Health Board", "montgomery v lanarkshire hb [2015] uksc 11")
    assert _names_match("R v Brown", "r v brown [1994] 1 ac 212") and not _names_match("R v Brown", "r v smith")
    assert _names_match("Offences Against the Person Act 1861", "s 20 of the offences against the person act 1861")
    assert not _names_match("Organ Harvesting Act 2019", "human tissue act 2004")


# ---------------------------------------------------------------- feedback: reject with a reason, retry, logging
def test_reject_reason_retry_and_preferences(tmp_path):
    cs, ds, did = _draft_with_source(tmp_path)
    b = ds.blocks(did)[1]
    s1 = ds.create_suggestion(did, b["block_id"], "make it shorter")
    assert s1["original"] == b["text"]
    ds.finish_suggestion(s1["id"], "Short.", "Cut.", {})
    ds.reject_suggestion(s1["id"], "too short, keep the thesis")
    assert ds.suggestion(s1["id"])["feedback"] == "too short, keep the thesis"
    assert ds.recent_feedback("u1") == [{"request": "make it shorter", "why_rejected": "too short, keep the thesis"}]
    assert ds.recent_feedback("someone-else") == []

    # the retry sees the rejected text, the reason, and the earlier feedback
    out = f"<<<BLOCK {b['block_id']}>>>\nA shorter thesis [S1].\n<<<REASON>>>\nKept the thesis.\n<<<END>>>"
    orch, prompts = _fake_orch([out])
    prev = {"id": s1["id"], "text": "Short.", "reason": "too short, keep the thesis"}
    asyncio.run(Reviser(orch, ds, cs).revise(did, [b["block_id"]], "make it shorter", "", {}, {}, _noop, previous=prev))
    p = prompts[0]
    assert "YOUR PREVIOUS SUGGESTION (REJECTED):\nShort." in p and "WHY THE STUDENT REJECTED IT:\ntoo short, keep the thesis" in p
    assert "EARLIER FEEDBACK FROM THIS STUDENT" in p
    s2 = ds.state(did)["suggestions"][0]
    assert s2["parent_id"] == s1["id"] and s2["new_text"] == "A shorter thesis [S1]."

    # accept, then the user rewrites it: claimed once
    ds.accept_suggestion(s2["id"])
    assert ds.claim_edit_after_accept(did, b["block_id"])["id"] == s2["id"]
    assert ds.claim_edit_after_accept(did, b["block_id"]) is None


def test_record_draft_feedback_files_and_report(tmp_path, monkeypatch):
    from legalbot.obs import improve
    from legalbot import weekly
    monkeypatch.setattr(improve, "root", lambda: tmp_path)
    monkeypatch.setattr(weekly.config, "path", lambda k: tmp_path)   # workflow -> a temp weekly_workflow/ folder
    base = {"suggestion_id": "s1", "question": "Q?", "intent": "essay", "topics": ["tort-law"], "request": "make it shorter",
            "quote": "", "original": "Old para.", "suggestion": "New para.", "reason": "Cut.", "attempt": 1}
    p1 = improve.record_draft_feedback({**base, "outcome": "rejected", "why_rejected": "lost the thesis"})
    p2 = improve.record_draft_feedback({**base, "outcome": "accepted", "suggestion_id": "s2", "attempt": 2})
    improve.record_draft_feedback({**base, "outcome": "edited_after_accept", "suggestion_id": "s2", "after": "My version."})
    t = p1.read_text()
    assert p1.parent.parent.name == "user_feedback" and "draft-rejected" in p1.name and t.startswith("status: open")
    assert "## Why you rejected it\n\nlost the thesis" in t and "## Paragraph before\n\nOld para." in t
    assert "(attempt 2)" in p2.read_text() and p2.read_text().startswith("status: noted")   # nothing to learn
    sec = "\n".join(weekly.draft_feedback_section(0))
    assert "3 outcomes · 1 accepted · 1 rejected" in sec and "acceptance rate 50%" in sec and "lost the thesis" in sec
    inbox = (tmp_path / "inbox.md").read_text()
    assert "draft-rejected" in inbox and "draft-accepted" not in inbox
    # the weekly learn step reads exactly the two items that say what to change
    fb = weekly.collect_feedback()
    assert len(fb) == 2 and any("lost the thesis" in x["problem"] for x in fb) and any("My version." in x["problem"] for x in fb)
