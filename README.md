# hermes-kanban-cost

A small, read-only command line tool that reports what each
[Hermes Agent](https://github.com/NousResearch/hermes-agent) Kanban card cost:
runs, outcomes, review rounds, the worker sessions and every descendant
sub-agent session, tokens, cache-read share and known dollars. Plan-billed
providers (no price) show up as tokens only.

The repository root is also an [Agent Skill](https://agentskills.io/specification)
(`SKILL.md`), so an agent can run it when asked "what did this card cost?".

- Python 3.10+, standard library only.
- Opens every database with SQLite `mode=ro`. It cannot modify your data.
- No network access.

## Install

```bash
git clone https://github.com/Efratti/hermes-kanban-cost.git hermes-kanban-cost
python3 hermes-kanban-cost/scripts/hermes_kanban_cost.py --help
```

To use it as a skill, place the directory (named `hermes-kanban-cost`) where
your agent loads skills from.

## Usage

```bash
# everything since a UTC date, as a table
python3 scripts/hermes_kanban_cost.py --home ~/.hermes --since 2026-12-05

# one card, JSON
python3 scripts/hermes_kanban_cost.py --card <card-id> --format json

# one board and one profile, CSV
python3 scripts/hermes_kanban_cost.py --board <slug> --profile <name> --format csv
```

| Flag | Meaning |
|---|---|
| `--home PATH` | Hermes root. Default `$HERMES_HOME`, else `~/.hermes`. A profile home (`.../profiles/<name>`) is mapped to the root with a warning. |
| `--board SLUG` | Only this board. The default board is `default`. |
| `--profile NAME` | Only runs executed by this profile. |
| `--card ID` | Only this card. |
| `--since YYYY-MM-DD` | Only runs started on or after this UTC date. Totals count those runs only. |
| `--format table\|json\|csv` | Output format. Default `table`. |

Exit codes: `0` ok, `2` Hermes home not found. Warnings (missing columns,
missing `state.db`, pruned sessions) go to stderr.

## Output columns

| Column | Meaning |
|---|---|
| `card`, `board`, `assignee` | Card id, board slug, card assignee. |
| `runs` | Number of `task_runs` (attempts, including retries). |
| `outcomes` | Count per run outcome (`completed`, `review_requested`, `changes_requested`, `rate_limited`, `crashed`, ...; `running` for an open run). |
| `reviews` | Runs that ended `review_requested` (review submissions). JSON/CSV also has `changes_requested`. |
| `lead` | Worker sessions, including compression continuations. |
| `child sessions` | Sub-agent sessions per model (`child_sessions_by_model` in JSON/CSV). |
| `input`, `output`, `cache_r`, `cache_w`, `reason` | Token sums over lead and child sessions. Reasoning tokens are reported separately and not added again. |
| `cache%` | `cache_read / (input + cache_read + cache_write)`. |
| `cost_usd` | Sum of sessions with a priced cost. Hermes' own estimate, not an invoice. |
| `unpriced_tokens` | Input, output and cache tokens of sessions with no price (plan-billed providers, NULL cost). |
| `sessions_not_found`, `link_methods` | JSON/CSV only: pruned sessions and how runs were linked. |

## How it works

A card's sessions are not stored on the card. For each run the tool finds the
worker session from the `owner_admitted` task event, else from
`task_runs.metadata.worker_session_id`, else by a time window over the run
profile's kanban sessions. It then walks `parent_session_id` to collect
sub-agents and continuations, and sums them from that profile's `state.db`.
See [references/schema-notes.md](references/schema-notes.md).

## Limits

- The time-window link is a guess when one profile runs several cards at once.
- Sessions pruned from `state.db` are counted in `sessions_not_found`; totals
  are then a lower bound.
- A session that switched model mid-run is attributed to its recorded model.
- Cost is Hermes' estimate; plan-billed usage has no dollar figure.
- Older databases without the cost or cache columns report those fields as 0
  or unpriced, with a warning.

## Compatibility

Developed against Hermes Agent v0.23.x. The tool reads columns defensively
(`PRAGMA table_info`), so a missing column degrades instead of failing, but
schemas other than v0.23.x are untested.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests build synthetic databases in a temporary directory; no real data is used.

## License

MIT. See [LICENSE](LICENSE).
