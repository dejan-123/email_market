#!/usr/bin/env python3
"""Standalone hourly scheduler. Run this instead of keeping the web app open."""
import os
import time

import gmail_client
from config import public_base
from db import connect
from sender import maybe_send_due


def main():
    poll_seconds = max(15, int(os.environ.get("SCHEDULER_POLL_SECONDS", "60")))
    last_sync = 0.0
    print(f"Email scheduler running; checking every {poll_seconds} seconds. Ctrl+C to stop.")
    while True:
        conn = connect()
        try:
            result = maybe_send_due(conn, public_base())
            if result:
                print(
                    f"send run: {len(result['sent'])} sent, "
                    f"{len(result['errors'])} failed",
                    flush=True,
                )
            if time.time() - last_sync > 300 and gmail_client.account(conn):
                try:
                    counts = gmail_client.sync(conn)
                    print(f"gmail sync: {counts}", flush=True)
                except Exception as exc:
                    print(f"gmail sync failed: {exc}", flush=True)
                last_sync = time.time()
        except Exception as exc:
            print(f"scheduler error: {exc}", flush=True)
        finally:
            conn.close()
        time.sleep(poll_seconds)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nScheduler stopped.")
