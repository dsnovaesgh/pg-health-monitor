"""Health checks. Each one = a read-only SQL query + a pure function that judges the rows.

The judging functions take plain dicts, so they are unit-tested without a database.
Nothing here writes to the database: `fix` is a suggestion for a human to review.
"""

from __future__ import annotations

from collections import defaultdict

from .model import Finding, Severity, Thresholds, human_bytes

# ---------------------------------------------------------------- indexes

INDEXES_SQL = """
select n.nspname as schema, t.relname as table_name, c.relname as index_name,
       -- key columns only: INCLUDE columns are stored in indkey too, but do not order the index
       array_to_string((string_to_array(i.indkey::text, ' '))[1:i.indnkeyatts], ' ') as cols,
       i.indclass::text as opclasses,
       i.indexprs is not null as has_exprs, i.indpred is not null as has_pred,
       i.indisunique as is_unique, i.indisprimary as is_primary,
       pg_relation_size(i.indexrelid) as bytes,
       coalesce(s.idx_scan, 0) as idx_scan
from pg_index i
join pg_class c on c.oid = i.indexrelid
join pg_class t on t.oid = i.indrelid
join pg_namespace n on n.oid = c.relnamespace
left join pg_stat_user_indexes s on s.indexrelid = i.indexrelid
where n.nspname not in ('pg_catalog', 'information_schema') and n.nspname not like 'pg_toast%'
"""


def _qual(r: dict, key: str) -> str:
    return f"{r['schema']}.{r[key]}"


def redundant_indexes(rows: list[dict], th: Thresholds) -> list[Finding]:
    """Exact duplicates, and non-unique indexes whose columns are a prefix of another index."""
    out: list[Finding] = []
    by_table: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_table[_qual(r, "table_name")].append(r)

    for idx in by_table.values():
        plain = [r for r in idx if not r["has_exprs"] and not r["has_pred"]]
        flagged: set[str] = set()
        # 1) exact duplicates: keep the unique/primary one, flag the rest
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for r in plain:
            groups[(r["cols"], r["opclasses"])].append(r)
        for same in groups.values():
            if len(same) < 2:
                continue
            same.sort(key=lambda r: (not r["is_primary"], not r["is_unique"], r["index_name"]))
            keep = same[0]
            for dup in same[1:]:
                if dup["is_unique"] and not keep["is_unique"]:
                    continue
                flagged.add(dup["index_name"])
                out.append(_redundant(dup, keep, "duplicate of", th))
        # 2) prefix: (a) is covered by (a, b) for lookups on a
        for a in plain:
            if a["is_unique"] or a["is_primary"] or a["index_name"] in flagged:
                continue
            a_cols, a_ops = a["cols"].split(), a["opclasses"].split()
            # Point at an index that stays: never one already flagged for dropping; prefer unique ones.
            for b in sorted(plain, key=lambda r: (not r["is_primary"], not r["is_unique"], r["index_name"])):
                if b is a or b["index_name"] in flagged:
                    continue
                b_cols, b_ops = b["cols"].split(), b["opclasses"].split()
                if len(b_cols) > len(a_cols) and b_cols[: len(a_cols)] == a_cols and b_ops[: len(a_ops)] == a_ops:
                    flagged.add(a["index_name"])
                    out.append(_redundant(a, b, "covered by the leading columns of", th))
                    break
    return out


def _redundant(extra: dict, keep: dict, how: str, th: Thresholds) -> Finding:
    # Size decides urgency: on a real database most redundant indexes are a few kB and only add noise.
    if extra["bytes"] >= th.redundant_index_critical_bytes:
        sev = Severity.CRITICAL
    elif extra["bytes"] >= th.unused_index_min_bytes:
        sev = Severity.WARNING
    else:
        sev = Severity.INFO
    return Finding(
        check="redundant_index",
        severity=sev,
        target=_qual(extra, "index_name"),
        summary=f"{human_bytes(extra['bytes'])} index {how} {keep['index_name']}: every insert/update "
        f"writes it twice for nothing",
        detail={"table": _qual(extra, "table_name"), "keep": _qual(keep, "index_name"),
                "bytes": extra["bytes"], "idx_scan": extra["idx_scan"]},
        fix=f"drop index concurrently {_qual(extra, 'index_name')};",
    )


def unused_indexes(rows: list[dict], th: Thresholds, stats_age_days: float | None) -> list[Finding]:
    out = []
    weak = stats_age_days is not None and stats_age_days < th.stats_min_age_days
    for r in rows:
        if r["idx_scan"] or r["is_unique"] or r["is_primary"] or r["bytes"] < th.unused_index_min_bytes:
            continue
        out.append(Finding(
            check="unused_index",
            severity=Severity.INFO if weak else Severity.WARNING,
            target=_qual(r, "index_name"),
            summary=f"{human_bytes(r['bytes'])} index never used since stats reset"
            + (f" (stats only {stats_age_days:.1f} days old)" if weak else ""),
            detail={"table": _qual(r, "table_name"), "bytes": r["bytes"]},
            fix=f"-- confirm on replicas/other workloads first\ndrop index concurrently {_qual(r, 'index_name')};",
        ))
    return out


