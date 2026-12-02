"""The weekly workflow: learn from feedback, re-test, undo a change that made answers worse (no Claude: stubs)."""
import asyncio

from legalbot import train, weekly


def _stub_bot(monkeypatch, tmp_path, scores):
    """grade() returns scores in turn (before, after, before, after …); the bot and search services are fakes."""
    seq = iter(scores)
    monkeypatch.setattr(train, "grade", lambda q, res: {"overall": next(seq)})

    async def ask_bot(orch, q, model):
        return {"answer": "new answer", "trace": {}}
    monkeypatch.setattr(train, "ask_bot", ask_bot)
    monkeypatch.setattr(train, "grpc_up", lambda: True)
    import legalbot.chat.orchestrator as o
    monkeypatch.setattr(o, "Orchestrator", lambda store: None)
    monkeypatch.setattr(weekly.config, "path", lambda k: tmp_path / k)
    monkeypatch.setattr(weekly, "ROOT", tmp_path)
    monkeypatch.setattr(train, "ROOT", tmp_path)


def _rule_file(tmp_path):
    f = tmp_path / "kb" / "style" / "essay.md"
    f.parent.mkdir(parents=True)
    f.write_text("# Essay\n- old rule\n")
    train.append_rules(f, ["Keep the thesis in every paragraph."], tmp_path / "backup")
    return f


def _case(qid):
    return {qid: {"q": {"id": qid, "question": "Q?"}, "trace": {"answer": "old answer"}, "before": None}}


def test_retest_undoes_a_rule_that_made_answers_worse(tmp_path, monkeypatch):
    _stub_bot(monkeypatch, tmp_path, [4, 2])   # old answer 4/5, new answer 2/5
    f = _rule_file(tmp_path)
    changes = {"kb/style/essay.md": {"added": ["Keep the thesis…"], "qids": ["f01"]}}
    out = asyncio.run(weekly.retest(changes, _case("f01"), tmp_path / "backup", 3, lambda s: None))
    assert out == [{"id": "f01", "before": 4, "after": 2}]
    assert changes["kb/style/essay.md"]["reverted"] and f.read_text() == "# Essay\n- old rule\n"


def test_retest_keeps_a_rule_that_helped(tmp_path, monkeypatch):
    _stub_bot(monkeypatch, tmp_path, [3, 4])
    f = _rule_file(tmp_path)
    changes = {"kb/style/essay.md": {"added": ["Keep the thesis…"], "qids": ["f01"]}}
    asyncio.run(weekly.retest(changes, _case("f01"), tmp_path / "backup", 3, lambda s: None))
    assert not changes["kb/style/essay.md"].get("reverted") and "Keep the thesis in every paragraph." in f.read_text()


def test_retest_limit_spreads_over_files(tmp_path, monkeypatch):
    _stub_bot(monkeypatch, tmp_path, [3, 3, 3, 3])
    changes = {"a.md": {"added": [], "qids": ["f01", "f02", "f03"]}, "b.md": {"added": [], "qids": ["f04"]}}
    cases = {**_case("f01"), **_case("f02"), **_case("f03"), **_case("f04")}
    out = asyncio.run(weekly.retest(changes, cases, tmp_path / "backup", 2, lambda s: None))
    assert [r["id"] for r in out] == ["f01", "f04"]   # one test per file before a second one for any file


def test_learn_step_end_to_end(tmp_path, monkeypatch):
    """A 👎 with a comment -> a rule in kb/style/essay.md -> re-tested (better) -> kept; the item becomes learned."""
    from legalbot.obs import improve
    _stub_bot(monkeypatch, tmp_path, [3, 4])
    monkeypatch.setattr(improve, "root", lambda: tmp_path / "workflow")
    style = tmp_path / "kb" / "style" / "essay.md"
    style.parent.mkdir(parents=True)
    style.write_text("# Essay\n")
    trace = {"trace_id": "t1", "question": "Is Caparo still the test?", "intent": "essay", "topics": ["tort-law"],
             "answer": "old answer", "ts": 0}
    monkeypatch.setattr(weekly, "find_trace", lambda tid: trace if tid == "t1" else None)
    p = improve.record_feedback(trace, -1, "No counter-argument at all.")
    improve.record_feedback({**trace, "trace_id": "t2"}, 1, "")              # a 👍: noted, nothing to learn
    monkeypatch.setattr(train, "ask_model", lambda system, prompt, model=None:
                        '{"add": ["Give at least one counter-argument before concluding."], "area_rules": []}')
    monkeypatch.setattr(train, "tidy_rules", lambda paths, backup: [])
    out = tmp_path / "workflow" / "weeks" / "w1"
    out.mkdir(parents=True)
    lines = asyncio.run(weekly.step_learn(out, {"max_rechecks": 3}, lambda s: None))
    text = "\n".join(lines)
    assert "Give at least one counter-argument" in style.read_text() and "kept (re-tested: 3→4)" in text
    assert p.read_text().startswith("status: learned") and "1 feedback item(s) read." in text
    assert weekly.collect_feedback() == []                                    # nothing is learned twice
