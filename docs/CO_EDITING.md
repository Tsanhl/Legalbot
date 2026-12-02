# Co-editing: user + model finish the answer together (design sketch)

Status: proposal, nothing built yet.

## Goal

After Legalbot writes an essay or problem-question answer, the user opens it as a **live draft** and finishes it
together with the model:

1. The user edits the text directly, or highlights a passage and leaves feedback ("too descriptive", "add Mickelsson",
   "cut 200 words from part 2"), or gives a whole-draft instruction.
2. The model's corrections **stream into the draft live**, shown as tracked-change suggestions with a one-line reason.
3. The user accepts or rejects each suggestion; the draft keeps a version history; the final version exports to .docx.

## Why not full OT / CRDT (yet)

The Google Docs design (OT with a central sequencer, consistent hashing by `doc_id`, compaction) solves up to 100 human
editors on one document. Here there is **one human plus one AI** per draft, and the AI never types character by
character into text the user is editing: it proposes replacements for whole blocks. So a **server-authoritative block
document with a revision number per block** is enough, fits the existing stack (FastAPI + SQLite + plain JS, no build
step), and keeps conflicts down to one rare case (the user edits a block the AI is still rewriting).

Move to Yjs (`pycrdt` on the server, Yjs + TipTap in the browser) only if drafts become shared between several people.

## Data model (SQLite, next to the conversation store)

```
drafts       id, session_id, message_id, user_id, title, intent, word_limit, created, updated, head_seq
blocks       draft_id, block_id, ord, kind (heading|para|list|footnotes), text, rev, author (ai|user|mixed)
suggestions  id, draft_id, block_id, base_rev, new_text, reason, status (streaming|open|accepted|rejected|stale),
             validation (json), created
draft_ops    draft_id, seq, kind (edit|insert_block|delete_block|accept|reject|comment), block_id, payload, actor, ts
versions     draft_id, seq, label ("AI draft", "round 2", "final"), snapshot (markdown), ts
```

- `block_id` is stable (short random id) and never reused; `ord` gives order. The AI addresses blocks by id, never by
  character offset, which solves the "LLM is slow, positions go stale" problem.
- `draft_ops` is the append-only log ordered by `seq` (the server assigns it, the same role as `server_seq` in the
  Google Docs note). `versions` are the snapshots/compaction points; reconnecting clients get blocks + ops after their
  `last_seq`.
- `author` per block protects text the user wrote: the revise prompt tells the model to leave user-authored blocks
  alone unless the feedback targets them.

## Protocol (extends the existing `/ws`)

Client → server

| type | fields |
|---|---|
| `draft_open` | `message_id` (creates the draft from that answer if it does not exist) or `draft_id`, `last_seq` |
| `block_edit` | `draft_id`, `block_id`, `base_rev`, `text` (debounced ~500 ms while typing) |
| `block_insert` / `block_delete` | `draft_id`, `after_block_id` / `block_id` |
| `revise` | `draft_id`, `block_ids` (or `[]` = whole draft), `quote` (selected text), `comment` |
| `suggestion_accept` / `suggestion_reject` | `suggestion_id` |
| `cursor` | `draft_id`, `block_id`, `offset` (memory only, never stored) |
| `revise_stop` | `draft_id` |

Server → client

| type | fields |
|---|---|
| `draft_state` | blocks, open suggestions, `head_seq`, word count |
| `block_updated` | `block_id`, `rev`, `text`, `seq` |
| `edit_conflict` | `block_id`, current `rev` + `text` (the client's `base_rev` was old) |
| `ai_presence` | `block_ids` being revised, stage ("reading sources", "writing") |
| `suggestion_start` / `suggestion_token` / `suggestion_done` | `suggestion_id`, `block_id`, text chunk, `reason`, validation |
| `suggestion_stale` | the user changed the block after the AI started; offer "regenerate" or "apply anyway" |

**Important change in `app.py`:** today one socket runs a single `task` and refuses a new `ask` with "still answering".
Draft revisions must run in their own task (one per draft), so the user can keep typing while the model revises.

## Revise path (new `Orchestrator.revise`)

1. Load the target blocks, their neighbours, the draft outline (headings), the word limit and the user's comment.
2. Sources: reuse the original answer's sources (ids are already in the message meta; store `content` too, or
   re-fetch by id), plus a fresh `Retrieve` on the comment when it names something new ("add Mickelsson").
3. Prompt: existing `build_system(intent, areas, strict, mode)` + a REVISE block: "return a replacement for each target
   block, keep [S#] citations, do not touch other blocks, one-line reason". Output is delimited per block
   (`<<<block p7>>> … <<<reason>>> …`) so tokens can be routed to the right suggestion while streaming.
4. After streaming: run the same accuracy guard and `validate()` on the new text, recount words for the **whole** draft,
   and attach the result to the suggestion (⚠︎ authorities show on the suggestion before the user accepts it).
5. Accept: if `blocks.rev == suggestion.base_rev`, apply; otherwise mark `stale` (optionally try a 3-way merge with
   `difflib` when the user's change and the AI's change touch different sentences).

## Frontend

- "✎ Edit together" button on each finished essay / problem-question answer → opens the draft view.
- Each block is a `contenteditable` element keyed by `block_id`; edits send `block_edit` after a pause.
- Suggestions render inline as a diff (deleted text struck through, new text highlighted) with Accept / Reject and the
  reason; while streaming, the AI's caret and "AI is revising §3…" label show on that block.
- Select text → small "Comment for AI" box → `revise` with the quote.
- Word count against the limit in the header; version list (AI draft → round 1 → … → final); Export .docx.

## Export

`python-docx` is already a dependency: headings, paragraphs, and footnotes (OSCOLA) built from the final blocks.

## Training-loop bonus

Every accepted / rejected suggestion with the user's comment is labelled feedback on the model's writing. It is filed
by `improve.record_draft_feedback` (`weekly_workflow/user_feedback/` + `draft_feedback.jsonl`); the weekly report counts
it, and the weekly learn step turns rejection reasons and rewrites into style rules, re-tested before they are kept.

## Build order

1. Tables + `draft_open` / `block_edit` / `draft_state` + the draft view with plain editing and saving (no AI yet).
2. `revise` on one block, streamed as a suggestion, accept / reject, stale check.
3. Selection comments, whole-draft instructions, live word count, accuracy guard on suggestions.
4. Versions + .docx export. (Feedback into `weekly_workflow/`: done.)
5. Only if needed: sharing a draft between people → Yjs.
