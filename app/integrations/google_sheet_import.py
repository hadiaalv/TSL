"""Read the structured deadline rows from the public Master Plan workbook."""

from __future__ import annotations

import re
from datetime import date, datetime, time
from io import BytesIO
from urllib.error import URLError
from urllib.request import Request, urlopen
from typing import Optional
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException


_MAX_WORKBOOK_BYTES = 20 * 1024 * 1024
_MASTER_PLAN_TAB = "Master Plan 26"
_SOCIAL_MEDIA_PLAN_TAB = "Social Media Managment-||"
_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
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
_MASTER_PLAN_EDIT_HEADERS = {
    "graphics_checked_by": "Graphics Checked By",
    "sale_status": "12.12 Sale Status",
    "graphics_till_date_iso": "Graphics Till Date",
    "planning_till_date_iso": "Planning Till Date",
    "status": "Status",
    "planning_due_date_iso": "Due Date For Planning",
    "planning_date_request": "Planning Date Request",
    "planning_request_status": "Planning Request Status",
    "graphics_due_date_iso": "Due Date For Graphics",
    "graphics_request_status": "Graphics Request Status",
    "social_scheduling_due_date_iso": "Due Date for Social Media Scheduling",
    "social_scheduling_issue": "Delay in Scheduling Issue",
}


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
                for pattern in (
                    "%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y",
                    "%m/%d/%Y", "%m/%d/%y",
                ):
                    try:
                        return datetime.strptime(text, pattern).date().isoformat()
                    except ValueError:
                        continue
                today = date.today()
                candidates = []
                for year in (today.year - 1, today.year, today.year + 1):
                    for pattern in ("%d %B %Y", "%d %b %Y"):
                        try:
                            candidates.append(
                                datetime.strptime(f"{text} {year}", pattern).date()
                            )
                        except ValueError:
                            continue
                if candidates:
                    return min(
                        candidates,
                        key=lambda candidate: (
                            abs((candidate - today).days),
                            candidate < today,
                        ),
                    ).isoformat()
                return None


def update_master_plan_sheet_fields(
    *,
    credentials: object,
    spreadsheet_id: str,
    brand_name: str,
    expected_row: dict[str, object],
    updates: dict[str, str],
) -> dict[str, object]:
    """Write non-conflicting dashboard values and return same-field conflicts."""
    if not updates:
        return {"row_created": False, "conflicts": [], "updated_fields": 0}

    from googleapiclient.discovery import build

    service = build("sheets", "v4", credentials=credentials, cache_discovery=False)
    sheet_range = f"'{_MASTER_PLAN_TAB}'!A1:AZ5000"
    response = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=sheet_range,
            valueRenderOption="FORMATTED_VALUE",
        )
        .execute(num_retries=3)
    )
    rows = response.get("values") or []
    if not rows:
        raise ValueError(f'The "{_MASTER_PLAN_TAB}" tab is empty.')
    headers = {
        _normalized_header(value): index
        for index, value in enumerate(rows[0])
        if value is not None
    }
    brand_index = headers.get("brands")
    if brand_index is None:
        raise ValueError(f'The "{_MASTER_PLAN_TAB}" tab has no Brands column.')
    row_index = next(
        (
            index
            for index, row in enumerate(rows[1:], start=2)
            if normalize_brand_name(
                row[brand_index] if brand_index < len(row) else ""
            ) == normalize_brand_name(brand_name)
        ),
        None,
    )
    mapped_fields = {
        field: headers.get(_normalized_header(header))
        for field, header in _MASTER_PLAN_EDIT_HEADERS.items()
    }
    missing = [
        _MASTER_PLAN_EDIT_HEADERS[field]
        for field in updates
        if field not in mapped_fields or mapped_fields[field] is None
    ]
    if missing:
        raise ValueError("The sheet is missing editable columns: " + ", ".join(missing))

    if row_index is None:
        columns = [brand_index, *(mapped_fields[field] for field in updates)]
        new_row = [""] * (max(columns) + 1)
        new_row[brand_index] = brand_name
        for field, value in updates.items():
            column = mapped_fields[field]
            if column is not None:
                new_row[column] = value
        service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=f"'{_MASTER_PLAN_TAB}'!A:AZ",
            valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS",
            body={"values": [new_row]},
        ).execute(num_retries=3)
        return {"row_created": True, "conflicts": [], "updated_fields": len(updates)}

    sheet_row = rows[row_index - 1]
    writes = []
    conflicts: list[dict[str, str]] = []
    for field, proposed_value in updates.items():
        column = mapped_fields[field]
        if column is None:
            continue
        current_value = sheet_row[column] if column < len(sheet_row) else ""
        if field.endswith("_iso"):
            sheet_value = _spreadsheet_date(current_value) or ""
            expected_value = _spreadsheet_date(expected_row.get(field)) or ""
        else:
            sheet_value = _spreadsheet_text(current_value)
            expected_value = _spreadsheet_text(expected_row.get(field))
        proposed = str(proposed_value or "")
        if sheet_value != expected_value and sheet_value != proposed:
            conflicts.append({
                "field_name": field,
                "sheet_value": sheet_value,
                "dashboard_value": proposed,
            })
            continue
        if sheet_value == proposed:
            continue
        column_letter = ""
        column_number = column + 1
        while column_number:
            column_number, remainder = divmod(column_number - 1, 26)
            column_letter = chr(65 + remainder) + column_letter
        writes.append({
            "range": f"'{_MASTER_PLAN_TAB}'!{column_letter}{row_index}",
            "values": [[proposed]],
        })
    if writes:
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": writes},
        ).execute(num_retries=3)
    return {
        "row_created": False,
        "conflicts": conflicts,
        "updated_fields": len(writes),
    }


