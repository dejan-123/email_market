import io
import os
import tempfile
import unittest
from unittest.mock import patch
import importlib

os.environ["EMAIL_MARKET_DB"] = os.path.join(tempfile.mkdtemp(), "test-email-market.db")
# Tests exercise the app without the optional password wall; setting the
# variable empty here also masks any LEADPASS present in a local .env.
os.environ["LEADPASS"] = ""

import gmail_client
from app import app
app_module = importlib.import_module("app")
from db import add_suppression, connect, get_setting, set_setting
from drafts import clean_company, generate_drafts
from importer import import_csv
from sender import future_time, maybe_send_due, save_auto_cfg, send_spacing_seconds


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        self.conn = connect()
        for table in ("messages", "email_events", "leads", "import_runs", "suppressions"):
            self.conn.execute(f"DELETE FROM {table}")
        self.conn.execute("DELETE FROM settings WHERE k NOT IN ('gmail_refresh','gmail_email')")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()

    def add_lead(self, email="alice@example.com"):
        import_csv(
            self.conn,
            io.StringIO("email,first_name,last_name,company,job_title,linkedin\n"
                        f"{email},Alice,Smith,Acme,CEO,https://www.linkedin.com/in/alicesmith\n"),
            "test.csv",
        )
        return self.conn.execute("SELECT * FROM leads WHERE email=?", (email,)).fetchone()

    def mark_ready(self, lead_id):
        self.conn.execute(
            "UPDATE leads SET status='draft_ready', scheduled_at='' WHERE id=?",
            (lead_id,),
        )
        self.conn.commit()


class ImporterTest(DatabaseTestCase):
    def test_import_deduplicates_validates_and_updates(self):
        first = import_csv(self.conn, io.StringIO(
            "email,first_name,company\n"
            "alice@example.com,Alice,OldCo\n"
            "alice@example.com,Alice Duplicate,OldCo\n"
            "not-an-email,Bad,BadCo\n"
        ), "first.csv")
        self.assertEqual(first["inserted"], 1)
        self.assertEqual(first["duplicates"], 1)
        self.assertEqual(first["invalid"], 1)

        second = import_csv(self.conn, io.StringIO(
            "email,first_name,company,city\n"
            "alice@example.com,Alicia,,Paris\n"
        ), "second.csv")
        self.assertEqual(second["updated"], 1)
        lead = self.conn.execute("SELECT * FROM leads").fetchone()
        self.assertEqual(lead["first_name"], "Alicia")
        self.assertEqual(lead["company"], "OldCo")  # blank CSV values do not erase data
        self.assertEqual(lead["city"], "Paris")
        count = self.conn.execute("SELECT COUNT(*) n FROM leads").fetchone()["n"]
        self.assertEqual(count, 1)


class DraftTest(DatabaseTestCase):
    def test_clean_company_removes_acquisition_and_legal_suffixes(self):
        self.assertEqual(
            clean_company("Scytale.io, acquired by Hewlett Packard Enterprise company in 2020"),
            "Scytale.io",
        )
        self.assertEqual(clean_company("Global Insurance Agency, Inc."), "Global Insurance Agency")
        self.assertEqual(clean_company("CampusIQ (formerly Degree Analytics)"), "CampusIQ")
        self.assertEqual(clean_company("360 Mortgage Group, LLC"), "360 Mortgage Group")

    def test_generates_personalized_draft_once(self):
        lead = self.add_lead()
        self.assertEqual(generate_drafts(self.conn), 1)
        lead = self.conn.execute("SELECT * FROM leads WHERE id=?", (lead["id"],)).fetchone()
        self.assertEqual(lead["status"], "new")
        self.assertEqual(lead["draft_subject"], "Partnership opportunity")
        self.assertIn("Hi Alice", lead["draft_body"])
        self.assertNotIn("Acme", lead["draft_body"])

        self.conn.execute(
            "UPDATE leads SET draft_body='Manual edit', draft_manually_edited=1 WHERE id=?",
            (lead["id"],),
        )
        self.conn.commit()
        self.assertEqual(generate_drafts(self.conn, overwrite=True), 0)
        self.assertEqual(generate_drafts(self.conn, overwrite=True, only_ids=[]), 0)


