"""Unit tests: the judging functions on hand-made catalog rows, no database needed."""

from pghealth import checks
from pghealth.model import Severity, Thresholds

TH = Thresholds()
GB = 1024**3


def idx(name, cols, unique=False, primary=False, bytes_=50 * 1024**2, scans=10, table="clicks", ops=None):
    return {"schema": "public", "table_name": table, "index_name": name, "cols": cols,
            "opclasses": ops or " ".join(["3124"] * len(cols.split())), "has_exprs": False, "has_pred": False,
            "is_unique": unique, "is_primary": primary, "bytes": bytes_, "idx_scan": scans}


def test_exact_duplicate_keeps_the_unique_one_and_is_critical_when_big():
    rows = [idx("clicks_cliente_gclid_key", "2 3", unique=True), idx("idx_gclid_lookup", "2 3", bytes_=3 * GB)]
    out = checks.redundant_indexes(rows, TH)
    assert [f.target for f in out] == ["public.idx_gclid_lookup"]
    assert out[0].severity == Severity.CRITICAL
    assert out[0].fix == "drop index concurrently public.idx_gclid_lookup;"


def test_prefix_index_is_redundant_but_unique_prefix_is_not():
    rows = [idx("by_cliente", "2"), idx("by_cliente_gclid", "2 3"), idx("pk", "1", primary=True, unique=True),
            idx("by_pk_and_date", "1 5")]
    out = checks.redundant_indexes(rows, TH)
    assert [f.target for f in out] == ["public.by_cliente"]


def test_small_redundant_index_is_only_info():
    rows = [idx("uk", "2", unique=True), idx("tiny_dup", "2", bytes_=16 * 1024)]
    assert checks.redundant_indexes(rows, TH)[0].severity == Severity.INFO


def test_prefix_points_at_the_index_that_stays():
    rows = [idx("uk", "2 3", unique=True), idx("dup", "2 3"), idx("by_client", "2")]
    out = {f.target: f.detail["keep"] for f in checks.redundant_indexes(rows, TH)}
    assert out == {"public.dup": "public.uk", "public.by_client": "public.uk"}


def test_different_tables_or_opclasses_are_not_duplicates():
    rows = [idx("a", "2"), idx("b", "2", table="other"), idx("c", "3", ops="3124"), idx("d", "3", ops="10009")]
    assert checks.redundant_indexes(rows, TH) == []


def test_unused_index_respects_size_unique_and_stats_age():
    rows = [idx("never", "4", scans=0), idx("tiny", "5", scans=0, bytes_=1024), idx("uk", "6", unique=True, scans=0)]
    out = checks.unused_indexes(rows, TH, stats_age_days=30)
    assert [(f.target, f.severity) for f in out] == [("public.never", Severity.WARNING)]
    assert checks.unused_indexes(rows, TH, stats_age_days=1)[0].severity == Severity.INFO


def table(name, live, scans, read, idx_scan=0, dead=0):
    return {"schema": "public", "table_name": name, "seq_scan": scans, "seq_tup_read": read, "idx_scan": idx_scan,
            "n_live_tup": live, "n_dead_tup": dead, "bytes": live * 200, "days_since_vacuum": 3}


def test_seq_scan_heavy_needs_big_table_many_full_scans_and_few_index_scans():
    rows = [table("leads", 200_000, 80, 80 * 200_000),
            table("small", 5_000, 900, 900 * 5_000),
            table("indexed", 200_000, 80, 80 * 200_000, idx_scan=10_000),
            table("partial", 200_000, 80, 80 * 1_000),
            # parallel scans: 3 seq_scan per query (leader + 2 workers), a third of the table each
            table("parallel", 400_000, 180, 60 * 400_000)]
    assert [f.target for f in checks.seq_scan_heavy(rows, TH)] == ["public.leads", "public.parallel"]


def test_bloat():
    rows = [table("events", 50_000, 0, 0, dead=40_000), table("ok", 50_000, 0, 0, dead=1_000)]
    assert [f.target for f in checks.bloat(rows, TH)] == ["public.events"]


def stmt(qid, read, temp=0, calls=100, mean=50.0):
    return {"queryid": qid, "query": f"select {qid}", "calls": calls, "total_ms": calls * mean, "mean_ms": mean,
            "shared_blks_read": read, "shared_blks_hit": 0, "temp_blks_written": temp}


def test_disk_read_hotspot_and_temp_spill():
    rows = [stmt("1", 900_000), stmt("2", 50_000), stmt("3", 50_000, temp=20_000)]
    out = checks.heavy_queries(rows, TH)
    assert {(f.check, f.target) for f in out} == {("disk_read_hotspot", "queryid 1"), ("temp_spill", "queryid 3")}


def act(pid, state, state_s=0, query_s=0, blocked=0, app="n8n"):
    return {"pid": pid, "user": "app", "app": app, "state": state, "xact_seconds": state_s,
            "state_seconds": state_s, "query_seconds": query_s, "blocked_by": blocked, "query": "select 1"}


def test_sessions():
    rows = [act(1, "idle in transaction", state_s=900), act(2, "active", query_s=120),
            act(3, "active", query_s=30, blocked=1), act(4, "idle")]
    out = checks.sessions(rows, TH, max_connections=100, total_connections=85)
    kinds = {(f.check, f.severity) for f in out}
    assert ("connections", Severity.CRITICAL) in kinds
    assert ("idle_in_transaction", Severity.WARNING) in kinds
    assert ("long_running", Severity.WARNING) in kinds
    assert ("blocked_session", Severity.CRITICAL) in kinds
    assert out[0].detail["by_app"] == {"n8n": 4}


def test_cache_hit_ratio():
    row = {"blks_hit": 900_000, "blks_read": 100_000, "temp_bytes": 0, "temp_files": 0}
    assert checks.database(row, TH)[0].severity == Severity.CRITICAL
    row = {"blks_hit": 999_900, "blks_read": 100, "temp_bytes": 0, "temp_files": 0}
    assert checks.database(row, TH) == []
