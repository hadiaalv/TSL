import tempfile
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.integrations.un_observances import parse_observances
from app.main import app


PASSWORD = "workflow-test-password"


class RequestedWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.super_admin = db.create_user(
            "workflow-super-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.admin = db.create_user(
            "workflow-admin",
            hash_password(PASSWORD),
            role="admin",
        )
        self.operator = db.create_user(
            "workflow-operator",
            hash_password(PASSWORD),
            role="operator",
        )
        self.assignee = db.create_user(
            "workflow-assignee",
            hash_password(PASSWORD),
            role="operator",
        )
        self.lead = db.create_user(
            "workflow-lead",
            hash_password(PASSWORD),
            role="operator",
        )
        self.brand = db.create_business("Workflow Brand")
        self.graphics = db.create_department("Graphics")
        for user in (self.admin, self.operator, self.assignee, self.lead):
            db.add_department_member(self.graphics["id"], user["id"], self.super_admin["id"])
        db.set_department_lead(self.graphics["id"], self.lead["id"])
        self.super_admin_client = self._client("workflow-super-admin")
        self.admin_client = self._client("workflow-admin")
        self.operator_client = self._client("workflow-operator")
        self.assignee_client = self._client("workflow-assignee")
        self.lead_client = self._client("workflow-lead")

    def tearDown(self):
        settings.data_dir = self.old_data_dir
        self.temp_dir.cleanup()

    @staticmethod
    def _client(username):
        client = TestClient(app, base_url="https://testserver")
        response = client.post(
            "/api/auth/login",
            json={"username": username, "password": PASSWORD},
        )
        if response.status_code != 200:
            raise AssertionError(f"Could not log in test user: {response.text}")
        return client

    def _create_graphics_task(self, title="Design campaign"):
        response = self.admin_client.post(
            "/api/tasks",
            json={
                "business_id": self.brand["id"],
                "department_id": self.graphics["id"],
                "assignee_ids": [self.operator["id"]],
                "title": title,
                "creatives_required": 4,
                "checklist": [{"text": "Finish the design", "done": False}],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_additive_migration_preserves_existing_tasks(self):
        task = self._create_graphics_task("Preserved after migration")
        db.init_db()
        preserved = db.get_task(task["id"])
        self.assertIsNotNone(preserved)
        self.assertEqual(preserved["title"], "Preserved after migration")
        self.assertEqual(preserved["creatives_required"], 4)

    def test_confirmed_task_purge_removes_tasks_but_keeps_workspace_data(self):
        from scripts.clear_all_tasks import create_database_backup

        task = self._create_graphics_task("Task for purge")
        backup_path = create_database_backup(settings.db_path)
        with sqlite3.connect(backup_path) as backup:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)

        self.assertEqual(db.delete_all_tasks(), 1)

        self.assertIsNone(db.get_task(task["id"]))
        self.assertIsNotNone(db.get_business(self.brand["id"]))
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_assignees").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)

    def test_push_subscription_is_user_scoped_and_rejects_unsupported_endpoint(self):
        previous = (
            settings.web_push_vapid_public_key,
            settings.web_push_vapid_private_key,
            settings.web_push_vapid_subject,
        )
        settings.web_push_vapid_public_key = "public"
        settings.web_push_vapid_private_key = "private"
        settings.web_push_vapid_subject = "mailto:test@example.com"
        endpoint = "https://updates.push.services.mozilla.com/push/v1/test"
        try:
            invalid = self.operator_client.post(
                "/api/push/subscriptions",
                json={
                    "endpoint": "https://127.0.0.1/push",
                    "keys": {"p256dh": "public-key", "auth": "auth-key"},
                },
            )
            self.assertEqual(invalid.status_code, 422, invalid.text)
            saved = self.operator_client.post(
                "/api/push/subscriptions",
                json={
                    "endpoint": endpoint,
                    "keys": {"p256dh": "public-key", "auth": "auth-key"},
                },
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(
                self.operator_client.get(
                    "/api/push/config", params={"endpoint": endpoint}
                ).json()["subscribed"]
            )
            self.assertFalse(
                self.admin_client.get(
                    "/api/push/config", params={"endpoint": endpoint}
                ).json()["subscribed"]
            )
        finally:
            (
                settings.web_push_vapid_public_key,
                settings.web_push_vapid_private_key,
                settings.web_push_vapid_subject,
            ) = previous

    def test_push_outbox_is_durable_and_dispatch_is_best_effort(self):
        from app.integrations import web_push

        endpoint = "https://updates.push.services.mozilla.com/push/v1/test"
        self.assertTrue(web_push.valid_push_endpoint(endpoint))
        self.assertFalse(web_push.valid_push_endpoint("http://updates.push.services.mozilla.com/test"))
        self.assertFalse(web_push.valid_push_endpoint("https://127.0.0.1/test"))
        db.save_web_push_subscription(self.operator["id"], endpoint, "public-key", "auth-key")
        notification_id = "push-test-notification"
        with db.connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications
                    (id, recipient_user_id, notification_type, source_id,
                     title, body, target_url, created_at)
                VALUES (?, ?, 'test', ?, 'New work', 'Review the task', '/#notifications', ?)
                """,
                (notification_id, self.operator["id"], notification_id, datetime.now(timezone.utc).isoformat()),
            )
        previous = (
            settings.web_push_vapid_public_key,
            settings.web_push_vapid_private_key,
            settings.web_push_vapid_subject,
        )
        settings.web_push_vapid_public_key = "public"
        settings.web_push_vapid_private_key = "private"
        settings.web_push_vapid_subject = "mailto:test@example.com"
        try:
            with patch.object(web_push, "_send_web_push") as send:
                self.assertEqual(web_push.process_web_push_outbox(), 1)
                send.assert_called_once()
            with db.connect() as conn:
                row = conn.execute(
                    "SELECT sent_at FROM web_push_outbox WHERE notification_id = ?",
                    (notification_id,),
                ).fetchone()
                self.assertIsNotNone(row["sent_at"])
        finally:
            (
                settings.web_push_vapid_public_key,
                settings.web_push_vapid_private_key,
                settings.web_push_vapid_subject,
            ) = previous

    def test_graphics_completion_requires_actual_count_and_reports_employee_filter(self):
        task = self._create_graphics_task()
        other_task = self.admin_client.post(
            "/api/tasks",
            json={
                "business_id": self.brand["id"],
                "department_id": self.graphics["id"],
                "assignee_ids": [self.assignee["id"]],
                "title": "Another employee's design",
                "creatives_required": 2,
                "checklist": [{"text": "Review the design", "done": False}],
            },
        )
        self.assertEqual(other_task.status_code, 200, other_task.text)
        pre_completion_count = self.operator_client.patch(
            f"/api/tasks/{task['id']}",
            json={"creatives_created": 2},
        )
        self.assertEqual(pre_completion_count.status_code, 200, pre_completion_count.text)
        self.assertIsNone(db.get_task(task["id"])["creatives_completed_at"])

        missing_count = self.operator_client.patch(
            f"/api/tasks/{task['id']}",
            json={"status": "done"},
        )
        self.assertEqual(missing_count.status_code, 422, missing_count.text)

        completed = self.operator_client.patch(
            f"/api/tasks/{task['id']}",
            json={
                "status": "done",
                "creatives_created": 3,
                "checklist": [{"text": "Finish the design", "done": True}],
            },
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["creatives_created"], 3)

        now = datetime.now(timezone.utc)
        report = self.admin_client.get(
            "/api/reports/overview",
            params={
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=2)).isoformat(),
                "user_id": self.operator["id"],
            },
        )
        self.assertEqual(report.status_code, 200, report.text)
        self.assertEqual(report.json()["totals"]["tasks"], 1)
        self.assertEqual(report.json()["totals"]["creatives_required"], 4)
        self.assertEqual(report.json()["totals"]["creatives_created"], 3)
        self.assertEqual(report.json()["totals"]["creatives_remaining"], 1)

    def test_verbal_request_approval_creates_one_task_and_notifies_requester(self):
        response = self.operator_client.post(
            "/api/verbal-task-requests",
            json={
                "title": "Prepare launch assets",
                "description": "Create the requested launch materials.",
                "business_id": self.brand["id"],
                "department_id": self.graphics["id"],
                "verbally_assigned_by": "Marketing Director",
                "intended_assignee_id": self.assignee["id"],
                "received_date": date.today().isoformat(),
                "due_date": (date.today() + timedelta(days=3)).isoformat(),
                "priority": "P1",
                "notes": "Discussed in the morning meeting.",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        request_id = response.json()["id"]
        approval = self.lead_client.post(
            f"/api/verbal-task-requests/{request_id}/decision",
            json={"action": "approve", "reason": ""},
        )
        self.assertEqual(approval.status_code, 200, approval.text)
        task_id = approval.json()["task_id"]
        task = db.get_task(task_id)
        self.assertTrue(task["is_verbal_assignment"])
        self.assertEqual(task["source_ref"], f"verbal-request:{request_id}")

        duplicate = self.lead_client.post(
            f"/api/verbal-task-requests/{request_id}/decision",
            json={"action": "approve", "reason": ""},
        )
        self.assertEqual(duplicate.status_code, 409)
        task_rows = db.list_tasks(viewer=self.super_admin)
        self.assertEqual(sum(row["source_ref"] == f"verbal-request:{request_id}" for row in task_rows), 1)

        notices = self.operator_client.get("/api/notifications").json()["items"]
        self.assertTrue(any("Verbal task request approved" in row["title"] for row in notices))

    def test_verbal_request_from_department_lead_notifies_super_admin(self):
        db.set_department_lead(self.graphics["id"], self.operator["id"])
        response = self.operator_client.post(
            "/api/verbal-task-requests",
            json={
                "title": "Lead-assigned work",
                "description": "Record this verbal assignment.",
                "business_id": self.brand["id"],
                "department_id": self.graphics["id"],
                "verbally_assigned_by": "Operations Lead",
                "intended_assignee_id": self.assignee["id"],
                "received_date": date.today().isoformat(),
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        notices = self.super_admin_client.get("/api/notifications").json()["items"]
        self.assertTrue(any(response.json()["title"] in row["title"] for row in notices))

    def test_concurrent_verbal_approvals_create_only_one_task(self):
        request = db.create_verbal_task_request(
            title="One task only",
            description="Avoid duplicate task creation.",
            business_id=self.brand["id"],
            department_id=self.graphics["id"],
            verbally_assigned_by="Marketing Director",
            intended_assignee_id=self.assignee["id"],
            received_date=date.today().isoformat(),
            due_date=None,
            priority="P2",
            notes="",
            requested_by=self.operator["id"],
        )
        barrier = Barrier(2)

        def approve():
            barrier.wait()
            try:
                return db.decide_verbal_task_request(
                    request["id"],
                    actor_user_id=self.lead["id"],
                    action="approve",
                    reason="",
                )
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: approve(), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        with db.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE source_ref = ?",
                (f"verbal-request:{request['id']}",),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_user_removal_keeps_verbal_request_audit_names(self):
        request = db.create_verbal_task_request(
            title="Preserved request history",
            description="Keep the request after a user account is removed.",
            business_id=self.brand["id"],
            department_id=self.graphics["id"],
            verbally_assigned_by="Marketing Director",
            intended_assignee_id=self.assignee["id"],
            received_date=date.today().isoformat(),
            due_date=None,
            priority="P2",
            notes="",
            requested_by=self.operator["id"],
        )
        db.delete_user(self.operator["id"], self.super_admin["id"])
        db.delete_user(self.assignee["id"], self.super_admin["id"])

        preserved = db.get_verbal_task_request(request["id"])
        self.assertIsNotNone(preserved)
        self.assertIsNone(preserved["requested_by"])
        self.assertIsNone(preserved["intended_assignee_id"])
        self.assertEqual(preserved["requester_name"], "workflow-operator")
        self.assertEqual(preserved["intended_assignee_name"], "workflow-assignee")

    def test_locked_due_date_requires_super_admin_decision_and_keeps_audit(self):
        db.upsert_master_plan_manual_row({
            "brand_name": "Workflow Brand",
            "planning_due_date_iso": "2030-01-15",
            "planning_due_date": "2030-01-15",
            "manual_entry": True,
        })
        request_response = self.admin_client.post(
            "/api/publishing-plan/due-date-requests",
            json={
                "brand_name": "Workflow Brand",
                "field_name": "planning_due_date_iso",
                "new_date": "2030-01-20",
                "reason": "The campaign launch moved.",
            },
        )
        self.assertEqual(request_response.status_code, 200, request_response.text)
        request_id = request_response.json()["id"]
        super_admin_notices = self.super_admin_client.get("/api/notifications").json()["items"]
        self.assertTrue(any("Due-date change request" in item["title"] for item in super_admin_notices))
        forbidden = self.admin_client.post(
            "/api/publishing-plan/brands",
            json={
                "brand_name": "Workflow Brand",
                "planning_due_date_iso": "2030-01-20",
                "due_date_change_reason": "Bypass attempt",
            },
        )
        self.assertEqual(forbidden.status_code, 403)

        decision = self.super_admin_client.post(
            f"/api/publishing-plan/due-date-requests/{request_id}/decision",
            json={"action": "approve", "reason": "Approved for the revised schedule."},
        )
        self.assertEqual(decision.status_code, 200, decision.text)
        self.assertEqual(
            db.get_master_plan_row("Workflow Brand")["planning_due_date_iso"],
            "2030-01-20",
        )
        history = db.list_publishing_due_date_history("Workflow Brand")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["previous_date"], "2030-01-15")
        self.assertEqual(history[0]["new_date"], "2030-01-20")
        self.assertEqual(history[0]["reason"], "The campaign launch moved.")
        admin_notices = self.admin_client.get("/api/notifications").json()["items"]
        self.assertTrue(any("Due-date change approved" in item["title"] for item in admin_notices))

    def test_international_reminders_are_exactly_two_days_ahead_and_idempotent(self):
        reference = datetime(2030, 1, 1, 12, tzinfo=timezone.utc)
        event = db.save_international_day(
            title="Test international day",
            event_date="2030-01-03",
            description="Source description.",
            source_url="https://example.org/event",
            source_name="Manual",
            actor_user_id=self.admin["id"],
            business_ids=[],
            plan_brand_names=[],
            campaign_event_ids=[],
            task_ids=[],
        )
        self.assertIsNotNone(event)
        self.assertGreater(db.process_international_day_reminders(reference), 0)
        self.assertEqual(db.process_international_day_reminders(reference), 0)
        with db.connect() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE source_id = ?",
                (f"international-day:{event['id']}:2030-01-03:2day-reminder",),
            ).fetchone()[0]
        self.assertEqual(count, 5)

    def test_un_source_parser_uses_listing_dates_without_inventing_content(self):
        html = """
        <h3>January</h3>
        <a href="/en/observances/braille-day">World Braille Day</a>
        <a href="https://undocs.org/resolution">A/RES/73/161</a>
        04 Jan
        <a href="/en/observances/education-day">International Day of Education</a>
        24 Jan
        """
        items = parse_observances(html, today=date(2030, 1, 1))
        self.assertEqual([item["event_date"] for item in items], ["2030-01-04", "2030-01-24"])
        self.assertEqual(items[0]["title"], "World Braille Day")


if __name__ == "__main__":
    unittest.main()
