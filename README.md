# pg-health-monitor

Read-only health checks for Postgres and Supabase, aimed at the problems that actually take a production database down: **indexes that double every write, queries that eat the disk I/O budget, sorts that spill gigabytes to temp files, connections running out, sessions holding locks, and tables autovacuum cannot keep up with.** Every finding comes with one plain-language line and a fix to review. It never runs the fix itself.

## Why it exists

Managed Postgres plans (Supabase and others) run on an I/O budget, and what drains it is usually invisible from the application: an index that duplicates another and doubles every write, a dashboard query that re-reads a large table on a schedule, a paginated sort that spills to temp files, connections running out under load. Each one shows up in a query against Postgres' own catalog. This tool runs those queries and says what to do.

## What it checks

| Check | Looks at | Fires when |
| --- | --- | --- |
| `redundant_index` | `pg_index` | exact duplicate of another index, or a non-unique index covered by the leading columns of one that stays. Critical above 1 GB |
| `unused_index` | `pg_stat_user_indexes` | never scanned since stats reset (info only if the stats are younger than 7 days) |
| `seq_scan_heavy` | `pg_stat_user_tables` | a large table read in full many times. Counted as rows read ÷ live rows, because parallel scans bump `seq_scan` once per worker |
| `disk_read_hotspot` | `pg_stat_statements` | one query doing ≥ 25% of all disk block reads |
| `temp_spill` / `temp_files` | `pg_stat_statements`, `pg_stat_database` | queries writing ≥ 100 MB of temp files |
| `cache_hit` | `pg_stat_database` | hit ratio below 99% (critical below 95%) |
| `bloat` | `pg_stat_user_tables` | ≥ 20% dead rows |
| `connections` | `pg_stat_activity` | ≥ 60% of `max_connections` (critical ≥ 80%), broken down by application |
| `idle_in_transaction`, `blocked_session`, `long_running` | `pg_stat_activity`, `pg_blocking_pids` | open idle transactions, sessions waiting on locks, long queries |

It connects with `default_transaction_read_only=on` and a 15 s statement timeout. In production, give it a role with only `pg_monitor`.

## Tested against a real Postgres

CI starts **PostgreSQL 16 with `pg_stat_statements`**, then [`demo/seed.py`](demo/seed.py) plants those problems at small scale: a click table with a duplicate `(client_id, gclid)` index, a prefix index and an unused one; 400k leads looked up by phone with no index; a paginated sort with tiny `work_mem`; a table with autovacuum off and its rows updated twice; a forgotten open transaction, a session waiting on a row lock, and a long query. [`tests/test_integration.py`](tests/test_integration.py) runs the monitor and requires every planted problem to be reported.

Excerpt of the report from the CI run:

```
## [CRITICAL] blocked_session: `pid 219 (waiting-writer)`
waiting on a lock held by 1 other session(s) for 3s

## [WARNING] redundant_index: `public.idx_gclid_lookup`
16.9 MB index duplicate of clicks_client_id_gclid_key: every insert/update writes it twice for nothing
    drop index concurrently public.idx_gclid_lookup;

## [INFO] redundant_index: `public.idx_clicks_client`
2.0 MB index covered by the leading columns of clicks_client_id_gclid_key: every insert/update writes it twice for nothing

## [WARNING] seq_scan_heavy: `public.leads`
read in full ~60 times (400,000 rows, 81.3 MB): likely a missing index; see the top queries

## [WARNING] temp_spill: `queryid -4659051120176194377`
wrote 195.8 MB of temp files over 5 calls: sorting/hashing more than fits in memory
    select gclid from clicks order by gclid desc offset $1 limit $2

## [WARNING] bloat: `public.events`
67% dead rows (100,000); autovacuum is not keeping up

## [WARNING] idle_in_transaction: `pid 217 (forgotten-job)`
transaction open and idle for 3s: holds locks and blocks vacuum
```

Testing against a real server found three things the unit tests could not:

1. **Parallel scans broke the first `seq_scan_heavy` rule.** Postgres 16 ran each lookup as three partial scans (leader + 2 workers), so "rows per scan" looked like a third of the table. The rule now counts full-table reads.
2. **My assumption about the top disk reader was wrong.** I expected the leads lookups. Once the table sat in `shared_buffers`, the sort over clicks did 96% of disk reads. The monitor was right, so I changed the test, not the data.
3. **The first report told you to drop two indexes**, the duplicate and a prefix index "covered by" that same duplicate. Following both happened to be safe only because the unique index remained. Now a suggestion always points at an index that stays.

Two more rules came from running it on a larger schema:

4. **Redundant-index severity scales with size.** On a schema with hundreds of indexes, most redundant ones are a few kB, and equal-weight warnings bury the two that matter. Under 10 MB is info, over 1 GB is critical.
5. **`INCLUDE` columns are not key columns.** `indkey` stores them too, so `(a) INCLUDE (b)` looked like `(a, b)`. Only the first `indnkeyatts` columns count now.

## Run it

```bash
pip install -e ".[dev]"
python -m pghealth --dsn "postgresql://monitor:...@db.<project>.supabase.co:5432/postgres" --md report.md

# cron / CI: exit code 2 and a webhook post when something is at or above the level
python -m pghealth --fail-on critical --webhook "$ALERT_WEBHOOK"

pytest -q                                    # unit tests, no database
PGHEALTH_TEST_DSN=postgresql://... pytest    # + integration (seeds and drops demo tables: use a scratch db)
```

## Layout

```
src/pghealth/
  checks.py   SQL per check + pure judging functions (unit-tested on plain dicts)
  runner.py   read-only connection, runs the checks, builds the report
  model.py    Finding, Severity, Thresholds
demo/seed.py  the problems, planted
tests/        unit (no DB) + integration (real Postgres in CI)
```

## Related

- [lead-qualifier-agent](https://github.com/dsnovaesgh/lead-qualifier-agent): WhatsApp sales agent, LangGraph + evals
- [meeting-brief-rag](https://github.com/dsnovaesgh/meeting-brief-rag): meeting briefs from client WhatsApp groups, hybrid retrieval + cited generation
- [ads-guardrail-engine](https://github.com/dsnovaesgh/ads-guardrail-engine): LLM proposes ad changes, deterministic guardrails decide
- [agent-ops-kit](https://github.com/dsnovaesgh/agent-ops-kit): multi-agent follow-up on the Claude Agent SDK, custom MCP server, guard hooks, evals
- [chatwoot-agent-bot](https://github.com/dsnovaesgh/chatwoot-agent-bot): AI agent for Chatwoot inboxes, tested against a real Chatwoot in CI

## License

MIT
