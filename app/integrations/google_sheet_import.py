"""Read the structured deadline rows from the public Master Plan workbook."""

from __future__ import annotations

import re
from datetime import date, datetime
from io import BytesIO
from urllib.error import URLError
from urllib.request import Request, urlopen
from typing import Optional
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


_MAX_WORKBOOK_BYTES = 20 * 1024 * 1024
_MASTER_PLAN_TAB = "Master Plan 26"
_TASK_COLUMNS = (
    (
        "Due Date For Planning",
        "Planning Request Status",
        "planning",
        "Content planning",
        "Content Writing & Planning",
    ),
    (
        "Due Date For Graphics",
        "Graphics Request Status",
        "graphics",
        "Graphic design",
        "Graphic Designing",
    ),
    (
        "Due Date for Social Media Scheduling",
        "Delay in Scheduling Issue",
        "social_scheduling",
        "Social media scheduling",
        "Social Media & Web Maintenance",
    ),
)
_ZONED_EVENT_DATETIME = re.compile(
    r"\b20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:\d{2})\b"
)


def download_public_spreadsheet(spreadsheet_id: str) -> bytes:
    url = (
        "https://docs.google.com/spreadsheets/d/"
        f"{spreadsheet_id}/export?format=xlsx"
    )
    request = Request(url, headers={"User-Agent": "TSL spreadsheet sync"})
    try:
        with urlopen(request, timeout=20) as response:
            content = response.read(_MAX_WORKBOOK_BYTES + 1)
    except (TimeoutError, URLError, OSError) as exc:
        raise RuntimeError(
            "Google Sheets could not be reached. Confirm the sheet is shared for viewing."
        ) from exc
    if len(content) > _MAX_WORKBOOK_BYTES:
        raise ValueError("The spreadsheet export exceeds the 20 MB import limit.")
    return content


def _normalized_header(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def normalize_brand_name(value: object) -> str:
    return " ".join(str(value or "").casefold().split())


def _source_key(brand_name: str, milestone: str) -> str:
    brand = re.sub(r"[^a-z0-9]+", "-", brand_name.casefold()).strip("-")
    return f"master-plan-26:{brand}:{milestone}"


def _spreadsheet_date(value: object) -> Optional[str]:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        text = value.strip()
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            try:
                return date.fromisoformat(text).isoformat()
            except ValueError:
                return None
    return None


def parse_master_plan(content: bytes) -> dict[str, list[dict[str, object]]]:
    if not content:
        raise ValueError("The spreadsheet export is empty.")
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, OSError) as exc:
        raise ValueError("Google Sheets did not return a readable XLSX workbook.") from exc

    try:
        if _MASTER_PLAN_TAB not in workbook.sheetnames:
            raise ValueError(f'The workbook is missing the "{_MASTER_PLAN_TAB}" tab.')
        sheet = workbook[_MASTER_PLAN_TAB]
        rows = sheet.iter_rows(max_row=5000, max_col=50, values_only=True)
        header_row = next(rows, None)
        if not header_row:
            raise ValueError(f'The "{_MASTER_PLAN_TAB}" tab is empty.')
        headers = {
            _normalized_header(value): index
            for index, value in enumerate(header_row)
            if value is not None
        }
        brand_index = headers.get("brands")
        if brand_index is None:
            raise ValueError(f'The "{_MASTER_PLAN_TAB}" tab has no Brands column.')
        deadline_columns = []
        for date_header, status_header, milestone, title, department in _TASK_COLUMNS:
            date_index = headers.get(_normalized_header(date_header))
            if date_index is None:
                continue
            deadline_columns.append(
                (
                    date_index,
                    headers.get(_normalized_header(status_header)),
                    milestone,
                    title,
                    department,
                )
            )
        if not deadline_columns:
            raise ValueError(
                f'The "{_MASTER_PLAN_TAB}" tab has no supported deadline columns.'
            )

        status_index = headers.get("status")
        event_index = headers.get("upcoming events")
        tasks = []
        events_by_key: dict[str, dict[str, object]] = {}
        skipped_event_notes = []
        for row_number, row in enumerate(rows, start=2):
            if row_number > 5000:
                break
            brand_value = row[brand_index] if brand_index < len(row) else None
            brand_name = str(brand_value or "").strip()
            if not brand_name:
                continue
            source_status = (
                str(row[status_index]).strip()
                if status_index is not None
                and status_index < len(row)
                and row[status_index] is not None
                else ""
            )
            for date_index, request_status_index, milestone, title, department in deadline_columns:
                cell = row[date_index] if date_index < len(row) else None
                deadline = _spreadsheet_date(cell)
                if not deadline:
                    continue
                request_status = (
                    str(row[request_status_index]).strip()
                    if request_status_index is not None
                    and request_status_index < len(row)
                    and row[request_status_index] is not None
                    else ""
                )
                notes = [
                    f"Imported from {_MASTER_PLAN_TAB}.",
                ]
                if source_status:
                    notes.append(f"Plan status: {source_status}.")
                if request_status:
                    notes.append(f"Milestone status: {request_status}.")
                tasks.append(
                    {
                        "source_ref": _source_key(brand_name, milestone),
                        "brand_name": brand_name,
                        "milestone": milestone,
                        "title": f"{brand_name}: {title}",
                        "department_name": department,
                        "deadline": deadline,
                        "notes": " ".join(notes),
                    }
                )

            if event_index is not None and event_index < len(row):
                event_text = str(row[event_index] or "").strip()
                if event_text:
                    event_match = _ZONED_EVENT_DATETIME.search(event_text)
                    if not event_match:
                        skipped_event_notes.append(
                            {
                                "brand_name": brand_name,
                                "row": row_number,
                                "text": event_text,
                            }
                        )
                        continue
                    try:
                        event_datetime = datetime.fromisoformat(
                            event_match.group().replace("Z", "+00:00")
                        )
                    except ValueError:
                        skipped_event_notes.append(
                            {
                                "brand_name": brand_name,
                                "row": row_number,
                                "text": event_text,
                            }
                        )
                        continue
                    if event_datetime.tzinfo is None:
                        skipped_event_notes.append(
                            {
                                "brand_name": brand_name,
                                "row": row_number,
                                "text": event_text,
                            }
                        )
                        continue
                    starts_at = event_datetime.isoformat()
                    title = (
                        event_text[:event_match.start()]
                        + event_text[event_match.end():]
                    ).strip(" -–—:;()")
                    title = title or event_text
                    event_key = f"master-plan-26:event:{_source_key(title, starts_at)}"
                    event = events_by_key.setdefault(
                        event_key,
                        {
                            "source_ref": event_key,
                            "title": title,
                            "starts_at": starts_at,
                            "event_type": (
                                "sale" if "sale" in title.casefold()
                                else "launch" if "launch" in title.casefold()
                                else "event"
                            ),
                            "business_names": [],
                            "notes": f"Imported from {_MASTER_PLAN_TAB}.",
                        },
                    )
                    names = event["business_names"]
                    if isinstance(names, list) and brand_name not in names:
                        names.append(brand_name)
        return {
            "tasks": tasks,
            "events": list(events_by_key.values()),
            "skipped_event_notes": skipped_event_notes,
        }
    finally:
        workbook.close()