class SenderTest(DatabaseTestCase):
    def test_send_due_marks_lead_sent_without_duplicate_claims(self):
        lead = self.add_lead()
        generate_drafts(self.conn)
        self.mark_ready(lead["id"])
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=1, auto_queue=True)

        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", return_value={"id": "m1", "threadId": "t1"}) as send:
            result = maybe_send_due(self.conn, "http://test.local", force=True)
            self.assertEqual(result["sent"], ["alice@example.com"])
            self.assertEqual(send.call_count, 1)
            again = maybe_send_due(self.conn, "http://test.local", force=True)
            self.assertEqual(again["sent"], [])
            self.assertEqual(send.call_count, 1)

        lead = self.conn.execute("SELECT * FROM leads WHERE id=?", (lead["id"],)).fetchone()
        self.assertEqual(lead["status"], "sent")
        self.assertEqual(lead["gmail_message_id"], "m1")
        self.assertEqual(lead["gmail_thread_id"], "t1")

    def test_scheduler_excludes_paused_suppressed_and_future_retries(self):
        csv_text = chr(10).join([
            "email,first_name,company",
            "paused@example.com,Paused,Co",
            "suppressed@example.com,Suppressed,Co",
            "future@example.com,Future,Co",
        ]) + chr(10)
        import_csv(self.conn, io.StringIO(csv_text), "x.csv")
        generate_drafts(self.conn)
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=10, auto_queue=True)
        self.conn.execute("UPDATE leads SET status='paused' WHERE email='paused@example.com'")
        self.conn.execute(
            "UPDATE leads SET status='error', scheduled_at=? WHERE email='future@example.com'",
            (future_time(60),),
        )
        add_suppression(self.conn, "suppressed@example.com")
        with patch.object(gmail_client, "configured", return_value=True), patch.object(gmail_client, "account", return_value="me@example.com"), patch.object(gmail_client, "send_tracked", return_value={"id": "m", "threadId": "t"}) as send:
            result = maybe_send_due(self.conn, "http://test.local", force=True)
        self.assertEqual(result["sent"], [])
        self.assertEqual(send.call_count, 0)

    def test_disabled_auto_send_does_not_require_gmail(self):
        self.add_lead()
        generate_drafts(self.conn)
        save_auto_cfg(self.conn, enabled=False, every_hours=1, batch_size=1, auto_queue=True)
        self.assertIsNone(maybe_send_due(self.conn, "http://test.local"))

    def test_failed_send_uses_error_state_and_retry_time(self):
        lead = self.add_lead()
        generate_drafts(self.conn)
        self.mark_ready(lead["id"])
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=1, auto_queue=True)
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", side_effect=RuntimeError("api down")):
            result = maybe_send_due(self.conn, "http://test.local", force=True)
        self.assertEqual(len(result["errors"]), 1)
        lead = self.conn.execute("SELECT * FROM leads WHERE id=?", (lead["id"],)).fetchone()
        self.assertEqual(lead["status"], "error")
        self.assertEqual(lead["send_attempts"], 1)
        self.assertIn("api down", lead["last_error"])
        self.assertNotEqual(lead["scheduled_at"], "")

    def test_automatic_tick_trickles_one_email_per_spacing_interval(self):
        """Automatic ticks send at most one email; batch size controls spacing, not bursts."""
        import_csv(self.conn, io.StringIO(
            "email,first_name\n"
            "one@example.com,One\n"
            "two@example.com,Two\n"
            "three@example.com,Three\n"
        ), "batch.csv")
        generate_drafts(self.conn)
        self.conn.execute("UPDATE leads SET status='draft_ready'")
        self.conn.commit()
        # 3 per hour => one every 20 minutes, never all at once.
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=3, auto_queue=True)
        cfg = {"every_hours": 1.0, "batch_size": 3}
        self.assertEqual(send_spacing_seconds(cfg), 1200.0)
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", return_value={"id": "m", "threadId": "t"}) as send:
            first = maybe_send_due(self.conn, "http://test.local")
            self.assertIsNotNone(first)
            self.assertEqual(len(first["sent"]), 1)
            self.assertEqual(send.call_count, 1)
            # A minute later the spacing interval has not elapsed: no more sends.
            second = maybe_send_due(self.conn, "http://test.local")
            self.assertIsNone(second)
            self.assertEqual(send.call_count, 1)
            sent_count = self.conn.execute(
                "SELECT COUNT(*) n FROM leads WHERE status='sent'"
            ).fetchone()["n"]
            self.assertEqual(sent_count, 1)
            ready_count = self.conn.execute(
                "SELECT COUNT(*) n FROM leads WHERE status='draft_ready'"
            ).fetchone()["n"]
            self.assertEqual(ready_count, 2)

    def test_spacing_not_consumed_when_nothing_eligible(self):
        """Idle ticks must not reset the clock, so newly approved leads send promptly."""
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=1, auto_queue=True)
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"):
            result = maybe_send_due(self.conn, "http://test.local")
        # Nothing was eligible, so the clock must stay at zero (still due).
        self.assertIsNotNone(result)
        self.assertEqual(result["claimed"], 0)
        self.assertEqual(float(get_setting(self.conn, "last_auto_send_at", "0") or 0), 0.0)
        # Approve a lead afterwards: it is due immediately, not an hour later.
        lead = self.add_lead()
        generate_drafts(self.conn)
        self.mark_ready(lead["id"])
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", return_value={"id": "m", "threadId": "t"}):
            result = maybe_send_due(self.conn, "http://test.local")
        self.assertEqual(result["sent"], ["alice@example.com"])

    def test_spacing_respects_elapsed_time(self):
        """After the spacing interval passes, exactly one more email may go out."""
        import time as time_mod
        lead = self.add_lead()
        generate_drafts(self.conn)
        self.mark_ready(lead["id"])
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=1, auto_queue=True)
        # Pretend the last send was 61 minutes ago: due again.
        set_setting(self.conn, "last_auto_send_at", str(time_mod.time() - 3660))
        self.conn.commit()
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", return_value={"id": "m", "threadId": "t"}):
            result = maybe_send_due(self.conn, "http://test.local")
        self.assertIsNotNone(result)
        self.assertEqual(len(result["sent"]), 1)


