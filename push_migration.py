"""Push local SQLite data to the deployed app's /admin/migrate endpoint.

Used when direct Postgres access (port 5432) is blocked locally: the Vercel
function reaches Neon over its own network, so the data travels over HTTPS.

Usage: python push_migration.py https://your-app.vercel.app
"""
import json
import os
import sqlite3
import sys

import requests

from config import DB_PATH

TABLES = ("leads", "import_runs", "settings", "messages", "email_events", "suppressions")


def main():
    base = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PUBLIC_BASE", "")).rstrip("/")
    if not base:
        print("usage: python push_migration.py https://your-app.vercel.app")
        sys.exit(1)
    secret = os.environ.get("CRON_SECRET", "")
    if not secret:
        print("error: CRON_SECRET not set in environment/.env")
        sys.exit(1)

    src = sqlite3.connect(DB_PATH)
    src.row_factory = sqlite3.Row
    tables = {}
    for table in TABLES:
        tables[table] = [dict(row) for row in src.execute(f"SELECT * FROM {table}")]
    src.close()
    total = sum(len(rows) for rows in tables.values())
    print(f"pushing {total} rows to {base}/admin/migrate ...")

    response = requests.post(
        base + "/admin/migrate",
        json={"tables": tables},
        headers={"Authorization": "Bearer " + secret},
        timeout=120,
    )
    print("status:", response.status_code)
    print("response:", response.text[:400])


if __name__ == "__main__":
    main()
