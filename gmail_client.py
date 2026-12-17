"""Gmail OAuth, tracked sending, and reply/bounce synchronization."""
import base64
import html as html_lib
import json
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from email.utils import getaddresses
from urllib.parse import quote, urlencode, urlparse

import requests

from db import get_setting, set_setting, utcnow

API = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = (
    "https://www.googleapis.com/auth/gmail.readonly "
    "https://www.googleapis.com/auth/gmail.send "
    "https://www.googleapis.com/auth/gmail.compose openid email"
)
SYNC_MAX_PER_LABEL = 150
SYNC_BATCH = 150
URL_RE = re.compile(r"https?://[^\s<>()\"']+")
AUTO_SUBJ = (
    "automatic reply", "auto-reply", "autoreply", "auto:",
    "out of office", "out of the office", "away from",
)
UNSUBSCRIBE_PHRASES = (
    "unsubscribe", "remove me", "remove us", "stop emailing",
    "stop contacting", "do not contact", "don't contact", "dont contact",
)

_token = {"v": "", "exp": 0}


def configured():
    return bool(os.environ.get("GOOGLE_CLIENT_ID") and os.environ.get("GOOGLE_CLIENT_SECRET"))


def account(conn):
    return get_setting(conn, "gmail_email") if get_setting(conn, "gmail_refresh") else ""


def auth_url(redirect_uri, state):
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": os.environ.get("GOOGLE_CLIENT_ID", ""),
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })


def finish_auth(conn, code, redirect_uri):
    response = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "code": code,
            "client_id": os.environ.get("GOOGLE_CLIENT_ID", ""),
            "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=20,
    )
    response.raise_for_status()
    token = response.json()
    if not token.get("refresh_token"):
        raise RuntimeError(
            "Google returned no refresh token. Remove the app at "
            "myaccount.google.com/permissions and connect again."
        )
    _token.update(v=token["access_token"], exp=time.time() + token.get("expires_in", 3600) - 60)
    profile = requests.get(
        f"{API}/profile",
        headers={"Authorization": "Bearer " + token["access_token"]},
        timeout=20,
    ).json()
    set_setting(conn, "gmail_refresh", token["refresh_token"])
    set_setting(conn, "gmail_email", profile.get("emailAddress", ""))
    conn.commit()


def disconnect(conn):
    refresh = get_setting(conn, "gmail_refresh")
    if refresh:
        try:
            requests.post("https://oauth2.googleapis.com/revoke", params={"token": refresh}, timeout=10)
        except requests.RequestException:
            pass
    for key in ("gmail_refresh", "gmail_email", "gmail_history", "gmail_pending"):
        conn.execute("DELETE FROM settings WHERE k=?", (key,))
    conn.commit()
    _token.update(v="", exp=0)


def _access_token(conn):
    if _token["v"] and time.time() < _token["exp"]:
        return _token["v"]
    response = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": os.environ.get("GOOGLE_CLIENT_ID", ""),
            "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET", ""),
            "refresh_token": get_setting(conn, "gmail_refresh"),
            "grant_type": "refresh_token",
        },
        timeout=20,
    )
    if response.status_code in (400, 401):
        raise RuntimeError("Gmail access was revoked — reconnect Gmail")
    response.raise_for_status()
    token = response.json()
    _token.update(v=token["access_token"], exp=time.time() + token.get("expires_in", 3600) - 60)
    return _token["v"]


