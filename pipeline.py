#!/usr/bin/env python3
"""Command-line pipeline for imports, drafts, sending, and Gmail sync."""
import argparse
import sys

import gmail_client
from config import public_base
from db import connect, utcnow
from drafts import generate_drafts
from importer import import_csv
from sender import maybe_send_due


def chunks(values, size=500):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def cmd_import(args):
    conn = connect()
    try:
        with open(args.csv, "rb") as f:
            stats = import_csv(conn, f, args.csv)
        generated = 0
        ids = stats.get("lead_ids", [])
        if args.generate_drafts and ids:
            generated = generate_drafts(conn, overwrite=args.overwrite, only_ids=ids)
        if args.queue and ids:
            now = utcnow()
            for chunk in chunks(ids):
                conn.execute(
                    "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? "
                    "WHERE COALESCE(draft_subject,'')!='' AND COALESCE(draft_body,'')!='' "
                    "AND status IN ('new','draft_ready','error','paused','queued') AND id IN (" +
                    ",".join("?" for _ in chunk) + ")",
                    [now, now] + chunk,
                )
            conn.commit()
        print(
            f"Import complete: {stats['rows_read']} rows read, "
            f"{stats['inserted']} inserted, {stats['updated']} updated, "
            f"{stats['duplicates']} duplicates, {stats['invalid']} invalid."
        )
        if args.generate_drafts:
            print(f"Generated {generated} drafts.")
        for error in stats["errors"]:
            print("  " + error, file=sys.stderr)
    finally:
        conn.close()


def cmd_generate(args):
    conn = connect()
    try:
        count = generate_drafts(conn, overwrite=args.overwrite, limit=args.limit)
        print(f"Generated {count} drafts.")
    finally:
        conn.close()


def cmd_queue(args):
    conn = connect()
    try:
        now = utcnow()
        sql = (
            "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? "
            "WHERE COALESCE(draft_subject,'')!='' AND COALESCE(draft_body,'')!='' "
            "AND status IN ('new','error','paused','queued')"
        )
        params = [now, now]
        if args.limit:
            ids = [row["id"] for row in conn.execute(
                "SELECT id FROM leads WHERE COALESCE(draft_subject,'')!='' "
                "AND COALESCE(draft_body,'')!='' AND status IN ('new','error','paused','queued') "
                "ORDER BY id LIMIT ?",
                (args.limit,),
            ).fetchall()]
            if not ids:
                print("No written drafts are waiting for draft-ready approval.")
                return
            sql += " AND id IN (" + ",".join("?" for _ in ids) + ")"
            params.extend(ids)
        result = conn.execute(sql, params)
        conn.commit()
        print(f"Marked {result.rowcount} leads draft ready.")
    finally:
        conn.close()


def cmd_send_due(args):
    conn = connect()
    try:
        result = maybe_send_due(
            conn,
            args.base_url or public_base(),
            force=args.force,
            limit=args.limit,
        )
        if result is None:
            print("No send run is due.")
            return
        print(
            f"Send run complete: {len(result['sent'])} sent, "
            f"{len(result['errors'])} failed, {result['claimed']} claimed."
        )
        for email in result["sent"]:
            print(f"  sent: {email}")
        for email, error in result["errors"]:
            print(f"  failed: {email}: {error}", file=sys.stderr)
    finally:
        conn.close()


def cmd_sync(args):
    conn = connect()
    try:
        counts = gmail_client.sync(conn)
        print(
            f"Gmail sync complete: {counts['replies']} replies, "
            f"{counts['sent']} sent, {counts['bounced']} bounced, "
            f"{counts['other']} other."
        )
    finally:
        conn.close()


def cmd_stats(_args):
    conn = connect()
    try:
        total = conn.execute("SELECT COUNT(*) n FROM leads").fetchone()["n"]
        print(f"Total leads: {total}")
        for row in conn.execute(
            "SELECT status, COUNT(*) n FROM leads GROUP BY status ORDER BY n DESC"
        ):
            print(f"  {row['status']:15s} {row['n']}")
        drafts = conn.execute(
            "SELECT COUNT(*) n FROM leads WHERE COALESCE(draft_body,'')!=''"
        ).fetchone()["n"]
        print(f"Drafts written: {drafts}")
    finally:
        conn.close()


def cmd_init_db(_args):
    conn = connect()
    conn.close()
    print("Database initialized.")


def main():
    parser = argparse.ArgumentParser(description="Individual-lead cold email pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-db", help="create the SQLite schema")
    p.set_defaults(fn=cmd_init_db)

    p = sub.add_parser("import", help="import and upsert a CSV file")
    p.add_argument("csv", help="path to the CSV file")
    p.add_argument("--generate-drafts", action="store_true", help="generate missing drafts after import")
    p.add_argument("--overwrite", action="store_true", help="overwrite existing generated drafts")
    p.add_argument("--queue", action="store_true", help="mark imported drafted leads as draft ready")
    p.set_defaults(fn=cmd_import)

    p = sub.add_parser("generate-drafts", help="generate missing personalized drafts")
    p.add_argument("--overwrite", action="store_true", help="overwrite generated, non-manual drafts")
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(fn=cmd_generate)

    p = sub.add_parser("queue", help="mark drafted leads as draft ready")
    p.add_argument("--limit", type=int, default=0)
    p.set_defaults(fn=cmd_queue)

    p = sub.add_parser("send-due", help="send due leads through Gmail")
    p.add_argument("--force", action="store_true", help="ignore the hourly interval")
    p.add_argument("--limit", type=int, default=0, help="override configured batch size")
    p.add_argument("--base-url", default="", help="public base URL for tracking links")
    p.set_defaults(fn=cmd_send_due)

    p = sub.add_parser("sync-gmail", help="sync recent Gmail replies, sent mail, and bounces")
    p.set_defaults(fn=cmd_sync)

    p = sub.add_parser("stats", help="show database statistics")
    p.set_defaults(fn=cmd_stats)

    args = parser.parse_args()
    try:
        args.fn(args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
