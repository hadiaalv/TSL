import tempfile
import unittest

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.main import app


PASSWORD = "test-password"


class AnnouncementApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.admin = db.create_user(
            "announcement-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.employee = db.create_user(
            "announcement-employee",
            hash_password(PASSWORD),
        )
        self.other_employee = db.create_user(
            "announcement-other",
            hash_password(PASSWORD),
        )
        self.admin_client = self._client("announcement-admin")
        self.employee_client = self._client("announcement-employee")
        self.other_client = self._client("announcement-other")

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

    def test_create_announcement_persists_and_targets_selected_users(self):
        response = self.admin_client.post(
            "/api/announcements",
            json={
                "title": "Launch update",
                "content": "The launch is scheduled.",
                "importance": "important",
                "audience": "users",
                "user_ids": [self.employee["id"]],
                "pinned": True,
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        announcement = response.json()
        self.assertEqual(announcement["title"], "Launch update")
        self.assertEqual(announcement["user_ids"], [self.employee["id"]])
        self.assertEqual(
            [item["id"] for item in self.employee_client.get("/api/announcements").json()],
            [announcement["id"]],
        )
        self.assertEqual(self.other_client.get("/api/announcements").json(), [])
        notifications = self.employee_client.get("/api/notifications").json()
        self.assertEqual(notifications["unread_count"], 1)
        self.assertEqual(notifications["items"][0]["notification_type"], "announcement")

    def test_update_changes_content_and_audience_without_resetting_reads(self):
        created = self.admin_client.post(
            "/api/announcements",
            json={
                "title": "Initial",
                "audience": "users",
                "user_ids": [self.employee["id"]],
            },
        )
        announcement_id = created.json()["id"]
        self.employee_client.post(f"/api/announcements/{announcement_id}/read")

        updated = self.admin_client.put(
            f"/api/announcements/{announcement_id}",
            json={
                "title": "Updated",
                "content": "New details",
                "importance": "critical",
                "audience": "users",
                "user_ids": [self.employee["id"], self.other_employee["id"]],
                "publish_at": "2026-01-01T10:00:00Z",
                "expires_at": "2027-01-01T10:00:00Z",
            },
        )

        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["title"], "Updated")
        self.assertEqual(set(updated.json()["user_ids"]), {self.employee["id"], self.other_employee["id"]})
        own_item = self.employee_client.get("/api/announcements").json()[0]
        self.assertIsNotNone(own_item["acknowledged_at"])
        self.assertEqual(self.other_client.get("/api/announcements").json()[0]["content"], "New details")
        self.assertEqual(self.other_client.get("/api/notifications").json()["unread_count"], 1)

        removed = self.admin_client.put(
            f"/api/announcements/{announcement_id}",
            json={
                "title": "Updated",
                "audience": "users",
                "user_ids": [self.other_employee["id"]],
            },
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(self.employee_client.get("/api/announcements").json(), [])
        self.assertEqual(self.employee_client.get("/api/notifications").json()["unread_count"], 0)

    def test_department_audience_targets_active_members(self):
        department = db.list_departments()[0]
        db.add_department_member(department["id"], self.employee["id"], self.admin["id"])

        response = self.admin_client.post(
            "/api/announcements",
            json={
                "title": "Department update",
                "audience": "departments",
                "department_ids": [department["id"], department["id"]],
            },
        )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["department_ids"], [department["id"]])
        self.assertEqual(len(self.employee_client.get("/api/announcements").json()), 1)
        self.assertEqual(self.other_client.get("/api/announcements").json(), [])

        notice = self.employee_client.get("/api/notifications").json()["items"][0]
        self.admin_client.delete(
            f"/api/departments/{department['id']}/members/{self.employee['id']}"
        )
        self.assertEqual(self.employee_client.get("/api/announcements").json(), [])
        self.assertEqual(self.employee_client.get("/api/notifications").json()["items"], [])
        self.assertEqual(
            self.employee_client.post(f"/api/notifications/{notice['id']}/read").status_code,
            404,
        )

    def test_delete_removes_announcement_and_its_notifications(self):
        created = self.admin_client.post(
            "/api/announcements",
            json={
                "title": "Remove me",
                "audience": "users",
                "user_ids": [self.employee["id"]],
            },
        )
        announcement_id = created.json()["id"]

        response = self.admin_client.delete(f"/api/announcements/{announcement_id}")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.admin_client.get(f"/api/announcements/{announcement_id}").status_code, 404)
        self.assertEqual(self.employee_client.get("/api/notifications").json()["unread_count"], 0)
        self.assertEqual(
            self.admin_client.delete(f"/api/announcements/{announcement_id}").status_code,
            404,
        )

    def test_non_admin_cannot_manage_and_invalid_targets_are_rejected(self):
        body = {
            "title": "Restricted",
            "audience": "users",
            "user_ids": [self.employee["id"]],
        }
        created = self.admin_client.post("/api/announcements", json=body)
        announcement_id = created.json()["id"]

        self.assertEqual(self.employee_client.post("/api/announcements", json=body).status_code, 403)
        self.assertEqual(
            self.employee_client.put(f"/api/announcements/{announcement_id}", json=body).status_code,
            403,
        )
        self.assertEqual(self.employee_client.delete(f"/api/announcements/{announcement_id}").status_code, 403)
        invalid = self.admin_client.post(
            "/api/announcements",
            json={"title": "Invalid audience", "audience": "users", "user_ids": ["unknown"]},
        )
        self.assertEqual(invalid.status_code, 422)


if __name__ == "__main__":
    unittest.main()