# ---------------------------------------------------------------- tables

TABLES_SQL = """
select schemaname as schema, relname as table_name, seq_scan, seq_tup_read,
       coalesce(idx_scan, 0) as idx_scan, n_live_tup, n_dead_tup,
       pg_total_relation_size(relid) as bytes,
       extract(epoch from now() - greatest(last_vacuum, last_autovacuum)) / 86400 as days_since_vacuum
from pg_stat_user_tables
"""


def seq_scan_heavy(rows: list[dict], th: Thresholds) -> list[Finding]:
    """Large tables read in full many times.

    Counted as full-table equivalents (rows read / live rows), not as seq_scan: a parallel
    sequential scan bumps seq_scan once per worker, each reading only part of the table.
    """
    out = []
    for r in rows:
        live, scans = r["n_live_tup"] or 0, r["seq_scan"] or 0
        if live < th.seq_scan_min_rows or scans <= r["idx_scan"]:
            continue
        full_reads = (r["seq_tup_read"] or 0) / live
        if full_reads < th.seq_scan_min_scans:
            continue
        out.append(Finding(
            check="seq_scan_heavy",
            severity=Severity.WARNING,
            target=f"{r['schema']}.{r['table_name']}",
            summary=f"read in full ~{full_reads:,.0f} times ({live:,} rows, {human_bytes(r['bytes'])}): "
            f"likely a missing index; see the top queries",
            detail={k: r[k] for k in ("seq_scan", "seq_tup_read", "idx_scan", "n_live_tup", "bytes")},
            fix="-- find the filter in the top queries, then:\n"
            f"create index concurrently on {r['schema']}.{r['table_name']} (<filter column>);",
        ))
    return out


def bloat(rows: list[dict], th: Thresholds) -> list[Finding]:
    out = []
    for r in rows:
        dead, live = r["n_dead_tup"] or 0, r["n_live_tup"] or 0
        if dead < th.bloat_min_dead or dead / max(dead + live, 1) < th.bloat_ratio:
            continue
        out.append(Finding(
            check="bloat",
            severity=Severity.WARNING,
            target=f"{r['schema']}.{r['table_name']}",
            summary=f"{dead / (dead + live):.0%} dead rows ({dead:,}); autovacuum is not keeping up",
            detail={"n_dead_tup": dead, "n_live_tup": live, "days_since_vacuum": r["days_since_vacuum"]},
            fix=f"vacuum (analyze) {r['schema']}.{r['table_name']};\n"
            f"-- and tune: alter table ... set (autovacuum_vacuum_scale_factor = 0.05);",
        ))
    return out


# ---------------------------------------------------------------- queries (pg_stat_statements)

STATEMENTS_SQL = """
select queryid::text, left(regexp_replace(query, '\\s+', ' ', 'g'), 300) as query, calls,
       total_exec_time as total_ms, mean_exec_time as mean_ms,
       shared_blks_read, shared_blks_hit, temp_blks_written
from {schema}.pg_stat_statements
where dbid = (select oid from pg_database where datname = current_database())
"""

BLOCK = 8192


def heavy_queries(rows: list[dict], th: Thresholds) -> list[Finding]:
    out = []
    total_read = sum(r["shared_blks_read"] or 0 for r in rows) or 1
    for r in sorted(rows, key=lambda r: r["shared_blks_read"] or 0, reverse=True)[:5]:
        share = (r["shared_blks_read"] or 0) / total_read
        if share >= th.io_query_share:
            out.append(Finding(
                check="disk_read_hotspot",
                severity=Severity.WARNING,
                target=f"queryid {r['queryid']}",
                summary=f"{share:.0%} of all disk reads ({human_bytes(r['shared_blks_read'] * BLOCK)}) "
                f"over {r['calls']:,} calls, {r['mean_ms']:.0f} ms each",
                detail={"query": r["query"], "calls": r["calls"], "mean_ms": round(r["mean_ms"], 1),
                        "total_ms": round(r["total_ms"]), "read_bytes": r["shared_blks_read"] * BLOCK},
                fix="-- explain (analyze, buffers) <query>; look for Seq Scan on large tables,\n"
                "-- then add an index for its filter or call it less often (cache the result)",
            ))
    for r in rows:
        tmp = (r["temp_blks_written"] or 0) * BLOCK
        if tmp >= th.temp_query_min_bytes:
            out.append(Finding(
                check="temp_spill",
                severity=Severity.WARNING,
                target=f"queryid {r['queryid']}",
                summary=f"wrote {human_bytes(tmp)} of temp files over {r['calls']:,} calls: "
                f"sorting/hashing more than fits in memory",
                detail={"query": r["query"], "temp_bytes": tmp, "calls": r["calls"]},
                fix="-- add an index that matches the ORDER BY / filter, paginate by a key (keyset),\n"
                "-- or raise work_mem for this role only: alter role <role> set work_mem = '32MB';",
            ))
    return out


