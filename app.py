"""Flask dashboard for lead import, draft review, Gmail sending, and automation."""
import base64
import csv
import html
import io
import math
import os
import re
import secrets
import tempfile
import threading
import time
import traceback
from datetime import datetime
from urllib.parse import unquote, urlparse

import requests
from flask import (
    Flask, abort, flash, g, jsonify, redirect, render_template, request,
    session, url_for, Response,
)

import gmail_client
from config import public_base
from db import add_suppression, connect, get_setting, set_setting, utcnow
from drafts import (
    DEFAULT_BODY, DEFAULT_SUBJECT, generate_drafts, generate_for_lead,
)
from importer import FIELDS, import_csv, valid_email
from sender import (
    auto_cfg, eligible_statuses, maybe_send_due, save_auto_cfg,
    send_now, send_spacing_seconds,
)

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)

STATUSES = (
    "new", "draft_ready", "queued", "sending", "paused", "error",
    "sent", "replied", "bounced", "dead", "unsubscribed",
)
TERMINAL_STATUSES = ("sent", "replied", "bounced", "dead", "unsubscribed")
LEAD_SORTS = {
    "name": "lower(trim(COALESCE(first_name,'') || ' ' || COALESCE(last_name,'')))",
    "email": "lower(email)",
    "linkedin": "lower(COALESCE(linkedin,''))",
    "company": "lower(COALESCE(company,''))",
    "status": "status",
    "scheduled": "COALESCE(scheduled_at,'')",
    "sent": "COALESCE(sent_at,'')",
    "error": "lower(COALESCE(last_error,''))",
}
PIXEL_GIF = base64.b64decode(
    "R0lGODlhAQABAPAAAP///wAAACH5BAEAAAAALAAAAAABAAEAAAICRAEAOw=="
)


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


@app.template_filter("dt")
def format_dt(value):
    if not value:
        return "—"
    return str(value)[:16]


@app.template_filter("ms")
def format_ms(value):
    if not value:
        return "—"
    try:
        return datetime.fromtimestamp(int(value) / 1000).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OSError):
        return "—"


@app.template_filter("gmail_link")
def gmail_link(thread_id):
    """Build a Gmail web URL for a thread, targeting the connected account."""
    if not thread_id:
        return ""
    try:
        acct = gmail_client.account(get_db())
    except Exception:
        acct = ""
    if acct:
        return f"https://mail.google.com/mail/?authuser={acct}#all/{thread_id}"
    return f"https://mail.google.com/mail/u/0/#all/{thread_id}"


def base_url():
    return public_base(request.host_url.rstrip("/"))


def gmail_redirect_uri():
    return base_url() + "/gmail/callback"


AVATAR_MIME_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}
AVATAR_MIME_TYPES = {value: key for key, value in AVATAR_MIME_EXTENSIONS.items()}
AVATAR_RETRY_SECONDS = 6 * 3600


def avatar_directory():
    # Serverless filesystems (Vercel) are read-only outside /tmp; cached
    # avatars become ephemeral there but still dedupe requests per instance.
    default = (
        os.path.join(tempfile.gettempdir(), "email_market_avatars")
        if os.environ.get("VERCEL")
        else os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "avatars")
    )
    path = os.environ.get("AVATAR_DIR") or default
    os.makedirs(path, exist_ok=True)
    return path


def linkedin_slug(url):
    if not url:
        return ""
    candidate = url.strip()
    if not candidate.startswith(("http://", "https://")):
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    if "linkedin.com" not in parsed.netloc.lower():
        return ""
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0].lower() != "in":
        return ""
    slug = unquote(parts[1]).strip().lower()
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{1,99}", slug):
        return slug
    return ""


def cached_avatar_path(lead_id):
    directory = avatar_directory()
    for extension in AVATAR_MIME_TYPES:
        path = os.path.join(directory, str(lead_id) + extension)
        if os.path.exists(path):
            return path
    return ""


def lead_initials(lead):
    first = (lead["first_name"] or "").strip()
    last = (lead["last_name"] or "").strip()
    if first or last:
        return ((first[:1] or "") + (last[:1] or "")).upper() or "?"
    local = (lead["email"] or "?").split("@")[0]
    return (local[:2] or "?").upper()


def avatar_image_response(path, content_type):
    with open(path, "rb") as f:
        data = f.read()
    response = Response(data, mimetype=content_type)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


