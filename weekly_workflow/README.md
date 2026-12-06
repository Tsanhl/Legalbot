# Weekly workflow: logging and improvement

Everything the bot learns about its own quality is logged here as it happens. Once a week, one command turns it into
improvements: **feedback → learn**, **knowledge gaps → fill**, **retrieval quality → measure**, **website questions →
mark**. You decide how far each run goes. Nothing is committed for you.

```
 on the site                        logged automatically                        weekly run: python -m legalbot.weekly
 ─────────────────────────          ────────────────────────────────            ─────────────────────────────────────
 every question + answer      ──►   debug/logs/<date>.jsonl            ──┬──►   1 report  the week in numbers (no Claude)
 👍 / 👎 + comment             ──►   user_feedback/<date>/              ──┼──►   2 learn   rules → re-test → keep or undo
 co-editing: accept / reject  ──►   user_feedback/ + draft_feedback.jsonl┘
   (+ why), rewrite after accept
 an authority the KB lacks    ──►   knowledge_gaps/<date>/             ─────►   3 gaps    official copy downloaded, indexed
 questions people asked       ──►   (the logs above)                   ─────►   4 site    Opus marks them, fixes notes
                                                                                    │
                                    inbox.md: everything still open  ◄──────────────┤
                                    weeks/<run>/summary.md: what this run did ◄─────┘
```

## Run it

```bash
.venv/bin/python -m legalbot.weekly                  # step 1 only (the default in config.yaml): no Claude usage
.venv/bin/python -m legalbot.weekly --until learn    # 1-2
.venv/bin/python -m legalbot.weekly --until gaps     # 1-3
.venv/bin/python -m legalbot.weekly --until site     # 1-4: the full workflow
.venv/bin/python -m legalbot.weekly --only gaps      # one step on its own
```

- **How far it goes** by default is `weekly.until` in `config.yaml` (`report` | `learn` | `gaps` | `site`); `--until`
  overrides it for one run. Other settings there: `days` (the report's period), `max_rechecks` (answers re-tested
  after new rules; each one is one answer plus two marks), `site_questions` (website questions marked per run).
- Steps 2-4 use your Claude login (`claude -p`; Opus marks and writes rules). If the usage limit is reached the run
  stops cleanly, keeps what it finished, and the same command later carries on: nothing is done twice.
- Every run writes `weeks/<date>-<time>/`: `summary.md` (start here), `report.md`, `metrics.json`, `log.txt` and,
  if rules changed, `backup/` with the original of every file it touched.

## The four steps

