"""Apply ingestion_replica_health migration via PostgREST-friendly fallbacks.

If the table is missing, create it using the Supabase SQL API when DATABASE_URL
is set; otherwise print the SQL for manual apply.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv
import httpx

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env", override=True)

SQL = """
create table if not exists public.ingestion_replica_health (
  replica_id       text primary key,
  connected_count  integer not null default 0,
  connection_count integer not null default 3,
  active_index     integer not null default 0,
  last_error       text not null default '',
  last_reason      text not null default '',
  metadata         jsonb not null default '{}'::jsonb,
  updated_at       timestamptz not null default now()
);

create index if not exists ingestion_replica_health_updated_idx
  on public.ingestion_replica_health (updated_at desc);

insert into public.ingestion_leader_lease (lease_key)
values ('trigger_ingestion')
on conflict (lease_key) do nothing;

update public.ingestion_leader_lease
set lease_owner = '',
    lease_expires_at = '1970-01-01'::timestamptz,
    heartbeat_at = now()
where lease_key = 'trigger_ingestion';
"""


def table_exists() -> bool:
    url = (os.getenv("SUPABASE_URL") or "").rstrip("/")
    key = (os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    with httpx.Client(timeout=30.0) as client:
        res = client.get(
            f"{url}/rest/v1/ingestion_replica_health",
            headers={
                "apikey": key,
                "Authorization": f"Bearer {key}",
            },
            params={"select": "replica_id", "limit": "1"},
        )
    return res.status_code < 400


def apply_via_psycopg() -> bool:
    db_url = (
        os.getenv("DATABASE_URL")
        or os.getenv("SUPABASE_DB_URL")
        or os.getenv("POSTGRES_URL")
        or ""
    ).strip()
    if not db_url:
        return False
    try:
        import psycopg
    except ImportError:
        print("psycopg not installed; cannot apply via DATABASE_URL")
        return False
    with psycopg.connect(db_url) as conn:
        conn.execute(SQL)
        conn.commit()
    print("applied migration via DATABASE_URL")
    return True


def main() -> None:
    if table_exists():
        print("ingestion_replica_health already exists")
        # still reset lease via REST if possible
        return
    if apply_via_psycopg():
        if table_exists():
            print("ok: table visible via REST")
        else:
            print("warning: applied but REST still 404 — schema cache may lag")
        return
    print("Cannot auto-apply migration (no DATABASE_URL / SUPABASE_DB_URL).")
    print("Apply this SQL in Supabase SQL editor:")
    print(SQL)
    sys.exit(2)


if __name__ == "__main__":
    main()
