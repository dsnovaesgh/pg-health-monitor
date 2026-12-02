"""Connect read-only, run every check, return a report."""

from __future__ import annotations

from dataclasses import dataclass, field

import psycopg
from psycopg.rows import dict_row

from . import checks
from .model import Finding, Severity, Thresholds, human_bytes

TOP_TABLES_SQL = """
select schemaname || '.' || relname as table_name, pg_total_relation_size(relid) as bytes, n_live_tup
from pg_stat_user_tables order by pg_total_relation_size(relid) desc limit 5
"""


@dataclass
class Report:
    database: dict
    findings: list[Finding] = field(default_factory=list)
    top_tables: list[dict] = field(default_factory=list)

    @property
    def worst(self) -> Severity | None:
        return max((f.severity for f in self.findings), default=None)

    def to_dict(self) -> dict:
        return {"database": self.database, "top_tables": self.top_tables,
                "findings": [f.to_dict() for f in self.findings]}

    def to_markdown(self) -> str:
        db = self.database
        counts = {s: sum(f.severity == s for f in self.findings) for s in Severity}
        lines = [
            "# Postgres health report", "",
            (f"PostgreSQL {db['version']} · {human_bytes(db['bytes'])} · "
            f"{db['connections']}/{db['max_connections']} connections · stats {db['stats_age_days']:.1f} days old"),
            "",
            (f"**{counts[Severity.CRITICAL]} critical · {counts[Severity.WARNING]} warning · "
            f"{counts[Severity.INFO]} info**"), "",
        ]
        for f in sorted(self.findings, key=lambda f: -f.severity):
            lines += [f"## [{f.severity.name}] {f.check}: `{f.target}`", "", f.summary, ""]
            if q := f.detail.get("query"):
                lines += ["```sql", q, "```", ""]
            if f.fix:
                lines += ["Suggested fix (review before running):", "", "```sql", f.fix, "```", ""]
        if self.top_tables:
            lines += ["## Largest tables", "", "| Table | Size | Rows |", "| --- | --- | --- |"]
            lines += [f"| {t['table_name']} | {human_bytes(t['bytes'])} | {t['n_live_tup']:,} |"
                      for t in self.top_tables]
        return "\n".join(lines) + "\n"


DEFAULT = Thresholds()


def run(dsn: str, th: Thresholds = DEFAULT) -> Report:
    with psycopg.connect(dsn, row_factory=dict_row, autocommit=True,
                         options="-c default_transaction_read_only=on -c statement_timeout=15000") as conn:
        q = lambda sql: conn.execute(sql).fetchall()
        db = q(checks.DATABASE_SQL)[0]
        db["stats_age_days"] = float(db["stats_age_days"] or 0.0)  # null until the first stats reset
        report = Report(database=dict(db))
        f = report.findings

        f += checks.database(db, th)

        idx = q(checks.INDEXES_SQL)
        redundant = checks.redundant_indexes(idx, th)
        f += redundant
        flagged = {x.target for x in redundant}
        f += [x for x in checks.unused_indexes(idx, th, report.database["stats_age_days"]) if x.target not in flagged]

        tables = q(checks.TABLES_SQL)
        f += checks.seq_scan_heavy(tables, th)
        f += checks.bloat(tables, th)

        f += checks.sessions(q(checks.ACTIVITY_SQL), th, db["max_connections"], db["connections"])

        ext = q("select n.nspname from pg_extension e join pg_namespace n on n.oid = e.extnamespace "
                "where e.extname = 'pg_stat_statements'")
        if not ext:
            f.append(Finding("pg_stat_statements", Severity.INFO, "database",
                             "pg_stat_statements is not installed: no per-query view of disk reads",
                             fix="create extension pg_stat_statements;  -- Supabase: enabled by default"))
        else:
            try:
                f += checks.heavy_queries(q(checks.STATEMENTS_SQL.format(schema=ext[0]["nspname"])), th)
            except psycopg.Error as err:
                f.append(Finding("pg_stat_statements", Severity.INFO, "database",
                                 f"pg_stat_statements not readable: {str(err).splitlines()[0]}"))

        report.top_tables = q(TOP_TABLES_SQL)
        return report
