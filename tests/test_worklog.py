"""logging/LOG.md: rows, the 'Still unfixed' list, and the index build hook."""
import datetime as dt

import pytest

from legalbot.obs import worklog
from legalbot.retrieval.engine import RetrievalEngine


@pytest.fixture
def log(tmp_path, monkeypatch):
    f = tmp_path / "LOG.md"
    monkeypatch.setattr(worklog, "log_file", lambda: f)
    return f


def test_unfixed_then_fixed_closes(log):
    worklog.log("gaps", "missing: Campbell v MGN Ltd", False, "404 | not found", dt.datetime(2026, 11, 22, 10, 38))
    worklog.log("gaps", "missing: R v Dica", False, "too short", dt.datetime(2026, 11, 22, 10, 39))
    assert len(worklog.still_unfixed(worklog.rows())) == 2
    worklog.log("gaps", "missing: Campbell v MGN Ltd", True, "case note written")
    open_ = worklog.still_unfixed(worklog.rows())
    assert [x[2] for x in open_] == ["missing: R v Dica"]
    t = log.read_text()
    assert "## Still unfixed (1)" in t and "404 \\| not found" in t and len(worklog.rows()) == 3


def test_rows_sorted_by_date(log):
    worklog.log("index", "index update (indexes)", True, "", dt.datetime(2026, 12, 1))
    worklog.log("gaps", "missing: X v Y", True, "", dt.datetime(2026, 11, 1))
    assert worklog.rows()[0].startswith("| 2026-11-01")


def test_good_index_build_closes_open_index_rows(log):
    worklog.log("index", "index update (indexes): note edited after the last build", False, "old wording")
    worklog.log("index", "index update (indexes_public)", True, "")
    assert len(worklog.still_unfixed(worklog.rows())) == 1     # another index does not close it
    worklog.log("index", "index update (indexes)", True, "")
    assert worklog.still_unfixed(worklog.rows()) == []


def test_engine_build_logs(log, monkeypatch):
    eng = RetrievalEngine()
    monkeypatch.setattr(eng, "_build", lambda only=None: {"sections": 10, "chunks": 20, "vector": True, "seconds": 1.0})
    eng.build()
    assert "| index | index update (indexes) | fixed | 10 sections, 20 chunks" in log.read_text()

    def boom(only=None):
        raise OSError("disk full")
    monkeypatch.setattr(eng, "_build", boom)
    with pytest.raises(OSError):
        eng.build()
    assert "| unfixed | build failed, old index kept: OSError: disk full" in log.read_text()


def test_log_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(worklog, "log_file", lambda: tmp_path / "missing-dir" / "x" / "\0bad")
    worklog.log("gaps", "anything", True)   # must not raise
