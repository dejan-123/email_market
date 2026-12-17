"""CSV import, validation, normalization, and upsert logic."""
import csv
import io
import re

from db import insert_and_get_id, utcnow

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

FIELDS = (
    "email", "first_name", "last_name", "company", "job_title", "website",
    "linkedin", "phone", "industry", "country", "city", "notes",
)

ALIASES = {
    "email": {"email", "emailaddress", "e_mail", "e_mail_address", "mail"},
    "first_name": {"first_name", "firstname", "first", "given_name"},
    "last_name": {"last_name", "lastname", "last", "surname", "family_name"},
    "company": {"company", "company_name", "organization", "organisation", "business"},
    "job_title": {"job_title", "jobtitle", "title", "position", "role"},
    "website": {"website", "website_url", "url", "domain", "site"},
    "linkedin": {"linkedin", "linkedin_url", "linkedin_profile"},
    "phone": {"phone", "phone_number", "telephone", "mobile"},
    "industry": {"industry", "sector", "niche"},
    "country": {"country", "country_name"},
    "city": {"city", "town", "location"},
    "notes": {"notes", "note", "comments", "comment"},
}


def norm_header(value):
    return re.sub(r"[^a-z0-9]+", "_", (value or "").strip().lower()).strip("_")


def clean(value):
    return re.sub(r"\s+", " ", str(value or "").strip())


def canonicalize(row):
    normalized = {}
    for key, value in row.items():
        normalized.setdefault(norm_header(key), value)
    out = {}
    for field, aliases in ALIASES.items():
        value = ""
        for alias in aliases:
            if alias in normalized:
                value = normalized[alias]
                break
        out[field] = clean(value)
    out["email"] = out["email"].lower()
    return out


def valid_email(email):
    return bool(EMAIL_RE.match(email or ""))


def upsert_lead(conn, lead, source_file, source_row):
    now = utcnow()
    exists = conn.execute(
        "SELECT 1 FROM leads WHERE email=?", (lead["email"],)
    ).fetchone()
    columns = list(FIELDS) + ["source_file", "source_row", "imported_at", "updated_at"]
    values = [lead[f] for f in FIELDS] + [source_file, source_row, now, now]
    optional_updates = ", ".join(
        f"{f}=COALESCE(NULLIF(excluded.{f}, ''), leads.{f})"
        for f in FIELDS
        if f != "email"
    )
    sql = (
        f"INSERT INTO leads ({','.join(columns)}) "
        f"VALUES ({','.join('?' for _ in columns)}) "
        f"ON CONFLICT(email) DO UPDATE SET {optional_updates}, "
        "source_file=excluded.source_file, source_row=excluded.source_row, "
        "updated_at=excluded.updated_at"
    )
    conn.execute(sql, values)
    return "updated" if exists else "inserted"


def import_csv(conn, fileobj, filename="leads.csv", max_errors=10):
    """Import a CSV stream. Existing emails are updated, not duplicated."""
    if isinstance(fileobj, (bytes, bytearray)):
        fileobj = io.BytesIO(fileobj)
    if hasattr(fileobj, "read") and isinstance(fileobj.read(0), bytes):
        text = io.TextIOWrapper(fileobj, encoding="utf-8-sig", errors="replace")
    else:
        text = fileobj

    started = utcnow()
    run_id = insert_and_get_id(
        conn,
        "INSERT INTO import_runs(filename, started_at) VALUES(?,?)",
        (filename, started),
    )

    stats = {
        "id": run_id,
        "rows_read": 0,
        "inserted": 0,
        "updated": 0,
        "duplicates": 0,
        "invalid": 0,
        "errors": [],
        "lead_ids": [],
    }
    seen = set()
    try:
        reader = csv.DictReader(text)
        for row_number, raw in enumerate(reader, start=2):
            stats["rows_read"] += 1
            lead = canonicalize(raw)
            email = lead["email"]
            if not valid_email(email):
                stats["invalid"] += 1
                if len(stats["errors"]) < max_errors:
                    stats["errors"].append(f"row {row_number}: invalid/missing email")
                continue
            if email in seen:
                stats["duplicates"] += 1
                continue
            seen.add(email)
            result = upsert_lead(conn, lead, filename, row_number)
            stats[result] += 1
            row_id = conn.execute("SELECT id FROM leads WHERE email=?", (email,)).fetchone()["id"]
            stats["lead_ids"].append(row_id)

        conn.execute(
            "UPDATE import_runs SET rows_read=?, inserted=?, updated=?, "
            "duplicates=?, invalid=?, errors=?, finished_at=? WHERE id=?",
            (
                stats["rows_read"], stats["inserted"], stats["updated"],
                stats["duplicates"], stats["invalid"],
                "\n".join(stats["errors"]), utcnow(), run_id,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return stats