def _spreadsheet_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, time):
        return value.strftime("%I:%M %p").lstrip("0")
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _looks_like_posting_time(value: str) -> bool:
    text = value.strip().casefold()
    return (
        not text
        or text in {"--", "none"}
        or ":" in text
        or " am" in f" {text}"
        or " pm" in f" {text}"
    )


def parse_social_media_posting_plan(content: bytes) -> dict[str, object]:
    if not content:
        raise ValueError("The spreadsheet export is empty.")
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, OSError) as exc:
        raise ValueError("Google Sheets did not return a readable XLSX workbook.") from exc

    try:
        if _SOCIAL_MEDIA_PLAN_TAB not in workbook.sheetnames:
            return {"available": False, "plans": [], "rules": ""}

        rows = list(workbook[_SOCIAL_MEDIA_PLAN_TAB].iter_rows(values_only=True))
        active_header_index = next(
            (
                index
                for index, row in enumerate(rows)
                if row and _spreadsheet_text(row[0]).casefold() == "days"
            ),
            None,
        )
        if active_header_index is None:
            raise ValueError(
                f'The "{_SOCIAL_MEDIA_PLAN_TAB}" tab has no active-brand Days header.'
            )

        closed_section_index = next(
            (
                index
                for index, row in enumerate(rows)
                if any(_spreadsheet_text(value).casefold() == "closed brands" for value in row)
            ),
            len(rows),
        )
        plans: list[dict[str, object]] = []
        active_header = rows[active_header_index]
        active_columns = [
            (index, _spreadsheet_text(value))
            for index, value in enumerate(active_header[1:], start=1)
            if _spreadsheet_text(value)
        ]
        active_times = {name: {} for _, name in active_columns}
        active_links = {name: {} for _, name in active_columns}
        no_post_days = {name: "" for _, name in active_columns}
        competitors = {name: "" for _, name in active_columns}
        rules = ""

        for row in rows[active_header_index + 1:closed_section_index]:
            if not row:
                continue
            label = _spreadsheet_text(row[0]).casefold()
            if label in {day.casefold() for day in _WEEKDAYS}:
                day = next(day for day in _WEEKDAYS if day.casefold() == label)
                for column, name in active_columns:
                    value = _spreadsheet_text(row[column] if column < len(row) else None)
                    active_times[name][day] = "" if value == "--" else value
            elif label in {"instagram link", "instagram account"}:
                key = "instagram"
                for column, name in active_columns:
                    active_links[name][key] = _spreadsheet_text(
                        row[column] if column < len(row) else None
                    )
            elif label in {"fb link", "facebook account"}:
                key = "facebook"
                for column, name in active_columns:
                    active_links[name][key] = _spreadsheet_text(
                        row[column] if column < len(row) else None
                    )
            elif label in {"website link", "website"}:
                for column, name in active_columns:
                    active_links[name]["website"] = _spreadsheet_text(
                        row[column] if column < len(row) else None
                    )
            elif label == "no-post days":
                for column, name in active_columns:
                    no_post_days[name] = _spreadsheet_text(
                        row[column] if column < len(row) else None
                    )
            elif label == "competitors to watch":
                for column, name in active_columns:
                    competitors[name] = _spreadsheet_text(
                        row[column] if column < len(row) else None
                    )
            elif label.startswith("rules for all brands:"):
                rules = " ".join(
                    text for text in (_spreadsheet_text(value) for value in row) if text
                )

        def append_plans(
            columns: list[tuple[int, str]],
            times: dict[str, dict[str, str]],
            links: dict[str, dict[str, str]],
            *,
            status: str,
            days_off: Optional[dict[str, str]] = None,
            competitor_notes: Optional[dict[str, str]] = None,
        ) -> None:
            for _, name in columns:
                plans.append(
                    {
                        "brand_name": name,
                        "status": status,
                        "posting_times": {
                            day: times.get(name, {}).get(day, "") for day in _WEEKDAYS
                        },
                        "social_links": links.get(name, {}),
                        "no_post_days": (days_off or {}).get(name, ""),
                        "competitors": (competitor_notes or {}).get(name, ""),
                    }
                )

        append_plans(
            active_columns,
            active_times,
            active_links,
            status="active",
            days_off=no_post_days,
            competitor_notes=competitors,
        )

        closed_marker = next(
            (
                index
                for index, row in enumerate(rows)
                if any(_spreadsheet_text(value).casefold() == "closed brands" for value in row)
            ),
            None,
        )
        if closed_marker is not None:
            closed_header_index = next(
                (
                    index
                    for index in range(closed_marker + 1, len(rows))
                    if rows[index]
                    and not _spreadsheet_text(rows[index][0])
                    and any(
                        _spreadsheet_text(value)
                        and not _looks_like_posting_time(_spreadsheet_text(value))
                        and not _spreadsheet_text(value).startswith("http")
                        for value in rows[index][1:]
                    )
                ),
                None,
            )
            if closed_header_index is not None:
                closed_header = rows[closed_header_index]
                closed_columns = [
                    (index, _spreadsheet_text(value))
                    for index, value in enumerate(closed_header[1:], start=1)
                    if _spreadsheet_text(value)
                ]
                closed_times = {name: {} for _, name in closed_columns}
                closed_link_rows: list[tuple[object, ...]] = []
                day_index = 0
                for row in rows[closed_header_index + 1:]:
                    if not row or not any(_spreadsheet_text(value) for value in row):
                        continue
                    values = [
                        _spreadsheet_text(row[column] if column < len(row) else None)
                        for column, _ in closed_columns
                    ]
                    if day_index < len(_WEEKDAYS) and all(
                        _looks_like_posting_time(value) for value in values if value
                    ):
                        day = _WEEKDAYS[day_index]
                        for (column, name), value in zip(closed_columns, values):
                            closed_times[name][day] = "" if value == "--" else value
                        day_index += 1
                    elif any(value.startswith("http") for value in values):
                        closed_link_rows.append(row)
                    if day_index == len(_WEEKDAYS) and len(closed_link_rows) >= 3:
                        break

                closed_links = {name: {} for _, name in closed_columns}
                link_keys = ("instagram", "facebook", "website")
                for link_row, key in zip(closed_link_rows, link_keys):
                    for column, name in closed_columns:
                        closed_links[name][key] = _spreadsheet_text(
                            link_row[column] if column < len(link_row) else None
                        )
                append_plans(closed_columns, closed_times, closed_links, status="closed")

        return {"available": True, "plans": plans, "rules": rules}
    finally:
        workbook.close()


