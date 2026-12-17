"""SQLite database helpers and schema."""
import os
import sqlite3
from datetime import datetime, timezone

from config import DB_PATH

TERMINAL_STATUSES = ("sent", "replied", "bounced", "dead", "unsubscribed")
ACTIVE_STATUSES = ("new", "draft_ready", "queued", "sending", "error")

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL UNIQUE,
  first_name TEXT DEFAULT '',
  last_name TEXT DEFAULT '',
  company TEXT DEFAULT '',
  job_title TEXT DEFAULT '',
  website TEXT DEFAULT '',
  linkedin TEXT DEFAULT '',
  phone TEXT DEFAULT '',
  industry TEXT DEFAULT '',
  country TEXT DEFAULT '',
  city TEXT DEFAULT '',
  notes TEXT DEFAULT '',

  source_file TEXT DEFAULT '',
  source_row INTEGER DEFAULT 0,
  imported_at TEXT DEFAULT '',
  updated_at TEXT DEFAULT '',

  status TEXT NOT NULL DEFAULT 'new',
  saved INTEGER NOT NULL DEFAULT 0,

  draft_subject TEXT DEFAULT '',
  draft_body TEXT DEFAULT '',
  draft_status TEXT NOT NULL DEFAULT 'pending',
  draft_created_at TEXT DEFAULT '',
  draft_manually_edited INTEGER NOT NULL DEFAULT 0,

  scheduled_at TEXT DEFAULT '',
  sent_at TEXT DEFAULT '',
  send_attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT DEFAULT '',
  gmail_message_id TEXT DEFAULT '',
  gmail_thread_id TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
CREATE INDEX IF NOT EXISTS idx_leads_scheduled ON leads(scheduled_at);
CREATE INDEX IF NOT EXISTS idx_leads_company ON leads(company);
CREATE INDEX IF NOT EXISTS idx_leads_saved ON leads(saved);

CREATE TABLE IF NOT EXISTS import_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT,
  rows_read INTEGER DEFAULT 0,
  inserted INTEGER DEFAULT 0,
  updated INTEGER DEFAULT 0,
  duplicates INTEGER DEFAULT 0,
  invalid INTEGER DEFAULT 0,
  errors TEXT DEFAULT '',
  started_at TEXT,
  finished_at TEXT
);

CREATE TABLE IF NOT EXISTS settings (
  k TEXT PRIMARY KEY,
  v TEXT
);

CREATE TABLE IF NOT EXISTS messages (
  gmail_id TEXT PRIMARY KEY,
  thread_id TEXT,
  lead_id INTEGER,
  direction TEXT,
  from_addr TEXT,
  to_addr TEXT,
  subject TEXT,
  snippet TEXT,
  ts INTEGER,
  unread INTEGER DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_messages_lead ON messages(lead_id);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id);

CREATE TABLE IF NOT EXISTS email_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  evt TEXT,
  lead_id INTEGER,
  kind TEXT,
  url TEXT DEFAULT '',
  ts INTEGER,
  ua TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_events_evt ON email_events(evt);
CREATE INDEX IF NOT EXISTS idx_events_lead ON email_events(lead_id);

CREATE TABLE IF NOT EXISTS suppressions (
  email TEXT PRIMARY KEY,
  reason TEXT DEFAULT '',
  created_at TEXT
);
"""


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def connect(path=None):
    path = path or DB_PATH
    if path != ":memory":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    init_db(conn)
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def get_setting(conn, key, default=""):
    row = conn.execute("SELECT v FROM settings WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(k,v) VALUES(?,?) "
        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (key, str(value)),
    )


def add_suppression(conn, email, reason=""):
    conn.execute(
        "INSERT INTO suppressions(email, reason, created_at) VALUES(?,?,?) "
        "ON CONFLICT(email) DO UPDATE SET reason=excluded.reason",
        (email.lower().strip(), reason, utcnow()),
    )
    conn.execute(
        "UPDATE leads SET status='unsubscribed', updated_at=? WHERE lower(email)=?",
        (utcnow(), email.lower().strip()),
    )
    conn.commit()
