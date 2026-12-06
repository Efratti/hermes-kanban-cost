# Schema notes

What `hermes_kanban_cost.py` reads, where it comes from upstream, and how far
each link can be trusted. Upstream: <https://github.com/NousResearch/hermes-agent>,
checked against Hermes Agent v0.23.6 (paths below are relative to that repo).
Line numbers drift between releases; treat them as pointers, not contracts.

## Where the databases live

| Database | Path under the Hermes root | Source |
|---|---|---|
| default board | `kanban.db` | `hermes_cli/kanban_db.py:564` (`kanban_db_path`), `:413` (`boards_root`) |
| named boards | `kanban/boards/<slug>/kanban.db` | `hermes_cli/kanban_db.py:413-416` |
| sessions, default profile | `state.db` | |
| sessions, other profile | `profiles/<name>/state.db` | |

A card's worker sessions live in the `state.db` of the profile that ran the
card (`task_runs.profile`), not of the orchestrator.

## Kanban board DB

- `tasks`: `hermes_cli/kanban_db.py:778`. Used: `id`, `title`, `assignee`.
- `task_runs`: `hermes_cli/kanban_db.py:911`. One row per claim. Used: `id`,
  `task_id`, `profile`, `outcome`, `metadata` (JSON), `started_at`, `ended_at`
  (epoch seconds). There is no session column.
- `task_events`: `hermes_cli/kanban_db.py:895`. Used: `run_id`, `kind`,
  `payload` (JSON).

### `task_runs.outcome` values

The comment in the DDL (`kanban_db.py:929`) lists only a subset. The values the
writers emit (all in `hermes_cli/kanban_db.py` unless noted):

| Outcome | Writer |
|---|---|
| `completed` | `:2675`, `:2685`, `:3061` |
| `blocked` | `:3166` |
| `review_requested` | `:3327` (implementer hands off to review) |
| `changes_requested` | `:3420` (reviewer rejects) |
| `reclaimed` | `:2397`, `:3648`, `:3780` |
| `scheduled` | `:3847` |
| `timed_out` | `kanban_db_dispatch.py:695` |
| `stale` | `kanban_db_dispatch.py:809` |
| `crashed` | `kanban_db_dispatch.py:1027`, `:1246` |
| `rate_limited` | `kanban_db_dispatch.py:1024-1027` (worker exit code 75; requeued, not counted as a failure) |
| `gave_up`, `spawn_failed` | `kanban_db_dispatch.py` (retry breaker, spawn errors) |
| NULL | run still open |

### Review rounds and retries

- A review round is two runs: the implementer's run closes `review_requested`,
  then the reviewer claims a new run (`claim_review_task`). A rejection closes
  that reviewer run as `changes_requested` and the card goes back to the
  implementer, who gets another run.
- The tool reports `reviews` as the count of `review_requested` runs (review submissions) and
  `changes_requested` separately.
- A rate-limited or crashed run is followed by a fresh run for the same card,
  so "runs" counts attempts, not hand-offs.

### Run to session link

Three sources exist; the tool tries them in this order.

1. **`task_events` kind `owner_admitted`** with `run_id`. Payload
   `{db, session_id, request_id, pid, birth}`, written when the gateway admits
   the worker (`gateway/session_kanban.py:139-144`; `request_id` is
   `kanban:["<board>","<card>",<run id>]`, `:103`). Most reliable. Covers runs
   that never completed.
2. **`task_runs.metadata.worker_session_id`**, stamped from `HERMES_SESSION_ID`
   by the worker tools on `kanban_complete` and `kanban_request_review`
   (`tools/kanban_tools.py:243`, called at `:758` and `:903`). Only present for
   runs that ended through those tools; crashed or timed-out runs have none.
3. **Time window** (this tool's own heuristic, not an upstream field):
   `source='kanban'` sessions of the run's profile that started between 30 s
   before the run and 5 s after its end, skipping sessions already claimed by
   another run of the same card. Concurrent runs of one profile can make this
   wrong; the report counts how each card was linked (`link_methods`).

`tasks.session_id` is the session that *created* the card, not the worker.

## `state.db` sessions

`persistence/sqlite/_schema_ddl.py:139` (`CREATE TABLE sessions`). Used columns:

| Column | Meaning | Line |
|---|---|---|
| `id` | session id | |
| `source` | `kanban` (worker lead), `subagent` (delegated child), plus `cli`, `cron`, `desktop`, `tui`, `local`, `oneshot`, `tool` | |
| `model`, `billing_provider` | model that ran and who billed it | |
| `parent_session_id` | spawning session (sub-agents, compression continuations) | `:157` |
| `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `reasoning_tokens` | integer counters, default 0 | `:163-167` |
| `estimated_cost_usd`, `actual_cost_usd` | REAL, may be NULL | `:175-176` |
| `cost_status` | `estimated`, `unknown`, or NULL | |

Observations on a real v0.23.x install:

- Plan-billed providers (MiniMax) have `cost_status='unknown'` and cost 0. The
  tool reports their tokens under `unpriced_tokens` and never adds their $0.
- A sub-agent's tokens are in its own session row; they are **not** rolled up
  into the parent's counters, so summing the tree does not double count.
- `cache_read_tokens` is separate from `input_tokens` (Anthropic-style
  accounting), so the tool defines
  `cache_read_share = cache_read / (input + cache_read + cache_write)`.
- Compression continuations: the parent is closed with
  `end_reason='compression'` and the new session carries `parent_session_id`
  (`persistence/sqlite/conversation/_store/compression.py:458`). The tool walks
  `parent_session_id` recursively, so continuations and sub-agents are both
  covered. A continuation is counted as a lead session; only `source='subagent'`
  rows are counted as child sessions.
- Columns arrive by declarative reconciliation
  (`persistence/sqlite/_schema.py:843`, `_reconcile_columns`), not per-column
  migrations. Databases from older releases may lack the cost or cache columns,
  which is why the tool probes `PRAGMA table_info` and degrades with a warning.
- `session_model_usage` holds a per-model split for sessions that switched
  model. The tool does not use it; it reads the `sessions` row (model = the
  session's final model). Cards whose sessions switched model mid-run can
  therefore attribute tokens to the wrong model, but the totals stay correct.

## Known limits

- Sessions deleted from `state.db` (pruning) are reported as
  `sessions_not_found`; their tokens are lost.
- The default board's legacy path `kanban.db` and `kanban/boards/default/` are
  treated as one board.
- Estimated costs are Hermes' own price-table estimates, not provider invoices.