def _request(method, url, session=None, **kwargs):
    client = session or requests
    for attempt in range(5):
        response = client.request(method, url, timeout=30, **kwargs)
        limited = response.status_code == 429 or (
            response.status_code == 403 and any(
                word in response.text for word in ("ate limit", "uota exceeded", "oncurrent")
            )
        )
        if not (limited or response.status_code >= 500):
            break
        time.sleep(1.5 * 2 ** attempt)
    if not response.ok:
        try:
            message = response.json()["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = response.text[:250]
        raise RuntimeError(f"Gmail API {response.status_code}: {message}")
    return response


def _session(conn):
    session = requests.Session()
    session.headers["Authorization"] = "Bearer " + _access_token(conn)
    return session


def _usable_tracking_base(base):
    """Avoid recipient-visible localhost tracking URLs during local sending."""
    host = (urlparse(base).hostname or "").lower()
    if not host or host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local"):
        return ""
    return base.rstrip("/")


def _tracked_html(base, evt, body):
    base = _usable_tracking_base(base)
    if not base:
        text = html_lib.escape(body).replace("\n", "<br>")
        return (
            "<div style='font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111'>"
            f"{text}</div>"
        )
    parts, last = [], 0
    for match in URL_RE.finditer(body):
        url = match.group(0).rstrip(".,;!?)")
        trailing = match.group(0)[len(url):]
        parts.append(html_lib.escape(body[last:match.start()]))
        parts.append(
            f'<a href="{base}/r?e={evt}&u={quote(url, safe="")}">'
            f'{html_lib.escape(url)}</a>{html_lib.escape(trailing)}'
        )
        last = match.end()
    parts.append(html_lib.escape(body[last:]))
    text = "".join(parts).replace("\n", "<br>")
    pixel = (
        f'<img src="{base}/px.gif?e={evt}" width="1" height="1" alt="" '
        'style="display:none">'
    )
    return (
        "<div style='font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111'>"
        f"{text}</div>{pixel}"
    )


def _last_thread(conn, lead_id):
    row = conn.execute(
        "SELECT thread_id FROM messages WHERE lead_id=? AND COALESCE(thread_id,'')!='' "
        "ORDER BY ts DESC LIMIT 1",
        (lead_id,),
    ).fetchone()
    return row["thread_id"] if row else ""


def _tracked_message(conn, base, lead_id, to, subject, body):
    evt = secrets.token_urlsafe(9)
    message = EmailMessage()
    message["From"] = account(conn)
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)
    message.add_alternative(_tracked_html(base, evt, body), subtype="html")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    payload = {"raw": raw}
    thread_id = _last_thread(conn, lead_id)
    if thread_id:
        payload["threadId"] = thread_id
    return evt, payload


def send_tracked(conn, base, lead, to, subject, body):
    """Send through Gmail and record the message plus a tracking event."""
    evt, payload = _tracked_message(conn, base, lead["id"], to, subject, body)
    response = _request("POST", f"{API}/messages/send", session=_session(conn), json=payload).json()
    now_ms = int(time.time() * 1000)
    me = account(conn)
    conn.execute(
        "INSERT INTO messages"
        "(gmail_id,thread_id,lead_id,direction,from_addr,to_addr,subject,snippet,ts,unread) "
        "VALUES(?,?,?,?,?,?,?,?,?,0) ON CONFLICT DO NOTHING",
        (
            response["id"], response.get("threadId", ""), lead["id"], "out",
            me, to, subject, body[:160], now_ms,
        ),
    )
    conn.execute(
        "INSERT INTO email_events(evt,lead_id,kind,url,ts) VALUES(?,?,?,?,?)",
        (evt, lead["id"], "sent", "", now_ms),
    )
    conn.commit()
    return response


def draft_in_gmail(conn, base, lead, to, subject, body):
    """Create a reviewable Gmail draft. Returns the Gmail draft id."""
    evt, payload = _tracked_message(conn, base, lead["id"], to, subject, body)
    response = _request("POST", f"{API}/drafts", session=_session(conn), json={"message": payload}).json()
    conn.execute(
        "INSERT INTO email_events(evt,lead_id,kind,url,ts) VALUES(?,?,?,?,?)",
        (evt, lead["id"], "token", "", int(time.time() * 1000)),
    )
    conn.commit()
    return response.get("id")


def log_event(conn, evt, kind, url, user_agent):
    row = conn.execute(
        "SELECT lead_id FROM email_events WHERE evt=? AND kind IN ('sent','token') ORDER BY id LIMIT 1",
        (evt,),
    ).fetchone()
    if not row:
        return None
    conn.execute(
        "INSERT INTO email_events(evt,lead_id,kind,url,ts,ua) VALUES(?,?,?,?,?,?)",
        (evt, row["lead_id"], kind, url, int(time.time() * 1000), (user_agent or "")[:200]),
    )
    conn.commit()
    return row["lead_id"]


def _addresses(*headers):
    return [address.lower() for _, address in getaddresses([h for h in headers if h]) if "@" in address]


