import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.main import app


PASSWORD = "test-password"


class WorkspaceEventApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.admin = db.create_user(
            "event-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.employee = db.create_user("event-employee", hash_password(PASSWORD))
        self.other_employee = db.create_user("event-other", hash_password(PASSWORD))
        self.brand_one = db.create_business("Event Brand One")
        self.brand_two = db.create_business("Event Brand Two")
        self.admin_client = self._client("event-admin")
        self.employee_client = self._client("event-employee")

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

    def test_create_and_filter_event_for_multiple_brands(self):
        response = self.admin_client.post(
            "/api/events",
            json={
                "business_ids": [self.brand_one["id"], self.brand_two["id"]],
                "title": "12/12 Sale",
                "event_type": "sale",
                "starts_at": "2026-12-12T10:00:00Z",
                "ends_at": "2026-12-13T23:59:00Z",
                "notes": "Campaign window",
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        event = response.json()
        self.assertEqual(set(event["business_ids"]), {self.brand_one["id"], self.brand_two["id"]})
        self.assertEqual(event["ends_at"], "2026-12-13T23:59:00+00:00")
        for brand in (self.brand_one, self.brand_two):
            filtered = self.admin_client.get(
                "/api/events",
                params={"business_id": brand["id"]},
            )
            self.assertEqual([item["id"] for item in filtered.json()], [event["id"]])
        notifications = self.employee_client.get("/api/notifications").json()
        event_notification = next(item for item in notifications["items"] if item["notification_type"] == "event")
        self.assertIn("12/12 Sale", event_notification["title"])
        self.assertEqual(event_notification["target_url"], f"/?event={event['id']}")

    def test_update_and_delete_event_and_emit_update_notification(self):
        created = self.admin_client.post(
            "/api/events",
            json={
                "business_id": self.brand_one["id"],
                "title": "Campaign",
                "starts_at": "2026-12-12T10:00:00Z",
            },
        )
        event_id = created.json()["id"]
        updated = self.admin_client.patch(
            f"/api/events/{event_id}",
            json={
                "business_ids": [self.brand_two["id"]],
                "title": "Updated Campaign",
                "starts_at": "2026-12-12T10:00:00Z",
                "ends_at": "2026-12-12T20:00:00Z",
            },
        )

        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["business_ids"], [self.brand_two["id"]])
        old_brand = self.admin_client.get(
            "/api/events",
            params={"business_id": self.brand_one["id"]},
        )
        new_brand = self.admin_client.get(
            "/api/events",
            params={"business_id": self.brand_two["id"]},
        )
        self.assertEqual(old_brand.json(), [])
        self.assertEqual([item["id"] for item in new_brand.json()], [event_id])
        notifications = self.employee_client.get("/api/notifications").json()
        self.assertEqual(
            {item["notification_type"] for item in notifications["items"]},
            {"event", "event_update"},
        )
        self.assertEqual(
            self.employee_client.get(f"/api/events/{event_id}").json()["title"],
            "Updated Campaign",
        )

        deleted = self.admin_client.delete(f"/api/events/{event_id}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(self.admin_client.get(f"/api/events/{event_id}").status_code, 404)
        self.assertEqual(self.employee_client.get("/api/notifications").json()["unread_count"], 0)

    def test_operator_cannot_manage_events_and_invalid_dates_are_rejected(self):
        body = {
            "business_id": self.brand_one["id"],
            "title": "Invalid event",
            "starts_at": "2026-12-12T10:00:00Z",
            "ends_at": "2026-12-11T10:00:00Z",
        }
        self.assertEqual(self.employee_client.post("/api/events", json=body).status_code, 403)
        invalid = self.admin_client.post("/api/events", json=body)
        self.assertEqual(invalid.status_code, 422)

    def test_task_and_report_filters_use_event_brands_and_inclusive_dates(self):
        created = self.admin_client.post(
            "/api/events",
            json={
                "business_ids": [self.brand_one["id"], self.brand_two["id"]],
                "title": "Past campaign",
                "starts_at": "2020-12-12T10:00:00Z",
                "ends_at": "2020-12-13T23:59:00Z",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        event_id = created.json()["id"]
        all_events = self.admin_client.get(
            "/api/events",
            params={"include_past": "true"},
        )
        self.assertIn(event_id, {event["id"] for event in all_events.json()})

        task_ids = {}
        task_rows = [
            ("First event day", self.brand_one["id"], "2020-12-12"),
            ("Last event day", self.brand_two["id"], "2020-12-13"),
            ("Outside date", self.brand_one["id"], "2020-12-14"),
            ("No deadline", self.brand_one["id"], None),
        ]
        for title, business_id, deadline in task_rows:
            response = self.admin_client.post(
                "/api/tasks",
                json={
                    "business_id": business_id,
                    "title": title,
                    "deadline": deadline,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            task_ids[title] = response.json()["id"]

        filtered_tasks = self.admin_client.get(
            "/api/tasks",
            params={"event_id": event_id, "open_only": "false"},
        )
        self.assertEqual(filtered_tasks.status_code, 200, filtered_tasks.text)
        self.assertEqual(
            {task["id"] for task in filtered_tasks.json()},
            {task_ids["First event day"], task_ids["Last event day"]},
        )

        now = datetime.now(timezone.utc)
        report = self.admin_client.get(
            "/api/reports/overview",
            params={
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
                "event_id": event_id,
            },
        )
        self.assertEqual(report.status_code, 200, report.text)
        self.assertEqual(report.json()["totals"]["tasks"], 2)

        brand_report = self.admin_client.get(
            "/api/reports/overview",
            params={
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
                "event_id": event_id,
                "business_id": self.brand_one["id"],
            },
        )
        self.assertEqual(brand_report.status_code, 200, brand_report.text)
        self.assertEqual(brand_report.json()["totals"]["tasks"], 1)

        outside_brand = db.create_business("Outside Event Brand")
        outside_event_report = self.admin_client.get(
            "/api/reports/overview",
            params={
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
                "event_id": event_id,
                "business_id": outside_brand["id"],
            },
        )
        self.assertEqual(outside_event_report.status_code, 200, outside_event_report.text)
        self.assertEqual(outside_event_report.json()["totals"]["tasks"], 0)

    def test_employee_report_includes_assigned_tasks_with_and_without_logged_time(self):
        completed = db.create_task(
            business_id=self.brand_one["id"],
            title="Completed and tracked",
            status="done",
            actor_user_id=self.admin["id"],
            assignee_ids=[self.employee["id"]],
        )
        pending = db.create_task(
            business_id=self.brand_one["id"],
            title="Pending without time",
            actor_user_id=self.admin["id"],
            assignee_ids=[self.employee["id"]],
        )
        now = datetime.now(timezone.utc)
        with db.connect() as conn:
            conn.execute(
                """
                INSERT INTO task_time_entries
                    (id, task_id, user_id, department_id, started_at, ended_at)
                VALUES (?, ?, ?, NULL, ?, ?)
                """,
                (
                    "report-time-entry",
                    completed["id"],
                    self.employee["id"],
                    (now - timedelta(hours=2)).isoformat(),
                    (now - timedelta(hours=1)).isoformat(),
                ),
            )
        report = self.admin_client.get(
            "/api/reports/overview",
            params={
                "start": (now - timedelta(days=1)).isoformat(),
                "end": (now + timedelta(days=1)).isoformat(),
            },
        )

        self.assertEqual(report.status_code, 200, report.text)
        employee = next(
            row for row in report.json()["by_employee"]
            if row["user_id"] == self.employee["id"]
        )
        self.assertEqual(employee["assigned_tasks"], 2)
        self.assertEqual(employee["completed_tasks"], 1)
        self.assertEqual(employee["open_tasks"], 1)
        self.assertEqual(employee["tasks_with_time"], 1)
        self.assertEqual(employee["tasks_without_time"], 1)
        self.assertEqual(employee["seconds"], 3600)


if __name__ == "__main__":
    unittest.main()
