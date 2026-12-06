# logging/

One place to see maintenance work: **`LOG.md`**, written automatically.

- **Gap fixes** (`python -m legalbot.fix_gaps`, the chat's "fix gaps" button, or the `gaps` step of
  `python -m legalbot.weekly`): one row per missing case or Act — `fixed` (official text downloaded, case note
  written, or already held) or `unfixed` (with the reason and the URL that failed).
- **Index updates** (`python -m legalbot.index build`, `--public`, or the rebuild after a gap fix): one row per
  build — `fixed` with the size, or `unfixed` with the error (the old index is kept).

Rows are never edited: when an `unfixed` issue is done later, a new `fixed` row is added. The **Still unfixed**
list at the top of `LOG.md` is rebuilt on every write. `gap_fixes/` holds each gap-fix run's full report.

Code: `legalbot/obs/worklog.py` (`worklog.log(area, issue, fixed, details)`). `LOG.md` and `gap_fixes/` stay on
this machine and in the private backup; only this README is public.
