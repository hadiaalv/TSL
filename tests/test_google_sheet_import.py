import tempfile
import unittest
from datetime import datetime
from io import BytesIO
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

from app import db
from app.auth import hash_password
from app.config import settings
from app.integrations.google_sheet_import import parse_master_plan
from app.main import app


PASSWORD = "test-password"
SHEET_URL = "https://docs.google.com/spreadsheets/d/abcdefghijklmnopqrstuvwxyz123456/edit"
HEADERS = [
    "Brands",
    "Status",
    "Due Date For Planning",
    "Planning Request Status",
    "Due Date For Graphics",
    "Graphics Request Status",
    "Due Date for Social Media Scheduling",
    "Delay in Scheduling Issue",
    "Upcoming Events",
]


def workbook_bytes(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Master Plan 26"
    sheet.append(HEADERS)
    for row in rows:
        sheet.append(row)
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    return output.getvalue()


class GoogleSheetImportTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir = settings.data_dir
        settings.data_dir = self.temp_dir.name
        db.init_db()
        self.admin = db.create_user(
            "sheet-admin",
            hash_password(PASSWORD),
            role="super_admin",
        )
        self.employee = db.create_user("sheet-employee", hash_password(PASSWORD))
        self.brand = db.create_business("North Star")
        self.second_brand = db.create_business("Moon House")
        self.admin_client = self._client("sheet-admin")
        self.employee_client = self._client("sheet-employee")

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

    def _ensure_department(self, name):
        existing = {
            department["name"].casefold()
            for department in db.list_departments()
        }
        if name.casefold() not in existing:
            db.create_department(name)

    def test_parser_imports_supported_deadlines_and_only_zoned_events(self):
        content = workbook_bytes([
            [
                "North Star",
                "In progress",
                datetime(2027, 2, 1),
                "Requested",
                None,
                None,
                None,
                None,
                "Product launch - 2027-02-04T10:30:00-05:00",
            ],
            [
                "No date brand",
                "",
                None,
                None,
                None,
                None,
                None,
                None,
                "Summer campaign, date TBD",
            ],
        ])

        parsed = parse_master_plan(content)

        self.assertEqual(len(parsed["tasks"]), 1)
        task = parsed["tasks"][0]
        self.assertEqual(task["brand_name"], "North Star")
        self.assertEqual(task["deadline"], "2027-02-01")
        self.assertEqual(task["department_name"], "Content Writing & Planning")
        self.assertEqual(len(parsed["events"]), 1)
        self.assertEqual(parsed["events"][0]["title"], "Product launch")
        self.assertEqual(parsed["events"][0]["starts_at"], "2027-02-04T10:30:00-05:00")
        self.assertEqual(len(parsed["skipped_event_notes"]), 1)

    def test_import_is_idempotent_and_preserves_conflicting_source_edits(self):
        self._ensure_department("Content Writing & Planning")
        original = workbook_bytes([[
            "North Star",
            "In progress",
            datetime(2027, 2, 1),
            "Requested",
            None,
            None,
            None,
            None,
            "Product launch - 2027-02-04T10:30:00-05:00",
        ], [
            "Moon House",
            "",
            None,
            None,
            None,
            None,
            None,
            None,
            "Product launch - 2027-02-04T10:30:00-05:00",
        ]])
        changed = workbook_bytes([[
            "North Star",
            "In progress",
            datetime(2027, 2, 2),
            "Requested",
            None,
            None,
            None,
            None,
            "Product launch - 2027-02-04T10:30:00-05:00",
        ], [
            "Moon House",
            "",
            None,
            None,
            None,
            None,
            None,
            None,
            "Product launch - 2027-02-04T10:30:00-05:00",
        ]])

        saved = self.admin_client.put(
            "/api/google/sheets/settings",
            json={"spreadsheet_url": SHEET_URL},
        )
        self.assertEqual(saved.status_code, 200, saved.text)

        with patch(
            "app.integrations.google_sheet_import.download_public_spreadsheet",
            return_value=original,
        ):
            first = self.admin_client.post("/api/google/sheets/import")
            second = self.admin_client.post("/api/google/sheets/import")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["created_tasks"], 1)
        self.assertEqual(first.json()["created_events"], 1)
        imported_event = self.admin_client.get("/api/events").json()[0]
        self.assertEqual(
            set(imported_event["business_ids"]),
            {self.brand["id"], self.second_brand["id"]},
        )
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["unchanged_tasks"], 1)
        self.assertEqual(second.json()["unchanged_events"], 1)

        with patch(
            "app.integrations.google_sheet_import.download_public_spreadsheet",
            return_value=changed,
        ):
            conflict = self.admin_client.post("/api/google/sheets/import")
        self.assertEqual(conflict.status_code, 200, conflict.text)
        self.assertEqual(conflict.json()["conflicting_tasks"], 1)
        self.assertEqual(conflict.json()["conflicting_events"], 0)

        with db.connect() as conn:
            task = conn.execute(
                "SELECT deadline FROM tasks WHERE source = 'google_sheet'"
            ).fetchone()
        self.assertEqual(task["deadline"], "2027-02-01")

    def test_settings_validate_sheet_urls_and_are_super_admin_only(self):
        invalid = self.admin_client.put(
            "/api/google/sheets/settings",
            json={"spreadsheet_url": "https://example.com/not-a-sheet"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(
            self.employee_client.get("/api/google/sheets/settings").status_code,
            403,
        )
        self.assertEqual(
            self.employee_client.put(
                "/api/google/sheets/settings",
                json={"spreadsheet_url": SHEET_URL},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.employee_client.post("/api/google/sheets/import").status_code,
            403,
        )

    def test_import_reports_unmatched_brands_and_missing_departments(self):
        content = workbook_bytes([
            [
                "Unknown Brand",
                "",
                datetime(2027, 2, 1),
                "",
                None,
                None,
                None,
                None,
                "",
            ],
            [
                "North Star",
                "",
                datetime(2027, 2, 1),
                "",
                None,
                None,
                None,
                None,
                "",
            ],
        ])
        self.admin_client.put(
            "/api/google/sheets/settings",
            json={"spreadsheet_url": SHEET_URL},
        )
        with patch(
            "app.integrations.google_sheet_import.download_public_spreadsheet",
            return_value=content,
        ), patch("app.main.db.list_departments", return_value=[]):
            response = self.admin_client.post("/api/google/sheets/import")

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["unmatched_brands"], ["Unknown Brand"])
        self.assertEqual(response.json()["missing_departments"], ["Content Writing & Planning"])
        self.assertEqual(response.json()["created_tasks"], 1)


if __name__ == "__main__":
    unittest.main()
