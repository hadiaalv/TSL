import tempfile
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook

from app import db
from app.auth import hash_password
from app.config import settings
from app.integrations.google_sheet_import import (
    parse_master_plan,
    parse_social_media_posting_plan,
)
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


def posting_plan_workbook_bytes():
    workbook = Workbook()
    master = workbook.active
    master.title = "Master Plan 26"
    master.append(HEADERS)
    sheet = workbook.create_sheet("Social Media Managment-||")
    sheet.append(["Days", "North Star"])
    for day, time in zip(
        ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
        ("9:00 AM", "10:00 AM", "11:00 AM", "12:00 PM", "1:00 PM", "--", "--"),
    ):
        sheet.append([day, time])
    sheet.append(["Instagram link", "https://instagram.com/northstar"])
    sheet.append(["FB link", "https://facebook.com/northstar"])
    sheet.append(["Website link", "https://northstar.example"])
    sheet.append(["No-post days", "Saturday and Sunday"])
    sheet.append(["Competitors to watch", "Moon House"])
    sheet.append(["Rules for all brands:", "Use approved campaign hashtags."])
    sheet.append(["Closed brands"])
    sheet.append([None, "Moon House"])
    for time in ("8:00 AM", "9:00 AM", "10:00 AM", "11:00 AM", "12:00 PM", "--", "--"):
        sheet.append([None, time])
    sheet.append([None, "https://instagram.com/moonhouse"])
    sheet.append([None, "https://facebook.com/moonhouse"])
    sheet.append([None, "https://moonhouse.example"])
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

    def test_parser_preserves_master_plan_tracker_columns(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Master Plan 26"
        sheet.append([
            "Brands",
            "Graphics Checked By",
            "12.12 Sale Status",
            "Graphics till Date",
            "Planning till date",
            "Status",
            "Due Date For Planning",
            "Planning Date Request",
            "Planning Request Status",
        ])
        sheet.append([
            "North Star",
            "Ayesha",
            "Ready",
            "27 December",
            datetime(2026, 12, 20),
            "Writing",
            datetime(2026, 12, 18),
            "Need campaign copy",
            "Requested",
        ])
        output = BytesIO()
        workbook.save(output)
        workbook.close()

        parsed = parse_master_plan(output.getvalue())

        self.assertEqual(len(parsed["brands"]), 1)
        row = parsed["brands"][0]
        self.assertEqual(row["brand_name"], "North Star")
        self.assertEqual(row["graphics_checked_by"], "Ayesha")
        self.assertEqual(row["sale_status"], "Ready")
        self.assertEqual(row["graphics_till_date"], "27 December")
        self.assertIsNotNone(row["graphics_till_date_iso"])
        self.assertEqual(row["planning_till_date"], "2026-12-20")
        self.assertEqual(row["status"], "Writing")
        self.assertEqual(row["planning_due_date"], "2026-12-18")
        self.assertEqual(row["planning_date_request"], "Need campaign copy")
        self.assertEqual(row["planning_request_status"], "Requested")

    def test_parser_maps_source_verified_publishing_plan_columns(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Master Plan 26"
        sheet.append([
            "Brands",
            "Graphics Checked By",
            "New Year Sale",
            "Graphics till Date",
            "Planning till date",
            "Status",
            "Due Date For Planning",
            "Planning Date Request",
            "Planning Request Status",
            "Creatives included in sale and launch plan",
            "Due Date For Graphics",
            "Graphics Date Request",
            "Graphics Request Status",
            "Upcoming Events",
            "Extra Stories Required",
            "Newsletters",
            "Social Media Scheduling ",
            "Due Date for Social Media Scheduling ",
            "Delay in Scheduling Issue",
            "Sale | New Collection",
            "Pre-hype",
            "Sale Stories",
            "Sale Grid",
            "Sale Banner",
            "25 dec Stories",
            "New Year Stories",
            "Christmas Stories",
        ])
        sheet.append([
            "North Star",
            "Ayesha",
            "Yes",
            datetime(2026, 12, 7),
            datetime(2026, 12, 8),
            "Designing",
            datetime(2026, 12, 9),
            "Need campaign copy",
            "Requested",
            "Four sale creatives",
            datetime(2026, 12, 10),
            "Request graphics",
            "In Progress",
            "Winter launch",
            "True",
            "True",
            datetime(2026, 12, 11),
            datetime(2026, 12, 12),
            "Waiting for final assets",
            "Winter collection",
            "True",
            "True",
            "False",
            "True",
            "False",
            "True",
            "False",
        ])
        output = BytesIO()
        workbook.save(output)
        workbook.close()

        parsed = parse_master_plan(output.getvalue())

        row = parsed["brands"][0]
        self.assertEqual(row["graphics_checked_by"], "Ayesha")
        self.assertEqual(row["new_year_sale"], "Yes")
        self.assertEqual(row["planning_due_date_iso"], "2026-12-09")
        self.assertEqual(row["creatives_included_in_sale_and_launch_plan"], "Four sale creatives")
        self.assertEqual(row["graphics_date_request"], "Request graphics")
        self.assertEqual(row["extra_stories_required"], "True")
        self.assertEqual(row["newsletters"], "True")
        self.assertEqual(row["social_media_scheduling_iso"], "2026-12-11")
        self.assertEqual(row["sale_new_collection"], "Winter collection")
        self.assertEqual(row["pre_hype"], "True")
        self.assertEqual(row["sale_stories"], "True")
        self.assertEqual(row["sale_grid"], "False")
        self.assertEqual(row["sale_banner"], "True")
        self.assertEqual(row["dec_25_stories"], "False")
        self.assertEqual(row["new_year_stories"], "True")
        self.assertEqual(row["christmas_stories"], "False")

    def test_sync_and_api_expose_master_plan_tracker_and_urgent_deadlines(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Master Plan 26"
        sheet.append([
            "Brands",
            "Graphics Checked By",
            "12.12 Sale Status",
            "Graphics till Date",
            "Planning till date",
            "Status",
            "Due Date For Planning",
            "Planning Date Request",
            "Planning Request Status",
        ])
        sheet.append([
            "North Star",
            "Ayesha",
            "Ready",
            None,
            None,
            "Writing",
            datetime.combine(date.today() - timedelta(days=1), datetime.min.time()),
            "Need campaign copy",
            "Requested",
        ])
        output = BytesIO()
        workbook.save(output)
        workbook.close()
        self.admin_client.put(
            "/api/google/sheets/settings",
            json={"spreadsheet_url": SHEET_URL},
        )

        with patch(
            "app.integrations.google_sheet_import.download_public_spreadsheet",
            return_value=output.getvalue(),
        ):
            imported = self.admin_client.post("/api/google/sheets/import")

        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()["master_plan_rows_synced"], 1)
        dashboard = self.employee_client.get("/api/publishing-plan")
        self.assertEqual(dashboard.status_code, 200, dashboard.text)
        payload = dashboard.json()
        self.assertEqual(payload["metrics"]["brand_count"], 1)
        self.assertEqual(payload["metrics"]["sale_status_count"], 1)
        self.assertEqual(payload["metrics"]["urgent_count"], 1)
        self.assertEqual(payload["urgent_rows"][0]["brand_name"], "North Star")
        self.assertEqual(payload["brand_rows"][0]["planning_request_status"], "Requested")

    def test_super_admin_can_manually_manage_plan_rows_and_manual_data_survives_sync(self):
        payload = {
            "brand_name": "North Star",
            "graphics_checked_by": "Ayesha",
            "sale_status": "Ready",
            "graphics_till_date_iso": "",
            "planning_till_date_iso": "",
            "status": "Writing",
            "planning_due_date_iso": "2026-12-10",
            "planning_date_request": "Prepare winter campaign",
            "planning_request_status": "Requested",
            "graphics_due_date_iso": "",
            "graphics_request_status": "",
            "social_scheduling_due_date_iso": "",
            "social_scheduling_issue": "",
        }

        forbidden = self.employee_client.post("/api/publishing-plan/brands", json=payload)
        saved = self.admin_client.post("/api/publishing-plan/brands", json=payload)

        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["brand_name"], "North Star")
        db.sync_master_plan_rows(
            [{"brand_name": "North Star", "status": "Old sheet status", "sale_status": ""}],
            "spreadsheet-id",
        )
        response = self.employee_client.get("/api/publishing-plan")
        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()["brand_rows"][0]
        self.assertEqual(row["status"], "Writing")
        self.assertEqual(row["sale_status"], "Ready")
        self.assertTrue(row["manual_entry"])

        edited = {**payload, "status": "Designing"}
        updated = self.admin_client.post("/api/publishing-plan/brands", json=edited)
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(
            self.employee_client.get("/api/publishing-plan").json()["brand_rows"][0]["status"],
            "Designing",
        )
        changed_date = {**edited, "planning_due_date_iso": "2026-12-12"}
        self.assertEqual(self.admin_client.post("/api/publishing-plan/brands", json=changed_date).status_code, 422)
        forbidden_override = self.employee_client.post(
            "/api/publishing-plan/brands",
            json={**changed_date, "due_date_change_reason": "Approved schedule update"},
        )
        self.assertEqual(forbidden_override.status_code, 403)
        recorded = self.admin_client.post(
            "/api/publishing-plan/brands",
            json={**changed_date, "due_date_change_reason": "Client approved revised launch"},
        )
        self.assertEqual(recorded.status_code, 200, recorded.text)
        history = self.admin_client.get(
            "/api/publishing-plan/brands/North%20Star/due-date-history"
        ).json()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["field_name"], "planning_due_date_iso")
        self.assertEqual(history[0]["previous_date"], "2026-12-10")
        self.assertEqual(history[0]["new_date"], "2026-12-12")
        self.assertEqual(history[0]["reason"], "Client approved revised launch")
        self.assertEqual(history[0]["actor_user_id"], self.admin["id"])
        self.assertTrue(history[0]["changed_at"])
        invalid_date = {**payload, "planning_due_date_iso": "not-a-date"}
        self.assertEqual(
            self.admin_client.post(
                "/api/publishing-plan/brands",
                json=invalid_date,
            ).status_code,
            422,
        )
        self.assertEqual(
            self.employee_client.request(
                "DELETE",
                "/api/publishing-plan/brands",
                json={"brand_name": "North Star"},
            ).status_code,
            403,
        )
        deleted = self.admin_client.request(
            "DELETE",
            "/api/publishing-plan/brands",
            json={"brand_name": "North Star"},
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        db.sync_master_plan_rows(
            [{"brand_name": "North Star", "status": "Synced again"}],
            "spreadsheet-id",
        )
        self.assertEqual(
            self.employee_client.get("/api/publishing-plan").json()["brand_rows"],
            [],
        )

    def test_posting_plan_parser_reads_active_closed_brands_and_shared_rules(self):
        parsed = parse_social_media_posting_plan(posting_plan_workbook_bytes())

        self.assertTrue(parsed["available"])
        plans = {plan["brand_name"]: plan for plan in parsed["plans"]}
        self.assertEqual(set(plans), {"North Star", "Moon House"})
        self.assertEqual(plans["North Star"]["status"], "active")
        self.assertEqual(plans["North Star"]["posting_times"]["Monday"], "9:00 AM")
        self.assertEqual(plans["North Star"]["posting_times"]["Sunday"], "")
        self.assertEqual(plans["North Star"]["social_links"]["instagram"], "https://instagram.com/northstar")
        self.assertEqual(plans["North Star"]["no_post_days"], "Saturday and Sunday")
        self.assertEqual(plans["North Star"]["competitors"], "Moon House")
        self.assertEqual(plans["Moon House"]["status"], "closed")
        self.assertEqual(plans["Moon House"]["posting_times"]["Tuesday"], "9:00 AM")
        self.assertEqual(plans["Moon House"]["social_links"]["website"], "https://moonhouse.example")
        self.assertEqual(parsed["rules"], "Rules for all brands: Use approved campaign hashtags.")

    def test_import_persists_posting_plan_idempotently_and_serves_it_to_users(self):
        self.admin_client.put(
            "/api/google/sheets/settings",
            json={"spreadsheet_url": SHEET_URL},
        )
        content = posting_plan_workbook_bytes()
        with patch(
            "app.integrations.google_sheet_import.download_public_spreadsheet",
            return_value=content,
        ):
            first = self.admin_client.post("/api/google/sheets/import")
            second = self.admin_client.post("/api/google/sheets/import")

        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(first.json()["posting_plan_available"])
        self.assertEqual(first.json()["posting_plans_created"], 2)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["posting_plans_created"], 0)
        self.assertEqual(second.json()["posting_plans_updated"], 2)

        response = self.employee_client.get("/api/publishing-plan")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rules"], "Rules for all brands: Use approved campaign hashtags.")
        plans = {plan["brand_name"]: plan for plan in response.json()["plans"]}
        self.assertEqual(plans["North Star"]["business_id"], self.brand["id"])
        self.assertEqual(plans["Moon House"]["business_id"], self.second_brand["id"])
        self.assertEqual(
            self.employee_client.get("/api/publishing-plan?status=closed").json()["plans"][0]["brand_name"],
            "Moon House",
        )
        self.assertEqual(self.employee_client.get("/api/publishing-plan?status=unknown").status_code, 422)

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
        self.assertFalse(response.json()["posting_plan_available"])


if __name__ == "__main__":
    unittest.main()