def _lead_matches(conn, addresses):
    addresses = sorted(set(addresses))
    found = {}
    for index in range(0, len(addresses), 100):
        chunk = addresses[index:index + 100]
        if not chunk:
            continue
        rows = conn.execute(
            "SELECT id, lower(email) email FROM leads WHERE lower(email) IN (" +
            ",".join("?" for _ in chunk) + ")",
            chunk,
        ).fetchall()
        for row in rows:
            found[row["email"]] = row["id"]
    return found


def _label_ids(session, label, limit):
    params = {"labelIds": label, "maxResults": min(500, limit)}
    data = _request("GET", f"{API}/messages", session=session, params=params).json()
    return [message["id"] for message in data.get("messages", [])[:limit]]


def _new_ids(session, history_id):
    """Return message ids added since the Gmail history checkpoint.

    The first sync — or a recovery after Google expires the checkpoint — scans
    recent inbox/sent mail and checkpoints before the scan so concurrently
    arriving mail is picked up by the next history sync.
    """
    if history_id:
        try:
            ids, page, newest = [], None, history_id
            while True:
                params = {
                    "startHistoryId": history_id,
                    "maxResults": 500,
                    "historyTypes": "messageAdded",
                }
                if page:
                    params["pageToken"] = page
                data = _request("GET", f"{API}/history", session=session, params=params).json()
                for history in data.get("history", []):
                    for added in history.get("messagesAdded", []):
                        labels = set(added["message"].get("labelIds", []))
                        if {"INBOX", "SENT"} & labels:
                            ids.append(added["message"]["id"])
                newest = data.get("historyId", newest)
                page = data.get("nextPageToken")
                if not page:
                    return list(dict.fromkeys(ids)), newest
        except RuntimeError as exc:
            if "404" not in str(exc):
                raise
    checkpoint = _request("GET", f"{API}/profile", session=session).json()["historyId"]
    ids = _label_ids(session, "INBOX", SYNC_MAX_PER_LABEL)
    ids += _label_ids(session, "SENT", SYNC_MAX_PER_LABEL)
    return list(dict.fromkeys(ids))[::-1], checkpoint


def _message_metadata(session, message_id):
    try:
        return _request(
            "GET",
            f"{API}/messages/{message_id}",
            session=session,
            params=[
                ("format", "metadata"),
                ("metadataHeaders", "From"),
                ("metadataHeaders", "To"),
                ("metadataHeaders", "Cc"),
                ("metadataHeaders", "Subject"),
                ("metadataHeaders", "X-Failed-Recipients"),
                ("metadataHeaders", "Auto-Submitted"),
            ],
        ).json()
    except RuntimeError:
        return None