def fallback_avatar(lead):
    initials = html.escape(lead_initials(lead))
    colors = ("#1d4ed8", "#047857", "#7c3aed", "#b45309", "#be123c")
    color = colors[sum(ord(ch) for ch in (lead["email"] or "")) % len(colors)]
    svg = (
        "<svg xmlns='http://www.w3.org/2000/svg' width='96' height='96' viewBox='0 0 96 96'>"
        f"<rect width='96' height='96' rx='48' fill='{color}'/>"
        f"<text x='48' y='58' text-anchor='middle' font-family='Arial,sans-serif' "
        f"font-size='32' font-weight='700' fill='white'>{initials}</text></svg>"
    )
    response = Response(svg, mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


def mark_avatar_missing(path):
    with open(path, "w", encoding="utf-8") as f:
        f.write(str(time.time()))


def avatar_recently_missing(path):
    try:
        return time.time() - os.path.getmtime(path) < AVATAR_RETRY_SECONDS
    except OSError:
        return False


@app.route("/leads/<int:lead_id>/photo")
def lead_photo(lead_id):
    lead = load_lead(lead_id)
    slug = linkedin_slug(lead["linkedin"])
    if not slug:
        return fallback_avatar(lead)

    cached = cached_avatar_path(lead_id)
    if cached:
        extension = os.path.splitext(cached)[1]
        return avatar_image_response(cached, AVATAR_MIME_TYPES.get(extension, "image/jpeg"))

    directory = avatar_directory()
    missing_path = os.path.join(directory, f"{lead_id}.missing")
    if avatar_recently_missing(missing_path):
        return fallback_avatar(lead)

    headers = {"User-Agent": "email-market-avatar-fetcher/1.0"}
    api_key = os.environ.get("UNAVATAR_API_KEY", "")
    if api_key:
        headers["x-api-key"] = api_key
    try:
        response = requests.get(
            f"https://unavatar.io/linkedin/{slug}?fallback=false",
            headers=headers,
            timeout=8,
        )
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        extension = AVATAR_MIME_EXTENSIONS.get(content_type)
        if response.status_code == 200 and extension and 100 < len(response.content) < 5_000_000:
            for old_extension in AVATAR_MIME_TYPES:
                old_path = os.path.join(directory, str(lead_id) + old_extension)
                if os.path.exists(old_path):
                    os.remove(old_path)
            path = os.path.join(directory, str(lead_id) + extension)
            with open(path, "wb") as f:
                f.write(response.content)
            if os.path.exists(missing_path):
                os.remove(missing_path)
            return avatar_image_response(path, content_type)
        mark_avatar_missing(missing_path)
    except (OSError, requests.RequestException):
        mark_avatar_missing(missing_path)
    return fallback_avatar(lead)


def cron_authorized():
    secret = os.environ.get("CRON_SECRET", "")
    if secret:
        return request.headers.get("Authorization") == "Bearer " + secret
    return request.remote_addr in ("127.0.0.1", "::1", "localhost")


def generate_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(24)
    return session["_csrf_token"]


@app.context_processor
def inject_csrf():
    return {"csrf_token": generate_csrf_token}


@app.before_request
def csrf_protect():
    if request.method != "POST" or request.endpoint in ("sender_tick", "admin_migrate"):
        return None
    expected = session.get("_csrf_token")
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    if not expected or supplied != expected:
        abort(400, description="Invalid CSRF token")
    return None


@app.before_request
def require_login():
    password = os.environ.get("LEADPASS", "")
    if not password:
        return None
    open_endpoints = {"login", "pixel", "click_redirect", "sender_tick", "admin_migrate", "static"}
    if request.endpoint in open_endpoints or session.get("auth"):
        return None
    return redirect(url_for("login", next=request.path))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if request.form.get("password") == os.environ.get("LEADPASS", ""):
            session["auth"] = True
            target = request.form.get("next") or url_for("dashboard")
            return redirect(target if target.startswith("/") and not target.startswith("//") else url_for("dashboard"))
        flash("Incorrect password", "error")
    return render_template("login.html", next=request.args.get("next", "/"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def dashboard():
    conn = get_db()
    counts = {
        row["status"]: row["n"] for row in conn.execute(
            "SELECT status, COUNT(*) n FROM leads GROUP BY status"
        ).fetchall()
    }
    total = conn.execute("SELECT COUNT(*) n FROM leads").fetchone()["n"]
    recent_replies = conn.execute(
        "SELECT m.*, l.email lead_email, l.company FROM messages m "
        "JOIN leads l ON l.id=m.lead_id WHERE m.direction='in' "
        "ORDER BY m.ts DESC LIMIT 8"
    ).fetchall()
    recent_imports = conn.execute(
        "SELECT * FROM import_runs ORDER BY id DESC LIMIT 6"
    ).fetchall()
    cfg = auto_cfg(conn)
    sendable_statuses = eligible_statuses(conn)
    due_count = conn.execute(
        "SELECT COUNT(*) n FROM leads WHERE status IN (" +
        ",".join("?" for _ in sendable_statuses) + ")",
        sendable_statuses,
    ).fetchone()["n"]
    spacing = send_spacing_seconds(cfg)
    last_send = cfg["last"]
    next_due = last_send + spacing
    seconds_until_next = max(0, int(next_due - time.time()))
    return render_template(
        "dashboard.html",
        counts=counts,
        total=total,
        recent_replies=recent_replies,
        recent_imports=recent_imports,
        cfg=cfg,
        due_count=due_count,
        spacing_minutes=round(spacing / 60, 1),
        last_send_display=(
            datetime.utcfromtimestamp(last_send).strftime("%Y-%m-%d %H:%M UTC")
            if last_send else "never"
        ),
        next_send_minutes=(seconds_until_next + 59) // 60,
        gmail_account=gmail_client.account(conn),
        gmail_configured=gmail_client.configured(),
    )


@app.route("/leads")
def leads_page():
    conn = get_db()
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    saved = request.args.get("saved", "").strip()
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1
    try:
        per_page = int(request.args.get("per_page", "50"))
    except ValueError:
        per_page = 50
    if per_page not in (25, 50, 100):
        per_page = 50
    sort = request.args.get("sort", "").strip()
    if sort not in LEAD_SORTS:
        sort = ""
    sort_dir = "desc" if request.args.get("dir", "").lower() == "desc" else "asc"

    where, params = [], []
    if q:
        like = f"%{q}%"
        where.append(
            "(email LIKE ? OR first_name LIKE ? OR last_name LIKE ? "
            "OR company LIKE ? OR job_title LIKE ? OR industry LIKE ?)"
        )
        params.extend([like] * 6)
    if status_filter in STATUSES:
        where.append("status=?")
        params.append(status_filter)
    if saved == "1":
        where.append("saved=1")
    sql_where = " WHERE " + " AND ".join(where) if where else ""

    total = conn.execute("SELECT COUNT(*) n FROM leads" + sql_where, params).fetchone()["n"]
    pages = max(1, math.ceil(total / per_page))
    page = min(page, pages)
    if sort:
        direction = "DESC" if sort_dir == "desc" else "ASC"
        expression = LEAD_SORTS[sort]
        empty_last = f"CASE WHEN COALESCE({expression}, '')='' THEN 1 ELSE 0 END"
        order_sql = f"{empty_last} ASC, {expression} {direction}, id {direction}"
    else:
        order_sql = "id DESC"
    rows = conn.execute(
        "SELECT * FROM leads" + sql_where +
        f" ORDER BY {order_sql} LIMIT ? OFFSET ?",
        params + [per_page, (page - 1) * per_page],
    ).fetchall()
    return render_template(
        "leads.html", rows=rows, q=q, status_filter=status_filter,
        saved=saved, statuses=STATUSES, page=page, pages=pages, total=total,
        sort=sort, sort_dir=sort_dir, per_page=per_page,
    )


def selected_lead_ids():
    ids = []
    for value in request.form.getlist("lead_ids"):
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    return list(dict.fromkeys(ids))


def leads_return_url():
    target = request.form.get("next") or url_for("leads_page")
    if target.startswith("/") and not target.startswith("//"):
        return target
    return url_for("leads_page")


@app.post("/leads/bulk")
def bulk_leads():
    conn = get_db()
    ids = selected_lead_ids()
    action = request.form.get("action", "")
    target = leads_return_url()
    if not ids:
        flash("Select at least one lead first.", "error")
        return redirect(target)
    if action not in ("mark_ready", "queue", "pause", "resume", "send_now"):
        flash("Unknown bulk action.", "error")
        return redirect(target)
    if action == "send_now" and len(ids) > 20:
        flash("Select at most 20 leads for one immediate send batch.", "error")
        return redirect(target)

    now = utcnow()
    if action in ("mark_ready", "queue"):
        ready, skipped = 0, 0
        for lead_id in ids:
            lead = conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
            if (
                not lead
                or lead["status"] in TERMINAL_STATUSES
                or lead["status"] == "sending"
                or not (lead["draft_subject"] and lead["draft_body"])
            ):
                skipped += 1
                continue
            result = conn.execute(
                "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? WHERE id=? "
                "AND status IN ('new','draft_ready','error','paused','queued')",
                (now, now, lead_id),
            )
            ready += result.rowcount
            skipped += 0 if result.rowcount else 1
        conn.commit()
        flash(f"Marked {ready} selected lead{'s' if ready != 1 else ''} draft ready." +
              (f" Skipped {skipped}." if skipped else ""))
        return redirect(target)

    if action == "pause":
        result = conn.execute(
            "UPDATE leads SET status='paused', scheduled_at='', updated_at=? "
            "WHERE status IN ('new','draft_ready','queued','error') AND id IN (" +
            ",".join("?" for _ in ids) + ")",
            [now] + ids,
        )
        conn.commit()
        flash(f"Paused {result.rowcount} selected lead{'s' if result.rowcount != 1 else ''}.")
        return redirect(target)

    if action == "resume":
        result = conn.execute(
            "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? "
            "WHERE status='paused' AND id IN (" + ",".join("?" for _ in ids) + ")",
            [now, now] + ids,
        )
        conn.commit()
        flash(f"Resumed {result.rowcount} selected lead{'s' if result.rowcount != 1 else ''}.")
        return redirect(target)

    sent, errors = [], []
    for lead_id in ids:
        try:
            send_now(conn, base_url(), lead_id)
            row = conn.execute("SELECT email FROM leads WHERE id=?", (lead_id,)).fetchone()
            sent.append(row["email"] if row else str(lead_id))
        except Exception as exc:
            row = conn.execute("SELECT email FROM leads WHERE id=?", (lead_id,)).fetchone()
            errors.append((row["email"] if row else str(lead_id), str(exc)[:250]))
    flash(f"Immediate send complete: {len(sent)} sent, {len(errors)} failed.")
    for email, error in errors[:5]:
        flash(f"{email}: {error}", "error")
    return redirect(target)


def load_lead(lead_id):
    lead = get_db().execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone()
    if not lead:
        abort(404)
    return lead


def save_posted_draft_if_changed(conn, lead):
    """Persist edits submitted with Send/Mark-ready/Gmail-draft formactions."""
    if "subject" not in request.form or "body" not in request.form:
        return
    subject = request.form.get("subject", "")
    body = request.form.get("body", "")
    if subject == (lead["draft_subject"] or "") and body == (lead["draft_body"] or ""):
        return
    conn.execute(
        "UPDATE leads SET draft_subject=?, draft_body=?, draft_status='ready', "
        "draft_created_at=?, draft_manually_edited=1, updated_at=? WHERE id=?",
        (subject, body, utcnow(), utcnow(), lead["id"]),
    )
    conn.commit()


@app.route("/leads/<int:lead_id>")
def lead_detail(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    messages = conn.execute(
        "SELECT * FROM messages WHERE lead_id=? ORDER BY ts", (lead_id,)
    ).fetchall()
    if any(message["direction"] == "in" and message["unread"] for message in messages):
        conn.execute("UPDATE messages SET unread=0 WHERE lead_id=? AND unread=1", (lead_id,))
        conn.commit()
    events = conn.execute(
        "SELECT * FROM email_events WHERE lead_id=? ORDER BY ts DESC LIMIT 50",
        (lead_id,),
    ).fetchall()
    return render_template(
        "lead_detail.html",
        lead=lead,
        messages=messages,
        events=events,
        statuses=STATUSES,
        terminal=TERMINAL_STATUSES,
        fields=FIELDS,
        gmail_account=gmail_client.account(conn),
    )


@app.post("/leads/<int:lead_id>/contact")
def update_contact(lead_id):
    conn = get_db()
    load_lead(lead_id)
    values = {field: request.form.get(field, "").strip() for field in FIELDS}
    values["email"] = values["email"].lower()
    if not valid_email(values["email"]):
        flash("A valid email address is required.", "error")
        return redirect(url_for("lead_detail", lead_id=lead_id))
    assignments = ",".join(f"{field}=?" for field in FIELDS)
    try:
        conn.execute(
            f"UPDATE leads SET {assignments}, updated_at=? WHERE id=?",
            [values[field] for field in FIELDS] + [utcnow(), lead_id],
        )
        conn.commit()
        flash("Contact updated.")
    except Exception as exc:
        conn.rollback()
        flash(f"Could not update contact: {exc}", "error")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/save")
def toggle_save(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    conn.execute("UPDATE leads SET saved=?, updated_at=? WHERE id=?",
                 (0 if lead["saved"] else 1, utcnow(), lead_id))
    conn.commit()
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/draft")
def save_draft(lead_id):
    conn = get_db()
    load_lead(lead_id)
    conn.execute(
        "UPDATE leads SET draft_subject=?, draft_body=?, draft_status='ready', "
        "draft_created_at=?, draft_manually_edited=1, updated_at=? WHERE id=?",
        (
            request.form.get("subject", ""), request.form.get("body", ""),
            utcnow(), utcnow(), lead_id,
        ),
    )
    conn.commit()
    flash("Draft saved. Mark it draft ready when you are ready to send it.")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/regenerate")
def regenerate_draft(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    subject, body = generate_for_lead(conn, lead)
    conn.execute(
        "UPDATE leads SET draft_subject=?, draft_body=?, draft_status='ready', "
        "draft_created_at=?, draft_manually_edited=0, updated_at=? WHERE id=?",
        (subject, body, utcnow(), utcnow(), lead_id),
    )
    conn.commit()
    flash("Draft regenerated from the current template. Mark it draft ready when you are ready to send it.")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/mark-ready")
@app.post("/leads/<int:lead_id>/queue")
def mark_ready_lead(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    save_posted_draft_if_changed(conn, lead)
    lead = load_lead(lead_id)
    if lead["status"] in TERMINAL_STATUSES or lead["status"] == "sending":
        flash(f"Cannot mark a lead with status {lead['status']} draft ready.", "error")
        return redirect(url_for("lead_detail", lead_id=lead_id))
    if not (lead["draft_subject"] and lead["draft_body"]):
        flash("Write or generate a draft before marking it ready.", "error")
        return redirect(url_for("lead_detail", lead_id=lead_id))
    now = utcnow()
    conn.execute(
        "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? WHERE id=?",
        (now, now, lead_id),
    )
    conn.commit()
    flash("Lead marked draft ready. It is now eligible for automatic sending.")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/pause")
def pause_lead(lead_id):
    conn = get_db()
    load_lead(lead_id)
    conn.execute(
        "UPDATE leads SET status='paused', updated_at=? WHERE id=? "
        "AND status IN ('draft_ready','queued','error','new')",
        (utcnow(), lead_id),
    )
    conn.commit()
    flash("Automatic sending paused for this lead.")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/resume")
def resume_lead(lead_id):
    conn = get_db()
    load_lead(lead_id)
    now = utcnow()
    conn.execute(
        "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? WHERE id=? AND status='paused'",
        (now, now, lead_id),
    )
    conn.commit()
    flash("Lead resumed as draft ready.")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/status")
def change_status(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    status = request.form.get("status", "")
    if status not in STATUSES:
        flash("Unknown status.", "error")
        return redirect(url_for("lead_detail", lead_id=lead_id))
    if status == "unsubscribed":
        add_suppression(conn, lead["email"], "manual suppression")
    else:
        conn.execute(
            "UPDATE leads SET status=?, updated_at=? WHERE id=?",
            (status, utcnow(), lead_id),
        )
        conn.commit()
    flash("Status updated.")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/send")
def send_lead_now(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    save_posted_draft_if_changed(conn, lead)
    try:
        send_now(conn, base_url(), lead_id)
        flash("Email sent through Gmail.")
    except Exception as exc:
        traceback.print_exc()
        flash(f"Send failed: {exc}", "error")
    return redirect(url_for("lead_detail", lead_id=lead_id))


@app.post("/leads/<int:lead_id>/gmail-draft")
def create_gmail_draft(lead_id):
    conn = get_db()
    lead = load_lead(lead_id)
    save_posted_draft_if_changed(conn, lead)
    lead = load_lead(lead_id)
    try:
        if not gmail_client.account(conn):
            raise RuntimeError("Connect Gmail first")
        if not (lead["draft_subject"] and lead["draft_body"]):
            raise RuntimeError("Generate or save a draft first")
        draft_id = gmail_client.draft_in_gmail(
            conn, base_url(), lead, lead["email"],
            lead["draft_subject"], lead["draft_body"],
        )
        flash(f"Gmail draft created: {draft_id}")
    except Exception as exc:
        flash(f"Could not create Gmail draft: {exc}", "error")
    return redirect(url_for("lead_detail", lead_id=lead_id))


def _chunks(values, size=500):
    for index in range(0, len(values), size):
        yield values[index:index + size]


@app.route("/import", methods=["GET", "POST"])
def import_page():
    conn = get_db()
    if request.method == "POST":
        upload = request.files.get("file")
        if not upload or not upload.filename:
            flash("Choose a CSV file first.", "error")
            return redirect(url_for("import_page"))
        try:
            stats = import_csv(conn, upload.stream, upload.filename)
            generated = 0
            ids = stats.get("lead_ids", [])
            if request.form.get("generate") and ids:
                generated = generate_drafts(conn, only_ids=ids)
            marked_ready = 0
            if request.form.get("mark_ready") and ids:
                now = utcnow()
                for chunk in _chunks(ids):
                    result = conn.execute(
                        "UPDATE leads SET status='draft_ready', scheduled_at=?, updated_at=? "
                        "WHERE COALESCE(draft_subject,'')!='' AND COALESCE(draft_body,'')!='' "
                        "AND status IN ('new','draft_ready','error','paused','queued') AND id IN (" +
                        ",".join("?" for _ in chunk) + ")",
                        [now, now] + chunk,
                    )
                    marked_ready += result.rowcount
                conn.commit()
            flash(
                f"Imported {stats['rows_read']} rows: {stats['inserted']} inserted, "
                f"{stats['updated']} updated, {stats['duplicates']} duplicate, "
                f"{stats['invalid']} invalid. Generated {generated} drafts. "
                f"Marked {marked_ready} draft ready."
            )
            if stats["errors"]:
                flash(" | ".join(stats["errors"][:5]), "error")
            return redirect(url_for("import_page"))
        except Exception as exc:
            traceback.print_exc()
            flash(f"Import failed: {exc}", "error")
            return redirect(url_for("import_page"))
    runs = conn.execute("SELECT * FROM import_runs ORDER BY id DESC LIMIT 20").fetchall()
    return render_template("import.html", runs=runs)


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    conn = get_db()
    if request.method == "POST":
        form_type = request.form.get("form_type", "template")
        if form_type == "template":
            set_setting(conn, "tpl_subject", request.form.get("tpl_subject", DEFAULT_SUBJECT))
            set_setting(conn, "tpl_body", request.form.get("tpl_body", DEFAULT_BODY))
            conn.commit()
            message = "Template saved."
            if request.form.get("regenerate_drafts"):
                regenerated = generate_drafts(conn, overwrite=True)
                message += f" Regenerated {regenerated} unedited draft{'s' if regenerated != 1 else ''}."
            flash(message)
            return redirect(url_for("settings_page"))

        try:
            every = max(0.05, float(request.form.get("send_every_hours", "1") or 1))
        except ValueError:
            every = 1
        try:
            batch = max(1, min(20, int(request.form.get("send_batch_size", "1") or 1)))
        except ValueError:
            batch = 1
        save_auto_cfg(
            conn,
            bool(request.form.get("auto_send_enabled")),
            every,
            batch,
            bool(request.form.get("auto_queue")),
        )
        flash("Scheduler settings saved.")
        if request.form.get("auto_send_enabled") and not gmail_client.account(conn):
            flash("Auto-send is enabled, but Gmail is not connected yet.", "error")
        return redirect(url_for("settings_page"))

    cfg = auto_cfg(conn)
    return render_template(
        "settings.html",
        tpl_subject=get_setting(conn, "tpl_subject", DEFAULT_SUBJECT) or DEFAULT_SUBJECT,
        tpl_body=get_setting(conn, "tpl_body", DEFAULT_BODY) or DEFAULT_BODY,
        cfg=cfg,
        gmail_account=gmail_client.account(conn),
        gmail_configured=gmail_client.configured(),
    )


@app.route("/gmail/connect")
def gmail_connect():
    if not gmail_client.configured():
        flash(
            "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env before connecting Gmail.",
            "error",
        )
        return redirect(url_for("settings_page"))
    state = secrets.token_urlsafe(18)
    session["gmail_oauth_state"] = state
    return redirect(gmail_client.auth_url(gmail_redirect_uri(), state))


@app.route("/gmail/callback")
def gmail_callback():
    if request.args.get("error"):
        flash("Gmail connection was cancelled.", "error")
        return redirect(url_for("settings_page"))
    if request.args.get("state") != session.pop("gmail_oauth_state", None):
        flash("Gmail sign-in state expired. Try connecting again.", "error")
        return redirect(url_for("settings_page"))
    try:
        gmail_client.finish_auth(get_db(), request.args.get("code", ""), gmail_redirect_uri())
        flash("Gmail connected.")
    except Exception as exc:
        flash(f"Gmail connection failed: {exc}", "error")
    return redirect(url_for("settings_page"))


@app.post("/gmail/disconnect")
def gmail_disconnect():
    gmail_client.disconnect(get_db())
    flash("Gmail disconnected.")
    return redirect(url_for("settings_page"))


@app.post("/gmail/sync")
def gmail_sync():
    try:
        counts = gmail_client.sync(get_db())
        return jsonify(counts)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": str(exc)}), 500


@app.post("/sender/run-now")
def sender_run_now():
    conn = get_db()
    try:
        try:
            count = int(request.form.get("count", "") or 0)
        except ValueError:
            count = 0
        result = maybe_send_due(
            conn,
            base_url(),
            force=True,
            limit=count or None,
            randomize=True,
            statuses=["draft_ready"],
        )
        if result:
            flash(
                f"Automatic random send complete: {len(result['sent'])} sent, "
                f"{len(result['errors'])} failed."
            )
            for email, error in result["errors"][:5]:
                flash(f"{email}: {error}", "error")
        else:
            flash("No send run was needed.")
    except Exception as exc:
        traceback.print_exc()
        flash(f"Send run failed: {exc}", "error")
    return redirect(url_for("dashboard"))


@app.route("/sender/tick", methods=["GET", "POST"])
def sender_tick():
    if not cron_authorized():
        return jsonify({"error": "unauthorized"}), 401
    try:
        conn = connect()
        sync_counts = None
        try:
            result = maybe_send_due(conn, public_base())
            # On serverless there is no background thread, so the cron tick is
            # also responsible for Gmail reply/bounce synchronization. The sync
            # is incremental after the first run and checkpointed, so even a
            # timeout makes progress.
            if request.args.get("sync", "1") != "0" and gmail_client.account(conn):
                try:
                    sync_counts = gmail_client.sync(conn)
                except Exception as exc:
                    sync_counts = {"error": str(exc)[:200]}
        finally:
            conn.close()
        payload = {"sync": sync_counts}
        if result is None:
            payload.update({"due": False, "sent": 0, "errors": 0})
            return jsonify(payload)
        payload.update({
            "due": True,
            "sent": len(result["sent"]),
            "errors": len(result["errors"]),
            "sent_leads": result["sent"],
            "error_details": result["errors"],
        })
        return jsonify(payload)
    except Exception as exc:
        traceback.print_exc()
        return jsonify({"error": str(exc)}), 500


@app.post("/admin/migrate")
def admin_migrate():
    """One-shot SQLite→Postgres data copy, callable over HTTPS.

    Protected by CRON_SECRET like /sender/tick. Accepts
    {"tables": {name: [row-dicts]}} and replaces the target tables, preserving
    ids so cross-references stay intact. Needed because direct Postgres access
    (port 5432) is blocked on some networks while the Vercel function itself
    reaches Neon fine.
    """
    if not cron_authorized():
        return jsonify({"error": "unauthorized"}), 401
    from db import DIALECT
    if DIALECT != "pg":
        return jsonify({"error": "migration endpoint requires PostgreSQL (DATABASE_URL)"}), 400
    payload = request.get_json(silent=True) or {}
    tables = payload.get("tables") or {}
    allowed = ("leads", "import_runs", "settings", "messages", "email_events", "suppressions")
    counts = {}
    conn = connect()
    try:
        for table in allowed:
            rows = tables.get(table) or []
            conn.execute(f"DELETE FROM {table}")
            for row in rows:
                columns = list(row.keys())
                placeholders = ",".join("?" for _ in columns)
                conn.execute(
                    f"INSERT INTO {table} ({','.join(columns)}) VALUES ({placeholders})",
                    [row[col] for col in columns],
                )
            counts[table] = len(rows)
        for table in ("leads", "import_runs", "email_events"):
            conn.execute(
                "SELECT setval(pg_get_serial_sequence(?,'id'), "
                f"COALESCE((SELECT MAX(id) FROM {table}), 1))",
                (table,),
            ).fetchone()
        conn.commit()
    except Exception as exc:
        conn.rollback()
        conn.close()
        traceback.print_exc()
        return jsonify({"error": str(exc)}), 500
    conn.close()
    return jsonify({"migrated": counts})


@app.route("/export.csv")
def export_csv():
    conn = get_db()
    output = io.StringIO()
    writer = csv.writer(output)
    columns = [
        "email", "first_name", "last_name", "company", "job_title", "website",
        "linkedin", "phone", "industry", "country", "city", "status",
        "draft_subject", "sent_at", "send_attempts", "last_error",
    ]
    writer.writerow(columns)
    for row in conn.execute("SELECT * FROM leads ORDER BY id"):
        writer.writerow([row[col] for col in columns])
    return Response(
        output.getvalue().encode("utf-8-sig"),
        content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=email_market_leads.csv"},
    )


@app.route("/px.gif")
def pixel():
    evt = request.args.get("e", "")
    if evt:
        try:
            conn = connect()
            try:
                gmail_client.log_event(conn, evt, "open", "", request.headers.get("User-Agent"))
            finally:
                conn.close()
        except Exception:
            pass
    return Response(PIXEL_GIF, content_type="image/gif", headers={"Cache-Control": "no-store"})


@app.route("/r")
def click_redirect():
    evt = request.args.get("e", "")
    dest = request.args.get("u", "")
    lead_id = None
    if evt:
        try:
            conn = connect()
            try:
                lead_id = gmail_client.log_event(
                    conn, evt, "click", dest, request.headers.get("User-Agent")
                )
            finally:
                conn.close()
        except Exception:
            lead_id = None
    if lead_id and dest.startswith(("http://", "https://")):
        return redirect(dest)
    abort(404)


def scheduler_log_path():
    if os.environ.get("VERCEL"):
        return os.path.join(tempfile.gettempdir(), "email_market_scheduler.log")
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "scheduler.log")


def scheduler_log(message):
    """Append a timestamped line to data/scheduler.log so automatic sending is auditable."""
    line = f"{datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')} UTC  {message}\n"
    try:
        os.makedirs(os.path.dirname(scheduler_log_path()), exist_ok=True)
        with open(scheduler_log_path(), "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
    print(f"[scheduler] {message}", flush=True)


def scheduler_loop():
    """In-process scheduler for local use; external cron can use /sender/tick."""
    poll_seconds = max(15, int(os.environ.get("SCHEDULER_POLL_SECONDS", "60")))
    last_sync = 0.0
    scheduler_log("scheduler started")
    while True:
        conn = connect()
        try:
            result = maybe_send_due(conn, public_base())
            if result and (result["sent"] or result["errors"]):
                parts = []
                if result["sent"]:
                    parts.append("sent: " + ", ".join(result["sent"]))
                for email, error in result["errors"]:
                    parts.append(f"failed {email}: {error}")
                scheduler_log("; ".join(parts))
            if time.time() - last_sync > 300 and gmail_client.account(conn):
                try:
                    counts = gmail_client.sync(conn)
                    if any(counts.get(k) for k in ("replies", "bounced", "sent")):
                        scheduler_log(f"gmail sync: {counts}")
                except Exception as exc:
                    scheduler_log(f"gmail sync failed: {exc}")
                last_sync = time.time()
        except Exception as exc:
            scheduler_log(f"error: {exc}")
        finally:
            conn.close()
        time.sleep(poll_seconds)


def start_scheduler():
    if os.environ.get("AUTO_SCHEDULER", "1") != "1":
        return
    thread = threading.Thread(target=scheduler_loop, name="email-scheduler", daemon=True)
    thread.start()


if __name__ == "__main__":
    start_scheduler()
    port = int(os.environ.get("PORT", "8000"))
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=port)
