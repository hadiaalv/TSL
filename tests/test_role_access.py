import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import db
from app.auth import hash_password
from app.config import Settings, settings
from app.main import app

PASSWORD = "test-password"


class RoleAccessTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.super_admin = db.create_user(
            "portfolio-owner", hash_password(PASSWORD), role="super_admin"
        )
        self.admin = db.create_user("operations-admin", hash_password(PASSWORD), role="admin")
        self.operator = db.create_user("content-operator", hash_password(PASSWORD))
        departments = db.list_departments()
        self.department = departments[0]
        self.other_department = departments[1]
        db.add_department_member(self.department["id"], self.admin["id"], self.super_admin["id"])
        db.add_department_member(self.department["id"], self.operator["id"], self.super_admin["id"])
        self.business = db.create_business("Authorized Brand")
        self.unrelated_business = db.create_business("Unrelated Brand")
        self.admin_client = self._client("operations-admin")
        self.operator_client = self._client("content-operator")
        self.sa_client = self._client("portfolio-owner")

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
        assert response.status_code == 200, response.text
        return client

    def test_admin_can_manage_tasks_only_in_authorized_departments(self):
        created = self.admin_client.post(
            "/api/tasks",
            json={
                "business_id": self.business["id"],
                "title": "Plan the launch",
                "department_id": self.department["id"],
                "assignee_ids": [self.operator["id"]],
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        task_id = created.json()["id"]
        self.assertEqual(
            self.admin_client.patch(
                f"/api/tasks/{task_id}",
                json={"priority": "P0", "assignee_ids": [self.operator["id"]]},
            ).status_code,
            200,
        )
        self.assertEqual(
            self.admin_client.post(
                "/api/tasks",
                json={
                    "business_id": self.business["id"],
                    "title": "Outside the team",
                    "department_id": self.other_department["id"],
                },
            ).status_code,
            403,
        )
        self.assertEqual(
            self.admin_client.patch(
                f"/api/tasks/{task_id}",
                json={"department_id": self.other_department["id"]},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.admin_client.patch(
                f"/api/tasks/{task_id}",
                json={"department_id": None},
            ).status_code,
            403,
        )

        outside_task = db.create_task(
            business_id=self.business["id"],
            title="Assigned from another department",
            department_id=self.other_department["id"],
            assignee_ids=[self.admin["id"]],
        )
        self.assertEqual(
            self.admin_client.patch(
                f"/api/tasks/{outside_task['id']}",
                json={"priority": "P0"},
            ).status_code,
            403,
        )

    def test_only_super_admin_can_permanently_delete_tasks_and_brands(self):
        task = db.create_task(
            business_id=self.business["id"],
            title="Junk task for cleanup test",
            actor_user_id=self.super_admin["id"],
            assignee_ids=[self.operator["id"]],
        )
        db.create_task_comment(task["id"], self.operator["id"], "Cleanup test", [])
        with db.connect() as conn:
            conn.execute(
                """
                INSERT INTO notifications (
                    id, recipient_user_id, notification_type, source_id,
                    title, target_url, created_at
                ) VALUES (?, ?, 'task_assigned', ?, ?, ?, ?)
                """,
                (
                    "task-cleanup-notification",
                    self.operator["id"],
                    task["id"],
                    "Task cleanup",
                    f"#task/{task['id']}",
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        task_url = f"/api/tasks/{task['id']}"
        self.assertEqual(self.admin_client.delete(task_url).status_code, 403)
        self.assertEqual(self.operator_client.delete(task_url).status_code, 403)
        self.assertEqual(self.sa_client.delete(task_url).status_code, 200)
        self.assertIsNone(db.get_task(task["id"]))
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM task_comments WHERE task_id = ?",
                    (task["id"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM notifications WHERE source_id = ?",
                    (task["id"],),
                ).fetchone()[0],
                0,
            )

        brand_task = db.create_task(
            business_id=self.unrelated_business["id"],
            title="Task removed with brand",
            actor_user_id=self.super_admin["id"],
            assignee_ids=[self.operator["id"]],
        )
        db.create_task_comment(brand_task["id"], self.operator["id"], "Brand cleanup", [])
        with db.connect() as conn:
            conn.execute(
                """
                INSERT INTO brand_posting_plans (
                    brand_key, brand_name, status, source_spreadsheet_id, updated_at
                ) VALUES (?, ?, 'active', 'legacy-sheet', ?)
                """,
                (
                    self.unrelated_business["name"].casefold(),
                    self.unrelated_business["name"],
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
            conn.execute(
                """
                INSERT INTO notifications (
                    id, recipient_user_id, notification_type, source_id,
                    title, target_url, created_at
                ) VALUES (?, ?, 'task_assigned', ?, ?, ?, ?)
                """,
                (
                    "brand-task-cleanup-notification",
                    self.operator["id"],
                    brand_task["id"],
                    "Task cleanup",
                    f"#task/{brand_task['id']}",
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        brand_url = f"/api/businesses/{self.unrelated_business['id']}"
        self.assertEqual(self.admin_client.delete(brand_url).status_code, 403)
        self.assertEqual(self.sa_client.delete(brand_url).status_code, 200)
        self.assertIsNone(db.get_business(self.unrelated_business["id"]))
        self.assertIsNone(db.get_task(brand_task["id"]))
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM brand_posting_plans WHERE brand_name = ?",
                    (self.unrelated_business["name"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM notifications WHERE source_id = ?",
                    (brand_task["id"],),
                ).fetchone()[0],
                0,
            )
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertTrue(
            any(
                row.get("brand_name") == self.unrelated_business["name"]
                and row.get("_deleted")
                for row in db.list_master_plan_manual_rows()
            )
        )
        self.assertEqual(
            self.admin_client.post("/api/admin/database/compact").status_code, 403
        )
        compacted = self.sa_client.post("/api/admin/database/compact")
        self.assertEqual(compacted.status_code, 200, compacted.text)
        self.assertGreaterEqual(compacted.json()["before_bytes"], 0)
        self.assertGreaterEqual(compacted.json()["after_bytes"], 0)

    def test_reports_include_employee_task_details_for_selected_period(self):
        task = db.create_task(
            business_id=self.business["id"],
            title="Employee report detail",
            status="in_progress",
            department_id=self.department["id"],
            assignee_ids=[self.operator["id"]],
            actor_user_id=self.super_admin["id"],
        )
        start = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        end = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        report = db.reports_overview(
            start,
            end,
            viewer={"id": self.super_admin["id"], "role": "super_admin"},
        )
        employee = next(row for row in report["by_employee"] if row["user_id"] == self.operator["id"])
        self.assertEqual(employee["tasks"][0]["id"], task["id"])
        self.assertEqual(employee["tasks"][0]["title"], "Employee report detail")
        self.assertEqual(employee["tasks"][0]["status"], "in_progress")

    def test_session_duration_defaults_to_thirty_days(self):
        self.assertEqual(Settings(_env_file=None).auth_session_hours, 720)

    def test_new_login_cookie_uses_configured_session_duration(self):
        client = TestClient(app, base_url="https://testserver")
        response = client.post(
            "/api/auth/login",
            json={"username": "portfolio-owner", "password": PASSWORD},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            f"Max-Age={settings.auth_session_hours * 3600}",
            response.headers["set-cookie"],
        )

    def test_task_approval_records_external_approver_and_notifies_super_admin(self):
        created = self.admin_client.post(
            "/api/tasks",
            json={
                "business_id": self.business["id"],
                "title": "Approve launch",
                "department_id": self.department["id"],
                "assignee_ids": [self.operator["id"]],
                "approver_name": "Client: Alex",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        brand_tasks = self.admin_client.get(
            f"/api/tasks?business_id={self.business['id']}&open_only=false"
        ).json()
        brand_task = next(row for row in brand_tasks if row["id"] == created.json()["id"])
        self.assertEqual(brand_task["status"], "open")
        status_update = self.admin_client.patch(
            f"/api/tasks/{created.json()['id']}",
            json={"status": "in_progress"},
        )
        self.assertEqual(status_update.status_code, 200)
        brand_tasks = self.admin_client.get(
            f"/api/tasks?business_id={self.business['id']}&open_only=false"
        ).json()
        self.assertEqual(
            next(row for row in brand_tasks if row["id"] == created.json()["id"])["status"],
            "in_progress",
        )
        approval = next(
            row for row in self.admin_client.get("/api/approvals").json()
            if row["task_id"] == created.json()["id"]
        )
        self.assertEqual(approval["approver_name"], "Client: Alex")

        notifications = self.sa_client.get("/api/notifications").json()
        request_notice = next(
            row for row in notifications["items"] if row["notification_type"] == "approval"
        )
        self.assertIn("Approval needed", request_notice["title"])
        self.assertEqual(request_notice["task_id"], created.json()["id"])

        decided = self.admin_client.post(
            f"/api/approvals/{approval['id']}/decide",
            json={"approved": True},
        )
        self.assertEqual(decided.status_code, 200)
        self.assertEqual(decided.json()["status"], "approved")
        notifications = self.sa_client.get("/api/notifications").json()
        self.assertEqual(
            len([row for row in notifications["items"] if row["notification_type"] == "approval"]),
            2,
        )

    def test_super_admin_can_edit_password_and_deactivate_user(self):
        edited = self.sa_client.patch(
            f"/api/admin/users/{self.operator['id']}",
            json={"display_name": "Updated Operator", "password": "new-password"},
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["user"]["display_name"], "Updated Operator")

        updated_client = TestClient(app)
        login = updated_client.post(
            "/api/auth/login",
            json={"username": "content-operator", "password": "new-password"},
        )
        self.assertEqual(login.status_code, 200, login.text)

        deactivated = self.sa_client.patch(
            f"/api/admin/users/{self.operator['id']}",
            json={"status": "disabled"},
        )
        self.assertEqual(deactivated.status_code, 200)
        self.assertEqual(
            updated_client.post(
                "/api/auth/login",
                json={"username": "content-operator", "password": "new-password"},
            ).status_code,
            401,
        )
        self.assertEqual(
            self.admin_client.patch(
                f"/api/admin/users/{self.operator['id']}",
                json={"display_name": "Unauthorized"},
            ).status_code,
            403,
        )

    def test_only_super_admin_can_delete_users_and_deletion_cleans_user_records(self):
        task = db.create_task(
            business_id=self.business["id"],
            title="Keep task after employee deletion",
            department_id=self.department["id"],
            assignee_ids=[self.operator["id"]],
            actor_user_id=self.super_admin["id"],
        )
        db.create_task_comment(task["id"], self.operator["id"], "Employee comment", [])
        photo = Path(settings.data_dir) / "profile_photos" / "operator-photo.png"
        photo.parent.mkdir(parents=True, exist_ok=True)
        photo.write_bytes(b"test")
        db.update_user(
            self.operator["id"],
            profile_photo_url="/api/auth/profile/photo/operator-photo.png",
        )
        with db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET owner = ? WHERE id = ?",
                (self.operator["username"], task["id"]),
            )

        delete_path = f"/api/admin/users/{self.operator['id']}"
        self.assertEqual(self.admin_client.delete(delete_path).status_code, 403)
        self.assertEqual(self.operator_client.delete(delete_path).status_code, 403)
        self.assertEqual(
            self.sa_client.delete(f"/api/admin/users/{self.super_admin['id']}").status_code,
            400,
        )

        deleted = self.sa_client.delete(delete_path)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["username"], "content-operator")
        self.assertIsNone(db.get_user(self.operator["id"]))
        self.assertFalse(photo.exists())
        retained_task = db.get_task(task["id"])
        self.assertIsNotNone(retained_task)
        self.assertEqual(retained_task["owner"], "me")
        with db.connect() as conn:
            for table, column in (
                ("department_members", "user_id"),
                ("task_assignees", "user_id"),
                ("task_assignment_history", "user_id"),
                ("task_comments", "author_user_id"),
            ):
                self.assertEqual(
                    conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE {column} = ?",
                        (self.operator["id"],),
                    ).fetchone()[0],
                    0,
                    f"{table} still references the deleted user",
                )

    def test_deleting_last_active_super_admin_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "At least one active super admin"):
            db.delete_user(self.super_admin["id"], "another-actor")

    def test_super_admin_can_create_user_and_new_user_can_log_in(self):
        created = self.sa_client.post(
            "/api/admin/users",
            json={
                "username": "new-operator",
                "display_name": "New Operator",
                "password": "new-user-password",
                "role": "operator",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["user"]["username"], "new-operator")
        self.assertEqual(created.json()["user"]["role"], "operator")

        client = TestClient(app)
        login = client.post(
            "/api/auth/login",
            json={"username": "new-operator", "password": "new-user-password"},
        )
        self.assertEqual(login.status_code, 200, login.text)

    def test_user_creation_succeeds_when_notification_storage_fails(self):
        with self.assertLogs("app.main", level="ERROR"):
            with patch(
                "app.main.db.notify_super_admins",
                side_effect=sqlite3.OperationalError("notification table unavailable"),
            ):
                created = self.sa_client.post(
                    "/api/admin/users",
                    json={
                        "username": "notification-failure-user",
                        "password": "new-user-password",
                        "role": "operator",
                    },
                )

        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["user"]["username"], "notification-failure-user")
        self.assertIn("notification could not be sent", created.json()["warning"])
        self.assertIsNotNone(db.get_user_by_username("notification-failure-user"))

    def test_admin_user_roster_does_not_decrypt_google_credentials(self):
        db.save_google_token(
            self.operator["id"],
            {"token": "test-token", "email": "operator@example.test"},
        )
        with patch(
            "app.db._decrypt_google_secret",
            side_effect=RuntimeError("Stored Google credentials cannot be decrypted"),
        ):
            users = self.sa_client.get("/api/admin/users")
            overview = self.sa_client.get("/api/admin/overview")

        self.assertEqual(users.status_code, 200, users.text)
        operator_row = next(
            user for user in users.json()["users"] if user["id"] == self.operator["id"]
        )
        self.assertTrue(operator_row["google_connected"])
        self.assertEqual(operator_row["google_email"], "operator@example.test")
        self.assertEqual(overview.status_code, 200, overview.text)

    def test_operator_can_request_tasks_but_cannot_edit_management_fields(self):
        task = db.create_task(
            business_id=self.business["id"],
            title="Assigned work",
            department_id=self.department["id"],
            assignee_ids=[self.operator["id"]],
        )
        request = self.operator_client.post(
            "/api/tasks",
            json={
                "business_id": self.business["id"],
                "department_id": self.department["id"],
                "title": "Employee-added work",
                "priority": "P1",
            },
        )
        self.assertEqual(request.status_code, 200, request.text)
        task_request = request.json()
        self.assertEqual(task_request["triage_status"], "pending")
        self.assertEqual(task_request["assignee_ids"], [self.operator["id"]])
        self.assertEqual(
            self.operator_client.post(
                f"/api/tasks/{task_request['id']}/start",
            ).status_code,
            409,
        )
        self.assertEqual(
            self.operator_client.post(
                f"/api/tasks/{task_request['id']}/triage",
                json={"action": "approve"},
            ).status_code,
            403,
        )
        reviewed = self.admin_client.post(
            f"/api/tasks/{task_request['id']}/triage",
            json={"action": "approve"},
        )
        self.assertEqual(reviewed.status_code, 200, reviewed.text)
        self.assertEqual(reviewed.json()["triage_status"], "approved")

        rejected_request = self.operator_client.post(
            "/api/tasks",
            json={
                "business_id": self.business["id"],
                "department_id": self.department["id"],
                "title": "Unneeded task",
            },
        ).json()
        reject_path = f"/api/tasks/{rejected_request['id']}/triage"
        self.assertEqual(
            self.admin_client.post(reject_path, json={"action": "reject"}).status_code,
            422,
        )
        rejected = self.admin_client.post(
            reject_path,
            json={"action": "reject", "comment": "Already covered by another task"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["triage_status"], "rejected")
        self.assertEqual(rejected.json()["status"], "cancelled")
        self.assertEqual(
            self.operator_client.patch(
                f"/api/tasks/{task['id']}", json={"priority": "P0"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.operator_client.patch(
                f"/api/tasks/{task['id']}", json={"status": "in_progress"}
            ).status_code,
            200,
        )

    def test_deadline_change_requires_reason_and_records_authorized_history(self):
        task = db.create_task(
            business_id=self.business["id"],
            title="Work with a deadline",
            department_id=self.department["id"],
            assignee_ids=[self.operator["id"]],
        )
        path = f"/api/tasks/{task['id']}"
        self.assertEqual(
            self.admin_client.patch(path, json={"deadline": "2027-03-10"}).status_code,
            422,
        )
        changed = self.admin_client.patch(
            path,
            json={
                "deadline": "2027-03-10",
                "deadline_change_reason": "Client moved the launch date",
            },
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        history = self.admin_client.get(f"{path}/events")
        self.assertEqual(history.status_code, 200, history.text)
        deadline_event = next(
            event for event in history.json() if event["event_type"] == "deadline_changed"
        )
        self.assertIsNone(deadline_event["previous_deadline"])
        self.assertEqual(deadline_event["new_deadline"], "2027-03-10")
        self.assertEqual(deadline_event["comment"], "Client moved the launch date")
        self.assertEqual(deadline_event["actor_name"], "operations-admin")

    def test_all_roles_see_workspace_but_management_and_reports_are_restricted(self):
        task = db.create_task(
            business_id=self.business["id"],
            title="Visible brand work",
            department_id=self.department["id"],
            assignee_ids=[self.operator["id"]],
        )
        unrelated_task = db.create_task(
            business_id=self.unrelated_business["id"],
            title="Workspace-wide task",
            department_id=self.other_department["id"],
        )
        operator_brands = {
            brand["id"] for brand in self.operator_client.get("/api/businesses").json()
        }
        self.assertEqual(
            operator_brands,
            {self.business["id"], self.unrelated_business["id"]},
        )
        self.assertEqual(
            self.operator_client.get(f"/api/businesses/{self.unrelated_business['id']}").status_code,
            200,
        )
        self.assertEqual(
            self.operator_client.get(f"/api/tasks/{unrelated_task['id']}").status_code,
            404,
        )
        self.assertEqual(
            self.operator_client.patch(
                f"/api/businesses/{self.business['id']}", json={"name": "Changed"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.operator_client.get("/api/admin/users").status_code,
            403,
        )
        self.assertEqual(
            self.admin_client.post("/api/departments", json={"name": "Unauthorized"}).status_code,
            403,
        )
        self.assertEqual(self.operator_client.get("/api/approvals").status_code, 200)
        self.assertEqual(self.admin_client.get("/api/approvals").status_code, 200)
        self.assertEqual(
            self.operator_client.get(f"/api/tasks/{task['id']}").status_code,
            200,
        )
        expected_department_ids = {item["id"] for item in db.list_departments()}
        for client, expected_task_ids in (
            (self.sa_client, {task["id"], unrelated_task["id"]}),
            (self.admin_client, {task["id"]}),
            (self.operator_client, {task["id"]}),
        ):
            self.assertEqual(
                {item["id"] for item in client.get("/api/tasks?open_only=false").json()},
                expected_task_ids,
            )
            self.assertEqual(
                {item["id"] for item in client.get("/api/departments").json()},
                expected_department_ids,
            )
        now = datetime.now(timezone.utc)
        report_params = {
            "start": (now - timedelta(days=1)).isoformat(),
            "end": (now + timedelta(days=1)).isoformat(),
        }
        self.assertEqual(
            self.admin_client.get("/api/reports/overview", params=report_params).status_code,
            403,
        )
        self.assertEqual(
            self.operator_client.get("/api/reports/overview", params=report_params).status_code,
            403,
        )
        self.assertEqual(
            self.sa_client.get("/api/reports/overview", params=report_params).status_code,
            200,
        )

    def test_integrations_are_limited_to_their_workspace_roles(self):
        for path in ("/api/google/status", "/api/google/auth"):
            self.assertEqual(self.operator_client.get(path).status_code, 403)
            self.assertEqual(self.admin_client.get(path).status_code, 403)
        for path in ("/api/slack/status", "/api/slack/auth"):
            self.assertEqual(self.operator_client.get(path).status_code, 403)

    def test_overview_metrics_and_brand_counts_use_visible_database_work(self):
        past_due = (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
        for title, status, deadline in (
            ("Pending task", "open", None),
            ("Overdue task", "open", past_due),
            ("Active task", "in_progress", None),
            ("Completed task", "done", None),
        ):
            db.create_task(
                business_id=self.business["id"],
                title=title,
                status=status,
                deadline=deadline,
                department_id=self.department["id"],
                assignee_ids=[self.operator["id"]],
            )

        brief = self.admin_client.get("/api/brief").json()
        self.assertEqual(brief["summary"]["pending_tasks"], 2)
        self.assertEqual(brief["summary"]["in_progress_tasks"], 1)
        self.assertEqual(brief["summary"]["completed_tasks"], 1)
        self.assertEqual(brief["summary"]["overdue"], 1)
        self.assertEqual(
            brief["brand_workload"][0]["id"],
            self.business["id"],
        )
        self.assertEqual(brief["brand_workload"][0]["overdue_tasks"], 1)
        self.assertEqual(brief["brand_workload"][0]["in_progress_tasks"], 1)


if __name__ == "__main__":
    unittest.main()
