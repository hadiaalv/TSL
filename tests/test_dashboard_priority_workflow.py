import tempfile
import unittest

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.main import app


PASSWORD = "test-password"


class DashboardTaskWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        db.create_user(
            "dashboard-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.business = db.create_business("Dashboard brand")
        self.client = TestClient(app, base_url="https://testserver")
        response = self.client.post(
            "/api/auth/login",
            json={"username": "dashboard-admin", "password": PASSWORD},
        )
        self.assertEqual(response.status_code, 200, response.text)

    def tearDown(self):
        settings.data_dir = self.old_data_dir
        self.temp_dir.cleanup()

    def test_create_requires_nonblank_checklist_and_completion_requires_checks(self):
        base = {
            "business_id": self.business["id"],
            "title": "Launch the campaign",
            "priority": "P0",
            "deadline": "2030-01-03",
        }
        self.assertEqual(self.client.post("/api/tasks", json=base).status_code, 422)
        self.assertEqual(
            self.client.post(
                "/api/tasks",
                json={**base, "checklist": [{"text": "   ", "done": False}]},
            ).status_code,
            422,
        )

        created = self.client.post(
            "/api/tasks",
            json={
                **base,
                "checklist": [
                    {"label": "Draft the launch copy", "checked": False, "position": 0}
                ],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        task = created.json()
        self.assertEqual(task["priority"], "P0")
        self.assertEqual(task["checklist"][0]["text"], "Draft the launch copy")
        self.assertEqual(task["due_at"], "2030-01-03T18:59:59+00:00")

        blocked = self.client.patch(
            f"/api/tasks/{task['id']}",
            json={"status": "done"},
        )
        self.assertEqual(blocked.status_code, 422)
        self.assertIn("Complete every checklist item", blocked.json()["detail"])

        completed = self.client.patch(
            f"/api/tasks/{task['id']}",
            json={
                "checklist": [{"text": "Draft the launch copy", "done": True}],
                "status": "done",
            },
        )
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "done")
        with db.connect() as conn:
            row = conn.execute(
                """
                SELECT label, is_checked, position FROM task_checklist_items
                WHERE task_id = ?
                """,
                (task["id"],),
            ).fetchone()
        self.assertEqual(
            (row["label"], row["is_checked"], row["position"]),
            ("Draft the launch copy", 1, 0),
        )


if __name__ == "__main__":
    unittest.main()