def parse_master_plan(content: bytes) -> dict[str, object]:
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
        brand_fields = {
            "graphics_checked_by": headers.get("graphics checked by"),
            "new_year_sale": headers.get("new year sale"),
            "sale_status": headers.get("12.12 sale status"),
            "graphics_till_date": headers.get("graphics till date"),
            "planning_till_date": headers.get("planning till date"),
            "planning_due_date": headers.get("due date for planning"),
            "planning_date_request": headers.get("planning date request"),
            "planning_request_status": headers.get("planning request status"),
            "creatives_included_in_sale_and_launch_plan": headers.get(
                "creatives included in sale and launch plan"
            ),
            "graphics_due_date": headers.get("due date for graphics"),
            "graphics_date_request": headers.get("graphics date request"),
            "graphics_request_status": headers.get("graphics request status"),
            "upcoming_events": headers.get("upcoming events"),
            "extra_stories_required": headers.get("extra stories required"),
            "newsletters": headers.get("newsletters"),
            "social_media_scheduling": headers.get("social media scheduling"),
            "social_scheduling_due_date": headers.get(
                "due date for social media scheduling"
            ),
            "social_scheduling_issue": headers.get("delay in scheduling issue"),
            "sale_new_collection": headers.get("sale | new collection"),
            "pre_hype": headers.get("pre-hype"),
            "sale_stories": headers.get("sale stories"),
            "sale_grid": headers.get("sale grid"),
            "sale_banner": headers.get("sale banner"),
            "dec_25_stories": headers.get("25 dec stories"),
            "new_year_stories": headers.get("new year stories"),
            "christmas_stories": headers.get("christmas stories"),
        }
        tasks = []
        brand_rows = []
        events_by_key: dict[str, dict[str, object]] = {}
        skipped_event_notes = []
        for row_number, row in enumerate(rows, start=2):
            if row_number > 5000:
                break
            brand_value = row[brand_index] if brand_index < len(row) else None
            brand_name = str(brand_value or "").strip()
            if not brand_name:
                continue
            brand_row: dict[str, object] = {"brand_name": brand_name}
            for field, column in brand_fields.items():
                value = row[column] if column is not None and column < len(row) else None
                brand_row[field] = _spreadsheet_text(value)
            for field in (
                "graphics_till_date",
                "planning_till_date",
                "planning_due_date",
                "graphics_due_date",
                "social_scheduling_due_date",
                "social_media_scheduling",
            ):
                brand_row[f"{field}_iso"] = _spreadsheet_date(brand_row[field])
            brand_row["status"] = (
                _spreadsheet_text(row[status_index])
                if status_index is not None and status_index < len(row)
                else ""
            )
            brand_rows.append(brand_row)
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
            "brands": brand_rows,
            "events": list(events_by_key.values()),
            "skipped_event_notes": skipped_event_notes,
        }
    finally:
        workbook.close()
