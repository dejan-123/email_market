"""Cold-email template rendering and draft generation."""

from db import get_setting, utcnow

DEFAULT_SUBJECT = "Partnership opportunity"

DEFAULT_BODY = """Hi {greeting_name},

My name is Conrado. I’m a manager at Denwebs and a senior software developer with 15 years of software-engineering experience.

I’m currently looking for a professional partner to collaborate with me on an exciting opportunity. The expected time commitment is no more than 10 hours per month, with compensation typically ranging from $2,000 to $3,000 per month, depending on the arrangement.

If this sounds interesting, I’d be happy to share more details and answer any questions. Would you be available for a brief call next week?

Best regards,
Conrado

P.S. If this isn’t relevant for you, just reply “no thanks” and I won’t follow up."""

TERMINAL = ("sent", "replied", "bounced", "dead", "unsubscribed")


def clean_company(company):
    company = " ".join((company or "").split()).strip(" ,")
    for separator in (", acquired by ", " acquired by ", " is now part of "):
        if separator.lower() in company.lower():
            index = company.lower().index(separator.lower())
            company = company[:index]
            break
    if " (formerly " in company:
        company = company.split(" (formerly ", 1)[0]
    for suffix in (", Inc.", ", Inc", " Inc.", " Inc", ", LLC", " LLC", ", Ltd.", ", Ltd", " Ltd.", " Ltd", ", LP", " LP"):
        if company.endswith(suffix):
            company = company[:-len(suffix)]
            break
    return company.strip(" ,")


def lead_value(lead, key):
    try:
        return lead[key] or ""
    except (KeyError, IndexError):
        return ""


def template_context(lead):
    first = lead_value(lead, "first_name").strip()
    last = lead_value(lead, "last_name").strip()
    raw_company = lead_value(lead, "company").strip()
    company = clean_company(raw_company)
    full_name = " ".join(x for x in (first, last) if x).strip()
    job_title = lead_value(lead, "job_title").strip()
    city = lead_value(lead, "city").strip()
    if first:
        greeting_name = first
    else:
        greeting_name = "there"
    if job_title and company:
        role_phrase = f"your work as {job_title} at {company}"
    elif job_title:
        role_phrase = f"your experience as {job_title}"
    elif company:
        role_phrase = f"your work at {company}"
    else:
        role_phrase = "your background"
    job_phrase = f"your experience as {job_title}" if job_title else "your background"
    return {
        "email": lead_value(lead, "email"),
        "first_name": first,
        "last_name": last,
        "full_name": full_name,
        "company": company,
        "raw_company": raw_company,
        "company_or_name": company or full_name or lead_value(lead, "email").split("@")[0],
        "greeting_name": greeting_name,
        "job_title": job_title,
        "job_phrase": job_phrase,
        "role_phrase": role_phrase,
        "website": lead_value(lead, "website"),
        "linkedin": lead_value(lead, "linkedin"),
        "industry": lead_value(lead, "industry"),
        "country": lead_value(lead, "country"),
        "city": city,
        "location_phrase": f" in {city}" if city else "",
    }


def render_template(text, lead):
    context = template_context(lead)
    out = text or ""
    for key, value in context.items():
        out = out.replace("{" + key + "}", value)
    return " ".join(out.splitlines()) if "\n" not in out else out


def templates(conn):
    return (
        get_setting(conn, "tpl_subject", DEFAULT_SUBJECT) or DEFAULT_SUBJECT,
        get_setting(conn, "tpl_body", DEFAULT_BODY) or DEFAULT_BODY,
    )


def generate_for_lead(conn, lead):
    subject_tpl, body_tpl = templates(conn)
    subject = " ".join(render_template(subject_tpl, lead).split())
    return subject, render_template(body_tpl, lead)


def eligible_draft_rows(conn, overwrite=False, limit=0, only_ids=None):
    params = []
    where = ["COALESCE(email,'') != ''"]
    where.append("status NOT IN (%s)" % ",".join("?" for _ in TERMINAL))
    params.extend(TERMINAL)
    where.append("NOT EXISTS (SELECT 1 FROM suppressions s WHERE s.email = lower(leads.email))")
    where.append("COALESCE(draft_manually_edited,0)=0")
    if not overwrite:
        where.append("(COALESCE(draft_body,'')='' OR draft_status='pending')")
    if only_ids:
        where.append("id IN (%s)" % ",".join("?" for _ in only_ids))
        params.extend(only_ids)
    sql = "SELECT * FROM leads WHERE " + " AND ".join(where) + " ORDER BY id"
    if limit:
        sql += " LIMIT ?"
        params.append(limit)
    return conn.execute(sql, params).fetchall()


def generate_drafts(conn, overwrite=False, limit=0, only_ids=None):
    if only_ids is not None and not only_ids:
        return 0
    rows = []
    if only_ids and len(only_ids) > 500:
        for index in range(0, len(only_ids), 500):
            rows.extend(eligible_draft_rows(
                conn, overwrite, 0, only_ids[index:index + 500]
            ))
        if limit:
            rows = rows[:limit]
    else:
        rows = eligible_draft_rows(conn, overwrite, limit, only_ids)
    count = 0
    now = utcnow()
    for lead in rows:
        subject, body = generate_for_lead(conn, lead)
        conn.execute(
            "UPDATE leads SET draft_subject=?, draft_body=?, draft_status='ready', "
            "draft_created_at=?, draft_manually_edited=0, updated_at=? WHERE id=?",
            (subject, body, now, now, lead["id"]),
        )
        count += 1
    if count:
        conn.commit()
    return count
