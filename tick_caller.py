"""Trigger the production /sender/tick endpoint. Run by Windows Task Scheduler every 15 min.

The server-side pacing logic enforces the real send interval, so frequent
triggering is safe — ticks that fire early are no-ops.
"""
import os
import sys
import time
import traceback

os.chdir(os.path.dirname(os.path.abspath(__file__)))

try:
    import requests
except ImportError:
    sys.exit(0)

LOG = os.path.join("data", "tick_caller.log")
URL = "https://emailmarket-five.vercel.app/sender/tick"


def main():
    secret = ""
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(env_path):
        for line in open(env_path, encoding="utf-8"):
            if line.startswith("CRON_SECRET="):
                secret = line.split("=", 1)[1].strip()
                break
    if not secret:
        return
    try:
        resp = requests.post(URL, headers={"Authorization": "Bearer " + secret}, timeout=120)
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {resp.status_code} {resp.text[:200]}\n"
    except Exception as exc:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} ERROR {exc}\n"
    try:
        os.makedirs("data", exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        try:
            os.makedirs("data", exist_ok=True)
            with open(LOG, "a", encoding="utf-8") as fh:
                fh.write(traceback.format_exc() + "\n")
        except OSError:
            pass