class GmailSyncTest(DatabaseTestCase):
    def test_threaded_reply_marks_lead_replied(self):
        lead = self.add_lead()
        set_setting(self.conn, "gmail_refresh", "refresh")
        set_setting(self.conn, "gmail_email", "me@example.com")
        self.conn.execute(
            "INSERT INTO messages(gmail_id,thread_id,lead_id,direction,from_addr,to_addr,subject,snippet,ts,unread) "
            "VALUES('out0','thread1',?,'out','me@example.com',?,'Pitch','Pitch snippet',1000,0)",
            (lead["id"], lead["email"]),
        )
        self.conn.commit()

        class Response:
            def __init__(self, payload):
                self.payload = payload
                self.ok = True
                self.status_code = 200
                self.text = ""

            def json(self):
                return self.payload

        inbox_message = {
            "id": "in1",
            "threadId": "thread1",
            "internalDate": "2000",
            "labelIds": ["INBOX"],
            "snippet": "Yes, tell me more",
            "payload": {"headers": [
                {"name": "From", "value": "Alice <alice@example.com>"},
                {"name": "To", "value": "me@example.com"},
                {"name": "Subject", "value": "Re: Pitch"},
            ]},
        }

        def fake_request(method, url, session=None, **kwargs):
            if url.endswith("/profile"):
                return Response({"historyId": "99"})
            if url.endswith("/messages"):
                if kwargs.get("params", {}).get("labelIds") == "INBOX":
                    return Response({"messages": [{"id": "in1"}]})
                return Response({"messages": []})
            if url.endswith("/messages/in1"):
                return Response(inbox_message)
            raise AssertionError("unexpected URL " + url)

        with patch.object(gmail_client, "_session", return_value=object()), \
             patch.object(gmail_client, "_request", side_effect=fake_request):
            counts = gmail_client.sync(self.conn)

        self.assertEqual(counts["replies"], 1)
        status = self.conn.execute("SELECT status FROM leads WHERE id=?", (lead["id"],)).fetchone()["status"]
        self.assertEqual(status, "replied")
        self.assertEqual(get_setting(self.conn, "gmail_history"), "99")

    def test_history_api_sync_uses_checkpoint(self):
        lead = self.add_lead()
        set_setting(self.conn, "gmail_refresh", "refresh")
        set_setting(self.conn, "gmail_email", "me@example.com")
        set_setting(self.conn, "gmail_history", "50")
        self.conn.execute(
            "INSERT INTO messages(gmail_id,thread_id,lead_id,direction,from_addr,to_addr,subject,snippet,ts,unread) "
            "VALUES('out0','thread1',?,'out','me@example.com',?,'Pitch','Pitch snippet',1000,0)",
            (lead["id"], lead["email"]),
        )
        self.conn.commit()

        class Response:
            def __init__(self, payload):
                self.payload = payload
                self.ok = True
                self.status_code = 200
                self.text = ""

            def json(self):
                return self.payload

        inbox_message = {
            "id": "in-history", "threadId": "thread1", "internalDate": "2000",
            "labelIds": ["INBOX"], "snippet": "Interested",
            "payload": {"headers": [
                {"name": "From", "value": "alice@example.com"},
                {"name": "To", "value": "me@example.com"},
                {"name": "Subject", "value": "Re: Pitch"},
            ]},
        }
        calls = []

        def fake_request(method, url, session=None, **kwargs):
            calls.append(url)
            if url.endswith("/history"):
                return Response({
                    "historyId": "77",
                    "history": [{"messagesAdded": [{"message": {"id": "in-history", "labelIds": ["INBOX"]}}]}],
                })
            if url.endswith("/messages/in-history"):
                return Response(inbox_message)
            raise AssertionError("unexpected URL " + url)

        with patch.object(gmail_client, "_session", return_value=object()), \
             patch.object(gmail_client, "_request", side_effect=fake_request):
            counts = gmail_client.sync(self.conn)

        self.assertEqual(counts["replies"], 1)
        self.assertEqual(get_setting(self.conn, "gmail_history"), "77")
        self.assertFalse(any(call.endswith("/messages") for call in calls))


