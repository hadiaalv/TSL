import tempfile
import unittest

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import settings
from app.main import app


class TSLTaskCollaborationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.author = db.create_user(
            "board-author",
            hash_password("test-password"),
            display_name="Board Author",
            role="super_admin",
        )
        self.recipient = db.create_user(
            "board-recipient",
            hash_password("test-password"),
            display_name="Board Recipient",
        )
        self.department = db.list_departments()[0]
        db.add_department_member(self.department["id"], self.recipient["id"], self.author["id"])
        self.business = db.create_business("Launch board")
        self.task = db.create_task(
            business_id=self.business["id"],
            title="Prepare launch",
            department_id=self.department["id"],
        )
        self.author_client = TestClient(app)
        self.recipient_client = TestClient(app)
        self._login(self.author_client, "board-author")
        self._login(self.recipient_client, "board-recipient")

    def tearDown(self):
        settings.data_dir = self.old_data_dir
        self.temp_dir.cleanup()

    @staticmethod
    def _login(client, username):
        response = client.post(
            "/api/auth/login",
            json={"username": username, "password": "test-password"},
        )
        if response.status_code != 200:
            raise AssertionError(f"Could not log in test user: {response.text}")

    def test_mentions_are_recorded_and_notify_mentioned_users(self):
        response = self.author_client.post(
            f"/api/tasks/{self.task['id']}/comments",
            json={"content": "Please review @BOARD-RECIPIENT and @board-recipient"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(db.list_task_comments(self.task["id"])), 1)
        self.assertEqual(
            self.author_client.get("/api/notifications").json()["unread_count"],
            0,
        )
        notification = self.recipient_client.get("/api/notifications").json()
        self.assertEqual(notification["unread_count"], 1)
        self.assertEqual(notification["items"][0]["notification_type"], "mention")
        self.assertIn("mentioned you", notification["items"][0]["title"])

    def test_unread_count_includes_every_supported_notification_type(self):
        notification_types = (
            "priority",
            "acknowledgement",
            "task_update",
            "deadline",
            "announcement",
        )
        for notification_type in notification_types:
            self.assertTrue(
                db.notify_user(
                    self.recipient["id"],
                    notification_type,
                    f"{notification_type} update",
                    "A workspace update needs your attention.",
                    self.author["id"],
                )
            )

        response = self.recipient_client.get("/api/notifications")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["unread_count"], len(notification_types))
        self.assertEqual(
            {item["notification_type"] for item in response.json()["items"]},
            set(notification_types),
        )

    def test_review_comments_and_mentions_notify_assignee(self):
        assigned = self.author_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"assignee_ids": [self.recipient["id"]], "status": "waiting_on"},
        )
        self.assertEqual(assigned.status_code, 200)
        self.recipient_client.post("/api/notifications/read-all")

        response = self.author_client.post(
            f"/api/tasks/{self.task['id']}/comments",
            json={"content": "Please check this"},
        )
        self.assertEqual(response.status_code, 200)
        notification = self.recipient_client.get("/api/notifications").json()
        comment_notification = next(
            item for item in notification["items"] if item["notification_type"] == "comment"
        )
        self.assertIn("commented on", comment_notification["title"])
        self.assertEqual(comment_notification["task_id"], self.task["id"])

        mentioned = self.author_client.post(
            f"/api/tasks/{self.task['id']}/comments",
            json={"content": "Please review @board-recipient"},
        )
        self.assertEqual(mentioned.status_code, 200)
        notifications = self.recipient_client.get("/api/notifications").json()
        mention_notification = next(
            item for item in notifications["items"] if item["notification_type"] == "mention"
        )
        self.assertIn("mentioned you", mention_notification["title"])
        self.assertEqual(notifications["unread_count"], 2)

    def test_user_can_edit_own_comment_and_not_other_users_comment(self):
        assigned = self.author_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"assignee_ids": [self.recipient["id"]]},
        )
        self.assertEqual(assigned.status_code, 200)
        other_comment = self.author_client.post(
            f"/api/tasks/{self.task['id']}/comments",
            json={"content": "Original author comment"},
        ).json()
        forbidden = self.recipient_client.put(
            f"/api/tasks/{self.task['id']}/comments/{other_comment['id']}",
            json={"content": "Should not be allowed"},
        )
        self.assertEqual(forbidden.status_code, 403)

        own_comment = self.recipient_client.post(
            f"/api/tasks/{self.task['id']}/comments",
            json={"content": "First version"},
        ).json()
        edited = self.recipient_client.put(
            f"/api/tasks/{self.task['id']}/comments/{own_comment['id']}",
            json={"content": "Updated version"},
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["content"], "Updated version")
        self.assertEqual(edited.json()["created_at"], own_comment["created_at"])
        self.assertTrue(edited.json()["edited_at"])

        notifications = self.author_client.get("/api/notifications").json()["items"]
        edited_notice = next(item for item in notifications if item["notification_type"] == "comment_edited")
        self.assertIn(self.task["title"], edited_notice["title"])
        self.assertIn("Board Recipient", edited_notice["title"])
        self.assertEqual(edited_notice["target_url"], f"/?task={self.task['id']}")

    def test_assigning_task_notifies_assignee_and_board_endpoints_work(self):
        response = self.author_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"assignee_ids": [self.recipient["id"]]},
        )

        self.assertEqual(response.status_code, 200)
        recipient_notifications = self.recipient_client.get("/api/notifications").json()
        self.assertEqual(recipient_notifications["unread_count"], 1)
        self.assertEqual(
            self.author_client.get("/api/notifications").json()["unread_count"],
            0,
        )
        self.assertIn(self.business["name"], recipient_notifications["items"][0]["title"])

        updated_board = self.author_client.patch(
            f"/api/businesses/{self.business['id']}",
            json={"name": "Updated launch board", "description": "Shared launch work"},
        )
        self.assertEqual(updated_board.status_code, 200)
        self.assertEqual(updated_board.json()["name"], "Updated launch board")

        created_task = self.author_client.post(
            "/api/tasks",
            json={
                "business_id": self.business["id"],
                "title": "Review launch assets",
                "assignee_ids": [self.recipient["id"]],
                "department_id": self.department["id"],
                "priority": "P1",
                "status": "open",
                "source": "board",
            },
        )
        self.assertEqual(created_task.status_code, 200)
        self.assertEqual(created_task.json()["business_id"], self.business["id"])
        self.assertEqual(created_task.json()["priority"], "P1")
        self.assertEqual(
            self.recipient_client.get("/api/notifications").json()["unread_count"],
            2,
        )
        self.assertIn(
            "board-recipient",
            {member["username"] for member in self.author_client.get("/api/team/members").json()},
        )

    def test_moving_assigned_task_to_review_notifies_reviewer_who_can_complete_it(self):
        assigned = self.author_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"assignee_ids": [self.recipient["id"]]},
        )
        self.assertEqual(assigned.status_code, 200)

        review = self.author_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"status": "waiting_on"},
        )
        self.assertEqual(review.status_code, 200)
        notifications = self.recipient_client.get("/api/notifications").json()
        self.assertEqual(notifications["unread_count"], 2)
        review_notification = next(
            item for item in notifications["items"] if item["notification_type"] == "review"
        )
        self.assertIn("requested your review", review_notification["title"])
        self.assertIn(self.business["name"], review_notification["title"])
        self.assertEqual(review_notification["task_id"], self.task["id"])

        completed = self.recipient_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"status": "done"},
        )
        self.assertEqual(completed.status_code, 200)
        self.assertEqual(completed.json()["status"], "done")

    def test_assigning_reviewer_to_task_already_in_review_sends_review_notification(self):
        db.update_task(self.task["id"], status="waiting_on")

        assigned = self.author_client.patch(
            f"/api/tasks/{self.task['id']}",
            json={"assignee_ids": [self.recipient["id"]]},
        )
        self.assertEqual(assigned.status_code, 200)
        notifications = self.recipient_client.get("/api/notifications").json()
        self.assertEqual(notifications["unread_count"], 1)
        self.assertEqual(notifications["items"][0]["notification_type"], "review")

    def test_creating_task_in_review_notifies_assigned_reviewer(self):
        created = self.author_client.post(
            "/api/tasks",
            json={
                "business_id": self.business["id"],
                "title": "Check final artwork",
                "assignee_ids": [self.recipient["id"]],
                "department_id": self.department["id"],
                "status": "waiting_on",
            },
        )
        self.assertEqual(created.status_code, 200)
        notifications = self.recipient_client.get("/api/notifications").json()
        self.assertEqual(notifications["unread_count"], 1)
        self.assertEqual(notifications["items"][0]["notification_type"], "review")

    def test_sound_preference_persists_per_user(self):
        enabled = self.recipient_client.put(
            "/api/notifications/sound",
            json={"enabled": True},
        )
        self.assertEqual(enabled.status_code, 200)
        self.assertTrue(enabled.json()["sound_enabled"])
        self.assertTrue(self.recipient_client.get("/api/notifications").json()["sound_enabled"])
        self.assertFalse(self.author_client.get("/api/notifications").json()["sound_enabled"])

    def test_brand_links_add_list_delete(self):
        base = f"/api/businesses/{self.business['id']}/links"
        added = self.author_client.post(
            base, json={"kind": "instagram", "url": "instagram.com/launch"}
        )
        self.assertEqual(added.status_code, 200)
        self.assertEqual(added.json()["url"], "https://instagram.com/launch")
        self.assertEqual(len(self.author_client.get(base).json()), 1)
        bad = self.author_client.post(base, json={"kind": "website", "url": "nonsense"})
        self.assertEqual(bad.status_code, 422)
        deleted = self.author_client.delete(f"{base}/{added.json()['id']}")
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(self.author_client.get(base).json(), [])


if __name__ == "__main__":
    unittest.main()