def sync(conn):
    """Scan recent inbox/sent mail and update lead conversation state."""
    if not account(conn):
        raise RuntimeError("Gmail is not connected")
    session = _session(conn)
    try:
        pending = json.loads(get_setting(conn, "gmail_pending", "[]") or "[]")
    except (ValueError, TypeError):
        pending = []
    history_checkpoint = None
    if not pending:
        pending, history_checkpoint = _new_ids(session, get_setting(conn, "gmail_history"))
    ids, pending = pending[:SYNC_BATCH], pending[SYNC_BATCH:]
    if history_checkpoint:
        set_setting(conn, "gmail_history", history_checkpoint)
    set_setting(conn, "gmail_pending", json.dumps(pending))
    more = bool(pending)
    if not ids:
        conn.commit()
        return {"replies": 0, "sent": 0, "bounced": 0, "other": 0, "scanned": 0, "more": more}

    existing = {
        row["gmail_id"] for row in conn.execute(
            "SELECT gmail_id FROM messages WHERE gmail_id IN (" +
            ",".join("?" for _ in ids) + ")",
            ids,
        ).fetchall()
    }
    ids = [message_id for message_id in ids if message_id not in existing]
    with ThreadPoolExecutor(4) as executor:
        messages = [m for m in executor.map(lambda mid: _message_metadata(session, mid), ids) if m]
    messages.sort(key=lambda m: int(m.get("internalDate", 0)))

    me = account(conn).lower()
    parsed = []
    for message in messages:
        headers = {
            h["name"].lower(): h["value"]
            for h in message.get("payload", {}).get("headers", [])
        }
        outgoing = "SENT" in message.get("labelIds", [])
        from_addrs = _addresses(headers.get("from"))
        to_addrs = _addresses(headers.get("to"), headers.get("cc"))
        bounce = not outgoing and (
            bool(headers.get("x-failed-recipients")) or any(
                address.startswith(("mailer-daemon@", "postmaster@")) for address in from_addrs
            )
        )
        if outgoing:
            candidates = to_addrs
        elif bounce:
            candidates = _addresses(headers.get("x-failed-recipients"))
        else:
            candidates = from_addrs
        parsed.append({
            "message": message,
            "headers": headers,
            "outgoing": outgoing,
            "bounce": bounce,
            "candidates": [a for a in candidates if a != me],
        })

    direct = _lead_matches(conn, [a for item in parsed for a in item["candidates"]])
    thread_ids = sorted({item["message"].get("threadId", "") for item in parsed if item["message"].get("threadId")})
    thread_leads = {}
    if thread_ids:
        rows = conn.execute(
            "SELECT DISTINCT thread_id, lead_id FROM messages WHERE direction='out' "
            "AND thread_id IN (" + ",".join("?" for _ in thread_ids) + ")",
            thread_ids,
        ).fetchall()
        thread_leads = {row["thread_id"]: row["lead_id"] for row in rows}

    counts = {"replies": 0, "sent": 0, "bounced": 0, "other": 0, "scanned": len(messages), "more": more}
    now = utcnow()
    for item in parsed:
        message = item["message"]
        headers = item["headers"]
        thread_id = message.get("threadId", "")
        lead_id = next((direct[a] for a in item["candidates"] if a in direct), None)
        if not lead_id and not item["outgoing"]:
            lead_id = thread_leads.get(thread_id)
        if not lead_id:
            continue

        subject = headers.get("subject", "")
        snippet = message.get("snippet", "")
        auto = (
            headers.get("auto-submitted", "no").lower() != "no"
            or subject.lower().startswith(AUTO_SUBJ)
        )
        if item["outgoing"]:
            direction = "out"
            thread_leads[thread_id] = lead_id
        elif item["bounce"]:
            direction = "bounce"
        elif not auto and (thread_id in thread_leads or subject.lower().startswith("re:")):
            direction = "in"
        else:
            direction = "other"

        result = conn.execute(
            "INSERT INTO messages"
            "(gmail_id,thread_id,lead_id,direction,from_addr,to_addr,subject,snippet,ts,unread) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
            (
                message["id"], thread_id, lead_id, direction,
                ",".join(_addresses(headers.get("from"))),
                ",".join(_addresses(headers.get("to"), headers.get("cc"))),
                subject, snippet, int(message.get("internalDate", 0)),
                1 if direction == "in" else 0,
            ),
        )
        if result.rowcount == 0:
            continue

        if direction == "in":
            counts["replies"] += 1
            lower = snippet.lower()
            if any(phrase in lower for phrase in UNSUBSCRIBE_PHRASES):
                conn.execute(
                    "INSERT INTO suppressions(email,reason,created_at) "
                    "SELECT lower(email),'reply opt-out',? FROM leads WHERE id=? "
                    "ON CONFLICT DO NOTHING",
                    (now, lead_id),
                )
                conn.execute(
                    "UPDATE leads SET status='unsubscribed', updated_at=? WHERE id=?",
                    (now, lead_id),
                )
            else:
                conn.execute(
                    "UPDATE leads SET status='replied', updated_at=? "
                    "WHERE id=? AND status NOT IN ('dead','unsubscribed','bounced')",
                    (now, lead_id),
                )
        elif direction == "bounce":
            counts["bounced"] += 1
            conn.execute(
                "UPDATE leads SET status='bounced', updated_at=? WHERE id=?",
                (now, lead_id),
            )
        elif direction == "out":
            counts["sent"] += 1
            conn.execute(
                "UPDATE leads SET status='sent', sent_at=COALESCE(NULLIF(sent_at,''),?), "
                "updated_at=? WHERE id=? AND status IN ('new','draft_ready','queued','sending','error')",
                (now, now, lead_id),
            )
        else:
            counts["other"] += 1
    conn.commit()
    return counts
