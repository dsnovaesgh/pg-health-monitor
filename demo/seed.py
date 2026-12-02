"""Build a database with the problems the monitor should catch.

A click-tracking table with a duplicate index on (client_id, gclid), a lookup with no index, a job
paginating with a sort that spills to temp files, a table autovacuum cannot keep up with.

    python demo/seed.py postgresql://postgres:postgres@localhost:5432/postgres
"""

from __future__ import annotations

import sys

import psycopg

DDL = """
create extension if not exists pg_stat_statements;
drop table if exists clicks, leads, events cascade;

-- click ids from ads, one row per click
create table clicks (
  id bigserial primary key,
  client_id int not null,
  gclid text not null,
  campaign text,
  created_at timestamptz default now(),
  unique (client_id, gclid)
);
insert into clicks (client_id, gclid, campaign)
select (g % 20) + 1, md5(g::text), 'campaign_' || (g % 50) from generate_series(1, 300000) g;
create index idx_gclid_lookup on clicks (client_id, gclid);   -- duplicate of the unique constraint
create index idx_clicks_client on clicks (client_id);           -- covered by (client_id, gclid)
create index idx_clicks_campaign on clicks (campaign);          -- never queried

-- leads, looked up by phone with no index
create table leads (
  id bigserial primary key,
  phone text,
  name text,
  notes text
);
insert into leads (phone, name, notes)
select '5562' || lpad(g::text, 9, '0'), 'lead ' || g, repeat('x', 120) from generate_series(1, 400000) g;

-- events, updated in place with autovacuum off
create table events (id int primary key, v int) with (autovacuum_enabled = false);
insert into events select g, 0 from generate_series(1, 50000) g;
update events set v = v + 1;
update events set v = v + 1;

analyze clicks;
analyze leads;
analyze events;
"""


def seed(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(DDL)
        c.execute("select pg_stat_statements_reset()")
        for i in range(60):  # the report job: full scans of leads
            c.execute("select id, name from leads where phone = %s", (f"5562{i:09d}",)).fetchall()
        c.execute("set work_mem = '64kB'")
        for _ in range(5):  # the paginating job: sort spills to disk
            c.execute("select gclid from clicks order by gclid desc offset 200000 limit 50").fetchall()
        for i in range(200):  # normal traffic through the unique index
            c.execute("select id from clicks where client_id = %s and gclid = %s", (i % 20 + 1, f"{i:032x}"))


if __name__ == "__main__":
    seed(sys.argv[1])
    print("seeded")
