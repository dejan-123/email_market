"""Copy all data from the local SQLite database into PostgreSQL.

Usage:
    set DATABASE_URL=postgresql://...   (or pass as first argument)
    python migrate_to_pg.py [database_url]

The target tables are wiped first, then every row is copied with its original
id so foreign references (messages.lead_id, email_events.lead_id) stay intact.
Settings are copied too — including the Gmail refresh token, so the deployed
app stays connected to Gmail without re-authorizing.
"""
import os
import sqlite3
import sys

import psycopg2
import psycopg2.extras

from config import DB_PATH

TABLES = ("leads", "import_runs", "settings", "messages", "email_events", "suppressions")
ID_TABLES = ("leads", "import_runs", "email_events")


def main():
    dsn = (sys.argv[1] if len(sys.argv) > 1 else "") or os.environ.get("DATABASE_URL", "")
    if not dsn:
        print("error: pass the Postgres connection string or set DATABASE_URL")
        sys.exit(1)

    src = sqlite3.connect(DB_PATH)
    src.row_factory = sqlite3.Row

    dst = psycopg2.connect(dsn)
    dst.autocommit = False
    cur = dst.cursor()

    counts = {}
    for table in TABLES:
        rows = src.execute(f"SELECT * FROM {table}").fetchall()
        cur.execute(f"DELETE FROM {table}")
        if rows:
            columns = rows[0].keys()
            col_list = ",".join(columns)
            placeholders = ",".join(["%s"] * len(columns))
            sql = f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})"
            data = [[row[col] for col in columns] for row in rows]
            psycopg2.extras.execute_batch(cur, sql, data, page_size=200)
        counts[table] = len(rows)

    # Reset identity sequences so new rows do not collide with copied ids.
    for table in ID_TABLES:
        cur.execute(
            "SELECT setval(pg_get_serial_sequence(%s,'id'), "
            "COALESCE((SELECT MAX(id) FROM " + table + "), 1))",
            (table,),
        )

    dst.commit()
    for table, count in counts.items():
        print(f"  {table}: {count} rows copied")
    print("migration complete")
    dst.close()
    src.close()


if __name__ == "__main__":
    main()
