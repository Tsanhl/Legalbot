"""One running log of maintenance work: logging/LOG.md.

Every gap fix (legalbot.fix_gaps) and every index update (RetrievalEngine.build, whoever calls it) adds rows:

  | Date | Area | Issue | Status | Details |

Status is `fixed` or `unfixed`. Rows are never edited: an issue fixed later gets a new `fixed` row.
The "Still unfixed" list at the top is rebuilt on every write (issues whose latest row is `unfixed`;
a successful index update closes the open rows of that index). Full gap-fix reports: logging/gap_fixes/.
"""
from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from .. import config

INTRO = """# Maintenance log

Every gap fix and every index update adds a row to the table below (newest at the bottom).
`unfixed` = still needs doing; when it is done later, a new `fixed` row is added.
Full gap-fix reports: [gap_fixes/](gap_fixes/).
"""
TABLE_HEAD = "| Date | Area | Issue | Status | Details |\n|---|---|---|---|---|\n"


def log_file() -> Path:
    return config.path("logging") / "LOG.md"


def _cell(s) -> str:
    return " ".join(str(s or "").split()).replace("|", "\\|")


def _split(row: str) -> list[str]:
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row)[1:-1]]


def _key(area: str, issue: str) -> str:
    if area == "index":                      # "index update (indexes): …" is closed by any later good build of that index
        m = re.match(r"index update \((\w+)\)", issue)
        if m:
            return f"index:{m.group(1)}"
    return f"{area}:{issue.lower()}"


def rows() -> list[str]:
    f = log_file()
    if not f.exists() or TABLE_HEAD not in f.read_text():
        return []
    return [r for r in f.read_text().split(TABLE_HEAD, 1)[1].splitlines() if r.startswith("| ")]


def still_unfixed(rs: list[str]) -> list[list[str]]:
    open_: dict[str, list[list[str]]] = {}
    for r in rs:
        date, area, issue, status, details = (_split(r) + [""] * 5)[:5]
        k = _key(area, issue)
        if status == "fixed":
            open_.pop(k, None)
        else:
            open_.setdefault(k, []).append([date, area, issue, details])
    return [x for v in open_.values() for x in v]


def _write(rs: list[str]) -> None:
    rs = sorted(rs, key=lambda r: _split(r)[0])   # stable: same-minute rows keep their order
    op = still_unfixed(rs)
    lines = [INTRO, f"## Still unfixed ({len(op)})", ""]
    lines += [f"- {d} · {a} · **{_cell(i)}** — {_cell(x)}" for d, a, i, x in op] or ["- nothing open"]
    lines += ["", "## All entries", "", TABLE_HEAD + "\n".join(rs)]
    f = log_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join(lines) + "\n")


def log(area: str, issue: str, fixed: bool, details: str = "", when: dt.datetime | None = None) -> None:
    """Append one row. Never raises: logging must not break a gap fix or an index build."""
    try:
        stamp = (when or dt.datetime.now()).strftime("%Y-%m-%d %H:%M")
        row = f"| {stamp} | {_cell(area)} | {_cell(issue)} | {'fixed' if fixed else 'unfixed'} | {_cell(details)} |"
        _write(rows() + [row])
    except Exception:
        pass
