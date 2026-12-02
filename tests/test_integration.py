"""End to end against a real Postgres (CI starts one). Skipped when PGHEALTH_TEST_DSN is unset.

Seeds the problems in demo/seed.py, opens the bad sessions, runs the monitor,
and requires every planted problem to be reported.
"""

import os
import sys
import threading
import time
from pathlib import Path

import psycopg
import pytest

from pghealth.model import Thresholds
from pghealth.runner import run

DSN = os.getenv("PGHEALTH_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="PGHEALTH_TEST_DSN not set")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "demo"))

# Small-database thresholds: same rules, scaled down to the demo's size.
TH = Thresholds(
    unused_index_min_bytes=1024**2,
    temp_query_min_bytes=1024**2,
    connections_warning=0.03,
    connections_critical=0.90,
    idle_in_tx_seconds=1,
    long_running_seconds=1,
)


@pytest.fixture(scope="module")
def report():
    from seed import seed

    seed(DSN)
    time.sleep(1.5)  # let cumulative stats flush

    idle = psycopg.connect(DSN, application_name="forgotten-job")
    idle.execute("select 1")  # opens a transaction and leaves it idle

    holder = psycopg.connect(DSN, application_name="holder")
    holder.execute("update events set v = 0 where id = 1")  # row lock, uncommitted

    def blocked():
        with psycopg.connect(DSN, application_name="waiting-writer", autocommit=True) as c:
            c.execute("set statement_timeout = '20s'")
            try:
                c.execute("update events set v = 1 where id = 1")
            except psycopg.Error:
                pass

    def slow():
        with psycopg.connect(DSN, application_name="slow-report", autocommit=True) as c:
            c.execute("select pg_sleep(8)")

    threads = [threading.Thread(target=blocked), threading.Thread(target=slow)]
    for t in threads:
        t.start()
    time.sleep(3)
    try:
        yield run(DSN, TH)
    finally:
        holder.rollback()
        holder.close()
        idle.rollback()
        idle.close()
        for t in threads:
            t.join()


def found(report, check, target_part=""):
    return [f for f in report.findings if f.check == check and target_part in f.target]


def test_duplicate_and_prefix_indexes(report):
    assert found(report, "redundant_index", "idx_gclid_lookup")
    assert found(report, "redundant_index", "idx_clicks_client")
    assert not found(report, "redundant_index", "clicks_client_id_gclid_key")  # the unique one stays


def test_unused_index(report):
    assert found(report, "unused_index", "idx_clicks_campaign")


def test_missing_index_and_disk_hotspot(report):
    assert found(report, "seq_scan_heavy", "leads")
    # Which planted workload reads most from disk depends on what is still in shared_buffers.
    # On CI it is the clicks sort (the leads table stays cached after the first scan).
    hot = found(report, "disk_read_hotspot")
    assert hot and any(w in hot[0].detail["query"] for w in ("from leads", "from clicks order by"))


def test_temp_spill(report):
    spills = found(report, "temp_spill")
    assert spills and "order by gclid" in spills[0].detail["query"]


def test_bloat(report):
    assert found(report, "bloat", "events")


def test_sessions(report):
    assert found(report, "idle_in_transaction", "forgotten-job")
    assert found(report, "blocked_session", "waiting-writer")
    assert found(report, "long_running", "slow-report")
    assert found(report, "connections")


def test_report_renders(report):
    md = report.to_markdown()
    assert "drop index concurrently public.idx_gclid_lookup;" in md
    print(md)  # shows up in the CI log