| Step | Reads | Does | Writes |
|---|---|---|---|
| **1 report** (no Claude) | `debug/logs/`, `user_feedback/`, `draft_feedback.jsonl`, `knowledge_gaps/`, `eval/evalset.yaml` | Counts questions, unanswered and low-confidence answers, grounding warn/fail, your 👍/👎, co-editing outcomes (acceptance rate, rejection reasons), missing authorities, search words the KB lacks; measures retrieval (Recall@K, MRR, fallback accuracy) and compares it with the last run | `weeks/<run>/report.md`, `metrics.json` |
| **2 learn** | open feedback that says what to change: a 👎 with a comment, a co-editing rejection with a reason, a paragraph you rewrote after accepting | Opus writes short answer-style rules into `kb/style/<essay, problem_question, general, common>.md` (or an area's `style.md`). **Apply, test, auto-undo:** the questions the feedback came from are answered again with the new rules, and the old and new answers are both marked; a file whose answers got worse is restored from `backup/`. Kept rules are tidied (merged, capped). Items become `learned` | `kb/style/…`, `weeks/<run>/summary.md` |
| **3 gaps** | open `knowledge_gaps/` items | `legalbot.fix_gaps`: Claude finds the official source (legislation.gov.uk, National Archives, EUR-Lex …); the script downloads and extracts it into `kb/topics/<area>/raw/`, or writes a cross-checked case note; re-indexes. Items become `fixed`, `needs-manual` (with the reason) or `wontfix` (nothing specific to add) | `kb/topics/…`, `../logging/gap_fixes/<run>.md`, a row per authority in `../logging/LOG.md` |
| **4 site** | answers in `debug/logs/` from real users (not the auto-tester), not marked before | Opus marks each for quality and legal accuracy (`eval/marking_guide.md`); every error goes to `eval/error_bank.jsonl`; the note behind an error is corrected or gets a "common errors" line; rules are written and re-tested as in step 2 | `training_runs/<run>-site/`, `kb/…` |

Rules may never contradict the bot's fixed system rules, may only name a case the notes already contain, and feedback
is only ever style evidence, never evidence for the law (the law comes from the knowledge base).

## After a run

1. Open `weeks/<run>/summary.md`: what each step did, which rules were kept or undone and why, links to the details.
2. `git diff kb/` shows every change. To undo one by hand, copy the file back from `weeks/<run>/backup/` (or the site
   run's `backup_learn/`).
3. Gaps marked `needs-manual`: download them in a browser into your Law folder, then
   `.venv/bin/python -m legalbot.ingest.run && .venv/bin/python -m legalbot.index build`.
4. Restart the chat server if step 3 or 4 re-indexed. Commit what you want to keep (run the privacy scan first).

## Scheduling (optional, not set up)

Nothing runs by itself. To run it every Monday at 09:00 with cron (`crontab -e`), for example:

```
0 9 * * 1 cd "/Users/<you>/Desktop/Legal bot " && .venv/bin/python -m legalbot.weekly --until site >> weekly_workflow/weeks/cron.log 2>&1
```

The Claude steps need your Claude login on that machine. A Claude Code scheduled task running the same command works
too. Choose `--until report` if you only want the numbers.

## Item statuses

Every item file starts with a status line. `open`: something to act on (a 👎 with a comment, a rejection with a
reason, a rewrite after accepting, a knowledge gap). `noted`: kept as a record, nothing to learn (a 👍, a 👎 without a
comment, an accepted suggestion). The weekly run sets `learned`, `fixed`, `needs-manual` or `wontfix`. Set `fixed` or
`wontfix` yourself when you deal with an item by hand. `inbox.md` always lists what is still open.

## Folder map

| Path | What | Kept |
|---|---|---|
| `inbox.md` | Every open item, newest first; rewritten whenever an item arrives | – |
| `user_feedback/<date>/` | Your 👍 / 👎 with the question, your comment and the answer; co-editing outcomes (`*-draft-*`) | until learned and no longer needed |
| `draft_feedback.jsonl` | Co-editing outcomes as data (for the report and the learn step) | always |
| `knowledge_gaps/<date>/` | Authorities an answer needed but the KB lacked; web sources used; invalid citations | `fixed` items are deleted at clean-up |
| `../logging/` | `LOG.md`: every gap fix and index update (date · issue · fixed/unfixed, open items listed at the top); `gap_fixes/`: each gap-fix run's report + `status.json` for the chat's "fix gaps" button | all |
| `weeks/<run>/` | Each weekly run (see above) | always |
| `training_runs/<run>/` | Automated test rounds and website-question marking (`grades.jsonl`, `summary.md`, `learned.md`); every learned rule's `ref` points here | always |
| `debug/logs/<date>.jsonl` | One full trace per answer (retrieval scores, prompt sources, answer, checks): the raw material for everything above | always |
| `debug/issues/` | ⚑ reports from the chat's Debug tab, one folder each | until fixed |
| `debug/playbook.md` | How to diagnose one bad answer (retrieval → prompt context → wording) | – |
| `CHANGELOG.md` | Fixes made by hand: trigger, change, where | – |

All of this stays on your machine and in the private backup; only this guide, the changelog and the playbook are in
the public repository.

## Related

- One bad answer, in depth: [debug/playbook.md](debug/playbook.md). Add it as a retrieval test case afterwards:
  `python -m legalbot.weekly promote <trace_id> --source <section id>` (or `out-of-scope <trace_id>`).
- Bigger automated test rounds (new questions per area, checkpoints): `python -m legalbot.train`,
  [docs/TRAINING_LOOP.md](../docs/TRAINING_LOOP.md). Where every lesson is written: [kb/LESSONS.md](../kb/LESSONS.md).

## Backlog (from the training plan paused on 2026-11-24)

1. Finish learning the earlier test rounds' errors (about 115 left; nothing is reviewed twice):
   `python -m legalbot.train --learn-from weekly_workflow/training_runs/2026-11-22-1301 --no-rules`, then the same for
   `2026-11-22-1855`.
2. The 132 open knowledge gaps: weekly step 3 (`--only gaps`). 96 more need a manual download (see the items).
3. Questions asked on the website: weekly step 4 (`--only site`).
4. Clean-up (no tokens): de-duplicate `eval/error_bank.jsonl`; then tidy the learned rule sections.
5. Optional: retrieval of key sections inside big statutes.
6. Review and commit; then, when ready, `python -m legalbot.train --cycle 100 --per-area 3 --cross 2`.