class WebTest(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        app.config["TESTING"] = True
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["_csrf_token"] = "test-token"

    def post(self, path, data=None, **kwargs):
        data = dict(data or {})
        data.setdefault("csrf_token", "test-token")
        return self.client.post(path, data=data, **kwargs)

    def test_pages_render(self):
        lead = self.add_lead()
        generate_drafts(self.conn)
        for path in ("/", "/leads", f"/leads/{lead['id']}", "/import", "/settings"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
        dashboard = self.client.get("/")
        self.assertIn(b"Send emails automatically", dashboard.data)
        self.assertIn(b"name=\"count\"", dashboard.data)

    def test_web_csv_import_generates_without_auto_approving(self):
        response = self.post("/import", data={
            "file": (io.BytesIO(b"email,first_name,company\nweb@example.com,Web,WebCo\n"), "leads.csv"),
            "generate": "1",
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        lead = self.conn.execute("SELECT * FROM leads WHERE email='web@example.com'").fetchone()
        self.assertIsNotNone(lead)
        self.assertEqual(lead["status"], "new")
        self.assertTrue(lead["draft_body"])

    def test_web_csv_import_can_explicitly_mark_ready(self):
        response = self.post("/import", data={
            "file": (io.BytesIO(b"email,first_name,company\nweb@example.com,Web,WebCo\n"), "leads.csv"),
            "generate": "1",
            "mark_ready": "1",
        }, content_type="multipart/form-data")
        self.assertEqual(response.status_code, 302)
        lead = self.conn.execute("SELECT * FROM leads WHERE email='web@example.com'").fetchone()
        self.assertEqual(lead["status"], "draft_ready")

    def test_send_now_uses_exact_edited_draft(self):
        lead = self.add_lead()
        generate_drafts(self.conn)
        edited_subject = "Edited subject"
        edited_body = "Edited body for Alice"
        with patch.object(app_module, "send_now", return_value={"id": "m1"}) as send:
            response = self.post(f"/leads/{lead['id']}/send", data={
                "subject": edited_subject,
                "body": edited_body,
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(send.call_count, 1)
        updated = self.conn.execute("SELECT * FROM leads WHERE id=?", (lead["id"],)).fetchone()
        self.assertEqual(updated["draft_subject"], edited_subject)
        self.assertEqual(updated["draft_body"], edited_body)
        self.assertEqual(updated["draft_manually_edited"], 1)

    def test_mark_ready_uses_edited_draft(self):
        lead = self.add_lead()
        response = self.post(f"/leads/{lead['id']}/mark-ready", data={
            "subject": "Ready subject",
            "body": "Ready body",
        })
        self.assertEqual(response.status_code, 302)
        updated = self.conn.execute("SELECT * FROM leads WHERE id=?", (lead["id"],)).fetchone()
        self.assertEqual(updated["status"], "draft_ready")
        self.assertEqual(updated["draft_subject"], "Ready subject")
        self.assertEqual(updated["draft_body"], "Ready body")

    def test_sender_tick_auth_and_disabled_state(self):
        with patch.dict(os.environ, {"CRON_SECRET": "secret"}):
            denied = self.client.post("/sender/tick")
            self.assertEqual(denied.status_code, 401)
            allowed = self.client.post(
                "/sender/tick",
                headers={"Authorization": "Bearer secret"},
            )
            self.assertEqual(allowed.status_code, 200)
            self.assertFalse(allowed.get_json()["due"])

    def test_sender_tick_end_to_end_with_mocked_gmail(self):
        lead = self.add_lead()
        generate_drafts(self.conn)
        self.mark_ready(lead["id"])
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=1, auto_queue=True)
        with patch.dict(os.environ, {"CRON_SECRET": "secret"}), patch.object(gmail_client, "configured", return_value=True), patch.object(gmail_client, "account", return_value="me@example.com"), patch.object(gmail_client, "send_tracked", return_value={"id": "tick-message", "threadId": "tick-thread"}), patch.object(gmail_client, "sync", return_value={"replies": 0, "bounced": 0, "sent": 0}) as sync_mock:
            response = self.client.post(
                "/sender/tick",
                headers={"Authorization": "Bearer secret"},
            )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["due"])
        self.assertEqual(payload["sent"], 1)
        # The cron tick also drives Gmail sync on serverless deployments.
        self.assertEqual(sync_mock.call_count, 1)
        self.assertEqual(payload["sync"], {"replies": 0, "bounced": 0, "sent": 0})
        updated = self.conn.execute("SELECT * FROM leads WHERE id=?", (lead["id"],)).fetchone()
        self.assertEqual(updated["status"], "sent")
        self.assertEqual(updated["gmail_message_id"], "tick-message")

    def test_tracking_open_and_click_are_recorded(self):
        lead = self.add_lead()
        self.conn.execute(
            "INSERT INTO email_events(evt,lead_id,kind,url,ts) VALUES('tok',?,'sent','',1000)",
            (lead["id"],),
        )
        self.conn.commit()
        pixel = self.client.get("/px.gif?e=tok")
        self.assertEqual(pixel.status_code, 200)
        click = self.client.get("/r?e=tok&u=https%3A%2F%2Fexample.com")
        self.assertEqual(click.status_code, 302)
        kinds = [row["kind"] for row in self.conn.execute(
            "SELECT kind FROM email_events WHERE lead_id=? ORDER BY id", (lead["id"],)
        )]
        self.assertEqual(kinds, ["sent", "open", "click"])

    def test_settings_forms_do_not_overwrite_each_other(self):
        # Save a custom template first.
        response = self.post("/settings", data={
            "form_type": "template",
            "tpl_subject": "Custom subject",
            "tpl_body": "Custom body",
        })
        self.assertEqual(response.status_code, 302)
        # Scheduler form must not reset the template.
        response = self.post("/settings", data={
            "form_type": "scheduler",
            "auto_send_enabled": "1",
            "send_every_hours": "2",
            "send_batch_size": "3",
            "auto_queue": "1",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_setting(self.conn, "tpl_subject"), "Custom subject")
        self.assertEqual(get_setting(self.conn, "send_every_hours"), "2.0")
        # Template form must not reset scheduler settings.
        response = self.post("/settings", data={
            "form_type": "template",
            "tpl_subject": "New subject",
            "tpl_body": "New body",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(get_setting(self.conn, "send_every_hours"), "2.0")
        self.assertEqual(get_setting(self.conn, "tpl_subject"), "New subject")

    def test_export_csv_contains_lead(self):
        self.add_lead()
        response = self.client.get("/export.csv")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"alice@example.com", response.data)
        self.assertIn(b"draft_subject", response.data)

    def test_leads_page_has_name_column_and_selection_controls(self):
        self.add_lead()
        response = self.client.get("/leads")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"<span>Name</span>", response.data)
        self.assertIn(b"<span>LinkedIn</span>", response.data)
        self.assertIn(b"https://www.linkedin.com/in/alicesmith", response.data)
        self.assertIn(b"Profile", response.data)
        self.assertIn(b"Alice Smith", response.data)
        self.assertIn(b"name=\"lead_ids\"", response.data)
        self.assertIn(b"Mark draft ready", response.data)

    def test_leads_columns_sort_and_page_size_controls_render(self):
        import_csv(self.conn, io.StringIO(
            "email,first_name,last_name,company\n"
            "charlie@example.com,Charlie,Stone,CCharter\n"
            "alice@example.com,Alice,Anderson,Alpha\n"
            "bob@example.com,Bob,Baker,Beta\n"
        ), "sorting.csv")
        response = self.client.get("/leads?sort=name&dir=asc&per_page=25")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"tablewrap", response.data)
        self.assertIn(b"sortlink", response.data)
        self.assertIn(b"name=\"per_page\"", response.data)
        alice = response.data.index(b"Alice Anderson")
        bob = response.data.index(b"Bob Baker")
        charlie = response.data.index(b"Charlie Stone")
        self.assertLess(alice, bob)
        self.assertLess(bob, charlie)

        response = self.client.get("/leads?sort=name&dir=desc&per_page=25")
        alice = response.data.index(b"Alice Anderson")
        bob = response.data.index(b"Bob Baker")
        charlie = response.data.index(b"Charlie Stone")
        self.assertLess(charlie, bob)
        self.assertLess(bob, alice)

    def test_bulk_mark_ready_only_approves_selected_leads(self):
        import_csv(self.conn, io.StringIO(
            "email,first_name,last_name,company\n"
            "one@example.com,One,Person,OneCo\n"
            "two@example.com,Two,Person,TwoCo\n"
        ), "bulk.csv")
        generate_drafts(self.conn)
        first = self.conn.execute("SELECT * FROM leads WHERE email='one@example.com'").fetchone()
        second = self.conn.execute("SELECT * FROM leads WHERE email='two@example.com'").fetchone()
        response = self.post("/leads/bulk", data={
            "lead_ids": [str(first["id"])],
            "action": "mark_ready",
            "next": "/leads",
        })
        self.assertEqual(response.status_code, 302)
        first = self.conn.execute("SELECT * FROM leads WHERE id=?", (first["id"],)).fetchone()
        second = self.conn.execute("SELECT * FROM leads WHERE id=?", (second["id"],)).fetchone()
        self.assertEqual(first["status"], "draft_ready")
        self.assertEqual(second["status"], "new")

    def test_sender_only_uses_manually_marked_draft_ready_leads(self):
        lead = self.add_lead()
        generate_drafts(self.conn)
        save_auto_cfg(self.conn, enabled=True, every_hours=1, batch_size=1, auto_queue=False)
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", return_value={"id": "m1", "threadId": "t1"}) as send:
            result = maybe_send_due(self.conn, "http://test.local", force=True)
            self.assertEqual(result["sent"], [])
            self.assertEqual(send.call_count, 0)
            self.mark_ready(lead["id"])
            result = maybe_send_due(self.conn, "http://test.local", force=True)
            self.assertEqual(result["sent"], ["alice@example.com"])
            self.assertEqual(send.call_count, 1)

    def test_send_emails_automatically_uses_requested_random_ready_batch(self):
        import_csv(self.conn, io.StringIO(
            "email,first_name,company\n"
            "one@example.com,One,OneCo\n"
            "two@example.com,Two,TwoCo\n"
            "three@example.com,Three,ThreeCo\n"
            "new@example.com,New,NewCo\n"
            "error@example.com,Error,ErrorCo\n"
        ), "random-send.csv")
        generate_drafts(self.conn)
        self.conn.execute(
            "UPDATE leads SET status='draft_ready', scheduled_at='' "
            "WHERE email IN ('one@example.com','two@example.com','three@example.com')"
        )
        self.conn.execute(
            "UPDATE leads SET status='error', scheduled_at='' WHERE email='error@example.com'"
        )
        self.conn.commit()
        with patch.object(gmail_client, "configured", return_value=True), \
             patch.object(gmail_client, "account", return_value="me@example.com"), \
             patch.object(gmail_client, "send_tracked", return_value={"id": "m1", "threadId": "t1"}) as send:
            response = self.post("/sender/run-now", data={"count": "2"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(send.call_count, 2)
        counts = {
            row["status"]: row["n"] for row in self.conn.execute(
                "SELECT status, COUNT(*) n FROM leads GROUP BY status"
            ).fetchall()
        }
        self.assertEqual(counts.get("sent", 0), 2)
        self.assertEqual(counts.get("draft_ready", 0), 1)
        self.assertEqual(counts.get("new", 0), 1)
        self.assertEqual(counts.get("error", 0), 1)

    def test_bulk_send_now_only_uses_selected_leads(self):
        import_csv(self.conn, io.StringIO(
            "email,first_name,company\n"
            "one@example.com,One,OneCo\n"
            "two@example.com,Two,TwoCo\n"
        ), "bulk-send.csv")
        generate_drafts(self.conn)
        first = self.conn.execute("SELECT * FROM leads WHERE email='one@example.com'").fetchone()
        second = self.conn.execute("SELECT * FROM leads WHERE email='two@example.com'").fetchone()
        with patch.object(app_module, "send_now", return_value={"id": "m1"}) as send:
            response = self.post("/leads/bulk", data={
                "lead_ids": [str(first["id"])],
                "action": "send_now",
                "next": "/leads",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args[0][2], first["id"])
        self.assertNotEqual(send.call_args[0][2], second["id"])

    def test_template_save_can_regenerate_only_unedited_drafts(self):
        import_csv(self.conn, io.StringIO(
            "email,first_name,company,job_title\n"
            "one@example.com,One,OneCo,CEO\n"
            "two@example.com,Two,TwoCo,CTO\n"
        ), "template.csv")
        generate_drafts(self.conn)
        self.conn.execute(
            "UPDATE leads SET draft_body='Manual body', draft_manually_edited=1 "
            "WHERE email='two@example.com'"
        )
        self.conn.commit()
        response = self.post("/settings", data={
            "form_type": "template",
            "tpl_subject": "Subject for {first_name}",
            "tpl_body": "Body for {first_name} at {company}: {role_phrase}",
            "regenerate_drafts": "1",
        })
        self.assertEqual(response.status_code, 302)
        one = self.conn.execute("SELECT * FROM leads WHERE email='one@example.com'").fetchone()
        two = self.conn.execute("SELECT * FROM leads WHERE email='two@example.com'").fetchone()
        self.assertEqual(one["draft_subject"], "Subject for One")
        self.assertIn("Body for One at OneCo", one["draft_body"])
        self.assertIn("your work as CEO at OneCo", one["draft_body"])
        self.assertEqual(two["draft_body"], "Manual body")

    def test_linkedin_photo_is_fetched_cached_and_served(self):
        lead = self.add_lead()
        self.conn.execute(
            "UPDATE leads SET linkedin='https://www.linkedin.com/in/alice-smith/' WHERE id=?",
            (lead["id"],),
        )
        self.conn.commit()
        image_bytes = b"avatar-image" * 20

        class AvatarResponse:
            status_code = 200
            content = image_bytes
            headers = {"content-type": "image/jpeg"}

        with tempfile.TemporaryDirectory() as avatar_dir, \
             patch.dict(os.environ, {"AVATAR_DIR": avatar_dir}), \
             patch.object(app_module.requests, "get", return_value=AvatarResponse()) as get:
            response = self.client.get(f"/leads/{lead['id']}/photo")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, image_bytes)
            self.assertIn("image/jpeg", response.content_type)
            response = self.client.get(f"/leads/{lead['id']}/photo")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(get.call_count, 1)

    def test_linkedin_photo_falls_back_to_initials_without_avatar(self):
        lead = self.add_lead()
        class MissingResponse:
            status_code = 404
            content = b""
            headers = {"content-type": "text/plain"}

        self.conn.execute(
            "UPDATE leads SET linkedin='https://www.linkedin.com/in/alice-smith/' WHERE id=?",
            (lead["id"],),
        )
        self.conn.commit()
        with tempfile.TemporaryDirectory() as avatar_dir, \
             patch.dict(os.environ, {"AVATAR_DIR": avatar_dir}), \
             patch.object(app_module.requests, "get", return_value=MissingResponse()):
            response = self.client.get(f"/leads/{lead['id']}/photo")
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/svg+xml", response.content_type)
        self.assertIn(b"AS", response.data)

    def test_csrf_required_for_posts(self):
        response = self.client.post("/leads/1/save", data={})
        self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main()
