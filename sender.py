"""Automatic sending for manually approved draft-ready leads."""
import time
from datetime import datetime, timedelta, timezone

import gmail_client
from db import get_setting, set_setting, utcnow
from drafts import generate_for_lead

ACTIVE_FOR_SEND = ("draft_ready", "error")


def _float_setting(conn, key, default):
    try:
        return float(get_setting(conn, key, str(default)) or default)
    except ValueError:
        return float(default)


def _int_setting(conn, key, default):
    try:
        return int(float(get_setting(conn, key, str(default)) or default))
    except ValueError:
        return int(default)


def auto_cfg(conn):
    return {
        "enabled": get_setting(conn, "auto_send_enabled", "0") == "1",
        "every_hours": max(0.05, _float_setting(conn, "send_every_hours", 1)),
        "batch_size": max(1, min(20, _int_setting(conn, "send_batch_size", 1))),
        "last": _float_setting(conn, "last_auto_send_at", 0),
        "auto_queue": get_setting(conn, "auto_queue", "0") == "1",
    }


def save_auto_cfg(conn, enabled, every_hours, batch_size, auto_queue):
    set_setting(conn, "auto_send_enabled", "1" if enabled else "0")
    set_setting(conn, "send_every_hours", str(every_hours))
    set_setting(conn, "send_batch_size", str(batch_size))
    set_setting(conn, "auto_queue", "1" if auto_queue else "0")
    conn.commit()


def future_time(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def eligible_statuses(conn):
    return ["draft_ready", "error"]


def claim_due_leads(conn, limit, randomize=False, statuses=None):
    """Atomically move due leads to sending so concurrent ticks cannot double-send."""
    statuses = statuses or eligible_statuses(conn)
    now = utcnow()
    params = list(statuses) + [now, limit]
    order_by = (
        "RANDOM()" if randomize else
        "COALESCE(NULLIF(scheduled_at,''),'0000-00-00 00:00:00'), id"
    )
    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT id,status FROM leads WHERE status IN (" + ",".join("?" for _ in statuses) + ") "
            "AND (COALESCE(scheduled_at,'')='' OR scheduled_at<=?) "
            "AND NOT EXISTS (SELECT 1 FROM suppressions s WHERE s.email=lower(leads.email)) "
            f"ORDER BY {order_by} LIMIT ?",
            params,
        ).fetchall()
        claimed = []
        for row in rows:
            result = conn.execute(
                "UPDATE leads SET status='sending', updated_at=? WHERE id=? AND status=?",
                (now, row["id"], row["status"]),
            )
            if result.rowcount == 1:
                claimed.append(row["id"])
        conn.commit()
        return claimed
    except Exception:
        conn.rollback()
        raise


def ensure_draft(conn, lead):
    subject = lead["draft_subject"] or ""
    body = lead["draft_body"] or ""
    if subject and body:
        return subject, body
    subject, body = generate_for_lead(conn, lead)
    conn.execute(
        "UPDATE leads SET draft_subject=?, draft_body=?, draft_status='ready', "
        "draft_created_at=? WHERE id=?",
        (subject, body, utcnow(), lead["id"]),
    )
    conn.commit()
    return subject, body


def send_claimed(conn, base, lead_id):
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not lead:
        raise RuntimeError("lead no longer exists")
    suppressed = conn.execute(
        "SELECT 1 FROM suppressions WHERE email=lower(?)", (lead["email"],)
    ).fetchone()
    if suppressed:
        conn.execute(
            "UPDATE leads SET status='unsubscribed', updated_at=? WHERE id=?",
            (utcnow(), lead_id),
        )
        conn.commit()
        raise RuntimeError("lead is suppressed/unsubscribed")

    subject, body = ensure_draft(conn, lead)
    try:
        response = gmail_client.send_tracked(
            conn, base, lead, lead["email"], subject, body
        )
    except Exception as exc:
        attempts = int(lead["send_attempts"] or 0) + 1
        status = "dead" if attempts >= 3 else "error"
        retry_at = "" if status == "dead" else future_time(30 * attempts)
        conn.execute(
            "UPDATE leads SET status=?, send_attempts=?, last_error=?, scheduled_at=?, "
            "updated_at=? WHERE id=?",
            (status, attempts, str(exc)[:500], retry_at, utcnow(), lead_id),
        )
        conn.commit()
        raise

    now = utcnow()
    conn.execute(
        "UPDATE leads SET status='sent', sent_at=?, scheduled_at='', last_error='', "
        "gmail_message_id=?, gmail_thread_id=?, updated_at=? WHERE id=?",
        (
            now,
            response.get("id", ""),
            response.get("threadId", ""),
            now,
            lead_id,
        ),
    )
    conn.commit()
    return response


def send_batch(conn, base, limit, randomize=False, statuses=None):
    claimed = claim_due_leads(conn, limit, randomize=randomize, statuses=statuses)
    sent, errors = [], []
    for lead_id in claimed:
        try:
            send_claimed(conn, base, lead_id)
            email = conn.execute("SELECT email FROM leads WHERE id=?", (lead_id,)).fetchone()["email"]
            sent.append(email)
        except Exception as exc:
            email_row = conn.execute("SELECT email FROM leads WHERE id=?", (lead_id,)).fetchone()
            errors.append((email_row["email"] if email_row else str(lead_id), str(exc)[:250]))
    return {"sent": sent, "errors": errors, "claimed": len(claimed)}


def send_spacing_seconds(cfg):
    """Seconds between individual automatic emails.

    The user's configured rate (batch_size emails per every_hours hours) is
    converted into even spacing so messages trickle out instead of bursting.
    """
    spacing = cfg["every_hours"] * 3600.0 / max(1, cfg["batch_size"])
    return max(60.0, spacing)


def next_send_due_at(cfg):
    """Epoch time when the next automatic email may go out (0 means due now)."""
    return cfg["last"] + send_spacing_seconds(cfg)


def maybe_send_due(conn, base, force=False, limit=None, randomize=False, statuses=None):
    cfg = auto_cfg(conn)
    if not force:
        if not cfg["enabled"]:
            return None
        if time.time() - cfg["last"] < send_spacing_seconds(cfg):
            return None
    if not gmail_client.configured():
        raise RuntimeError("Gmail API credentials are not configured")
    if not gmail_client.account(conn):
        raise RuntimeError("Gmail is not connected")
    if force:
        batch_size = max(1, min(20, int(limit or cfg["batch_size"])))
    else:
        # Automatic ticks trickle one email at a time so a batch never bursts.
        batch_size = 1
    result = send_batch(conn, base, batch_size, randomize=randomize, statuses=statuses)
    if result["claimed"]:
        # Only consume the time slot when an email was actually attempted;
        # idle periods must not delay leads approved later.
        set_setting(conn, "last_auto_send_at", str(time.time()))
        conn.commit()
    return result


def send_now(conn, base, lead_id):
    lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not lead:
        raise RuntimeError("Unknown lead")
    if lead["status"] in ("sent", "replied", "bounced", "dead", "unsubscribed"):
        raise RuntimeError(f"Lead cannot be sent from status '{lead['status']}'")
    result = conn.execute(
        "UPDATE leads SET status='sending', updated_at=? WHERE id=? AND status IN ('new','draft_ready','queued','error')",
        (utcnow(), lead_id),
    )
    conn.commit()
    if result.rowcount != 1:
        raise RuntimeError("Lead is already being sent or is not sendable")
    return send_claimed(conn, base, lead_id)
