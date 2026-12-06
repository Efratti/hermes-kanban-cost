---
name: hermes-kanban-cost
description: Report Hermes Kanban cost per card from a Hermes home's state.db and board databases. Use when asked what a card, board, profile or day of kanban work cost, how many tokens a card used, how much sub-agent fan-out spent, the cache-read share, how many runs or review rounds a card took, or why a card was expensive. Read-only; standard library only.
license: MIT
compatibility: Python 3.10+, no third-party packages. Reads Hermes Agent v0.23.x SQLite files (state.db, kanban.db) on the local disk. No network.
---

# hermes-kanban-cost

Per-card cost report for Hermes Kanban. For every card it totals the worker
sessions of each run plus all descendant sessions (sub-agents, compression
continuations): tokens, cache-read share, known dollars, and the tokens that
have no price (plan-billed providers). It never writes to any database.

## When to use

- "What did card X cost?" / "Which cards were most expensive today?"
- "How much did the sub-agent fan-out use, and on which models?"
- "How many runs, retries or review rounds did card X need?"

## Run it

```bash
python3 scripts/hermes_kanban_cost.py --home ~/.hermes --since 2026-12-05
python3 scripts/hermes_kanban_cost.py --card <card-id> --format json
python3 scripts/hermes_kanban_cost.py --board <slug> --profile <name> --format csv
```

Flags: `--home PATH` (default `$HERMES_HOME`, else `~/.hermes`; a profile home
is mapped to the Hermes root with a warning), `--board`, `--profile` (runs
executed by that profile), `--card`, `--since YYYY-MM-DD` (UTC; filters runs
by start time), `--format table|json|csv`. Warnings go to stderr.

## Reading the output

| Column | Meaning |
|---|---|
| `runs` / `outcomes` | task_runs for the card and a count per outcome |
| `reviews` | runs that ended `review_requested` (review submissions); `changes_requested` is a separate JSON/CSV field |
| `lead` | worker sessions (and compression continuations) |
| `child sessions` | `source='subagent'` sessions, grouped by model |
| `input`, `output`, `cache_r`, `cache_w`, `reason` | token sums over lead and child sessions |
| `cache%` | `cache_read / (input + cache_read + cache_write)` |
| `cost_usd` | sum of sessions that have a priced cost (`estimated`/`actual`) |
| `unpriced_tokens` | input+output+cache tokens of sessions with no price; tokens only, never $0 |

JSON/CSV add `title`, `child_sessions_by_model` (sessions and tokens per
model), `sessions_not_found` and `link_methods`.

## How sessions are linked to a card

There is no card column on sessions. Per run the tool uses, in order: the
`owner_admitted` event's `session_id`; `task_runs.metadata.worker_session_id`;
then a time-window guess (kanban sessions of the run's profile that started
inside the run). `link_methods` shows how each card was linked; treat
`window` as approximate. Details and upstream line references are in
`references/schema-notes.md`.

## Interpreting results

- Unpriced tokens are not free: plan-billed providers (for example MiniMax)
  report `cost_status='unknown'` and $0. Compare cards by tokens when their
  models differ in billing.
- `cost_usd` is Hermes' own estimate from its price table, not an invoice.
- A card with several runs sums all of them, including crashed and
  rate-limited attempts; `outcomes` shows where the retries came from.
- `sessions_not_found > 0` means a linked session was pruned from `state.db`;
  the totals are a lower bound.

## Limits

Read `references/schema-notes.md` before relying on edge cases (model switches
mid-session, concurrent runs of one profile, older schemas). Tested against the
Hermes v0.23.x schema; missing columns degrade to zero with a warning.