# ---------------------------------------------------------------- sessions

ACTIVITY_SQL = """
select pid, usename as user, application_name as app, state,
       extract(epoch from now() - xact_start) as xact_seconds,
       extract(epoch from now() - state_change) as state_seconds,
       extract(epoch from now() - query_start) as query_seconds,
       cardinality(pg_blocking_pids(pid)) as blocked_by,
       left(regexp_replace(query, '\\s+', ' ', 'g'), 200) as query
from pg_stat_activity
where backend_type = 'client backend' and pid <> pg_backend_pid()
"""


def sessions(rows: list[dict], th: Thresholds, max_connections: int, total_connections: int) -> list[Finding]:
    out = []
    use = total_connections / max(max_connections, 1)
    if use >= th.connections_warning:
        sev = Severity.CRITICAL if use >= th.connections_critical else Severity.WARNING
        by_app: dict[str, int] = defaultdict(int)
        for r in rows:
            by_app[r["app"] or "(no name)"] += 1
        out.append(Finding(
            check="connections",
            severity=sev,
            target="server",
            summary=f"{total_connections}/{max_connections} connections in use ({use:.0%}); "
            f"new clients will be refused near 100%",
            detail={"by_app": dict(sorted(by_app.items(), key=lambda kv: -kv[1]))},
            fix="-- route apps through the pooler (Supabase: port 6543, transaction mode)\n"
            "-- and cap each app's pool size",
        ))
    for r in rows:
        if r["state"] == "idle in transaction" and (r["state_seconds"] or 0) >= th.idle_in_tx_seconds:
            out.append(Finding(
                check="idle_in_transaction",
                severity=Severity.WARNING,
                target=f"pid {r['pid']} ({r['app'] or r['user']})",
                summary=f"transaction open and idle for {r['state_seconds']:.0f}s: holds locks and blocks vacuum",
                detail={"query": r["query"], "user": r["user"]},
                fix="alter database <db> set idle_in_transaction_session_timeout = '5min';",
            ))
        if r["blocked_by"]:
            out.append(Finding(
                check="blocked_session",
                severity=Severity.CRITICAL,
                target=f"pid {r['pid']} ({r['app'] or r['user']})",
                summary=f"waiting on a lock held by {r['blocked_by']} other session(s) "
                f"for {r['query_seconds'] or 0:.0f}s",
                detail={"query": r["query"]},
                fix="select pid, query from pg_stat_activity where pid = any(pg_blocking_pids(<pid>));",
            ))
        elif r["state"] == "active" and (r["query_seconds"] or 0) >= th.long_running_seconds:
            out.append(Finding(
                check="long_running",
                severity=Severity.WARNING,
                target=f"pid {r['pid']} ({r['app'] or r['user']})",
                summary=f"query running for {r['query_seconds']:.0f}s",
                detail={"query": r["query"]},
                fix=f"-- if it must stop: select pg_cancel_backend({r['pid']});",
            ))
    return out


# ---------------------------------------------------------------- database

DATABASE_SQL = """
select pg_database_size(current_database()) as bytes, blks_hit, blks_read, temp_bytes, temp_files,
       extract(epoch from now() - stats_reset) / 86400 as stats_age_days,
       current_setting('max_connections')::int as max_connections,
       (select count(*) from pg_stat_activity where backend_type = 'client backend') as connections,
       current_setting('server_version') as version
from pg_stat_database where datname = current_database()
"""


def database(row: dict, th: Thresholds) -> list[Finding]:
    out = []
    hit, read = row["blks_hit"] or 0, row["blks_read"] or 0
    if hit + read > 10_000:
        ratio = hit / (hit + read)
        if ratio < th.cache_hit_warning:
            out.append(Finding(
                check="cache_hit",
                severity=Severity.CRITICAL if ratio < th.cache_hit_critical else Severity.WARNING,
                target="database",
                summary=f"cache hit ratio {ratio:.2%}: reads are going to disk (watch the Disk IO budget)",
                detail={"blks_hit": hit, "blks_read": read},
                fix="-- fix the read hotspots above first; if the working set truly outgrew memory,\n"
                "-- a larger compute size raises shared_buffers",
            ))
    if (row["temp_bytes"] or 0) >= 10 * th.temp_query_min_bytes:
        out.append(Finding(
            check="temp_files",
            severity=Severity.WARNING,
            target="database",
            summary=f"{human_bytes(row['temp_bytes'])} written to temp files since stats reset "
            f"({row['temp_files']:,} files)",
            detail={"temp_bytes": row["temp_bytes"]},
            fix="-- see temp_spill findings for the queries responsible",
        ))
    return out
