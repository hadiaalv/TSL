import tempfile
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.main import app


PASSWORD = "test-password"


def parse_utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class TaskReminderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.admin = db.create_user(
            "reminder-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.employee = db.create_user("reminder-employee", hash_password(PASSWORD))
        self.other_employee = db.create_user("reminder-other", hash_password(PASSWORD))
        self.business = db.create_business("Reminder brand")
        self.admin_client = self._client("reminder-admin")
        self.employee_client = self._client("reminder-employee")
        self.other_employee_client = self._client("reminder-other")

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

    def _task(self, assignee_ids=None, deadline=None):
        return db.create_task(
            business_id=self.business["id"],
            title="Prepare campaign",
            deadline=deadline,
            assignee_ids=assignee_ids or [self.employee["id"]],
            actor_user_id=self.admin["id"],
        )

    def _assigned_at(self, task_id, user_id):
        with db.connect() as conn:
            row = conn.execute(
                "SELECT assigned_at FROM task_assignees WHERE task_id = ? AND user_id = ?",
                (task_id, user_id),
            ).fetchone()
        return parse_utc(row["assigned_at"])

    def test_reminders_are_persisted_deduplicated_and_show_overdue_duration(self):
        profile = self.employee_client.patch(
            "/api/auth/profile",
            json={"timezone": "America/Los_Angeles"},
        )
        self.assertEqual(profile.status_code, 200, profile.text)
        task = self._task()
        assigned_at = self._assigned_at(task["id"], self.employee["id"])
        deadline = assigned_at + timedelta(hours=10)
        db.update_task(task["id"], deadline=deadline.isoformat(), actor_user_id=self.admin["id"])

        self.assertEqual(
            db.process_task_reminders(assigned_at + timedelta(hours=5)),
            1,
        )
        self.assertEqual(
            db.process_task_reminders(assigned_at + timedelta(hours=5)),
            0,
        )
        reminder = self.employee_client.get("/api/notifications").json()["items"][0]
        reminder_id = reminder["id"]
        self.assertEqual(reminder["notification_type"], "task_reminder")
        self.assertIn("5 hours left", reminder["body"])
        self.assertEqual(reminder["target_url"], f"/?task={task['id']}")
        local_deadline = deadline.astimezone(ZoneInfo("America/Los_Angeles"))
        self.assertIn(
            local_deadline.strftime("%b %d, %Y %I:%M %p %Z"),
            reminder["body"],
        )
        self.assertEqual(
            self.employee_client.post(f"/api/notifications/{reminder_id}/read").status_code,
            200,
        )

        overdue_at = deadline + timedelta(days=1, hours=3)
        self.assertEqual(db.process_task_reminders(overdue_at), 1)
        notification_data = self.employee_client.get("/api/notifications").json()
        reminders = notification_data["items"]
        self.assertEqual(len(reminders), 1)
        self.assertEqual(reminders[0]["id"], reminder_id)
        self.assertEqual(notification_data["unread_count"], 1)
        overdue = reminders[0]
        self.assertIn("Task overdue", overdue["title"])
        self.assertIn("1 day and 3 hours", overdue["body"])
        self.assertEqual(
            self.employee_client.post(f"/api/notifications/{reminder_id}/archive").status_code,
            200,
        )
        self.assertEqual(
            self.other_employee_client.post(f"/api/notifications/{reminder_id}/restore").status_code,
            404,
        )
        self.assertEqual(self.employee_client.get("/api/notifications").json()["items"], [])
        archived = self.employee_client.get(
            "/api/notifications", params={"filter": "archived"}
        ).json()["items"]
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0]["id"], reminder_id)
        self.assertEqual(self.employee_client.get("/api/notifications").json()["unread_count"], 0)
        self.assertEqual(
            self.employee_client.post(f"/api/notifications/{reminder_id}/restore").status_code,
            200,
        )

    def test_completion_and_reassignment_stop_reminders_to_previous_assignee(self):
        completed = self._task()
        assigned_at = self._assigned_at(completed["id"], self.employee["id"])
        self.assertEqual(db.process_task_reminders(assigned_at + timedelta(hours=1)), 1)
        db.update_task(completed["id"], status="done", actor_user_id=self.admin["id"])
        self.assertEqual(db.process_task_reminders(assigned_at + timedelta(hours=2)), 0)
        self.assertEqual(self.employee_client.get("/api/notifications").json()["items"], [])
        self.assertEqual(
            len(self.employee_client.get("/api/notifications", params={"filter": "archived"}).json()["items"]),
            1,
        )
        self.employee_client.post("/api/notifications/read-all")

        reassigned = self._task()
        db.set_task_assignees(reassigned["id"], [self.other_employee["id"]], self.admin["id"])
        new_assignment = self._assigned_at(reassigned["id"], self.other_employee["id"])
        self.assertEqual(db.process_task_reminders(new_assignment + timedelta(minutes=59)), 0)
        self.assertEqual(db.process_task_reminders(new_assignment + timedelta(hours=1)), 1)
        self.assertEqual(
            self.employee_client.get("/api/notifications").json()["unread_by_type"].get("task_reminder", 0),
            0,
        )
        self.assertEqual(
            db.count_unread_notifications_by_type(self.other_employee["id"]).get("task_reminder"),
            1,
        )

    def test_reminder_describes_time_remaining_to_the_minute(self):
        task = self._task()
        assigned_at = self._assigned_at(task["id"], self.employee["id"])
        deadline = assigned_at + timedelta(minutes=90)
        db.update_task(task["id"], deadline=deadline.isoformat(), actor_user_id=self.admin["id"])

        self.assertEqual(db.process_task_reminders(assigned_at + timedelta(hours=1)), 1)
        reminder = self.employee_client.get("/api/notifications").json()["items"][0]
        self.assertIn("Task due soon", reminder["title"])
        self.assertIn("Due in 30 minutes", reminder["body"])

    def test_super_admin_can_configure_interval_and_operators_cannot(self):
        invalid_timezone = self.employee_client.patch(
            "/api/auth/profile",
            json={"timezone": "Mars/Phobos"},
        )
        self.assertEqual(invalid_timezone.status_code, 422)
        self.assertEqual(
            self.admin_client.get("/api/admin/task-reminder-settings").json()["interval_minutes"],
            60,
        )
        self.assertEqual(
            self.employee_client.get("/api/admin/task-reminder-settings").status_code,
            403,
        )
        saved = self.admin_client.put(
            "/api/admin/task-reminder-settings",
            json={"interval_minutes": 30},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["interval_minutes"], 30)
        invalid = self.admin_client.put(
            "/api/admin/task-reminder-settings",
            json={"interval_minutes": 2},
        )
        self.assertEqual(invalid.status_code, 422)


if __name__ == "__main__":
    unittest.main()
