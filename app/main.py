"""FastAPI app — AI Chief of Staff MVP."""

from __future__ import annotations

from email.message import EmailMessage
import hashlib
import hmac
import base64
import json
import logging
from pathlib import Path
import re
import sqlite3
import smtplib
import ssl
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
import secrets
from typing import Any, MutableMapping, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from app import attendance, auth, db
from app.brand_import import merge_drive_context, normalize_import_items
from app.config import settings


STATIC = Path(__file__).parent / "static"
BRAND_UPLOADS = Path(settings.data_dir) / "brand_logos"
BRAND_UPLOADS.mkdir(parents=True, exist_ok=True)
PROFILE_UPLOADS = Path(settings.data_dir) / "profile_photos"
PROFILE_UPLOADS.mkdir(parents=True, exist_ok=True)
MAX_BRAND_LOGO_BYTES = 4 * 1024 * 1024
MAX_PROFILE_PHOTO_BYTES = 4 * 1024 * 1024
BRAND_MANUAL_DOCUMENT_ID = "171Gh2J5JFxVk0Wk6MSV-IM7VRCRgEHlBUEIhaOLKk6U"
BRAND_MANUAL_SOURCE_URL = (
    "https://docs.google.com/document/d/"
    f"{BRAND_MANUAL_DOCUMENT_ID}/edit"
)


class _WebhookTokenLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "uvicorn.access" and isinstance(record.args, tuple):
            args = list(record.args)
            if len(args) > 2 and isinstance(args[2], str):
                args[2] = re.sub(
                    r"([?&]token=)[^& ]+", r"\1[redacted]", args[2]
                )
                record.args = tuple(args)
        return True


logging.getLogger("uvicorn.access").addFilter(_WebhookTokenLogFilter())

app = FastAPI(
    title="The Social Links",
    version="0.1.0",
)
_task_reminder_scheduler_thread: Optional[threading.Thread] = None
_task_reminder_scheduler_stop = threading.Event()
_task_reminder_scheduler_lock = threading.Lock()
SLACK_NOTIFICATION_SYNC_INTERVAL_SECONDS = 300
_international_days_refresh_lock = threading.Lock()
_international_days_last_refresh_date: Optional[date] = None
INTERNATIONAL_DAYS_TIMEZONE = ZoneInfo("Asia/Karachi")


def _google():
    from app.integrations import google_services as google

    return google


def _cos_chat(
    message: str,
    history: list[dict[str, str]],
    user_id: Optional[str] = None,
    persist: bool = True,
):
    from app.agent import chat as cos_chat

    return cos_chat(message, history, user_id=user_id, persist=persist)


class AuthGateMiddleware:
    """Pure ASGI gate — avoids BaseHTTPMiddleware recursion under a2wsgi/Passenger."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        path = request.url.path

        if auth.is_public_path(path):
            await self.app(scope, receive, send)
            return

        user = auth.current_user(request)

        if not user:
            response = auth.unauthorized_response(request)
            await response(scope, receive, send)
            return

        request.state.user = user
        await self.app(scope, receive, send)


# Order: last added runs first. Session must wrap Auth so request.session exists.
app.add_middleware(AuthGateMiddleware)


class _StaticCacheMiddleware:
    """Long-cache static assets (they are versioned via ?v= query strings)."""

    _IMMUTABLE = ("/static/", "/public/")

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        cacheable = path.startswith(self._IMMUTABLE)

        async def send_with_cache(message: MutableMapping[str, Any]) -> None:
            if cacheable and message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"cache-control", b"public, max-age=86400"))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_cache)


app.add_middleware(_StaticCacheMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.auth_secret,
    session_cookie="cos_session",
    max_age=max(
        3600,
        settings.auth_session_hours * 3600,
    ),
    same_site="lax",
    https_only=settings.auth_cookie_secure,
)


@app.on_event("startup")
def startup() -> None:
    db.init_db()
    from app.integrations.web_push import ensure_web_push_configuration

    ensure_web_push_configuration()

    if settings.auth_username and settings.auth_password:
        created = db.ensure_bootstrap_admin(
            settings.auth_username,
            settings.auth_password,
            auth.hash_password,
        )

        if created:
            print(
                f"[auth] Bootstrap super_admin created: "
                f"{created['username']}"
            )

    elif db.count_users() == 0:
        print(
            "[auth] WARNING: No users in DB and AUTH_PASSWORD is empty. "
            "Set AUTH_USERNAME / AUTH_PASSWORD in .env and restart."
        )

    # Ensure legacy users have a role
    for u in db.list_users(include_inactive=True):
        if not u.get("role"):
            db.update_user(
                u["id"],
                role="super_admin",
            )
            print(
                f"[auth] Promoted legacy user to super_admin: "
                f"{u['username']}"
            )

    if settings.seed_demo:
        db.seed_demo_data()

    db.seed_ncc_brand_portfolio()
    global _task_reminder_scheduler_thread
    with _task_reminder_scheduler_lock:
        if (
            _task_reminder_scheduler_thread is None
            or not _task_reminder_scheduler_thread.is_alive()
        ):
            _task_reminder_scheduler_stop.clear()
            _task_reminder_scheduler_thread = threading.Thread(
                target=_run_task_reminder_scheduler,
                name="tsl-reminder-scheduler",
                daemon=True,
            )
            _task_reminder_scheduler_thread.start()


def _run_task_reminder_scheduler() -> None:
    last_slack_sync_at = 0.0
    while not _task_reminder_scheduler_stop.is_set():
        try:
            db.process_task_reminders()
        except Exception:
            logging.getLogger(__name__).exception("Task reminder scheduler pass failed")
        try:
            db.process_international_day_reminders()
        except Exception:
            logging.getLogger(__name__).exception(
                "International day reminder scheduler pass failed"
            )
        if time.monotonic() - last_slack_sync_at >= SLACK_NOTIFICATION_SYNC_INTERVAL_SECONDS:
            last_slack_sync_at = time.monotonic()
            try:
                for slack_user_id in db.list_slack_user_ids():
                    try:
                        _sync_slack_notifications(slack_user_id)
                    except Exception:
                        logging.getLogger(__name__).exception(
                            "Slack notification sync failed user_id=%s", slack_user_id
                        )
            except Exception:
                logging.getLogger(__name__).exception("Slack notification sync pass failed")
        try:
            from app.integrations.web_push import process_web_push_outbox

            process_web_push_outbox()
        except Exception:
            logging.getLogger(__name__).exception("Web Push delivery pass failed")
        _maybe_refresh_international_days()
        _task_reminder_scheduler_stop.wait(60)


def _fetch_international_day_sources(today: date) -> list[dict[str, str]]:
    from app.integrations.popular_observances import (
        fetch_upcoming_observances as fetch_popular_observances,
    )
    from app.integrations.un_observances import (
        fetch_upcoming_observances as fetch_un_observances,
    )

    events: dict[str, dict[str, str]] = {}
    failures: list[str] = []
    for source_name, fetch in (
        ("Days Of The Year", fetch_popular_observances),
        ("United Nations", fetch_un_observances),
    ):
        try:
            for item in fetch(today=today):
                events[item["source_key"]] = item
        except RuntimeError as exc:
            failures.append(f"{source_name}: {exc}")
            logging.getLogger(__name__).warning(
                "International day source refresh failed source=%s error=%s",
                source_name,
                exc,
            )
    if not events:
        raise RuntimeError("; ".join(failures) or "No events were returned by the sources.")
    return sorted(
        events.values(),
        key=lambda item: (item["event_date"], item["title"].casefold()),
    )


def _maybe_refresh_international_days() -> None:
    global _international_days_last_refresh_date
    today = datetime.now(INTERNATIONAL_DAYS_TIMEZONE).date()
    with _international_days_refresh_lock:
        if _international_days_last_refresh_date == today:
            return
        _international_days_last_refresh_date = today
    try:
        items = _fetch_international_day_sources(today)
        db.upsert_international_day_sources(items)
    except (RuntimeError, sqlite3.Error):
        logging.getLogger(__name__).exception(
            "Automatic international day refresh failed; retaining stored events"
        )


def _mark_international_days_refreshed() -> None:
    global _international_days_last_refresh_date
    with _international_days_refresh_lock:
        _international_days_last_refresh_date = datetime.now(
            INTERNATIONAL_DAYS_TIMEZONE
        ).date()


@app.on_event("shutdown")
def shutdown_task_reminder_scheduler() -> None:
    global _task_reminder_scheduler_thread
    _task_reminder_scheduler_stop.set()
    thread = _task_reminder_scheduler_thread
    if thread and thread is not threading.current_thread():
        thread.join(timeout=2)
    if thread and not thread.is_alive():
        _task_reminder_scheduler_thread = None


# ── Schemas ─────────────────────────────────────────────────


class ChatIn(BaseModel):
    message: str
    history: list[dict[str, str]] = Field(
        default_factory=list
    )


class BusinessIn(BaseModel):
    name: str
    description: str = ""
    context_md: str = ""
    slug: Optional[str] = None
    status: str = "active"


class BusinessPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=160)
    description: Optional[str] = Field(default=None, max_length=2000)


class MasterPlanRowIn(BaseModel):
    brand_name: str = Field(min_length=1, max_length=160)
    graphics_checked_by: str = Field(default="", max_length=120)
    sale_status: str = Field(default="", max_length=120)
    graphics_till_date_iso: str = Field(default="", max_length=10)
    planning_till_date_iso: str = Field(default="", max_length=10)
    status: str = Field(default="", max_length=120)
    planning_due_date_iso: str = Field(default="", max_length=10)
    planning_date_request: str = Field(default="", max_length=500)
    planning_request_status: str = Field(default="", max_length=120)
    graphics_due_date_iso: str = Field(default="", max_length=10)
    graphics_request_status: str = Field(default="", max_length=120)
    social_scheduling_due_date_iso: str = Field(default="", max_length=10)
    social_scheduling_issue: str = Field(default="", max_length=500)
    due_date_change_reason: str = Field(default="", max_length=1000)


class MasterPlanDeleteIn(BaseModel):
    brand_name: str = Field(min_length=1, max_length=160)


class DueDateChangeRequestIn(BaseModel):
    brand_name: str = Field(min_length=1, max_length=160)
    field_name: str = Field(min_length=1, max_length=80)
    new_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    reason: str = Field(min_length=1, max_length=1000)


class PublishingSheetConflictResolveIn(BaseModel):
    choice: str = Field(pattern=r"^(dashboard|sheet)$")


class WorkflowDecisionIn(BaseModel):
    action: str = Field(pattern=r"^(approve|reject)$")
    reason: str = Field(default="", max_length=2000)


class VerbalTaskRequestIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(min_length=1, max_length=5000)
    business_id: str = Field(min_length=1)
    department_id: str = Field(min_length=1)
    verbally_assigned_by: str = Field(min_length=1, max_length=160)
    intended_assignee_id: str = Field(min_length=1)
    received_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    due_date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    priority: str = "P2"
    notes: str = Field(default="", max_length=2000)


class InternationalDayIn(BaseModel):
    title: str = Field(min_length=1, max_length=180)
    event_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    category: str = Field(default="Observance", max_length=80)
    description: str = Field(default="", max_length=5000)
    source_url: str = Field(default="", max_length=1000)
    business_ids: list[str] = Field(default_factory=list, max_length=100)
    plan_brand_names: list[str] = Field(default_factory=list, max_length=200)
    campaign_event_ids: list[str] = Field(default_factory=list, max_length=100)
    task_ids: list[str] = Field(default_factory=list, max_length=200)


class BrandStarIn(BaseModel):
    starred: bool


class AttendanceHeartbeatIn(BaseModel):
    request_id: str = Field(default_factory=lambda: uuid.uuid4().hex, min_length=16, max_length=64)


class AttendancePolicyIn(BaseModel):
    timezone: str = Field(min_length=1, max_length=80)
    heartbeat_interval_seconds: int = Field(ge=15, le=300)
    inactivity_timeout_seconds: int = Field(ge=16, le=900)
    work_start: str = Field(pattern=r"^\d{2}:\d{2}$")
    work_end: str = Field(pattern=r"^\d{2}:\d{2}$")
    late_grace_minutes: int = Field(ge=0, le=240)
    overtime_enabled: bool
    overtime_grace_minutes: int = Field(ge=0, le=480)
    working_days: list[int] = Field(min_length=1, max_length=7)
    allowed_half_leaves: int = Field(default=1, ge=0, le=31)
    allowed_days_off: int = Field(default=2, ge=0, le=31)
    allowed_late_checkins: int = Field(default=3, ge=0, le=31)
    allowed_early_offs: int = Field(default=3, ge=0, le=31)


class AttendanceLeaveIn(BaseModel):
    user_id: str = Field(min_length=1)
    leave_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    leave_type: str = Field(pattern=r"^(half|full)$")
    reason: str = Field(default="", max_length=500)


class AttendanceCorrectionIn(BaseModel):
    delta_seconds: int = Field(ge=-86400, le=86400)
    reason: str = Field(min_length=1, max_length=500)


class AttendanceResolutionIn(BaseModel):
    resolution_note: str = Field(min_length=1, max_length=500)


BRAND_LINK_KINDS = {"website", "instagram", "facebook", "tiktok", "youtube", "linkedin", "x", "shop", "drive", "other"}


class BrandLinkIn(BaseModel):
    kind: str = "website"
    label: str = Field(default="", max_length=80)
    url: str = Field(min_length=3, max_length=500)


class BrandSopIn(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(default="", max_length=20000)
    url: str = Field(default="", max_length=500)


class BrandSopPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=160)
    content: Optional[str] = Field(default=None, max_length=20000)
    url: Optional[str] = Field(default=None, max_length=500)


class BrandSopChecklistItemIn(BaseModel):
    title: str = Field(min_length=1, max_length=240)


class BrandSopChecklistItemPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=240)
    completed: Optional[bool] = None
    position: Optional[int] = Field(default=None, ge=0)


class WorkspaceEventIn(BaseModel):
    business_id: Optional[str] = None
    business_ids: list[str] = Field(default_factory=list)
    plan_brand_names: Optional[list[str]] = Field(default=None, max_length=200)
    title: str = Field(min_length=1, max_length=180)
    event_type: str = Field(default="event", max_length=40)
    starts_at: datetime
    ends_at: Optional[datetime] = None
    notes: str = Field(default="", max_length=2000)


class BrandImportIn(BaseModel):
    """Bulk-create businesses from structured items or a multi-brand markdown pack."""

    items: Optional[list[dict[str, Any]]] = None
    markdown: Optional[str] = None
    skip_existing_names: bool = True


class TaskIn(BaseModel):
    business_id: Optional[str] = None
    title: str = Field(min_length=1, max_length=300)
    approver_name: str = Field(default="", max_length=160)
    category: str = "other"
    owner: str = "me"
    priority: str = "P2"
    deadline: Optional[str] = None
    due_at: Optional[str] = None
    status: str = "open"
    next_follow_up: Optional[str] = None
    waiting_on: str = ""
    notes: str = ""
    description: Optional[str] = None
    source: str = "manual"
    department_id: Optional[str] = None
    assignee_ids: list[str] = Field(default_factory=list)
    checklist: list[dict[str, Any]] = Field(default_factory=list)
    links: list[dict[str, Any]] = Field(default_factory=list)
    requires_approval: bool = False
    approver_user_id: Optional[str] = None
    creatives_required: int = Field(default=0, ge=0, le=10000)


class TaskPatch(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    category: Optional[str] = None
    owner: Optional[str] = None
    priority: Optional[str] = None
    deadline: Optional[str] = None
    due_at: Optional[str] = None
    deadline_change_reason: str = Field(default="", max_length=1000)
    status: Optional[str] = None
    next_follow_up: Optional[str] = None
    waiting_on: Optional[str] = None
    notes: Optional[str] = None
    description: Optional[str] = None
    department_id: Optional[str] = None
    assignee_ids: Optional[list[str]] = None
    checklist: Optional[list[dict[str, Any]]] = None
    links: Optional[list[dict[str, Any]]] = None
    requires_approval: Optional[bool] = None
    approver_user_id: Optional[str] = None
    creatives_required: Optional[int] = Field(default=None, ge=0, le=10000)
    creatives_created: Optional[int] = Field(default=None, ge=0, le=10000)


class DepartmentIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = ""
    color: str = Field(default="#6366f1", pattern=r"^#[0-9a-fA-F]{6}$")
    icon: str = Field(default="", max_length=8)


class DepartmentPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    description: Optional[str] = None
    color: Optional[str] = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    icon: Optional[str] = Field(default=None, max_length=8)
    sort_order: Optional[int] = None
    status: Optional[str] = None


class DepartmentMemberIn(BaseModel):
    user_id: str


class DepartmentLeadIn(BaseModel):
    user_id: Optional[str] = None


class TaskCommentIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000)


class AnnouncementIn(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    content: str = Field(default="", max_length=20000)
    importance: str = Field(default="normal", pattern=r"^(normal|important|critical)$")
    audience: str = Field(default="all", pattern=r"^(all|leads|departments|users)$")
    department_ids: list[str] = Field(default_factory=list)
    user_ids: list[str] = Field(default_factory=list)
    attachment_url: str = Field(default="", max_length=2000)
    publish_at: Optional[str] = None
    expires_at: Optional[str] = None
    pinned: bool = False


class NotificationSoundIn(BaseModel):
    enabled: bool


class WebPushKeysIn(BaseModel):
    p256dh: str = Field(min_length=1, max_length=256)
    auth: str = Field(min_length=1, max_length=128)


class WebPushSubscriptionIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=4096)
    keys: WebPushKeysIn


class WebPushUnsubscribeIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=4096)


class TaskReminderSettingsIn(BaseModel):
    interval_minutes: int = Field(ge=5, le=1440)


class GoogleSheetSettingsIn(BaseModel):
    spreadsheet_url: str = Field(min_length=1, max_length=500)


class ApprovalDecision(BaseModel):
    approved: Optional[bool] = None
    action: Optional[str] = None
    reason: str = Field(default="", max_length=2000)


class TaskTriageDecision(BaseModel):
    action: str = Field(pattern=r"^(approve|reject)$")
    comment: str = Field(default="", max_length=2000)


class LoginIn(BaseModel):
    username: str
    password: str


class RegistrationIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=256)


class AuthEmailIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class AuthTokenIn(BaseModel):
    token: str = Field(min_length=32, max_length=200)


class PasswordResetIn(AuthTokenIn):
    password: str = Field(min_length=12, max_length=256)


class AuthorizedEmailCreate(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    status: str = Field(default="pending", pattern=r"^(pending|approved|deactivated)$")


class AuthorizedEmailPatch(BaseModel):
    status: str = Field(pattern=r"^(pending|approved|deactivated)$")


class AdminUserCreate(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "operator"


class AdminUserPatch(BaseModel):
    display_name: Optional[str] = None
    role: Optional[str] = None
    status: Optional[str] = None
    password: Optional[str] = None


class ProfilePatch(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=120)
    preferred_name: Optional[str] = Field(default=None, max_length=80)
    designation: Optional[str] = Field(default=None, max_length=120)
    timezone: Optional[str] = Field(default=None, max_length=64)


# ── Auth ────────────────────────────────────────────────────


@app.get("/login")
def login_page(request: Request):
    if auth.current_user(request):
        return RedirectResponse(
            "/",
            status_code=303,
        )

    return FileResponse(
        STATIC / "login.html"
    )


@app.post("/api/auth/login")
def api_login(
    request: Request,
    body: LoginIn,
) -> dict[str, Any]:
    login_started = time.perf_counter()
    lookup_started = time.perf_counter()
    user = db.get_user_by_username(
        body.username
    )
    lookup_ms = (time.perf_counter() - lookup_started) * 1000

    if user and user.get("status") == "pending_verification":
        raise HTTPException(403, "Verify your email address before signing in.")
    if not user or user.get("status") != "active":
        _log_slow_login(login_started, lookup_ms, 0)
        raise HTTPException(
            401,
            "Invalid username or password",
        )

    verification_started = time.perf_counter()
    password_valid = auth.verify_password(
        body.password,
        user["password_hash"],
    )
    password_ms = (time.perf_counter() - verification_started) * 1000
    if not password_valid:
        _log_slow_login(login_started, lookup_ms, password_ms)
        raise HTTPException(
            401,
            "Invalid username or password",
        )

    if user.get("email") and (
        not user.get("email_verified")
        or not db.is_email_authorized(str(user["email"]))
    ):
        raise HTTPException(
            403,
            "This account needs an approved, verified company email address.",
        )

    # Backfill role for older rows
    if not user.get("role"):
        user = (
            db.update_user(
                user["id"],
                role="super_admin",
            )
            or user
        )

    auth.login_user(
        request,
        user,
    )
    _log_slow_login(login_started, lookup_ms, password_ms)

    return {
        "ok": True,
        "user": auth.public_user(user),
    }


def _clean_auth_email(value: str) -> str:
    email = value.strip().casefold()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "Enter a valid company email address.")
    return email


def _email_action_link(request: Request, path: str, token: str) -> str:
    base_url = settings.public_base_url.rstrip("/")
    if not base_url:
        raise RuntimeError("Set PUBLIC_BASE_URL to send secure account links.")
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError("PUBLIC_BASE_URL must use HTTPS.")
    return f"{base_url}/login?{path}={token}"


def _send_account_email(recipient: str, subject: str, action_url: str, action: str) -> None:
    if not settings.email_smtp_host or not settings.email_smtp_from:
        raise RuntimeError("Email delivery is not configured. Contact your Super Admin.")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = settings.email_smtp_from
    message["To"] = recipient
    message.set_content(
        f"Use the secure link below to {action}. The link expires in one hour.\n\n"
        f"{action_url}\n\nIf you did not request this, you can ignore this message."
    )
    try:
        if settings.email_smtp_ssl:
            with smtplib.SMTP_SSL(
                settings.email_smtp_host,
                settings.email_smtp_port,
                timeout=20,
                context=ssl.create_default_context(),
            ) as smtp:
                if settings.email_smtp_username:
                    smtp.login(settings.email_smtp_username, settings.email_smtp_password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(
                settings.email_smtp_host,
                settings.email_smtp_port,
                timeout=20,
            ) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                if settings.email_smtp_username:
                    smtp.login(settings.email_smtp_username, settings.email_smtp_password)
                smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        logging.getLogger(__name__).error("Account email delivery failed: %s", type(exc).__name__)
        raise RuntimeError("The account email could not be sent. Try again later.") from exc


def _issue_auth_email_token(user_id: str, purpose: str) -> str:
    raw_token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
    expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(
        microsecond=0
    ).isoformat().replace("+00:00", "Z")
    db.create_auth_email_token(user_id, digest, purpose, expires_at)
    return raw_token


@app.post("/api/auth/register")
def register_account(request: Request, body: RegistrationIn) -> dict[str, Any]:
    email = _clean_auth_email(body.email)
    if not db.is_email_authorized(email):
        raise HTTPException(
            403,
            "Access is restricted to approved company accounts. Contact your Super Admin to authorize this email.",
        )
    try:
        user = db.create_registered_user(
            email,
            body.name.strip(),
            auth.hash_password(body.password),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    token = _issue_auth_email_token(str(user["id"]), "verify_email")
    try:
        link = _email_action_link(request, "verify", token)
        _send_account_email(
            email,
            "Verify your TSL workspace account",
            link,
            "verify your email address",
        )
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    return {"ok": True, "message": "Check your email for a verification link."}


@app.post("/api/auth/verify-email")
def verify_account_email(body: AuthTokenIn) -> dict[str, Any]:
    digest = hashlib.sha256(body.token.encode("ascii", errors="ignore")).hexdigest()
    user = db.consume_email_verification_token(digest)
    if not user:
        raise HTTPException(400, "This verification link is invalid, expired, or no longer authorized.")
    return {"ok": True, "message": "Email verified. You can now sign in."}


@app.post("/api/auth/resend-verification")
def resend_account_verification(request: Request, body: AuthEmailIn) -> dict[str, Any]:
    email = _clean_auth_email(body.email)
    user = db.get_user_by_username(email)
    if user and user.get("status") == "pending_verification" and db.is_email_authorized(email):
        token = _issue_auth_email_token(str(user["id"]), "verify_email")
        try:
            link = _email_action_link(request, "verify", token)
            _send_account_email(
                email,
                "Verify your TSL workspace account",
                link,
                "verify your email address",
            )
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
    return {"ok": True, "message": "If this email has a pending approved signup, a verification link has been sent."}


@app.post("/api/auth/forgot-password")
def request_password_reset(request: Request, body: AuthEmailIn) -> dict[str, Any]:
    email = _clean_auth_email(body.email)
    user = db.get_user_for_password_reset(email)
    if user:
        token = _issue_auth_email_token(str(user["id"]), "password_reset")
        try:
            link = _email_action_link(request, "reset", token)
            _send_account_email(
                email,
                "Reset your TSL workspace password",
                link,
                "reset your password",
            )
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
    return {"ok": True, "message": "If an active account uses that approved email, a password reset link has been sent."}


@app.post("/api/auth/reset-password")
def reset_account_password(body: PasswordResetIn) -> dict[str, Any]:
    digest = hashlib.sha256(body.token.encode("ascii", errors="ignore")).hexdigest()
    user = db.reset_password_with_email_token(digest, auth.hash_password(body.password))
    if not user:
        raise HTTPException(400, "This reset link is invalid, expired, or no longer authorized.")
    return {"ok": True, "message": "Password updated. You can now sign in."}


def _log_slow_login(started_at: float, lookup_ms: float, password_ms: float) -> None:
    elapsed_ms = (time.perf_counter() - started_at) * 1000
    if elapsed_ms >= 2000:
        logging.getLogger(__name__).warning(
            "Slow login request elapsed_ms=%.0f user_lookup_ms=%.0f "
            "password_check_ms=%.0f",
            elapsed_ms,
            lookup_ms,
            password_ms,
        )


@app.post("/api/auth/logout")
def api_logout(
    request: Request,
) -> dict[str, Any]:
    auth.logout_user(request)

    return {
        "ok": True
    }


@app.get("/api/auth/me")
def api_me(
    request: Request,
) -> dict[str, Any]:
    user = auth.require_user(request)

    return {
        "user": {
            **auth.public_user(user),
            "department_ids": db.user_department_ids(str(user["id"])),
            "led_department_ids": (led := db.led_department_ids(str(user["id"]))),
            "is_department_lead": bool(led),
        }
    }


@app.patch("/api/auth/profile")
def update_my_profile(request: Request, body: ProfilePatch) -> dict[str, Any]:
    user = auth.require_user(request)
    fields: dict[str, str] = {}
    if body.display_name is not None:
        fields["display_name"] = body.display_name.strip() or str(user["username"])
    if body.preferred_name is not None:
        fields["preferred_name"] = body.preferred_name.strip()
    if body.designation is not None:
        fields["designation"] = body.designation.strip()
    if body.timezone is not None:
        timezone_name = body.timezone.strip()
        try:
            ZoneInfo(timezone_name)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise HTTPException(
                422,
                "timezone must be a valid IANA timezone, such as America/Los_Angeles",
            ) from exc
        fields["timezone"] = timezone_name
    updated = db.update_user(str(user["id"]), **fields)
    if not updated:
        raise HTTPException(404, "User not found")
    return {"user": auth.public_user(updated)}


@app.get("/api/auth/profile/photo/{filename}")
def get_profile_photo(request: Request, filename: str) -> FileResponse:
    auth.require_user(request)
    if not re.fullmatch(r"[A-Za-z0-9_-]+\.(?:png|jpg|webp)", filename):
        raise HTTPException(404, "Profile photo not found.")
    photo_path = Path(settings.data_dir) / "profile_photos" / filename
    if not photo_path.is_file():
        raise HTTPException(404, "Profile photo not found.")
    return FileResponse(photo_path)


@app.post("/api/auth/profile/photo")
async def upload_profile_photo(
    request: Request,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    user = auth.require_user(request)
    data = await file.read(MAX_PROFILE_PHOTO_BYTES + 1)
    if not data:
        raise HTTPException(400, "Choose an image to upload.")
    if len(data) > MAX_PROFILE_PHOTO_BYTES:
        raise HTTPException(413, "Profile photos must be 4 MB or smaller.")
    safe_data, extension = _validated_logo(data, file.content_type or "")
    if extension == "svg":
        raise HTTPException(415, "Profile photos must be PNG, JPEG, or WebP images.")
    filename = f"{user['id']}-{uuid.uuid4().hex}.{extension}"
    uploads = Path(settings.data_dir) / "profile_photos"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / filename).write_bytes(safe_data)
    updated = db.update_user(
        str(user["id"]),
        profile_photo_url=f"/api/auth/profile/photo/{filename}",
    )
    if not updated:
        (uploads / filename).unlink(missing_ok=True)
        raise HTTPException(404, "User not found")
    _remove_stored_profile_photo(user.get("profile_photo_url"))
    return {"user": auth.public_user(updated)}


@app.delete("/api/auth/profile/photo")
def remove_profile_photo(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    updated = db.update_user(str(user["id"]), profile_photo_url="")
    if not updated:
        raise HTTPException(404, "User not found")
    _remove_stored_profile_photo(user.get("profile_photo_url"))
    return {"user": auth.public_user(updated)}


# ── Admin (Phase 2) ─────────────────────────────────────────


@app.get("/admin")
def admin_page(request: Request):
    user = auth.require_user(request)

    if not auth.can_manage_users(user):
        raise HTTPException(
            403,
            "Admin access required",
        )

    return FileResponse(
        STATIC / "admin.html"
    )


def _admin_user_row(
    u: dict[str, Any],
) -> dict[str, Any]:
    tok = db.get_google_token_summary(u["id"]) or {}

    return {
        **auth.public_user(u),
        "department_ids": db.user_department_ids(u["id"]),
        "status": u.get("status"),
        "email": u.get("email") or "",
        "email_verified": bool(u.get("email_verified", True)),
        "created_at": u.get("created_at"),
        "google_connected": bool(tok.get("connected")),
        "google_email": tok.get("email") or "",
        "last_email_pull_at": tok.get(
            "last_email_pull_at"
        ),
        "last_calendar_pull_at": tok.get(
            "last_calendar_pull_at"
        ),
        "last_email_count": tok.get(
            "last_email_count"
        )
        or 0,
        "last_calendar_count": tok.get(
            "last_calendar_count"
        )
        or 0,
    }


@app.get("/api/admin/task-reminder-settings")
def get_task_reminder_settings(request: Request) -> dict[str, int]:
    auth.require_super_admin(request)
    return {"interval_minutes": db.task_reminder_interval_minutes()}


@app.put("/api/admin/task-reminder-settings")
def update_task_reminder_settings(
    request: Request,
    body: TaskReminderSettingsIn,
) -> dict[str, int]:
    actor = auth.require_super_admin(request)
    interval = db.set_task_reminder_interval_minutes(
        body.interval_minutes,
        str(actor["id"]),
    )
    return {"interval_minutes": interval}


@app.get("/api/admin/overview")
def admin_overview(
    request: Request,
) -> dict[str, Any]:
    """Portfolio snapshot for super admin tracking."""

    auth.require_super_admin(request)

    users = [
        _admin_user_row(u)
        for u in db.list_users(
            include_inactive=True
        )
    ]

    brief = db.attention_brief()
    businesses = db.list_businesses(
        active_only=False
    )
    tasks = db.list_tasks(
        open_only=True,
        limit=80,
    )
    approvals = db.list_approvals(
        "pending"
    )

    google_on = sum(
        1
        for u in users
        if u["google_connected"]
    )

    by_role: dict[str, int] = {}

    for u in users:
        r = u.get("role") or "operator"
        by_role[r] = (
            by_role.get(r, 0) + 1
        )

    return {
        "stats": {
            "users_total": len(users),
            "users_active": sum(
                1
                for u in users
                if u.get("status") == "active"
            ),
            "google_connected": google_on,
            "businesses": len(businesses),
            **brief.get("summary", {}),
            "by_role": by_role,
            "by_business": brief.get(
                "by_business",
                {},
            ),
        },
        "users": users,
        "businesses": businesses,
        "tasks": tasks,
        "approvals": approvals,
        "attention": {
            "overdue": brief.get(
                "overdue",
                [],
            )[:15],
            "due_today": brief.get(
                "due_today",
                [],
            )[:15],
            "followups_due": brief.get(
                "followups_due",
                [],
            )[:15],
            "waiting_on": brief.get(
                "waiting_on",
                [],
            )[:15],
            "decisions": brief.get(
                "decisions",
                [],
            )[:15],
        },
        "as_of": brief.get("as_of"),
    }


@app.get("/api/admin/users")
def admin_list_users(
    request: Request,
) -> dict[str, Any]:
    auth.require_super_admin(request)

    rows = db.list_users(
        include_inactive=True
    )

    return {
        "users": [
            _admin_user_row(u)
            for u in rows
        ]
    }


@app.get("/api/admin/authorized-emails")
def admin_list_authorized_emails(request: Request) -> dict[str, Any]:
    auth.require_super_admin(request)
    return {"emails": db.list_authorized_emails()}


@app.post("/api/admin/authorized-emails")
def admin_add_authorized_email(
    request: Request,
    body: AuthorizedEmailCreate,
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    email = _clean_auth_email(body.email)
    try:
        return db.add_authorized_email(email, body.status, str(actor["id"]))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "That email address is already on the authorization list.") from exc


@app.patch("/api/admin/authorized-emails/{email:path}")
def admin_update_authorized_email(
    request: Request,
    email: str,
    body: AuthorizedEmailPatch,
) -> dict[str, Any]:
    auth.require_super_admin(request)
    normalized = _clean_auth_email(email)
    updated = db.update_authorized_email(normalized, body.status)
    if not updated:
        raise HTTPException(404, "Authorized email not found.")
    return updated


@app.delete("/api/admin/authorized-emails/{email:path}")
def admin_delete_authorized_email(request: Request, email: str) -> dict[str, bool]:
    auth.require_super_admin(request)
    normalized = _clean_auth_email(email)
    if not db.delete_authorized_email(normalized):
        raise HTTPException(404, "Authorized email not found.")
    return {"ok": True}


@app.post("/api/admin/users")
def admin_create_user(
    request: Request,
    body: AdminUserCreate,
) -> dict[str, Any]:
    auth.require_super_admin(request)
    raise HTTPException(
        410,
        "Manual account creation is disabled. Authorize the company email and let the employee register.",
    )


@app.patch("/api/admin/users/{user_id}")
def admin_patch_user(
    request: Request,
    user_id: str,
    body: AdminUserPatch,
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)

    target = db.get_user(user_id)

    if not target:
        raise HTTPException(
            404,
            "User not found",
        )

    fields: dict[str, Any] = {}

    if body.display_name is not None:
        fields["display_name"] = (
            body.display_name
        )

    if body.status is not None:
        if body.status not in (
            "active",
            "disabled",
        ):
            raise HTTPException(
                400,
                "status must be active or disabled",
            )

        if (
            target["id"] == actor["id"]
            and body.status == "disabled"
        ):
            raise HTTPException(
                400,
                "Cannot disable your own account",
            )

        fields["status"] = body.status

    if body.role is not None:
        if body.role not in db.USER_ROLES:
            raise HTTPException(
                400,
                "Invalid role",
            )

        if (
            target["id"] == actor["id"]
            and body.role != target.get("role")
        ):
            raise HTTPException(
                400,
                "Cannot change your own role",
            )

        fields["role"] = body.role

    if (
        target.get("role") == "super_admin"
        and target.get("status") == "active"
        and (
            fields.get("role", "super_admin") != "super_admin"
            or fields.get("status", "active") != "active"
        )
        and sum(
            1
            for u in db.list_users(include_inactive=False)
        )
        <= 1
    ):
        raise HTTPException(
            400,
            "At least one active super admin is required",
        )

    if body.password:
        if len(body.password) < 8:
            raise HTTPException(
                400,
                "Password must be at least 8 characters",
            )

        fields["password_hash"] = (
            auth.hash_password(
                body.password
            )
        )

    updated = db.update_user(
        user_id,
        **fields,
    )
    if fields:
        db.notify_super_admins(
            "admin",
            f"User updated: {updated['username']}",
            "A workspace user account was updated.",
            str(actor["id"]),
            target_url="/admin",
        )

    return {
        "user": {
            **auth.public_user(updated),
            "status": updated.get("status"),
        }
    }  # type: ignore


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(request: Request, user_id: str) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        deleted = db.delete_user(user_id, str(actor["id"]))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not deleted:
        raise HTTPException(404, "User not found")
    warning = None
    try:
        _remove_stored_profile_photo(deleted.get("profile_photo_url"))
    except OSError:
        logging.getLogger(__name__).exception(
            "User account deleted but profile photo cleanup failed"
        )
        warning = "The account was deleted, but its profile photo could not be removed."
    return {"ok": True, "username": deleted["username"], "warning": warning}


# ── Core API ────────────────────────────────────────────────


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "ai_configured": bool(
            settings.gemini_api_key
            and not settings.gemini_api_key.startswith(
                "your_"
            )
        ),
        "google": _google().connection_status(),
        "model": settings.gemini_model,
        "auth_users": db.count_users(),
    }


@app.get("/api/brief")
def brief(request: Request) -> dict[str, Any]:
    return db.attention_brief(viewer=auth.require_user(request))


def _visible_business_ids(_user: dict[str, Any]) -> set[str]:
    return {str(row["id"]) for row in db.list_businesses()}


def _require_business_access(user: dict[str, Any], business_id: str) -> dict[str, Any]:
    business = db.get_business(business_id)
    if not business:
        raise HTTPException(404, "Brand not found")
    if auth.is_super_admin(user) or user.get("role") == "admin":
        return business
    if business_id not in _visible_business_ids(user):
        raise HTTPException(404, "Brand not found")
    return business


def _event_task_scope(
    event_id: Optional[str],
    user: dict[str, Any],
) -> Optional[tuple[list[str], str, str]]:
    if not event_id:
        return None
    event = db.get_workspace_event(event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    business_ids = [str(value) for value in event.get("business_ids", [])]
    if not auth.is_super_admin(user) and user.get("role") != "admin":
        visible = _visible_business_ids(user)
        business_ids = [business_id for business_id in business_ids if business_id in visible]
    if not business_ids:
        raise HTTPException(404, "Event not found")
    start_date = str(event["starts_at"])[:10]
    end_date = str(event.get("ends_at") or event["starts_at"])[:10]
    return business_ids, start_date, end_date


def _google_sheet_id(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", value):
        return value
    parsed = urlparse(value)
    if parsed.scheme != "https" or parsed.hostname != "docs.google.com":
        raise HTTPException(
            422,
            "Enter a Google Sheets URL or spreadsheet ID.",
        )
    match = re.fullmatch(
        r"/spreadsheets/d/([A-Za-z0-9_-]{20,})(?:/.*)?",
        parsed.path,
    )
    if not match:
        raise HTTPException(
            422,
            "The URL must point to a Google spreadsheet.",
        )
    return match.group(1)


@app.get("/api/businesses")
def businesses(request: Request) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    visible_businesses = _visible_business_ids(user)
    preferences = {
        item["business_id"]: item for item in db.list_brand_preferences(str(user["id"]))
    }
    return [
        {
            **business,
            "is_starred": bool(preferences.get(business["id"], {}).get("starred")),
            "last_visited_at": preferences.get(business["id"], {}).get("last_visited_at"),
        }
        for business in db.list_businesses()
        if business["id"] in visible_businesses
    ]


@app.post("/api/businesses")
def create_business(
    request: Request,
    body: BusinessIn,
) -> dict[str, Any]:
    auth.require_super_admin(request)
    return db.create_business(
        name=body.name,
        description=body.description,
        context_md=body.context_md,
        slug=body.slug,
        status=body.status,
    )


@app.delete("/api/businesses/{business_id}")
def delete_business(request: Request, business_id: str) -> dict[str, Any]:
    auth.require_super_admin(request)
    business = db.delete_business(business_id)
    if not business:
        raise HTTPException(404, "Brand not found")
    _remove_stored_brand_logo(business.get("logo_url"))
    return {"ok": True, "business_id": business_id, "name": business["name"]}


@app.post("/api/admin/database/compact")
def compact_database(request: Request) -> dict[str, int]:
    auth.require_super_admin(request)
    return db.compact_database()


def _remove_stored_brand_logo(logo_url: Optional[str]) -> None:
    if not logo_url or not logo_url.startswith("/uploads/brands/"):
        return
    filename = Path(logo_url).name
    if filename != logo_url.removeprefix("/uploads/brands/"):
        return
    stored = BRAND_UPLOADS / filename
    if stored.is_file():
        stored.unlink()


def _remove_stored_profile_photo(photo_url: Optional[str]) -> None:
    if not photo_url:
        return
    prefixes = ("/uploads/profiles/", "/api/auth/profile/photo/")
    prefix = next((value for value in prefixes if photo_url.startswith(value)), None)
    if not prefix:
        return
    filename = photo_url.removeprefix(prefix)
    if not filename or Path(filename).name != filename:
        return
    stored = Path(settings.data_dir) / "profile_photos" / filename
    if stored.is_file():
        stored.unlink()


def _validated_logo(data: bytes, content_type: str) -> tuple[bytes, str]:
    media_type = content_type.split(";", 1)[0].strip().lower()
    extensions = {
        "image/png": ("png", lambda value: value.startswith(b"\x89PNG\r\n\x1a\n")),
        "image/jpeg": ("jpg", lambda value: value.startswith(b"\xff\xd8\xff")),
        "image/webp": (
            "webp",
            lambda value: len(value) >= 12 and value[:4] == b"RIFF" and value[8:12] == b"WEBP",
        ),
    }
    if media_type in extensions:
        extension, valid = extensions[media_type]
        if not valid(data):
            raise HTTPException(400, "The uploaded file is not a valid image.")
        return data, extension

    if media_type != "image/svg+xml":
        raise HTTPException(415, "Upload a PNG, JPEG, WebP, or SVG image.")
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise HTTPException(400, "SVG files with document types or entities are not supported.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise HTTPException(400, "The uploaded SVG could not be parsed.") from exc
    if root.tag.rsplit("}", 1)[-1].lower() != "svg":
        raise HTTPException(400, "The uploaded file is not an SVG image.")

    allowed_tags = {
        "svg", "g", "path", "rect", "circle", "ellipse", "line",
        "polyline", "polygon", "defs", "linearGradient", "radialGradient",
        "stop", "clipPath", "mask", "title", "desc",
    }
    for parent in root.iter():
        for child in list(parent):
            if child.tag.rsplit("}", 1)[-1] not in allowed_tags:
                parent.remove(child)
        for attribute in list(parent.attrib):
            local_attribute = attribute.rsplit("}", 1)[-1].lower()
            value = parent.attrib[attribute].strip()
            if local_attribute.startswith("on"):
                del parent.attrib[attribute]
            elif local_attribute in {"href", "src"} and not value.startswith("#"):
                del parent.attrib[attribute]
            elif local_attribute == "style" and (
                "@import" in value.lower()
                or re.search(r"url\((?!\s*#)", value, flags=re.IGNORECASE)
            ):
                del parent.attrib[attribute]
    return ET.tostring(root, encoding="utf-8", xml_declaration=True), "svg"


@app.post("/api/businesses/{business_id}/logo")
async def upload_business_logo(
    request: Request,
    business_id: str,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    auth.require_super_admin(request)
    business = db.get_business(business_id)
    if not business:
        raise HTTPException(404, "Brand not found")
    data = await file.read(MAX_BRAND_LOGO_BYTES + 1)
    if not data:
        raise HTTPException(400, "Choose an image to upload.")
    if len(data) > MAX_BRAND_LOGO_BYTES:
        raise HTTPException(413, "Logo files must be 4 MB or smaller.")
    safe_data, extension = _validated_logo(data, file.content_type or "")
    filename = f"{business_id}-{uuid.uuid4().hex}.{extension}"
    BRAND_UPLOADS.mkdir(parents=True, exist_ok=True)
    (BRAND_UPLOADS / filename).write_bytes(safe_data)
    updated = db.update_business(
        business_id,
        logo_url=f"/uploads/brands/{filename}",
    )
    if not updated:
        (BRAND_UPLOADS / filename).unlink(missing_ok=True)
        raise HTTPException(404, "Brand not found")
    _remove_stored_brand_logo(business.get("logo_url"))
    return updated


@app.delete("/api/businesses/{business_id}/logo")
def remove_business_logo(request: Request, business_id: str) -> dict[str, Any]:
    auth.require_super_admin(request)
    business = db.get_business(business_id)
    if not business:
        raise HTTPException(404, "Brand not found")
    updated = db.update_business(business_id, logo_url="")
    _remove_stored_brand_logo(business.get("logo_url"))
    return updated or {}


@app.put("/api/businesses/{business_id}/star")
def set_business_star(
    request: Request,
    business_id: str,
    body: BrandStarIn,
) -> dict[str, bool]:
    user = auth.require_user(request)
    if not db.get_business(business_id):
        raise HTTPException(404, "Brand not found")
    db.set_brand_starred(str(user["id"]), business_id, body.starred)
    return {"starred": body.starred}


@app.get("/api/businesses/{business_id}/links")
def list_brand_links(request: Request, business_id: str) -> list[dict[str, Any]]:
    _require_business_access(auth.require_user(request), business_id)
    return db.list_brand_links(business_id)


@app.post("/api/businesses/{business_id}/links")
def add_brand_link(request: Request, business_id: str, body: BrandLinkIn) -> dict[str, Any]:
    auth.require_super_admin(request)
    if not db.get_business(business_id):
        raise HTTPException(404, "Brand not found")
    url = body.url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not re.match(r"^https?://[^\s/]+\.[^\s/]+", url, re.I):
        raise HTTPException(422, "Enter a valid link")
    kind = body.kind if body.kind in BRAND_LINK_KINDS else "other"
    return db.add_brand_link(business_id, kind, body.label.strip(), url)


@app.delete("/api/businesses/{business_id}/links/{link_id}")
def delete_brand_link(request: Request, business_id: str, link_id: str) -> dict[str, bool]:
    auth.require_super_admin(request)
    if not db.delete_brand_link(business_id, link_id):
        raise HTTPException(404, "Link not found")
    return {"ok": True}


def _normalize_sop_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    if not re.match(r"^https?://[^\s/]+\.[^\s/]+", url, re.I):
        raise HTTPException(422, "Enter a valid link")
    return url


@app.get("/api/businesses/{business_id}/sops")
def list_brand_sops(request: Request, business_id: str) -> list[dict[str, Any]]:
    _require_business_access(auth.require_user(request), business_id)
    return db.list_brand_sops(business_id)


@app.post("/api/businesses/{business_id}/sops")
def add_brand_sop(request: Request, business_id: str, body: BrandSopIn) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    if not db.get_business(business_id):
        raise HTTPException(404, "Brand not found")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Title is required")
    return db.add_brand_sop(
        business_id,
        title,
        body.content.strip(),
        _normalize_sop_url(body.url),
        created_by=str(actor["id"]),
    )


@app.patch("/api/businesses/{business_id}/sops/{sop_id}")
def update_brand_sop(
    request: Request, business_id: str, sop_id: str, body: BrandSopPatch
) -> dict[str, Any]:
    auth.require_super_admin(request)
    if not db.get_brand_sop(business_id, sop_id):
        raise HTTPException(404, "SOP not found")
    title = body.title.strip() if body.title is not None else None
    if title == "":
        raise HTTPException(422, "Title is required")
    return db.update_brand_sop(
        business_id,
        sop_id,
        title=title,
        content=body.content.strip() if body.content is not None else None,
        url=_normalize_sop_url(body.url) if body.url is not None else None,
    )  # type: ignore[return-value]


@app.delete("/api/businesses/{business_id}/sops/{sop_id}")
def delete_brand_sop(request: Request, business_id: str, sop_id: str) -> dict[str, bool]:
    auth.require_super_admin(request)
    if not db.delete_brand_sop(business_id, sop_id):
        raise HTTPException(404, "SOP not found")
    return {"ok": True}


@app.post("/api/businesses/{business_id}/sops/{sop_id}/checklist")
def add_brand_sop_checklist_item(
    request: Request,
    business_id: str,
    sop_id: str,
    body: BrandSopChecklistItemIn,
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    if not db.get_brand_sop(business_id, sop_id):
        raise HTTPException(404, "SOP not found")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Checklist item is required.")
    item = db.add_brand_sop_checklist_item(
        business_id,
        sop_id,
        title,
        created_by=str(actor["id"]),
    )
    if not item:
        raise HTTPException(404, "SOP not found")
    return item


@app.patch("/api/businesses/{business_id}/sops/{sop_id}/checklist/{item_id}")
def update_brand_sop_checklist_item(
    request: Request,
    business_id: str,
    sop_id: str,
    item_id: str,
    body: BrandSopChecklistItemPatch,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    _require_business_access(actor, business_id)
    title = None
    if body.title is not None:
        auth.require_super_admin(request)
        title = body.title.strip()
        if not title:
            raise HTTPException(422, "Checklist item is required.")
    if body.position is not None:
        auth.require_super_admin(request)
    if title is None and body.completed is None and body.position is None:
        raise HTTPException(422, "Provide an item title, completion state, or position.")
    item = db.update_brand_sop_checklist_item(
        business_id,
        sop_id,
        item_id,
        title=title,
        completed=body.completed,
        position=body.position,
        actor_user_id=str(actor["id"]),
    )
    if not item:
        raise HTTPException(404, "Checklist item not found.")
    return item


@app.delete("/api/businesses/{business_id}/sops/{sop_id}/checklist/{item_id}")
def delete_brand_sop_checklist_item(
    request: Request,
    business_id: str,
    sop_id: str,
    item_id: str,
) -> dict[str, bool]:
    auth.require_super_admin(request)
    if not db.delete_brand_sop_checklist_item(business_id, sop_id, item_id):
        raise HTTPException(404, "Checklist item not found.")
    return {"ok": True}


@app.post("/api/businesses/{business_id}/visit")
def visit_business(request: Request, business_id: str) -> dict[str, bool]:
    user = auth.require_user(request)
    _require_business_access(user, business_id)
    db.record_brand_visit(str(user["id"]), business_id)
    return {"ok": True}


@app.get("/api/events")
def workspace_events(
    request: Request,
    business_id: Optional[str] = None,
    include_past: bool = False,
    include_archived: bool = False,
    limit: int = Query(default=100, ge=1, le=250),
) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    if business_id:
        _require_business_access(user, business_id)
    visible_business_ids = (
        None
        if auth.is_super_admin(user) or user.get("role") == "admin"
        else sorted(_visible_business_ids(user))
    )
    now = None if include_past else datetime.now(timezone.utc).isoformat(timespec="seconds")
    return db.list_workspace_events(
        business_id=business_id,
        business_ids=visible_business_ids,
        from_time=now,
        limit=limit,
        include_archived=include_archived and auth.is_super_admin(user),
    )


@app.post("/api/events")
def create_workspace_event(
    request: Request,
    body: WorkspaceEventIn,
) -> dict[str, Any]:
    user = auth.require_task_manager(request)
    business_ids = list(dict.fromkeys(
        body.business_ids or ([body.business_id] if body.business_id else [])
    ))
    if not business_ids:
        raise HTTPException(422, "Choose at least one participating brand.")
    available_business_ids = {str(item["id"]) for item in db.list_businesses()}
    if not set(business_ids).issubset(available_business_ids):
        raise HTTPException(422, "Choose only existing brands.")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Event title cannot be empty.")
    starts_at = body.starts_at
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    ends_at = body.ends_at
    if ends_at and ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    if ends_at and ends_at < starts_at:
        raise HTTPException(422, "Event end must be on or after its start.")
    return db.create_workspace_event(
        business_id=business_ids[0],
        business_ids=business_ids,
        title=title,
        event_type=body.event_type.strip() or "event",
        starts_at=starts_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        ends_at=ends_at.astimezone(timezone.utc).isoformat(timespec="seconds") if ends_at else None,
        notes=body.notes.strip(),
        created_by=str(user["id"]),
        plan_brand_names=body.plan_brand_names,
    )


@app.get("/api/events/{event_id}")
def get_workspace_event(request: Request, event_id: str) -> dict[str, Any]:
    user = auth.require_user(request)
    event = db.get_workspace_event(event_id)
    if not event:
        raise HTTPException(404, "Event not found")
    visible_businesses = _visible_business_ids(user)
    if not set(event["business_ids"]).intersection(visible_businesses):
        raise HTTPException(404, "Event not found")
    return event


@app.patch("/api/events/{event_id}")
def update_workspace_event(
    request: Request,
    event_id: str,
    body: WorkspaceEventIn,
) -> dict[str, Any]:
    user = auth.require_task_manager(request)
    business_ids = list(dict.fromkeys(
        body.business_ids or ([body.business_id] if body.business_id else [])
    ))
    if not business_ids:
        raise HTTPException(422, "Choose at least one participating brand.")
    available_business_ids = {str(item["id"]) for item in db.list_businesses()}
    if not set(business_ids).issubset(available_business_ids):
        raise HTTPException(422, "Choose only existing brands.")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Event title cannot be empty.")
    starts_at = body.starts_at
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    ends_at = body.ends_at
    if ends_at and ends_at.tzinfo is None:
        ends_at = ends_at.replace(tzinfo=timezone.utc)
    if ends_at and ends_at < starts_at:
        raise HTTPException(422, "Event end must be on or after its start.")
    event = db.update_workspace_event(
        event_id,
        business_ids=business_ids,
        title=title,
        event_type=body.event_type.strip() or "event",
        starts_at=starts_at.astimezone(timezone.utc).isoformat(timespec="seconds"),
        ends_at=ends_at.astimezone(timezone.utc).isoformat(timespec="seconds") if ends_at else None,
        notes=body.notes.strip(),
        updated_by=str(user["id"]),
        plan_brand_names=body.plan_brand_names,
    )
    if not event:
        raise HTTPException(404, "Event not found")
    return event


@app.post("/api/events/{event_id}/archive")
def archive_workspace_event(request: Request, event_id: str) -> dict[str, Any]:
    auth.require_task_manager(request)
    event = db.set_workspace_event_status(event_id, "archived")
    if not event:
        raise HTTPException(404, "Event not found")
    return event


@app.post("/api/events/{event_id}/restore")
def restore_workspace_event(request: Request, event_id: str) -> dict[str, Any]:
    auth.require_super_admin(request)
    event = db.set_workspace_event_status(event_id, "active")
    if not event:
        raise HTTPException(404, "Event not found")
    return event


@app.delete("/api/events/{event_id}")
def delete_workspace_event(request: Request, event_id: str) -> dict[str, bool]:
    auth.require_super_admin(request)
    if not db.delete_workspace_event(event_id):
        raise HTTPException(404, "Event not found")
    return {"ok": True}


@app.get("/api/brand-manual")
def brand_manual(request: Request) -> dict[str, Any]:
    viewer = auth.require_user(request)
    cached = db.get_brand_manual_cache()
    error = ""
    checked_at = str((cached or {}).get("checked_at") or "")
    checked_recently = False
    if checked_at:
        try:
            checked = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=timezone.utc)
            checked_recently = datetime.now(timezone.utc) - checked < timedelta(minutes=5)
        except ValueError:
            checked_recently = False
    if not checked_recently:
        from app.integrations.google_drive import (
            get_google_document_metadata,
            read_google_document_structured,
        )

        actor_id = str((cached or {}).get("synced_by") or viewer["id"])
        try:
            metadata = get_google_document_metadata(
                actor_id, BRAND_MANUAL_DOCUMENT_ID
            )
            if cached and (
                cached.get("modified_time") == metadata.get("modified_time")
                and cached.get("content")
            ):
                db.touch_brand_manual_cache_check()
                cached = db.get_brand_manual_cache()
            else:
                document = read_google_document_structured(
                    actor_id,
                    BRAND_MANUAL_DOCUMENT_ID,
                    metadata=metadata,
                )
                cached = db.save_brand_manual_cache(
                    document_id=BRAND_MANUAL_DOCUMENT_ID,
                    source_url=BRAND_MANUAL_SOURCE_URL,
                    title=document["title"],
                    content=json.dumps(document["blocks"], ensure_ascii=False),
                    synced_by=actor_id,
                    modified_time=document["modified_time"],
                )
        except RuntimeError as exc:
            error = str(exc)
            if cached:
                db.touch_brand_manual_cache_check()
                cached = db.get_brand_manual_cache()
    blocks: list[dict[str, Any]] = []
    cached_content = str((cached or {}).get("content") or "")
    if cached_content:
        try:
            parsed = json.loads(cached_content)
            if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
                blocks = parsed
            else:
                error = error or "The saved Brand Manual content is not in a readable format."
        except json.JSONDecodeError:
            blocks = [
                {"type": "paragraph", "text": paragraph}
                for paragraph in cached_content.split("\n\n")
                if paragraph.strip()
            ]
    return {
        "title": (cached or {}).get("title") or "Brand Manual",
        "source_url": BRAND_MANUAL_SOURCE_URL,
        "synced_at": (cached or {}).get("synced_at"),
        "synced_by": (cached or {}).get("synced_by"),
        "modified_time": (cached or {}).get("modified_time") or "",
        "blocks": blocks,
        "error": error,
    }


@app.get("/api/brand-manual/link")
def brand_manual_link(
    request: Request,
    brand_name: str = Query(min_length=1, max_length=160),
) -> dict[str, str]:
    auth.require_user(request)
    tab = db.get_brand_manual_tab(brand_name)
    url = BRAND_MANUAL_SOURCE_URL
    if tab:
        url = f"{BRAND_MANUAL_SOURCE_URL}?tab=t.{tab['tab_id']}"
    return {"url": url, "tab_name": tab["brand_name"] if tab else ""}


@app.post("/api/brand-manual/sync")
def sync_brand_manual(request: Request) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    from app.integrations.google_drive import (
        read_google_document_structured,
        read_google_document_tabs,
    )

    try:
        tabs_document = read_google_document_tabs(
            str(actor["id"]), BRAND_MANUAL_DOCUMENT_ID
        )
        document = read_google_document_structured(
            str(actor["id"]), BRAND_MANUAL_DOCUMENT_ID
        )
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc
    db.save_brand_manual_tabs(tabs_document["tabs"])
    db.save_brand_manual_cache(
        document_id=BRAND_MANUAL_DOCUMENT_ID,
        source_url=document.get("source_url") or BRAND_MANUAL_SOURCE_URL,
        title=document["title"],
        content=json.dumps(document["blocks"], ensure_ascii=False),
        synced_by=str(actor["id"]),
        modified_time=document["modified_time"],
    )
    return {
        "title": document["title"],
        "tabs_synced": len(tabs_document["tabs"]),
        "blocks_synced": len(document["blocks"]),
    }


def _validate_international_day_links(
    actor: dict[str, Any],
    body: InternationalDayIn,
) -> tuple[list[str], list[str], list[str], list[str]]:
    business_ids = list(dict.fromkeys(body.business_ids))
    campaign_event_ids = list(dict.fromkeys(body.campaign_event_ids))
    task_ids = list(dict.fromkeys(body.task_ids))
    plan_brand_names = list(dict.fromkeys(
        " ".join(name.strip().split()) for name in body.plan_brand_names if name.strip()
    ))
    available_business_ids = {str(item["id"]) for item in db.list_businesses()}
    if not set(business_ids).issubset(available_business_ids):
        raise HTTPException(422, "Choose only existing brands.")
    if not auth.is_super_admin(actor) and not set(business_ids).issubset(_visible_business_ids(actor)):
        raise HTTPException(403, "You can only link brands in your work areas.")
    plan_names = {
        _plan_brand_key(str(row.get("brand_name") or ""))
        for row in [*db.list_master_plan_rows(), *db.list_master_plan_manual_rows()]
        if not row.get("_deleted")
    }
    if any(_plan_brand_key(name) not in plan_names for name in plan_brand_names):
        raise HTTPException(422, "Choose only existing Publishing Plan brands.")
    for event_id in campaign_event_ids:
        event = db.get_workspace_event(event_id)
        if not event:
            raise HTTPException(422, "Choose only existing campaigns or events.")
        if not auth.is_super_admin(actor) and not set(event["business_ids"]).intersection(_visible_business_ids(actor)):
            raise HTTPException(403, "You can only link campaigns in your work areas.")
    for task_id in task_ids:
        _visible_task(actor, task_id)
    return business_ids, plan_brand_names, campaign_event_ids, task_ids


def _international_day_payload(
    actor: dict[str, Any],
    body: InternationalDayIn,
) -> dict[str, Any]:
    try:
        event_date = date.fromisoformat(body.event_date).isoformat()
    except ValueError as exc:
        raise HTTPException(422, "event_date must be a valid YYYY-MM-DD date.") from exc
    title = body.title.strip()
    category = body.category.strip()
    source_url = body.source_url.strip()
    if not category:
        raise HTTPException(422, "Event category cannot be empty.")
    if source_url:
        parsed = urlparse(source_url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise HTTPException(422, "Source links must use https.")
    business_ids, plan_brand_names, campaign_event_ids, task_ids = (
        _validate_international_day_links(actor, body)
    )
    return {
        "title": title,
        "event_date": event_date,
        "category": category,
        "description": body.description.strip(),
        "source_url": source_url,
        "source_name": "Manual",
        "actor_user_id": str(actor["id"]),
        "business_ids": business_ids,
        "plan_brand_names": plan_brand_names,
        "campaign_event_ids": campaign_event_ids,
        "task_ids": task_ids,
    }


@app.get("/api/international-days")
def international_days(
    request: Request,
    include_past: bool = False,
    limit: int = Query(default=250, ge=1, le=500),
) -> list[dict[str, Any]]:
    actor = auth.require_user(request)
    today = datetime.now(INTERNATIONAL_DAYS_TIMEZONE).date()
    days = db.list_international_days(
        from_date=None if include_past else today.isoformat(),
        limit=limit,
    )
    visible_business_ids = (
        set() if auth.is_super_admin(actor) else _visible_business_ids(actor)
    )
    for item in days:
        item["days_remaining"] = (
            date.fromisoformat(item["event_date"]) - today
        ).days
        if not auth.is_super_admin(actor):
            visible_brands = [
                (value, name)
                for value, name in zip(item["business_ids"], item["business_names"])
                if value in visible_business_ids
            ]
            item["business_ids"] = [value for value, _ in visible_brands]
            item["business_names"] = [name for _, name in visible_brands]
            visible_task_ids = []
            for task_id in item["task_ids"]:
                try:
                    _visible_task(actor, task_id)
                    visible_task_ids.append(task_id)
                except HTTPException:
                    continue
            item["task_ids"] = visible_task_ids
            visible_campaign_ids = []
            for event_id in item["campaign_event_ids"]:
                event = db.get_workspace_event(event_id)
                if event and set(event["business_ids"]).intersection(visible_business_ids):
                    visible_campaign_ids.append(event_id)
            item["campaign_event_ids"] = visible_campaign_ids
    return days


@app.post("/api/international-days/sync")
def sync_international_days(request: Request) -> dict[str, Any]:
    auth.require_roles(request, "admin", "super_admin")
    try:
        items = _fetch_international_day_sources(
            datetime.now(INTERNATIONAL_DAYS_TIMEZONE).date()
        )
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from exc
    result = db.upsert_international_day_sources(items)
    _mark_international_days_refreshed()
    return {
        **result,
        "total": len(items),
        "source": "Days Of The Year and United Nations",
    }


@app.post("/api/international-days")
def create_international_day(
    request: Request,
    body: InternationalDayIn,
) -> dict[str, Any]:
    actor = auth.require_roles(request, "admin", "super_admin")
    payload = _international_day_payload(actor, body)
    try:
        day = db.save_international_day(**payload)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return day or {}


@app.patch("/api/international-days/{day_id}")
def update_international_day(
    request: Request,
    day_id: str,
    body: InternationalDayIn,
) -> dict[str, Any]:
    actor = auth.require_roles(request, "admin", "super_admin")
    payload = _international_day_payload(actor, body)
    try:
        day = db.save_international_day(day_id=day_id, **payload)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not day:
        raise HTTPException(404, "Only manually-added international days can be edited.")
    return day


@app.delete("/api/international-days/{day_id}")
def delete_international_day(request: Request, day_id: str) -> dict[str, bool]:
    auth.require_roles(request, "admin", "super_admin")
    if not db.delete_manual_international_day(day_id):
        raise HTTPException(404, "Only manually-added international days can be deleted.")
    return {"ok": True}


@app.get("/api/activity")
def recent_activity(request: Request) -> list[dict[str, Any]]:
    return db.list_recent_activity(viewer=auth.require_user(request))


@app.post("/api/businesses/import")
def import_businesses(
    request: Request,
    body: BrandImportIn,
) -> dict[str, Any]:
    """Create one business per brand brief (markdown headings or JSON items)."""

    auth.require_super_admin(request)
    payloads = normalize_import_items(
        body.items,
        body.markdown,
    )

    if not payloads:
        raise HTTPException(
            400,
            "No brands found. Paste markdown with # Brand headings, or send items[].",
        )

    existing = {
        b["name"].strip().lower()
        for b in db.list_businesses(
            active_only=False
        )
    }

    created: list[dict[str, Any]] = []
    skipped: list[str] = []

    for p in payloads:
        key = p["name"].strip().lower()

        if (
            body.skip_existing_names
            and key in existing
        ):
            skipped.append(p["name"])
            continue

        row = db.create_business(
            name=p["name"],
            description=p.get(
                "description",
                "",
            ),
            context_md=p.get(
                "context_md",
                "",
            ),
            status=p.get("status", "active"),
        )

        created.append(row)
        existing.add(key)

    return {
        "created": created,
        "created_count": len(created),
        "skipped": skipped,
        "parsed_count": len(payloads),
    }


@app.get("/api/businesses/{business_id}")
def get_business(
    request: Request,
    business_id: str,
) -> dict[str, Any]:
    user = auth.require_user(request)
    biz = _require_business_access(user, business_id)

    return {
        "business": biz,
        "notes": db.list_notes(
            business_id=business_id
        ),
        "tasks": db.list_tasks(
            business_id=business_id,
            open_only=True,
            viewer=user,
        ),
        "drive_sync": db.get_google_drive_business_sync(
            str(user["id"]),
            business_id,
        ),
    }


@app.patch("/api/businesses/{business_id}")
def patch_business(
    request: Request,
    business_id: str,
    body: BusinessPatch,
) -> dict[str, Any]:
    auth.require_super_admin(request)
    fields = body.model_dump(exclude_none=True)
    if "name" in fields:
        fields["name"] = fields["name"].strip()
        if not fields["name"]:
            raise HTTPException(422, "Board title cannot be empty")
    updated = db.update_business(business_id, **fields)
    if not updated:
        raise HTTPException(404, "Board not found")
    return updated


TASK_VIEWS = {"mine", "unassigned", "completed", "overdue"}


def _clean_deadline(value: Optional[str], label: str) -> Optional[str]:
    if not value:
        return None
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(422, f"{label} must be an ISO date") from e
    return value.strip()


def _clean_checklist(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(items) > 100:
        raise HTTPException(422, "Checklist is limited to 100 items")
    out = []
    for item in items:
        text = str(item.get("text") or item.get("label") or "").strip()[:300]
        if not text:
            raise HTTPException(422, "Checklist items need text")
        out.append(
            {
                "text": text,
                "done": bool(item.get("done", item.get("checked", False))),
            }
        )
    return out


def _clean_links(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(items) > 50:
        raise HTTPException(422, "Links are limited to 50 items")
    out = []
    for item in items:
        url = str(item.get("url") or "").strip()
        if not re.match(r"^https?://[^\s]+$", url, re.IGNORECASE):
            raise HTTPException(422, "Links and attachments must be http(s) URLs")
        kind = "attachment" if item.get("kind") == "attachment" else "link"
        out.append({"url": url[:2000], "label": str(item.get("label") or url)[:200], "kind": kind})
    return out


def _validate_task_fields(fields: dict[str, Any]) -> None:
    if fields.get("status") is not None and fields["status"] not in db.TASK_STATUSES:
        raise HTTPException(422, "Invalid status")
    if fields.get("priority") is not None and fields["priority"] not in db.PRIORITIES:
        raise HTTPException(422, "Invalid priority")
    for key in ("deadline", "next_follow_up", "due_at"):
        if key in fields:
            fields[key] = _clean_deadline(fields[key], key)
    if fields.get("due_at"):
        try:
            fields["due_at"] = db.normalize_task_due_at(fields["due_at"])
        except ValueError as exc:
            raise HTTPException(422, "due_at must be a valid ISO date or datetime.") from exc
    if fields.get("checklist") is not None:
        fields["checklist"] = _clean_checklist(fields["checklist"])
    if fields.get("links") is not None:
        fields["links"] = _clean_links(fields["links"])


def _check_assignment(department_id: Optional[str], assignee_ids: list[str]) -> list[str]:
    if department_id:
        dept = db.get_department(department_id)
        if not dept or dept["status"] != "active":
            raise HTTPException(400, "Department not found or inactive")
    try:
        return db.validate_task_assignees(department_id, assignee_ids)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


def _is_graphics_task(task_or_fields: dict[str, Any]) -> bool:
    department_id = task_or_fields.get("department_id")
    if not department_id:
        return False
    department = db.get_department(str(department_id))
    name = str(
        (department or {}).get("name")
        or task_or_fields.get("department_name")
        or task_or_fields.get("department_slug")
        or ""
    )
    return "graphic" in name.casefold()


def _general_business_id() -> str:
    biz = db.get_business_by_slug("general")
    if not biz:
        biz = db.create_business("General", description="Tasks not tied to a brand", slug="general")
    return biz["id"]


def _visible_task(user: dict[str, Any], task_id: str) -> dict[str, Any]:
    task = db.get_task(task_id, viewer=user)
    if not task:
        raise HTTPException(404, "Task not found")
    return task


def _visible_notification(user: dict[str, Any], notification_id: str) -> dict[str, Any]:
    notification = db.get_notification(notification_id, str(user["id"]))
    if not notification:
        raise HTTPException(404, "Notification not found")
    if notification.get("task_id"):
        _visible_task(user, str(notification["task_id"]))
    if notification.get("notification_type") == "announcement" and not any(
        str(item["id"]) == str(notification.get("source_id"))
        for item in db.list_announcements(user)
    ):
        raise HTTPException(404, "Notification not found")
    return notification


def _validate_approver(approver_user_id: Optional[str], actor_id: str) -> Optional[dict[str, Any]]:
    if not approver_user_id:
        return None
    approver = db.get_user(approver_user_id)
    if not approver or approver.get("status") != "active":
        raise HTTPException(422, "Choose an active registered approver")
    if str(approver["id"]) == actor_id:
        raise HTTPException(422, "The task creator cannot approve their own task")
    return approver


@app.get("/api/tasks")
def tasks(
    request: Request,
    business_id: Optional[str] = None,
    event_id: Optional[str] = None,
    status: Optional[str] = None,
    open_only: bool = True,
    department_id: Optional[str] = None,
    assignee_id: Optional[str] = None,
    priority: Optional[str] = None,
    search: Optional[str] = None,
    creator_id: Optional[str] = None,
    assigned_from: Optional[str] = None,
    assigned_to: Optional[str] = None,
    due_from: Optional[str] = None,
    due_to: Optional[str] = None,
    acknowledgement: Optional[str] = None,
    overdue: bool = False,
    view: Optional[str] = None,
    limit: int = 300,
) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    if view and view not in TASK_VIEWS:
        raise HTTPException(422, "Invalid view")
    event_scope = _event_task_scope(event_id, user)
    business_ids = None
    if event_scope:
        business_ids, event_start, event_end = event_scope
        due_from = max(value for value in (due_from, event_start) if value)
        due_to = min(value for value in (due_to, event_end) if value)
        if due_from > due_to:
            return []
    return db.list_tasks(
        business_id=business_id,
        business_ids=business_ids,
        status=status,
        open_only=open_only and view != "completed",
        department_id=department_id,
        assignee_id=assignee_id,
        priority=priority,
        search=search,
        creator_id=creator_id,
        assigned_from=assigned_from,
        assigned_to=assigned_to,
        due_from=due_from,
        due_to=due_to,
        acknowledgement=acknowledgement,
        overdue=overdue,
        view=view,
        viewer=user,
        limit=max(1, min(limit, 1000)),
    )


@app.get("/api/tasks/{task_id}/events")
def task_events(request: Request, task_id: str) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    _visible_task(user, task_id)
    return db.list_task_events(task_id, viewer=user)


@app.post("/api/tasks/{task_id}/acknowledge")
def acknowledge_task(request: Request, task_id: str) -> dict[str, Any]:
    user = auth.require_user(request)
    task = _visible_task(user, task_id)
    if task.get("triage_status") == "pending":
        raise HTTPException(409, "This task request is waiting for lead triage")
    if not db.user_is_task_assignee(str(user["id"]), task_id):
        raise HTTPException(403, "Only assignees can acknowledge this task")
    acknowledged = db.acknowledge_task(task_id, str(user["id"]))
    if not acknowledged:
        raise HTTPException(409, "Task is no longer assigned to you")
    if task.get("department_id"):
        department = db.get_department(task["department_id"])
        lead_id = department.get("lead_user_id") if department else None
        if lead_id:
            db.notify_user(
                lead_id,
                "acknowledgement",
                f"Task acknowledged: {task['title']}",
                f"{user.get('display_name') or user['username']} acknowledged the task.",
                str(user["id"]),
                source_id=f"{task_id}:ack:{user['id']}",
                task_id=task_id,
                target_url=f"/?task={task_id}",
            )
    return acknowledged


@app.post("/api/tasks/{task_id}/start")
def start_task(request: Request, task_id: str) -> dict[str, Any]:
    user = auth.require_user(request)
    task = _visible_task(user, task_id)
    if not db.user_is_task_assignee(str(user["id"]), task_id):
        raise HTTPException(403, "Only assignees can start this task")
    if task.get("triage_status") == "pending":
        raise HTTPException(409, "This task request is waiting for lead triage")
    if not task.get("acknowledged"):
        raise HTTPException(409, "Acknowledge the task before starting work")
    updated = db.update_task(task_id, status="in_progress", actor_user_id=str(user["id"]))
    return updated or task


@app.post("/api/tasks/{task_id}/pause")
def pause_task(request: Request, task_id: str) -> dict[str, Any]:
    user = auth.require_user(request)
    task = _visible_task(user, task_id)
    if not db.user_is_task_assignee(str(user["id"]), task_id):
        raise HTTPException(403, "Only assignees can pause this task")
    updated = db.update_task(task_id, status="paused", actor_user_id=str(user["id"]))
    return updated or task


@app.post("/api/tasks/{task_id}/resume")
def resume_task(request: Request, task_id: str) -> dict[str, Any]:
    user = auth.require_user(request)
    task = _visible_task(user, task_id)
    if not db.user_is_task_assignee(str(user["id"]), task_id):
        raise HTTPException(403, "Only assignees can resume this task")
    updated = db.update_task(task_id, status="in_progress", actor_user_id=str(user["id"]))
    return updated or task


@app.get("/api/tasks/{task_id}")
def get_task(request: Request, task_id: str) -> dict[str, Any]:
    user = auth.require_user(request)
    return _visible_task(user, task_id)


@app.delete("/api/tasks/{task_id}")
def delete_task(request: Request, task_id: str) -> dict[str, Any]:
    auth.require_super_admin(request)
    if not db.delete_task(task_id):
        raise HTTPException(404, "Task not found")
    return {"ok": True, "task_id": task_id}


@app.post("/api/tasks")
def create_task(
    request: Request,
    body: TaskIn,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    is_employee_request = actor.get("role") == "operator"
    if not is_employee_request and not auth.can_manage_tasks(actor):
        raise HTTPException(403, "Insufficient role permissions")
    fields = body.model_dump()
    creatives_required = int(fields.pop("creatives_required", 0) or 0)
    approver_name = body.approver_name.strip()
    fields.pop("approver_name")
    requires_approval = bool(fields.pop("requires_approval", False))
    approver_user_id = fields.pop("approver_user_id", None)
    triage_status = "pending" if is_employee_request else "approved"
    if is_employee_request:
        if creatives_required:
            raise HTTPException(403, "Only task managers can set required creative counts")
        if requires_approval or approver_user_id or approver_name:
            raise HTTPException(403, "Only task managers can assign work approvals")
        if not body.department_id or body.department_id not in db.user_department_ids(str(actor["id"])):
            raise HTTPException(403, "Choose one of your departments for this task request")
        if any(user_id != str(actor["id"]) for user_id in body.assignee_ids):
            raise HTTPException(403, "You can only request work for yourself")
        fields["assignee_ids"] = [str(actor["id"])]
        fields["status"] = "open"
    else:
        _validate_approver(approver_user_id, str(actor["id"]))
        if requires_approval and not approver_user_id:
            raise HTTPException(422, "Choose a registered approver when approval is required")
    _validate_task_fields(fields)
    business_id = body.business_id or _general_business_id()
    if not db.get_business(business_id):
        raise HTTPException(400, "Unknown business_id")
    if actor.get("role") == "admin" and business_id not in _visible_business_ids(actor):
        raise HTTPException(403, "You can only create tasks for brands in your work areas")
    fields["business_id"] = business_id
    if actor.get("role") == "admin":
        if not body.department_id:
            raise HTTPException(422, "Choose one of your departments for this task")
        if body.department_id not in db.user_department_ids(str(actor["id"])):
            raise HTTPException(403, "You can only create tasks in your departments")
    if creatives_required and not _is_graphics_task({"department_id": body.department_id}):
        raise HTTPException(422, "Creative targets can only be set for Graphics department tasks")
    requested_assignee_ids = (
        [str(actor["id"])] if is_employee_request else body.assignee_ids
    )
    assignee_ids = _check_assignment(body.department_id, requested_assignee_ids)
    if not fields.get("checklist"):
        raise HTTPException(422, "Add at least one checklist item.")
    fields["assignee_ids"] = assignee_ids
    description = fields.pop("description", None)
    if description is not None and not fields.get("notes"):
        fields["notes"] = description
    fields.pop("owner", None)
    task = db.create_task(
        **fields,
        creatives_required=creatives_required,
        actor_user_id=str(actor["id"]),
        triage_status=triage_status,
    )
    if is_employee_request:
        department = db.get_department(str(body.department_id))
        lead_id = department.get("lead_user_id") if department else None
        if lead_id and str(lead_id) != str(actor["id"]):
            db.notify_user(
                str(lead_id),
                "task_request",
                f"Task request needs review: {task['title']}",
                f"{actor.get('display_name') or actor['username']} requested work for {task.get('business_name') or 'General'}.",
                str(actor["id"]),
                source_id=f"{task['id']}:triage-request",
                task_id=task["id"],
                target_url=f"/?task={task['id']}",
            )
        else:
            reviewer = next(
                (
                    user for user in db.list_users(include_inactive=False)
                    if user["role"] == "super_admin" and user["id"] != str(actor["id"])
                ),
                None,
            )
            if reviewer:
                db.notify_user(
                    str(reviewer["id"]),
                    "task_request",
                    f"Task request needs review: {task['title']}",
                    f"{actor.get('display_name') or actor['username']} requested work for {task.get('business_name') or 'General'}.",
                    str(actor["id"]),
                    source_id=f"{task['id']}:triage-request",
                    task_id=task["id"],
                    target_url=f"/?task={task['id']}",
                )
        return db.get_task(task["id"]) or task
    if requires_approval:
        approval = db.create_approval(
            summary=f"Approval requested for task: {task['title']}",
            action_type="task_approval",
            business_id=business_id,
            task_id=task["id"],
            approver_user_id=approver_user_id,
            actor_user_id=str(actor["id"]),
            previous_status=task["status"],
        )
        db.notify_user(
            approver_user_id,
            "approval",
            f"Approval requested: {task['title']}",
            f"{task.get('business_name') or 'General'} needs your decision.",
            str(actor["id"]),
            source_id=f"{approval['id']}:requested",
            task_id=task["id"],
            target_url=f"/?task={task['id']}",
        )
    elif approver_name:
        reviewer = next(
            (
                user for user in db.list_users(include_inactive=False)
                if user["role"] == "super_admin" and user["id"] != str(actor["id"])
            ),
            None,
        )
        approval = db.create_approval(
            summary=f"Approval requested for task: {task['title']}",
            action_type="task_approval",
            business_id=business_id,
            task_id=task["id"],
            payload={"approver_name": approver_name},
            approver_user_id=str(reviewer["id"]) if reviewer else None,
            actor_user_id=str(actor["id"]),
            previous_status=task["status"],
        )
        if reviewer:
            db.notify_user(
                str(reviewer["id"]),
                "approval",
                f"Approval needed: {approver_name}",
                f"{task['title']} · {task.get('business_name') or 'General'}",
                str(actor["id"]),
                source_id=f"{approval['id']}:requested",
                task_id=task["id"],
                target_url=f"/?task={task['id']}",
            )
    event_type = "review" if task.get("status") == "waiting_on" else "assignment"
    db.notify_task_event(task["id"], event_type, assignee_ids, str(actor["id"]))
    return db.get_task(task["id"]) or task


@app.get("/api/verbal-task-requests")
def verbal_task_requests(
    request: Request,
    status: Optional[str] = None,
) -> list[dict[str, Any]]:
    actor = auth.require_user(request)
    if status not in (None, "", "pending", "approved", "rejected"):
        raise HTTPException(422, "Invalid request status.")
    rows = db.list_verbal_task_requests(status=status or None)
    if auth.is_super_admin(actor):
        return rows
    departments = set(db.user_department_ids(str(actor["id"])))
    departments.update(db.led_department_ids(str(actor["id"])))
    if auth.can_manage_tasks(actor):
        return [row for row in rows if row["department_id"] in departments]
    return [
        row for row in rows
        if row["requested_by"] == str(actor["id"])
        or (
            row["status"] == "pending"
            and row["department_id"] in db.led_department_ids(str(actor["id"]))
        )
    ]


@app.post("/api/verbal-task-requests")
def create_verbal_task_request(
    request: Request,
    body: VerbalTaskRequestIn,
) -> dict[str, Any]:
    actor = auth.require_roles(request, "operator", "admin")
    title = body.title.strip()
    description = body.description.strip()
    verbally_assigned_by = body.verbally_assigned_by.strip()
    if not title or not description or not verbally_assigned_by:
        raise HTTPException(422, "Task title, description, and verbal assigner are required.")
    if body.priority not in db.PRIORITIES:
        raise HTTPException(422, "Choose a valid priority.")
    try:
        received = date.fromisoformat(body.received_date)
        due = date.fromisoformat(body.due_date) if body.due_date else None
    except ValueError as exc:
        raise HTTPException(422, "Received and due dates must be valid YYYY-MM-DD dates.") from exc
    if due and due < received:
        raise HTTPException(422, "Due date cannot be before the received date.")
    if body.department_id not in db.user_department_ids(str(actor["id"])):
        raise HTTPException(403, "Choose one of your departments.")
    department = db.get_department(body.department_id)
    if not department or department["status"] != "active":
        raise HTTPException(422, "Choose an active department.")
    _require_business_access(actor, body.business_id)
    try:
        assignee_ids = _check_assignment(body.department_id, [body.intended_assignee_id])
    except HTTPException as exc:
        raise HTTPException(422, str(exc.detail)) from exc
    if len(assignee_ids) != 1:
        raise HTTPException(422, "Choose an active assignee in this department.")
    department_members = db.list_department_members(body.department_id)
    lead_id = str(department.get("lead_user_id") or "")
    approver = next(
        (
            member
            for member in department_members
            if member["id"] == lead_id
            and member["status"] == "active"
            and member["id"] != str(actor["id"])
        ),
        None,
    )
    if not approver:
        approver = next(
            (
                member
                for member in department_members
                if member["role"] in ("admin", "super_admin")
                and member["status"] == "active"
                and member["id"] != str(actor["id"])
            ),
            None,
        )
    if not approver:
        approver = next(
            (
                user
                for user in db.list_users(include_inactive=False)
                if user["role"] == "super_admin" and user["id"] != str(actor["id"])
            ),
            None,
        )
    if not approver:
        raise HTTPException(
            409,
            "Assign a department lead or manager before submitting this request.",
        )
    result = db.create_verbal_task_request(
        title=title,
        description=description,
        business_id=body.business_id,
        department_id=body.department_id,
        verbally_assigned_by=verbally_assigned_by,
        intended_assignee_id=body.intended_assignee_id,
        received_date=received.isoformat(),
        due_date=due.isoformat() if due else None,
        priority=body.priority,
        notes=body.notes.strip(),
        requested_by=str(actor["id"]),
        assigned_approver_user_id=str(approver["id"]),
    )
    message = (
        f"{actor.get('display_name') or actor['username']} submitted a verbally "
        f"assigned task for {result['intended_assignee_name']}."
    )
    db.notify_user(
        str(approver["id"]),
        "task_request",
        f"Verbal task request needs review: {title}",
        message,
        str(actor["id"]),
        source_id=f"verbal-task-request:{result['id']}:pending",
        target_url="/#requests",
    )
    return result


@app.post("/api/verbal-task-requests/{request_id}/decision")
def decide_verbal_task_request(
    request: Request,
    request_id: str,
    body: WorkflowDecisionIn,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    existing = db.get_verbal_task_request(request_id)
    if not existing:
        raise HTTPException(404, "Verbal task request not found.")
    if str(existing["assigned_approver_user_id"] or "") != str(actor["id"]):
        raise HTTPException(403, "Only the assigned approver can decide this request.")
    if body.action == "reject" and not body.reason.strip():
        raise HTTPException(422, "A reason is required when rejecting a verbal task request.")
    try:
        result = db.decide_verbal_task_request(
            request_id,
            actor_user_id=str(actor["id"]),
            action=body.action,
            reason=body.reason.strip(),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not result:
        raise HTTPException(404, "Verbal task request not found.")
    decision = "approved" if body.action == "approve" else "rejected"
    recipients = {str(result["requested_by"]), str(result["intended_assignee_id"])}
    for recipient_id in recipients - {str(actor["id"])}:
        db.notify_user(
            recipient_id,
            "task_request",
            f"Verbal task request {decision}: {result['title']}",
            body.reason.strip() or "The task request was approved and added to the workspace.",
            str(actor["id"]),
            source_id=f"verbal-task-request:{request_id}:{decision}:{recipient_id}",
            task_id=result.get("task_id"),
            target_url=f"/?task={result['task_id']}" if result.get("task_id") else "/#requests",
        )
    return result


@app.post("/api/tasks/{task_id}/triage")
def triage_task_request(
    request: Request,
    task_id: str,
    body: TaskTriageDecision,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    if not auth.can_manage_tasks(actor):
        raise HTTPException(403, "Only task managers can review task requests")
    task = _visible_task(actor, task_id)
    if (
        not auth.is_super_admin(actor)
        and task.get("department_id") not in db.user_department_ids(str(actor["id"]))
    ):
        raise HTTPException(403, "You can only review requests in your departments")
    if task.get("triage_status") != "pending":
        raise HTTPException(409, "Task request has already been reviewed")
    comment = body.comment.strip()
    if body.action == "reject" and not comment:
        raise HTTPException(422, "Add a reason before rejecting this request")
    try:
        reviewed = db.resolve_task_triage(
            task_id,
            str(actor["id"]),
            action=body.action,
            comment=comment,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not reviewed:
        raise HTTPException(404, "Task not found")
    recipients = set(reviewed.get("assignee_ids", []))
    if reviewed.get("created_by"):
        recipients.add(str(reviewed["created_by"]))
    decision_label = "approved" if body.action == "approve" else "rejected"
    for recipient_id in recipients - {str(actor["id"])}:
        db.notify_user(
            recipient_id,
            "task_request",
            f"Task request {decision_label}: {reviewed['title']}",
            comment or "Your task request is approved and ready to start.",
            str(actor["id"]),
            source_id=f"{task_id}:triage:{reviewed['triage_status']}:{recipient_id}",
            task_id=task_id,
            target_url=f"/?task={task_id}",
        )
    return reviewed


@app.patch("/api/tasks/{task_id}")
def patch_task(
    request: Request,
    task_id: str,
    body: TaskPatch,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    previous = _visible_task(actor, task_id)
    fields = {
        k: v
        for k, v in body.model_dump().items()
        if k in body.model_fields_set and (v is not None or k in ("deadline", "due_at", "next_follow_up", "department_id"))
    }
    deadline_change_reason = str(fields.pop("deadline_change_reason", "") or "").strip()
    graphics_task = _is_graphics_task({
        **previous,
        "department_id": fields.get("department_id", previous.get("department_id")),
    })
    if "creatives_required" in fields:
        if not auth.can_manage_tasks(actor):
            raise HTTPException(403, "Only task managers can set required creative counts")
        if fields["creatives_required"] and not graphics_task:
            raise HTTPException(422, "Creative targets can only be set for Graphics department tasks")
    if "creatives_created" in fields and not graphics_task:
        raise HTTPException(422, "Actual creative counts are only valid for Graphics department tasks")
    if (
        "deadline" in fields
        and fields["deadline"] != previous.get("deadline")
        and not deadline_change_reason
    ):
        raise HTTPException(422, "Explain why the deadline is changing")
    if (
        previous.get("triage_status") == "pending"
        and fields.get("status") not in (None, "open")
    ):
        raise HTTPException(409, "This task request is waiting for lead triage")
    requires_approval = fields.pop("requires_approval", None)
    approver_user_id = fields.pop("approver_user_id", None)
    if requires_approval is False:
        raise HTTPException(422, "Pending approvals cannot be disabled")
    if requires_approval is True or approver_user_id is not None:
        if not auth.can_manage_tasks(actor):
            raise HTTPException(403, "Only task managers can change approval assignment")
        approver = _validate_approver(approver_user_id, str(actor["id"]))
        if requires_approval is True and not approver_user_id:
            raise HTTPException(422, "Choose a registered approver when approval is required")
    _validate_task_fields(fields)
    if (
        graphics_task
        and fields.get("status") == "done"
        and previous.get("status") != "done"
        and "creatives_created" not in fields
    ):
        raise HTTPException(422, "Enter the number of creatives created before completing this task")
    if "creatives_created" in fields:
        fields["creatives_created_by"] = str(actor["id"])
        if fields.get("status", previous.get("status")) == "done":
            fields["creatives_completed_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if (
        fields.get("status") == "done"
        and not auth.can_manage_tasks(actor)
        and db.get_pending_task_approval(task_id)
    ):
        fields["status"] = "pending_approval"
    if not auth.can_manage_tasks(actor):
        if not db.user_is_task_assignee(str(actor["id"]), task_id):
            raise HTTPException(403, "Only assignees can update this task")
        allowed_assignee_fields = {"status", "checklist"}
        if graphics_task:
            allowed_assignee_fields.update(
                {"creatives_created", "creatives_created_by", "creatives_completed_at"}
            )
        if set(fields) - allowed_assignee_fields:
            raise HTTPException(403, "You can only update status, checklist, and creative completion on assigned tasks")
        if "checklist" in fields:
            old = [str(i.get("text")) for i in previous.get("checklist", [])]
            if old != [i["text"] for i in fields["checklist"]]:
                raise HTTPException(403, "You can only tick or untick checklist items")
    else:
        new_dept = fields["department_id"] if "department_id" in fields else previous.get("department_id")
        new_business_id = fields.get("business_id", previous["business_id"])
        if actor.get("role") == "admin":
            allowed_departments = set(db.user_department_ids(str(actor["id"])))
            if previous.get("department_id") not in allowed_departments:
                raise HTTPException(403, "You can only manage tasks in your departments")
            if new_dept not in allowed_departments:
                raise HTTPException(403, "You can only manage tasks in your departments")
        if (
            actor.get("role") == "admin"
            and new_business_id not in _visible_business_ids(actor)
        ):
            raise HTTPException(403, "You can only manage tasks for brands in your work areas")
        if (
            actor.get("role") == "admin"
            and new_dept
            and new_dept not in db.user_department_ids(str(actor["id"]))
        ):
            raise HTTPException(403, "You can only manage tasks in your departments")
        new_ids = fields.get("assignee_ids")
        if new_ids is None and "department_id" in fields:
            new_ids = previous.get("assignee_ids", [])
        if new_ids is not None:
            fields["assignee_ids"] = _check_assignment(new_dept, new_ids)
        fields.pop("owner", None)
    if "checklist" in fields and not fields["checklist"]:
        raise HTTPException(422, "Add at least one checklist item.")
    if fields.get("status") == "done":
        checklist = fields.get("checklist", previous.get("checklist", []))
        if any(not item.get("done", item.get("checked", False)) for item in checklist):
            raise HTTPException(
                422,
                "Complete every checklist item before marking this task completed.",
            )
    updated = db.update_task(
        task_id,
        actor_user_id=str(actor["id"]),
        deadline_change_reason=deadline_change_reason,
        **fields,
    )
    if not updated:
        raise HTTPException(404, "Task not found")

    actor_id = str(actor["id"])
    if previous.get("deadline") != updated.get("deadline"):
        recipients = set(updated.get("assignee_ids", []))
        if updated.get("created_by"):
            recipients.add(str(updated["created_by"]))
        deadline_label = updated.get("deadline") or "No deadline"
        previous_label = previous.get("deadline") or "No deadline"
        for recipient_id in recipients - {actor_id}:
            db.notify_user(
                recipient_id,
                "deadline",
                f"Deadline changed: {updated['title']}",
                f"{previous_label} → {deadline_label}. Reason: {deadline_change_reason}",
                actor_id,
                source_id=f"{task_id}:deadline:{updated.get('updated_at')}:{recipient_id}",
                task_id=task_id,
                target_url=f"/?task={task_id}",
            )
    if previous.get("priority") != updated.get("priority"):
        labels = {"P0": "Critical", "P1": "High", "P2": "Medium", "P3": "Low"}
        for assignee_id in updated.get("assignee_ids", []):
            db.notify_user(
                assignee_id,
                "priority",
                f"Priority changed: {updated['title']}",
                f"New priority: {labels.get(updated.get('priority'), updated.get('priority'))}",
                actor_id,
                source_id=f"{task_id}:priority:{updated.get('priority')}",
                task_id=task_id,
                target_url=f"/?task={task_id}",
            )
    if approver_user_id is not None:
        pending = db.get_pending_task_approval(task_id)
        if pending:
            reassigned = db.reassign_approval(
                pending["id"],
                actor_id,
                approver_user_id,
            )
            if reassigned:
                db.notify_user(
                    approver_user_id,
                    "approval",
                    f"Approval reassigned: {updated['title']}",
                    f"{actor.get('display_name') or actor['username']} assigned this task to you.",
                    actor_id,
                    source_id=f"{pending['id']}:reassigned:{approver_user_id}",
                    task_id=task_id,
                    target_url=f"/?task={task_id}",
                )
        elif requires_approval is True:
            approval = db.create_approval(
                summary=f"Approval requested for task: {updated['title']}",
                action_type="task_approval",
                business_id=updated["business_id"],
                task_id=task_id,
                approver_user_id=approver_user_id,
                actor_user_id=actor_id,
                previous_status=previous["status"],
            )
            db.notify_user(
                approver_user_id,
                "approval",
                f"Approval requested: {updated['title']}",
                f"{updated.get('business_name') or 'General'} needs your decision.",
                actor_id,
                source_id=f"{approval['id']}:requested",
                task_id=task_id,
                target_url=f"/?task={task_id}",
            )
    before = set(previous.get("assignee_ids", []))
    after = set(updated.get("assignee_ids", []))
    newly_assigned = after - before
    requested_review = previous.get("status") != "waiting_on" and updated.get("status") == "waiting_on"
    review_recipients = after if requested_review else (
        newly_assigned if updated.get("status") == "waiting_on" else set()
    )
    db.notify_task_event(task_id, "review", sorted(review_recipients), actor_id)
    db.notify_task_event(task_id, "assignment", sorted(newly_assigned - review_recipients), actor_id)

    # Notify participants about other meaningful edits (title, status, notes, etc.)
    edit_labels = {
        "title": "title",
        "status": "status",
        "notes": "description",
        "description": "description",
        "business_id": "brand",
        "next_follow_up": "follow-up date",
        "waiting_on": "waiting-on",
        "category": "category",
        "links": "links",
    }
    changed = [
        label
        for field, label in edit_labels.items()
        if field in fields and previous.get(field) != updated.get(field)
    ]
    # deadline/priority have their own dedicated notifications above, and a
    # status change to waiting_on already notifies via the review event.
    if requested_review:
        changed = [label for label in changed if label != "status"]
    if changed:
        edit_recipients = set(updated.get("assignee_ids", []))
        if updated.get("created_by"):
            edit_recipients.add(str(updated["created_by"]))
        edit_recipients -= {actor_id}
        actor_name = actor.get("display_name") or actor.get("username") or "Someone"
        for recipient_id in edit_recipients:
            db.notify_user(
                recipient_id,
                "task_update",
                f"{actor_name} updated {updated['title']}",
                f"Changed: {', '.join(sorted(set(changed)))}.",
                actor_id,
                source_id=f"{task_id}:edit:{updated.get('updated_at')}:{recipient_id}:{uuid.uuid4().hex[:6]}",
                task_id=task_id,
                target_url=f"/?task={task_id}",
            )
    return updated




def _report_window(start: str, end: str) -> tuple[str, str]:
    try:
        start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(400, "start and end must be ISO timestamps") from e
    if start_dt.tzinfo is None or end_dt.tzinfo is None:
        raise HTTPException(400, "start and end must include a timezone")
    if end_dt <= start_dt:
        raise HTTPException(400, "end must be after start")
    if (end_dt - start_dt).days > 62:
        raise HTTPException(400, "Report range is limited to 62 days")
    return (
        start_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        end_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


@app.get("/api/time/report")
def time_report(
    request: Request,
    start: str,
    end: str,
    user_id: Optional[str] = None,
    department_id: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    # Operators see only themselves; admins may inspect work within their departments.
    target = user_id or str(actor["id"])
    led = set(db.led_department_ids(str(actor["id"])))
    lead_scope = actor.get("role") != "super_admin" and bool(department_id) and department_id in led
    if lead_scope:
        members = {m["id"] for m in db.list_department_members(department_id)}
        if target != "all" and target not in members:
            raise HTTPException(403, "That employee is not in your department")
    elif actor.get("role") == "operator" and target != str(actor["id"]):
        raise HTTPException(403, "You can only view your own time log")
    elif actor.get("role") == "admin":
        allowed_departments = set(db.user_department_ids(str(actor["id"])))
        if target == "all" or target != str(actor["id"]):
            if not department_id or department_id not in allowed_departments:
                raise HTTPException(403, "Choose one of your departments to view team time logs")
        elif department_id and department_id != "none" and department_id not in allowed_departments:
            raise HTTPException(403, "You can only view time logs in your departments")
    start_s, end_s = _report_window(start, end)
    return db.time_report(
        start_s,
        end_s,
        user_id=None if target == "all" else target,
        department_id=department_id,
        status=status,
        priority=priority,
        viewer=actor,
    )


@app.get("/api/attendance/status")
def attendance_status(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    return attendance.status(str(user["id"]))


@app.post("/api/attendance/check-in")
def attendance_check_in(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    try:
        return attendance.check_in(str(user["id"]))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/attendance/heartbeat")
def attendance_heartbeat(
    request: Request, body: AttendanceHeartbeatIn
) -> dict[str, Any]:
    user = auth.require_user(request)
    try:
        return attendance.heartbeat(str(user["id"]), body.request_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.post("/api/attendance/check-out")
def attendance_check_out(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    try:
        return attendance.check_out(str(user["id"]))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/api/attendance/report")
def attendance_report(
    request: Request,
    month: str,
    user_id: Optional[str] = None,
    department_id: Optional[str] = None,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    actor_id = str(actor["id"])
    role = actor.get("role")
    target = user_id or actor_id
    led = set(db.led_department_ids(actor_id))
    if role != "super_admin" and department_id and department_id in led:
        members = {m["id"] for m in db.list_department_members(department_id) if m["status"] == "active"}
        if target == "all":
            selected_ids = sorted(members)
        elif target in members:
            selected_ids = [target]
        else:
            raise HTTPException(403, "That employee is not in your department")
        try:
            return attendance.report(month, selected_ids, department_id=department_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    if role == "super_admin":
        if department_id and not db.get_department(department_id):
            raise HTTPException(404, "Department not found")
        if target == "all":
            selected_ids = [str(user["id"]) for user in db.list_users()]
        elif not db.get_user(target):
            raise HTTPException(404, "Employee not found")
        else:
            selected_ids = [target]
    elif role in ("admin", "operator"):
        # Only Super Admins may generate other people's or organisation reports.
        if target != actor_id or department_id:
            raise HTTPException(403, "You can only view your own attendance report")
        selected_ids = [actor_id]
    else:
        raise HTTPException(403, "Insufficient role permissions")
    try:
        return attendance.report(month, selected_ids, department_id=department_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/attendance/overview")
def attendance_overview(request: Request, department_id: Optional[str] = None) -> dict[str, Any]:
    """Department attendance + task activity: Super Admin (any/all) or a lead (own departments)."""
    actor = auth.require_user(request)
    if auth.is_super_admin(actor):
        if department_id:
            if not db.get_department(department_id):
                raise HTTPException(404, "Department not found")
            ids = [department_id]
        else:
            ids = [d["id"] for d in db.list_departments(include_inactive=False)]
    else:
        led = db.led_department_ids(str(actor["id"]))
        if not led:
            raise HTTPException(403, "Department lead access required")
        if department_id and department_id not in led:
            raise HTTPException(403, "You can only view your own department")
        ids = [department_id] if department_id else led
    return attendance.department_overview(ids)


@app.get("/api/attendance/today")
def attendance_today(request: Request) -> dict[str, Any]:
    auth.require_super_admin(request)
    return attendance.today_overview()


@app.get("/api/attendance/policy")
def attendance_policy(request: Request) -> dict[str, Any]:
    auth.require_user(request)
    return attendance.get_policy()


@app.put("/api/attendance/policy")
def attendance_policy_update(
    request: Request, body: AttendancePolicyIn
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        return attendance.update_policy(
            str(actor["id"]),
            timezone_name=body.timezone,
            heartbeat_interval_seconds=body.heartbeat_interval_seconds,
            inactivity_timeout_seconds=body.inactivity_timeout_seconds,
            work_start=body.work_start,
            work_end=body.work_end,
            late_grace_minutes=body.late_grace_minutes,
            overtime_enabled=body.overtime_enabled,
            overtime_grace_minutes=body.overtime_grace_minutes,
            working_days=body.working_days,
            allowed_half_leaves=body.allowed_half_leaves,
            allowed_days_off=body.allowed_days_off,
            allowed_late_checkins=body.allowed_late_checkins,
            allowed_early_offs=body.allowed_early_offs,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/attendance/leaves")
def attendance_leave_add(request: Request, body: AttendanceLeaveIn) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        return attendance.add_leave(
            str(actor["id"]), body.user_id, body.leave_date, body.leave_type, body.reason
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.delete("/api/attendance/leaves/{leave_id}")
def attendance_leave_delete(request: Request, leave_id: str) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        attendance.delete_leave(str(actor["id"]), leave_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"deleted": True}


@app.post("/api/attendance/sessions/{session_id}/corrections")
def attendance_correction(
    request: Request, session_id: str, body: AttendanceCorrectionIn
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        return attendance.correct_session(
            str(actor["id"]), session_id, body.delta_seconds, body.reason
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/attendance/events/{event_id}/resolve")
def attendance_resolve_event(
    request: Request, event_id: str, body: AttendanceResolutionIn
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        return attendance.resolve_event(
            str(actor["id"]), event_id, body.resolution_note
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/attendance/audit")
def attendance_audit(
    request: Request, session_id: Optional[str] = None, limit: int = Query(100, ge=1, le=500)
) -> list[dict[str, Any]]:
    auth.require_super_admin(request)
    return attendance.audit_history(session_id=session_id, limit=limit)


@app.get("/api/reports/overview")
def reports_overview(
    request: Request,
    start: str,
    end: str,
    department_id: Optional[str] = None,
    business_id: Optional[str] = None,
    user_id: Optional[str] = None,
    event_id: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    completion: Optional[str] = None,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    if completion not in (None, "", "completed", "pending"):
        raise HTTPException(422, "completion must be completed or pending")
    if not auth.is_super_admin(actor):
        department_ids = set(db.user_department_ids(str(actor["id"])))
        if not department_ids:
            raise HTTPException(403, "Department membership required")
        if department_id and department_id not in department_ids:
            raise HTTPException(403, "You can only report on your departments")
        if user_id:
            authorized_user_ids = {
                str(member["id"])
                for dept_id in department_ids
                for member in db.list_department_members(dept_id)
                if member.get("status") == "active"
            }
            if user_id not in authorized_user_ids:
                raise HTTPException(403, "You can only report on department members")
    event_scope = _event_task_scope(event_id, actor)
    business_ids = event_scope[0] if event_scope else None
    if business_id:
        if not db.get_business(business_id):
            raise HTTPException(404, "Brand not found")
        business_ids = (
            [business_id]
            if business_ids is None or business_id in business_ids
            else []
        )
    start_s, end_s = _report_window(start, end)
    return db.reports_overview(
        start_s,
        end_s,
        viewer=actor,
        department_id=department_id or None,
        business_ids=business_ids,
        due_from=event_scope[1] if event_scope else None,
        due_to=event_scope[2] if event_scope else None,
        user_id=user_id or None,
        status=status or None,
        priority=priority or None,
        completion=completion or None,
    )


# ── Departments ─────────────────────────────────────────────


@app.get("/api/departments")
def list_departments(request: Request, include_inactive: bool = False) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    include = include_inactive and auth.is_super_admin(user)
    return db.list_departments(viewer=user, include_inactive=include)


@app.post("/api/departments")
def create_department(request: Request, body: DepartmentIn) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    try:
        department = db.create_department(body.name, body.description, body.color, body.icon)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    db.notify_super_admins(
        "admin", f"Department created: {department['name']}",
        "A workspace department was created.", str(actor["id"]), target_url="/?route=deptmgmt",
    )
    return department


@app.patch("/api/departments/{department_id}")
def patch_department(request: Request, department_id: str, body: DepartmentPatch) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    if body.status is not None and body.status not in ("active", "inactive"):
        raise HTTPException(422, "status must be active or inactive")
    try:
        updated = db.update_department(department_id, **body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    if not updated:
        raise HTTPException(404, "Department not found")
    db.notify_super_admins(
        "admin", f"Department updated: {updated['name']}",
        "A workspace department was updated.", str(actor["id"]), target_url="/?route=deptmgmt",
    )
    return updated


@app.get("/api/departments/{department_id}/members")
def department_members(request: Request, department_id: str) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    if not db.get_department(department_id):
        raise HTTPException(404, "Department not found")
    if not auth.is_super_admin(user) and department_id not in db.user_department_ids(str(user["id"])):
        raise HTTPException(403, "Not a member of this department")
    return db.list_department_members(department_id)


@app.post("/api/departments/{department_id}/members")
def add_department_member(request: Request, department_id: str, body: DepartmentMemberIn) -> list[dict[str, Any]]:
    actor = auth.require_super_admin(request)
    if not db.get_department(department_id):
        raise HTTPException(404, "Department not found")
    target = db.get_user(body.user_id)
    if not target or target.get("status") != "active":
        raise HTTPException(400, "User not found or inactive")
    department = db.get_department(department_id)
    db.add_department_member(department_id, body.user_id, str(actor["id"]))
    db.notify_super_admins(
        "admin", f"Department member added: {target.get('display_name') or target['username']}",
        f"A member was added to {department['name']}.",
        str(actor["id"]), target_url="/?route=deptmgmt",
    )
    return db.list_department_members(department_id)


@app.delete("/api/departments/{department_id}/members/{user_id}")
def remove_department_member(request: Request, department_id: str, user_id: str) -> list[dict[str, Any]]:
    actor = auth.require_super_admin(request)
    department = db.get_department(department_id)
    if not department:
        raise HTTPException(404, "Department not found")
    db.remove_department_member(department_id, user_id)
    db.notify_super_admins(
        "admin", f"Department member removed: {user_id}",
        f"A member was removed from {department['name']}.",
        str(actor["id"]), target_url="/?route=deptmgmt",
    )
    return db.list_department_members(department_id)


@app.put("/api/departments/{department_id}/lead")
def set_department_lead(request: Request, department_id: str, body: DepartmentLeadIn) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    department = db.get_department(department_id)
    if not department:
        raise HTTPException(404, "Department not found")
    previous = department.get("lead_user_id")
    try:
        updated = db.set_department_lead(department_id, body.user_id)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    detail = "The department lead was removed." if not body.user_id else "A new department lead was assigned."
    db.notify_super_admins(
        "admin", f"Department lead updated: {department['name']}", detail,
        str(actor["id"]), target_url="/?route=deptmgmt",
    )
    return {**(updated or {}), "previous_lead_user_id": previous}


@app.get("/api/team/members")
def team_members(request: Request) -> list[dict[str, str]]:
    user = auth.require_user(request)
    if auth.is_super_admin(user):
        members = db.list_users(include_inactive=False)
    else:
        member_ids = {str(user["id"])}
        for department_id in db.user_department_ids(str(user["id"])):
            member_ids.update(
                str(member["id"])
                for member in db.list_department_members(department_id)
                if member.get("status") == "active"
            )
        members = [
            member for member in db.list_users(include_inactive=False)
            if str(member["id"]) in member_ids
        ]
    return [
        {
            "id": str(user["id"]),
            "username": str(user["username"]),
            "display_name": str(user.get("display_name") or user["username"]),
        }
        for user in members
    ]


@app.get("/api/tasks/{task_id}/comments")
def task_comments(request: Request, task_id: str) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    _visible_task(user, task_id)
    db.mark_task_read(str(user["id"]), task_id)
    return db.list_task_comments(task_id)


@app.post("/api/tasks/{task_id}/comments")
def add_task_comment(
    request: Request,
    task_id: str,
    body: TaskCommentIn,
) -> dict[str, Any]:
    user = auth.require_user(request)
    _visible_task(user, task_id)
    content = body.content.strip()
    if not content:
        raise HTTPException(422, "Comment cannot be empty")
    usernames = {
        match.casefold()
        for match in re.findall(r"(?<![\w@])@([A-Za-z0-9_.-]{1,64})", content)
    }
    mentioned_ids = [
        str(member["id"])
        for member in db.list_users(include_inactive=False)
        if str(member["username"]).casefold() in usernames
    ]
    comment = db.create_task_comment(
        task_id,
        str(user["id"]),
        content,
        mentioned_ids,
    )
    if not comment:
        raise HTTPException(404, "Task not found")
    return comment


@app.put("/api/tasks/{task_id}/comments/{comment_id}")
def edit_task_comment(
    request: Request,
    task_id: str,
    comment_id: str,
    body: TaskCommentIn,
) -> dict[str, Any]:
    user = auth.require_user(request)
    task = _visible_task(user, task_id)
    comment = next(
        (row for row in db.list_task_comments(task_id) if row["id"] == comment_id),
        None,
    )
    if not comment:
        raise HTTPException(404, "Comment not found")
    is_author = str(comment["author_user_id"]) == str(user["id"])
    if not is_author and not auth.can_manage_tasks(user):
        raise HTTPException(403, "You can only edit your own comments")
    content = body.content.strip()
    if not content:
        raise HTTPException(422, "Comment cannot be empty")
    updated = db.edit_task_comment(task_id, comment_id, str(user["id"]), content)
    if not updated:
        raise HTTPException(404, "Comment not found")
    return updated


@app.get("/api/announcements")
def announcements(request: Request) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    items = db.list_announcements(user)
    for item in items:
        item["can_manage"] = _can_manage_announcement(user, item)
    return items


@app.post("/api/announcements/{announcement_id}/dismiss")
def dismiss_announcement(request: Request, announcement_id: str) -> dict[str, bool]:
    user = auth.require_user(request)
    visible_ids = {str(item["id"]) for item in db.list_announcements(user)}
    if announcement_id not in visible_ids:
        raise HTTPException(404, "Announcement not found")
    db.dismiss_announcement(announcement_id, str(user["id"]))
    return {"ok": True}


@app.post("/api/announcements")
def create_announcement(request: Request, body: AnnouncementIn) -> dict[str, Any]:
    actor = auth.require_user(request)
    if not auth.is_super_admin(actor) and not db.led_department_ids(str(actor["id"])):
        raise HTTPException(403, "Announcement publishing is limited to department leads.")
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Announcement title cannot be empty.")
    if body.audience == "departments" and not body.department_ids:
        raise HTTPException(422, "Select at least one department")
    if body.audience == "users" and not body.user_ids:
        raise HTTPException(422, "Select at least one employee")
    _validate_announcement_targets(body, actor)
    return db.create_announcement(
        title=title,
        content=body.content.strip(),
        importance=body.importance,
        audience=body.audience,
        department_ids=body.department_ids,
        user_ids=body.user_ids,
        attachment_url=body.attachment_url.strip(),
        publish_at=body.publish_at,
        expires_at=body.expires_at,
        pinned=body.pinned,
        created_by=str(actor["id"]),
    )


def _announcement_scope_user_ids(actor: dict[str, Any]) -> set[str]:
    department_ids = db.led_department_ids(str(actor["id"]))
    return {
        str(member["id"])
        for department_id in department_ids
        for member in db.list_department_members(department_id)
        if member.get("status") == "active"
    }


def _validate_announcement_targets(
    body: AnnouncementIn,
    actor: dict[str, Any],
) -> None:
    is_super_admin = auth.is_super_admin(actor)
    led_department_ids = set(db.led_department_ids(str(actor["id"])))
    if not is_super_admin and not led_department_ids:
        raise HTTPException(403, "Announcement publishing is limited to department leads.")
    if not is_super_admin and body.audience == "all":
        raise HTTPException(403, "Department leads cannot publish to all employees.")
    if body.audience == "departments":
        available = {
            item["id"] for item in db.list_departments()
            if item.get("status") == "active"
        }
        if not set(body.department_ids).issubset(available):
            raise HTTPException(422, "Select only active departments.")
        if not is_super_admin and not set(body.department_ids).issubset(led_department_ids):
            raise HTTPException(403, "You can only target departments you lead.")
    elif body.audience == "users":
        available = {item["id"] for item in db.list_users(include_inactive=False)}
        if not set(body.user_ids).issubset(available):
            raise HTTPException(422, "Select only active employees.")
        if not is_super_admin and not set(body.user_ids).issubset(
            _announcement_scope_user_ids(actor)
        ):
            raise HTTPException(403, "You can only target active employees in departments you lead.")


def _can_manage_announcement(
    actor: dict[str, Any],
    announcement: dict[str, Any],
) -> bool:
    if auth.is_super_admin(actor):
        return True
    led_department_ids = set(db.led_department_ids(str(actor["id"])))
    if not led_department_ids:
        return False
    audience = announcement.get("audience")
    if audience == "leads":
        return True
    if audience == "departments":
        return bool(announcement.get("department_ids")) and set(
            announcement.get("department_ids") or []
        ).issubset(led_department_ids)
    if audience == "users":
        user_ids = set(announcement.get("user_ids") or [])
        return bool(user_ids) and user_ids.issubset(
            _announcement_scope_user_ids(actor)
        )
    return False


@app.get("/api/announcements/options")
def announcement_options(request: Request) -> dict[str, Any]:
    actor = auth.require_user(request)
    is_super_admin = auth.is_super_admin(actor)
    led_department_ids = set(db.led_department_ids(str(actor["id"])))
    if not is_super_admin and not led_department_ids:
        raise HTTPException(403, "Announcement publishing is limited to department leads.")
    departments = [
        item for item in db.list_departments()
        if item.get("status") == "active"
        and (is_super_admin or item["id"] in led_department_ids)
    ]
    if is_super_admin:
        members = db.list_users(include_inactive=False)
    else:
        members_by_id = {
            str(member["id"]): member
            for department_id in led_department_ids
            for member in db.list_department_members(department_id)
            if member.get("status") == "active"
        }
        members = list(members_by_id.values())
    return {
        "departments": departments,
        "users": [
            {
                "id": str(member["id"]),
                "username": str(member["username"]),
                "display_name": str(member.get("display_name") or member["username"]),
            }
            for member in members
        ],
    }


@app.get("/api/announcements/{announcement_id}")
def get_announcement(request: Request, announcement_id: str) -> dict[str, Any]:
    actor = auth.require_user(request)
    announcement = db.get_announcement(announcement_id)
    if not announcement:
        raise HTTPException(404, "Announcement not found")
    if not _can_manage_announcement(actor, announcement):
        raise HTTPException(403, "You cannot manage this announcement.")
    return announcement


@app.put("/api/announcements/{announcement_id}")
def update_announcement(
    request: Request,
    announcement_id: str,
    body: AnnouncementIn,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    title = body.title.strip()
    if not title:
        raise HTTPException(422, "Announcement title cannot be empty.")
    if body.audience == "departments" and not body.department_ids:
        raise HTTPException(422, "Select at least one department")
    if body.audience == "users" and not body.user_ids:
        raise HTTPException(422, "Select at least one employee")
    existing = db.get_announcement(announcement_id)
    if not existing:
        raise HTTPException(404, "Announcement not found")
    if not _can_manage_announcement(actor, existing):
        raise HTTPException(403, "You cannot manage this announcement.")
    _validate_announcement_targets(body, actor)
    announcement = db.update_announcement(
        announcement_id,
        title=title,
        content=body.content.strip(),
        importance=body.importance,
        audience=body.audience,
        department_ids=body.department_ids,
        user_ids=body.user_ids,
        attachment_url=body.attachment_url.strip(),
        publish_at=body.publish_at,
        expires_at=body.expires_at,
        pinned=body.pinned,
        updated_by=str(actor["id"]),
    )
    if not announcement:
        raise HTTPException(404, "Announcement not found")
    return announcement


@app.delete("/api/announcements/{announcement_id}")
def delete_announcement(request: Request, announcement_id: str) -> dict[str, bool]:
    actor = auth.require_user(request)
    announcement = db.get_announcement(announcement_id)
    if not announcement:
        raise HTTPException(404, "Announcement not found")
    if not _can_manage_announcement(actor, announcement):
        raise HTTPException(403, "You cannot manage this announcement.")
    if not db.delete_announcement(announcement_id):
        raise HTTPException(404, "Announcement not found")
    return {"ok": True}


@app.post("/api/announcements/{announcement_id}/read")
def read_announcement(request: Request, announcement_id: str) -> dict[str, bool]:
    user = auth.require_user(request)
    if not db.acknowledge_announcement(announcement_id, str(user["id"])):
        raise HTTPException(404, "Announcement not found")
    return {"ok": True}


@app.get("/api/notifications/stream")
def notification_stream(request: Request) -> Response:
    auth.require_user(request)
    # Stop legacy EventSource clients; the dashboard uses bounded polling.
    return Response(status_code=204)


@app.get("/api/notifications")
def notifications(request: Request, filter: str = "all", limit: int = 50) -> dict[str, Any]:
    user = auth.require_user(request)
    if filter not in ("all", "read", "unread", "archived"):
        raise HTTPException(422, "filter must be all, read, unread or archived")
    rows = db.list_notifications(str(user["id"]), limit=limit, read_filter=filter, viewer=user)
    return {
        "items": rows,
        "unread_count": db.count_unread_notifications(str(user["id"]), viewer=user),
        "unread_by_type": db.count_unread_notifications_by_type(str(user["id"]), viewer=user),
        "sound_enabled": db.notification_sound_enabled(str(user["id"])),
    }


@app.post("/api/notifications/read-all")
def read_all_notifications(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    return {"ok": True, "updated": db.mark_all_notifications_read(str(user["id"]), viewer=user)}


@app.post("/api/notifications/{notification_id}/unread")
def unread_notification(request: Request, notification_id: str) -> dict[str, bool]:
    user = auth.require_user(request)
    _visible_notification(user, notification_id)
    if not db.mark_notification_unread(notification_id, str(user["id"])):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@app.post("/api/notifications/{notification_id}/read")
def read_notification(
    request: Request,
    notification_id: str,
) -> dict[str, bool]:
    user = auth.require_user(request)
    _visible_notification(user, notification_id)
    db.mark_notification_read(notification_id, str(user["id"]))
    return {"ok": True}


@app.post("/api/notifications/{notification_id}/archive")
def archive_notification(request: Request, notification_id: str) -> dict[str, bool]:
    user = auth.require_user(request)
    _visible_notification(user, notification_id)
    if not db.archive_notification(notification_id, str(user["id"])):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@app.post("/api/notifications/{notification_id}/restore")
def restore_notification(request: Request, notification_id: str) -> dict[str, bool]:
    user = auth.require_user(request)
    _visible_notification(user, notification_id)
    if not db.archive_notification(notification_id, str(user["id"]), archived=False):
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@app.put("/api/notifications/sound")
def set_notification_sound(
    request: Request,
    body: NotificationSoundIn,
) -> dict[str, bool]:
    user = auth.require_user(request)
    db.set_notification_sound_enabled(str(user["id"]), body.enabled)
    return {"sound_enabled": body.enabled}


@app.get("/api/push/config")
def web_push_config(request: Request, endpoint: Optional[str] = None) -> dict[str, Any]:
    user = auth.require_user(request)
    enabled = bool(
        settings.web_push_vapid_public_key
        and settings.web_push_vapid_private_key
        and settings.web_push_vapid_subject
    )
    return {
        "enabled": enabled,
        "public_key": settings.web_push_vapid_public_key if enabled else "",
        "subscribed": bool(
            endpoint
            and db.has_web_push_subscription(str(user["id"]), endpoint)
        ),
    }


@app.post("/api/push/subscriptions")
def create_web_push_subscription(
    request: Request,
    body: WebPushSubscriptionIn,
) -> dict[str, bool]:
    user = auth.require_user(request)
    if not (
        settings.web_push_vapid_public_key
        and settings.web_push_vapid_private_key
        and settings.web_push_vapid_subject
    ):
        raise HTTPException(503, "System notifications are not configured on this server.")
    from app.integrations.web_push import valid_push_endpoint

    if not valid_push_endpoint(body.endpoint):
        raise HTTPException(422, "Unsupported push service endpoint.")
    try:
        db.save_web_push_subscription(
            str(user["id"]),
            body.endpoint,
            body.keys.p256dh,
            body.keys.auth,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@app.delete("/api/push/subscriptions")
def delete_web_push_subscription(
    request: Request,
    body: WebPushUnsubscribeIn,
) -> dict[str, bool]:
    user = auth.require_user(request)
    removed = db.delete_web_push_subscription(str(user["id"]), body.endpoint)
    return {"ok": True, "removed": removed}


@app.get("/api/approvals")
def approvals(
    request: Request,
    status: str = "pending",
) -> list[dict[str, Any]]:
    actor = auth.require_user(request)
    include_all = auth.can_manage_tasks(actor)
    return db.list_approvals(
        status,
        viewer_user_id=str(actor["id"]),
        include_all=include_all,
    )


@app.post("/api/approvals/{approval_id}/decide")
def decide(
    request: Request,
    approval_id: str,
    body: ApprovalDecision,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    existing = db.get_approval(approval_id)
    if not existing:
        raise HTTPException(404, "Approval not found")
    assigned = existing.get("approver_user_id")
    if assigned:
        if str(actor["id"]) != str(assigned) and not auth.is_super_admin(actor):
            raise HTTPException(403, "Only the assigned approver can decide this approval")
    elif not auth.can_manage_tasks(actor):
        raise HTTPException(403, "Insufficient role permissions")
    action = body.action
    if action is None:
        if body.approved is None:
            raise HTTPException(422, "Choose approve, reject, or request_changes")
        action = "approve" if body.approved else "reject"
    try:
        row = db.decide_approval(
            approval_id,
            str(actor["id"]),
            action=action,
            comment=body.reason,
            override=auth.is_super_admin(actor) and str(actor["id"]) != str(assigned),
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not row:
        raise HTTPException(
            404,
            "Approval not found",
        )
    status_text = action.replace("_", " ")
    db.notify_super_admins(
        "approval",
        f"Approval {status_text}",
        str(row.get("summary") or "A workspace approval was decided."),
        str(actor["id"]),
        source_id=f"{approval_id}:decided",
        task_id=row.get("task_id"),
        target_url=f"/?task={row['task_id']}" if row.get("task_id") else "/admin",
    )

    return row


@app.post("/api/chat")
def chat_endpoint(
    request: Request,
    body: ChatIn,
) -> dict[str, Any]:
    try:
        return _cos_chat(
            body.message,
            body.history,
            user_id=str(auth.require_user(request)["id"]),
        )
    except RuntimeError as e:
        raise HTTPException(
            400,
            str(e),
        ) from e
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).exception("Chat failed")
        raise HTTPException(502, f"Gemini error: {e}") from e


@app.get("/api/whatsapp/webhook")
def whatsapp_webhook_verify(
    mode: Optional[str] = Query(default=None, alias="hub.mode"),
    verify_token: Optional[str] = Query(default=None, alias="hub.verify_token"),
    challenge: Optional[str] = Query(default=None, alias="hub.challenge"),
) -> Any:
    if settings.whatsapp_provider.strip().lower() == "360dialog":
        return PlainTextResponse("ok")
    if not settings.whatsapp_verify_token:
        raise HTTPException(503, "WhatsApp webhook verification is not configured")
    if (
        mode != "subscribe"
        or not verify_token
        or not challenge
        or not hmac.compare_digest(verify_token, settings.whatsapp_verify_token)
    ):
        raise HTTPException(403, "Webhook verification failed")
    return PlainTextResponse(challenge)



def _valid_360dialog_webhook_auth(request: Request) -> bool:
    auth_mode = settings.d360_webhook_auth.strip().lower()

    if auth_mode == "basic":
        username = settings.d360_webhook_username
        password = settings.d360_webhook_password

        if not username or not password:
            logging.getLogger(__name__).error(
                "360dialog webhook Basic Auth is not configured"
            )
            return False

        credentials = f"{username}:{password}".encode("utf-8")
        expected = "Basic " + base64.b64encode(credentials).decode("ascii")
        received = request.headers.get("Authorization", "")
        scheme, separator, value = received.partition(" ")
        if not separator or scheme.lower() != "basic":
            logging.getLogger(__name__).warning(
                "360dialog webhook rejected: Basic authorization header missing"
            )
            return False

        valid = hmac.compare_digest(
            value.encode("utf-8"), expected.removeprefix("Basic ").encode("ascii")
        )
        if not valid:
            logging.getLogger(__name__).warning(
                "360dialog webhook rejected: invalid Basic authorization credentials"
            )
        return valid

    if auth_mode == "token":
        return bool(settings.d360_webhook_token) and hmac.compare_digest(
            request.query_params.get("token", ""),
            settings.d360_webhook_token,
        )

    logging.getLogger(__name__).error("360dialog webhook auth mode is unsupported")
    return False



@app.post("/api/whatsapp/webhook")
async def whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    from app.integrations import whatsapp

    if settings.whatsapp_provider.strip().lower() == "360dialog":
        auth_valid = _valid_360dialog_webhook_auth(request)
        logging.getLogger(__name__).info(
            "[AUTH] 360dialog webhook authentication result=%s",
            "accepted" if auth_valid else "rejected",
        )
        if not auth_valid:
            raise HTTPException(403, "Invalid 360dialog webhook authorization")
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "Invalid JSON webhook payload") from exc
        if not isinstance(payload, dict):
            raise HTTPException(400, "Webhook payload must be a JSON object")
        try:
            whatsapp.validate_configuration()
        except RuntimeError as exc:
            raise HTTPException(503, str(exc)) from exc
        background_tasks.add_task(whatsapp.process_webhook_payload, payload)
        logging.getLogger(__name__).info("[INBOUND] 360dialog webhook payload accepted")
        return {"ok": True, "accepted": True}

    raw_body = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not settings.whatsapp_app_secret:
        raise HTTPException(503, "WhatsApp webhook signature validation is not configured")
    if not whatsapp.validate_signature(raw_body, signature, settings.whatsapp_app_secret):
        raise HTTPException(403, "Invalid webhook signature")
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Invalid JSON webhook payload") from exc
    if not isinstance(payload, dict):
        raise HTTPException(400, "Webhook payload must be a JSON object")
    try:
        whatsapp.validate_configuration()
        return {"ok": True, "processed": whatsapp.process_webhook_payload(payload)}
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    except Exception as e:  # noqa: BLE001
        raise HTTPException(
            502,
            f"Gemini error: {e}",
        ) from e


@app.get("/api/chat/history")
def chat_history(
    limit: int = 40,
) -> list[dict[str, Any]]:
    return db.recent_messages(limit)


# ── Slack ───────────────────────────────────────────────────


def _slack():
    from app.integrations import slack

    return slack


def _slack_call(fn, *args):
    try:
        return fn(*args)
    except RuntimeError as e:
        msg = str(e)
        if msg == "not_connected":
            raise HTTPException(409, "Slack is not connected.") from e
        if msg in {"invalid_auth", "token_revoked", "account_inactive", "not_authed"}:
            raise HTTPException(409, "Slack session expired. Reconnect Slack.") from e
        if msg == "missing_scope":
            raise HTTPException(
                409,
                "Slack needs more permissions for this. Add the scope in your Slack app, then Disconnect and Connect Slack again.",
            ) from e
        raise HTTPException(400, msg) from e


class SlackMessageIn(BaseModel):
    channel: str = Field(min_length=1, max_length=40)
    text: str = Field(min_length=1, max_length=4000)
    thread_ts: Optional[str] = Field(default=None, max_length=40)


@app.get("/api/slack/status")
def slack_status(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    return _slack().status(str(user["id"]))


@app.get("/api/slack/auth")
def slack_auth(request: Request):
    user = auth.require_user(request)
    try:
        return RedirectResponse(_slack().auth_url(str(user["id"])))
    except RuntimeError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/slack/file")
def slack_file(request: Request, url: str, download: bool = False):
    user = auth.require_user(request)
    res = _slack_call(_slack().fetch_file, str(user["id"]), url)
    ctype = res.headers.get("content-type", "application/octet-stream")
    if ctype.startswith("text/html"):
        raise HTTPException(409, "Slack file access denied. Reconnect Slack to grant file access.")
    safe_inline = ctype.startswith(("image/", "video/", "audio/")) and "svg" not in ctype
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=3600"}
    if download or not safe_inline:
        headers["Content-Disposition"] = "attachment"
    return Response(content=res.content, media_type=ctype, headers=headers)


def _sync_slack_notifications(uid: str) -> dict[str, Any]:
    items = _slack_call(_slack().unread, uid)
    for cid, info in items.items():
        where = "" if info["kind"] == "dm" else f" in {'#' if info['kind'] == 'channel' else ''}{info['name']}"
        db.create_slack_notification(
            uid,
            f"{cid}:{info['ts']}",
            f"Slack: {info['user']}{where}",
            f"{info['count']} new message{'s' if info['count'] != 1 else ''}. {info['text']}",
        )
    return items


@app.get("/api/slack/unread")
def slack_unread(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    return {"items": _slack().unread_cached(str(user["id"]))}


@app.get("/api/slack/callback")
def slack_callback(
    request: Request,
    code: Optional[str] = None,
    error: Optional[str] = None,
    state: Optional[str] = None,
):
    from urllib.parse import quote

    if error or not code or not state:
        return RedirectResponse(f"/?slack=error&reason={quote(error or 'missing_code_or_state')}#chat")
    try:
        _slack().exchange_code(code, state)
    except RuntimeError as e:
        return RedirectResponse(f"/?slack=error&reason={quote(str(e))}#chat")
    return RedirectResponse("/?slack=connected#chat")


@app.post("/api/slack/disconnect")
def slack_disconnect(request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    _slack().disconnect(str(user["id"]))
    return {"ok": True, "connected": False}


@app.get("/api/slack/conversations")
def slack_conversations(request: Request) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    return _slack_call(_slack().list_conversations, str(user["id"]))


@app.get("/api/slack/messages")
def slack_messages(request: Request, channel: str) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    return _slack_call(_slack().list_messages, str(user["id"]), channel)


@app.get("/api/slack/replies")
def slack_replies(request: Request, channel: str, ts: str) -> list[dict[str, Any]]:
    user = auth.require_user(request)
    return _slack_call(_slack().list_replies, str(user["id"]), channel, ts)


class SlackReactionIn(BaseModel):
    channel: str = Field(min_length=1, max_length=40)
    ts: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_+\-:']+$")
    remove: bool = False


@app.post("/api/slack/reactions")
def slack_reaction(body: SlackReactionIn, request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    _slack_call(_slack().set_reaction, str(user["id"]), body.channel, body.ts, body.name, body.remove)
    return {"ok": True}


SLACK_MAX_UPLOAD = 25 * 1024 * 1024


@app.post("/api/slack/upload")
async def slack_upload(
    request: Request,
    channel: str = Form(..., max_length=40),
    comment: str = Form("", max_length=4000),
    thread_ts: Optional[str] = Form(None, max_length=40),
    file: UploadFile = File(...),
) -> dict[str, Any]:
    user = auth.require_user(request)
    content = await file.read(SLACK_MAX_UPLOAD + 1)
    if not content:
        raise HTTPException(400, "The file is empty.")
    if len(content) > SLACK_MAX_UPLOAD:
        raise HTTPException(413, "File is too large (25 MB max).")
    name = (file.filename or "file").replace("\\", "/").rsplit("/", 1)[-1] or "file"
    return _slack_call(
        _slack().upload_file, str(user["id"]), channel, name, content, comment.strip(), thread_ts or None
    )


@app.post("/api/slack/messages")
def slack_send(body: SlackMessageIn, request: Request) -> dict[str, Any]:
    user = auth.require_user(request)
    return _slack_call(_slack().post_message, str(user["id"]), body.channel, body.text.strip(), body.thread_ts)


# ── Google ──────────────────────────────────────────────────


@app.get("/api/google/status")
def google_status(
    request: Request,
) -> dict[str, Any]:
    user = auth.require_super_admin(request)

    status = _google().connection_status(user["id"])
    from app.integrations.google_drive import verify_drive_access

    return {
        **status,
        **verify_drive_access(str(user["id"])),
        "redirect_uri": settings.effective_google_redirect_uri,
    }


@app.get("/api/google/auth")
def google_auth(
    request: Request,
):
    user = auth.require_super_admin(request)

    try:
        return RedirectResponse(
            _google().auth_url(
                user_id=str(user["id"]),
                redirect_uri=settings.effective_google_redirect_uri,
            )
        )
    except RuntimeError as e:
        raise HTTPException(
            400,
            str(e),
        ) from e


@app.get("/api/google/callback")
def google_callback(
    request: Request,
    code: Optional[str] = None,
    error: Optional[str] = None,
    state: Optional[str] = None,
):
    if error:
        raise HTTPException(
            400,
            f"Google OAuth error: {error}",
        )

    if not code:
        raise HTTPException(
            400,
            "Missing code",
        )

    if not state:
        raise HTTPException(
            400,
            "Missing Google sign-in state.",
        )

    try:
        _google().exchange_code(
            code,
            state,
        )
    except RuntimeError as e:
        raise HTTPException(
            400,
            str(e),
        ) from e

    return RedirectResponse(
        "/?google=connected"
    )


@app.post("/api/google/disconnect")
def google_disconnect(
    request: Request,
) -> dict[str, Any]:
    user = auth.require_super_admin(request)

    _google().disconnect(
        user["id"]
    )

    return {
        "ok": True,
        "connected": False,
    }


@app.get("/api/google/emails")
def google_emails(
    request: Request,
    max_results: int = 15,
) -> dict[str, Any]:
    user = auth.require_super_admin(request)

    try:
        emails = _google().fetch_recent_emails(
            user["id"],
            max_results=max_results,
        )

        proposals = _google().propose_tasks_from_email(
            emails
        )

        return {
            "emails": emails,
            "proposed_actions": proposals,
        }

    except RuntimeError as e:
        raise HTTPException(
            400,
            str(e),
        ) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Google pull failed")
        raise HTTPException(
            502,
            "Google could not be reached or access was refused. Reconnect Google in Integrations and try again.",
        ) from e


@app.get("/api/google/calendar")
def google_calendar(
    request: Request,
    days: int = 7,
) -> dict[str, Any]:
    user = auth.require_super_admin(request)

    try:
        return {
            "events": _google().fetch_upcoming_events(
                user["id"],
                days=days,
            )
        }

    except RuntimeError as e:
        raise HTTPException(
            400,
            str(e),
        ) from e
    except Exception as e:
        logging.getLogger(__name__).exception("Google pull failed")
        raise HTTPException(
            502,
            "Google could not be reached or access was refused. Reconnect Google in Integrations and try again.",
        ) from e


@app.get("/api/google/sheets/settings")
def google_sheet_settings(request: Request) -> dict[str, Any]:
    auth.require_super_admin(request)
    stored = db.google_sheet_sync_settings()
    spreadsheet_id = stored["spreadsheet_id"] or ""
    return {
        "spreadsheet_url": (
            f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
            if spreadsheet_id
            else ""
        ),
        "last_synced_at": stored["last_synced_at"],
    }


@app.put("/api/google/sheets/settings")
def update_google_sheet_settings(
    request: Request,
    body: GoogleSheetSettingsIn,
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    spreadsheet_id = _google_sheet_id(body.spreadsheet_url)
    db.set_google_sheet_sync_settings(spreadsheet_id, str(actor["id"]))
    return {
        "spreadsheet_url": (
            f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
        ),
        "last_synced_at": None,
    }


def _plan_brand_key(value: Any) -> str:
    return " ".join(str(value or "").casefold().split())


def _write_plan_fields_to_sheet(
    actor_id: str,
    brand_name: str,
    expected_row: dict[str, Any],
    updates: dict[str, str],
) -> dict[str, Any]:
    stored = db.google_sheet_sync_settings()
    spreadsheet_id = str(stored.get("spreadsheet_id") or "")
    if not spreadsheet_id or not updates:
        return {"conflicts": [], "updated_fields": 0}
    google = _google()
    try:
        credentials = google.load_credentials(actor_id)
    except google.GoogleConnectionError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not credentials:
        raise HTTPException(409, "Connect Google before editing the synced Publishing Plan.")
    if google.SHEETS_EDIT_SCOPE not in (credentials.scopes or []):
        raise HTTPException(
            409,
            "Reconnect Google and approve Google Sheets edit access before changing synced plan data.",
        )
    from app.integrations.google_sheet_import import update_master_plan_sheet_fields
    from google.auth.exceptions import TransportError
    from googleapiclient.errors import HttpError

    try:
        return update_master_plan_sheet_fields(
            credentials=credentials,
            spreadsheet_id=spreadsheet_id,
            brand_name=brand_name,
            expected_row=expected_row,
            updates=updates,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (HttpError, TransportError, OSError) as exc:
        raise HTTPException(502, "Google Sheets could not be reached. The dashboard change was not saved.") from exc


@app.get("/api/publishing-plan")
def publishing_plan(
    request: Request,
    status: Optional[str] = None,
    event_id: Optional[str] = None,
) -> dict[str, Any]:
    viewer = auth.require_user(request)
    if status not in (None, "", "active", "closed"):
        raise HTTPException(422, "status must be active or closed")
    rows_by_key = {
        " ".join(str(row.get("brand_name") or "").casefold().split()): row
        for row in db.list_master_plan_rows()
    }
    for row in db.list_master_plan_manual_rows():
        key = " ".join(str(row.get("brand_name") or "").casefold().split())
        if row.get("_deleted"):
            rows_by_key.pop(key, None)
            continue
        rows_by_key[key] = {**rows_by_key.get(key, {}), **row, "manual_entry": True}
    brand_rows = sorted(
        rows_by_key.values(),
        key=lambda row: str(row.get("brand_name") or "").casefold(),
    )
    plan_settings = db.brand_posting_plan_settings()
    source_spreadsheet_id = plan_settings["source_spreadsheet_id"]
    if not source_spreadsheet_id:
        source_spreadsheet_id = db.google_sheet_sync_settings()["spreadsheet_id"]
    today = date.today()
    urgent_rows = []
    status_counts: dict[str, int] = {}
    sale_status_count = 0
    for row in brand_rows:
        row_status = str(row.get("status") or "").strip() or "Not set"
        status_counts[row_status] = status_counts.get(row_status, 0) + 1
        if row.get("sale_status"):
            sale_status_count += 1
        deadlines = []
        for field, label in (
            ("planning_till_date_iso", "Planning till"),
            ("graphics_till_date_iso", "Graphics till"),
            ("planning_due_date_iso", "Planning"),
            ("graphics_due_date_iso", "Graphics"),
            ("social_scheduling_due_date_iso", "Social scheduling"),
        ):
            value = row.get(field)
            if not value:
                continue
            try:
                deadline = date.fromisoformat(str(value))
            except ValueError:
                continue
            request_status = str(
                row.get({
                    "planning_till_date_iso": "planning_request_status",
                    "graphics_till_date_iso": "graphics_request_status",
                    "planning_due_date_iso": "planning_request_status",
                    "graphics_due_date_iso": "graphics_request_status",
                    "social_scheduling_due_date_iso": "social_scheduling_issue",
                }[field]) or ""
            ).casefold()
            is_complete = bool(
                re.search(r"\b(complete|completed|approved|done|closed)\b", request_status)
            )
            if deadline <= today + timedelta(days=1) and not is_complete:
                deadlines.append({"phase": label, "date": deadline.isoformat()})
        if deadlines:
            urgent_rows.append({
                "brand_name": row.get("brand_name", ""),
                "deadlines": deadlines,
            })

    posting_plans = db.list_brand_posting_plans(status or None)
    scheduled_count = sum(
        1
        for plan in posting_plans
        if plan["status"] == "active"
        and any(str(value).strip() not in {"", "--"} for value in plan["posting_times"].values())
    )

    plan_events = db.list_workspace_events(include_archived=False, limit=250)
    event_brand_keys: dict[str, set[str]] = {}
    for event in plan_events:
        event_brand_keys[event["id"]] = {
            _plan_brand_key(name) for name in event.get("plan_brand_names", [])
        }
    events_payload = [
        {
            "id": event["id"],
            "title": event["title"],
            "starts_at": event["starts_at"],
            "ends_at": event.get("ends_at"),
            "status": event.get("status") or "active",
            "business_names": event.get("business_names", []),
            "plan_brand_names": event.get("plan_brand_names", []),
        }
        for event in plan_events
    ]
    if event_id:
        if event_id not in event_brand_keys:
            raise HTTPException(404, "Event not found")
        allowed_keys = event_brand_keys[event_id]
        brand_rows = [
            row for row in brand_rows
            if _plan_brand_key(row.get("brand_name")) in allowed_keys
        ]
    brand_events: dict[str, list[str]] = {}
    for event in plan_events:
        for key in event_brand_keys[event["id"]]:
            brand_events.setdefault(key, []).append(event["title"])
    for row in brand_rows:
        row["event_names"] = sorted(
            brand_events.get(_plan_brand_key(row.get("brand_name")), [])
        )
    return {
        **plan_settings,
        "source_spreadsheet_id": source_spreadsheet_id,
        "plans": posting_plans,
        "brand_rows": brand_rows,
        "events": events_payload,
        "last_sheet_sync_at": db.google_sheet_sync_settings().get("last_synced_at"),
        "sheet_conflicts": db.list_publishing_sheet_conflicts()
        if auth.is_super_admin(viewer) else [],
        "metrics": {
            "brand_count": len(brand_rows),
            "status_counts": status_counts,
            "sale_status_count": sale_status_count,
            "scheduled_count": scheduled_count,
            "urgent_count": len(urgent_rows),
        },
        "urgent_rows": urgent_rows,
    }


@app.post("/api/publishing-plan/brands")
def save_publishing_plan_brand(
    payload: MasterPlanRowIn,
    request: Request,
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    brand_name = payload.brand_name.strip()
    if not brand_name:
        raise HTTPException(422, "Brand name is required.")

    fields = payload.model_dump()
    fields["brand_name"] = brand_name
    reason = str(fields.pop("due_date_change_reason", "")).strip()
    date_fields = (
        "graphics_till_date_iso",
        "planning_till_date_iso",
        "planning_due_date_iso",
        "graphics_due_date_iso",
        "social_scheduling_due_date_iso",
    )
    for field in date_fields:
        value = str(fields[field]).strip()
        if value:
            try:
                date.fromisoformat(value)
            except ValueError as exc:
                raise HTTPException(422, f"{field} must be a valid YYYY-MM-DD date.") from exc
        fields[field] = value

    existing = db.get_master_plan_row(brand_name) or {}
    sheet_updates = {
        field: str(fields[field] or "")
        for field in (
            "graphics_checked_by",
            "sale_status",
            "graphics_till_date_iso",
            "planning_till_date_iso",
            "status",
            "planning_due_date_iso",
            "planning_date_request",
            "planning_request_status",
            "graphics_due_date_iso",
            "graphics_request_status",
            "social_scheduling_due_date_iso",
            "social_scheduling_issue",
        )
        if str(fields[field] or "") != str(existing.get(field) or "")
    }
    due_date_changes = []
    for field in date_fields:
        previous_date = str(existing.get(field) or "").strip()
        new_date = fields[field]
        if not previous_date or previous_date == new_date:
            continue
        if not new_date:
            raise HTTPException(422, f"{field} is locked and cannot be cleared.")
        if not reason:
            raise HTTPException(422, "A reason is required to change a locked due date.")
        due_date_changes.append({
            "field_name": field,
            "previous_date": previous_date,
            "new_date": new_date,
            "reason": reason,
        })

    row = {
        **fields,
        "graphics_till_date": fields["graphics_till_date_iso"],
        "planning_till_date": fields["planning_till_date_iso"],
        "planning_due_date": fields["planning_due_date_iso"],
        "graphics_due_date": fields["graphics_due_date_iso"],
        "social_scheduling_due_date": fields["social_scheduling_due_date_iso"],
        "manual_entry": True,
    }
    sheet_result = _write_plan_fields_to_sheet(
        str(actor["id"]), brand_name, existing, sheet_updates
    )
    db.upsert_master_plan_manual_row(
        row,
        due_date_changes=due_date_changes,
        actor_user_id=str(actor["id"]),
    )
    conflicts = sheet_result.get("conflicts") or []
    if conflicts:
        db.save_publishing_sheet_conflicts(brand_name, conflicts)
    return {"ok": True, "brand_name": brand_name, "sheet_conflicts": conflicts}


@app.get("/api/publishing-plan/due-date-requests")
def publishing_plan_due_date_requests(
    request: Request,
    status: Optional[str] = None,
) -> list[dict[str, Any]]:
    actor = auth.require_user(request)
    if actor.get("role") not in ("admin", "super_admin"):
        raise HTTPException(403, "Task manager access required.")
    if status not in (None, "", "pending", "approved", "rejected"):
        raise HTTPException(422, "Invalid due-date request status.")
    return db.list_publishing_due_date_requests(
        status=status or None,
        requester_user_id=None if auth.is_super_admin(actor) else str(actor["id"]),
        assigned_approver_user_id=(
            str(actor["id"]) if auth.is_super_admin(actor) else None
        ),
    )


@app.post("/api/publishing-plan/due-date-requests")
def request_publishing_due_date_change(
    request: Request,
    body: DueDateChangeRequestIn,
) -> dict[str, Any]:
    actor = auth.require_roles(request, "admin")
    if not body.reason.strip():
        raise HTTPException(422, "A reason is required for a due-date change request.")
    allowed_fields = {
        "graphics_till_date_iso", "planning_till_date_iso",
        "planning_due_date_iso", "graphics_due_date_iso",
        "social_scheduling_due_date_iso",
    }
    if body.field_name not in allowed_fields:
        raise HTTPException(422, "Choose a locked Publishing Plan due date.")
    try:
        new_date = date.fromisoformat(body.new_date).isoformat()
    except ValueError as exc:
        raise HTTPException(422, "new_date must be a valid YYYY-MM-DD date.") from exc
    brand_name = body.brand_name.strip()
    row = db.get_master_plan_row(brand_name)
    previous_date = str((row or {}).get(body.field_name) or "").strip()
    if not previous_date:
        raise HTTPException(404, "The brand does not have an assigned locked due date.")
    if new_date == previous_date:
        raise HTTPException(422, "Choose a different date.")
    reviewer = next(
        (
            user for user in db.list_users(include_inactive=False)
            if user["role"] == "super_admin"
        ),
        None,
    )
    if not reviewer:
        raise HTTPException(409, "No active super admin is available to approve this request.")
    try:
        result = db.create_publishing_due_date_request(
            brand_name=brand_name,
            field_name=body.field_name,
            previous_date=previous_date,
            new_date=new_date,
            requester_user_id=str(actor["id"]),
            assigned_approver_user_id=str(reviewer["id"]),
            reason=body.reason.strip(),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    db.notify_user(
        str(result["assigned_approver_user_id"]),
        "approval",
        f"Due-date change request: {brand_name}",
        f"{actor.get('display_name') or actor['username']} requested "
        f"{body.field_name.replace('_iso', '').replace('_', ' ')}: "
        f"{previous_date} → {new_date}. Reason: {body.reason.strip()}",
        str(actor["id"]),
        source_id=f"due-date-request:{result['id']}",
        target_url="/#requests",
    )
    return result


@app.post("/api/publishing-plan/due-date-requests/{request_id}/decision")
def decide_publishing_due_date_change(
    request: Request,
    request_id: str,
    body: WorkflowDecisionIn,
) -> dict[str, Any]:
    actor = auth.require_user(request)
    existing = db.list_publishing_due_date_requests(
        status="pending",
        assigned_approver_user_id=str(actor["id"]),
    )
    request_row = next((row for row in existing if row["id"] == request_id), None)
    if not request_row:
        raise HTTPException(404, "Due-date request not found.")
    if not auth.is_super_admin(actor):
        raise HTTPException(403, "Only the assigned super admin can decide this request.")
    if body.action == "reject" and not body.reason.strip():
        raise HTTPException(422, "A reason is required when rejecting a due-date request.")
    sheet_result = {"conflicts": []}
    if body.action == "approve":
        sheet_result = _write_plan_fields_to_sheet(
            str(actor["id"]),
            str(request_row["brand_name"]),
            {str(request_row["field_name"]): str(request_row["previous_date"])},
            {str(request_row["field_name"]): str(request_row["new_date"])},
        )
    try:
        result = db.decide_publishing_due_date_request(
            request_id,
            approver_user_id=str(actor["id"]),
            action=body.action,
            decision_reason=body.reason.strip(),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not result:
        raise HTTPException(404, "Due-date request not found.")
    if sheet_result.get("conflicts"):
        db.save_publishing_sheet_conflicts(
            str(request_row["brand_name"]),
            sheet_result["conflicts"],
        )
    decision = "approved" if body.action == "approve" else "rejected"
    if result.get("requester_user_id"):
        db.notify_user(
            str(result["requester_user_id"]),
            "approval",
            f"Due-date change {decision}: {result['brand_name']}",
            f"{result['previous_date']} → {result['new_date']}. "
            f"{body.reason.strip() or 'No additional decision note.'}",
            str(actor["id"]),
            source_id=f"due-date-request:{request_id}:{decision}",
            target_url="/#publishing-plan",
        )
    return result


@app.get("/api/publishing-plan/sync")
def publishing_plan_sync(request: Request) -> dict[str, Any]:
    auth.require_user(request)
    settings_row = db.google_sheet_sync_settings()
    return {
        "last_synced_at": settings_row.get("last_synced_at"),
        "spreadsheet_id": settings_row.get("spreadsheet_id") or "",
        "recent": db.list_publishing_sync_log(limit=20),
    }


@app.post("/api/publishing-plan/sync-conflicts/{conflict_id}/resolve")
def resolve_publishing_sheet_conflict(
    request: Request,
    conflict_id: str,
    body: PublishingSheetConflictResolveIn,
) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    conflict = next(
        (
            item
            for item in db.list_publishing_sheet_conflicts()
            if item["id"] == conflict_id
        ),
        None,
    )
    if not conflict:
        raise HTTPException(404, "Publishing Plan sync conflict not found.")
    if body.choice == "dashboard":
        result = _write_plan_fields_to_sheet(
            str(actor["id"]),
            str(conflict["brand_name"]),
            {str(conflict["field_name"]): str(conflict["sheet_value"])},
            {str(conflict["field_name"]): str(conflict["dashboard_value"])},
        )
        if result.get("conflicts"):
            db.save_publishing_sheet_conflicts(
                str(conflict["brand_name"]),
                result["conflicts"],
            )
            raise HTTPException(
                409,
                "The sheet changed again. Both values are preserved; review the refreshed conflict.",
            )
    try:
        resolved = db.resolve_publishing_sheet_conflict(
            conflict_id,
            choice=body.choice,
            actor_user_id=str(actor["id"]),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not resolved:
        raise HTTPException(404, "Publishing Plan sync conflict not found.")
    return resolved


@app.get("/api/publishing-plan/brands/{brand_name}/due-date-history")
def publishing_plan_due_date_history(request: Request, brand_name: str) -> list[dict[str, Any]]:
    auth.require_user(request)
    return db.list_publishing_due_date_history(brand_name)


@app.delete("/api/publishing-plan/brands")
def delete_publishing_plan_brand(
    payload: MasterPlanDeleteIn,
    request: Request,
) -> dict[str, Any]:
    auth.require_super_admin(request)
    brand_name = payload.brand_name.strip()
    if not brand_name:
        raise HTTPException(422, "Brand name is required.")
    db.delete_master_plan_row(brand_name)
    return {"ok": True, "brand_name": brand_name}


@app.post("/api/google/sheets/import")
def import_google_sheet(request: Request) -> dict[str, Any]:
    actor = auth.require_super_admin(request)
    stored = db.google_sheet_sync_settings()
    spreadsheet_id = stored["spreadsheet_id"]
    if not spreadsheet_id:
        raise HTTPException(400, "Save a Google Sheets URL before importing.")

    from app.integrations.google_sheet_import import (
        download_public_spreadsheet,
        normalize_brand_name,
        parse_master_plan,
        parse_social_media_posting_plan,
    )

    try:
        workbook = download_public_spreadsheet(spreadsheet_id)
        parsed = parse_master_plan(workbook)
        posting_plan = parse_social_media_posting_plan(workbook)
    except RuntimeError as exc:
        db.record_publishing_sync(
            spreadsheet_id=spreadsheet_id, status="error",
            message=str(exc), actor_user_id=str(actor["id"]),
        )
        raise HTTPException(502, str(exc)) from exc
    except ValueError as exc:
        db.record_publishing_sync(
            spreadsheet_id=spreadsheet_id, status="error",
            message=str(exc), actor_user_id=str(actor["id"]),
        )
        raise HTTPException(422, str(exc)) from exc

    editable_plan_fields = (
        "graphics_checked_by",
        "sale_status",
        "graphics_till_date_iso",
        "planning_till_date_iso",
        "status",
        "planning_due_date_iso",
        "planning_date_request",
        "planning_request_status",
        "graphics_due_date_iso",
        "graphics_request_status",
        "social_scheduling_due_date_iso",
        "social_scheduling_issue",
    )
    manual_rows_by_key = {
        _plan_brand_key(row.get("brand_name")): row
        for row in db.list_master_plan_manual_rows()
        if not row.get("_deleted")
    }
    plan_conflicts = 0
    for sheet_row in parsed["brands"]:
        dashboard_row = manual_rows_by_key.get(
            _plan_brand_key(sheet_row.get("brand_name"))
        )
        if not dashboard_row:
            continue
        row_conflicts = [
            {
                "field_name": field,
                "sheet_value": str(sheet_row.get(field) or ""),
                "dashboard_value": str(dashboard_row.get(field) or ""),
            }
            for field in editable_plan_fields
            if field in dashboard_row
            and str(sheet_row.get(field) or "") != str(dashboard_row.get(field) or "")
        ]
        if row_conflicts:
            plan_conflicts += db.save_publishing_sheet_conflicts(
                str(sheet_row["brand_name"]),
                row_conflicts,
            )

    master_plan_rows_synced = db.sync_master_plan_rows(
        parsed["brands"],
        spreadsheet_id,
    )
    businesses: dict[str, list[dict[str, Any]]] = {}
    for business in db.list_businesses(active_only=False):
        businesses.setdefault(normalize_brand_name(business["name"]), []).append(business)
    departments = {
        " ".join(department["name"].casefold().split()): department["id"]
        for department in db.list_departments()
    }

    counts = {
        "created_tasks": 0,
        "unchanged_tasks": 0,
        "conflicting_tasks": 0,
        "created_events": 0,
        "unchanged_events": 0,
        "conflicting_events": 0,
    }
    unmatched_brands: set[str] = set()
    missing_departments: set[str] = set()
    for candidate in parsed["tasks"]:
        matches = businesses.get(normalize_brand_name(candidate["brand_name"]), [])
        if len(matches) != 1:
            unmatched_brands.add(str(candidate["brand_name"]))
            continue
        department_name = str(candidate["department_name"])
        department_id = departments.get(" ".join(department_name.casefold().split()))
        if not department_id:
            missing_departments.add(department_name)
        status, _ = db.import_google_sheet_task(
            source_ref=str(candidate["source_ref"]),
            business_id=str(matches[0]["id"]),
            title=str(candidate["title"]),
            deadline=str(candidate["deadline"]),
            department_id=department_id,
            notes=str(candidate["notes"]),
            actor_user_id=str(actor["id"]),
        )
        counts[{
            "created": "created_tasks",
            "unchanged": "unchanged_tasks",
            "conflict": "conflicting_tasks",
        }[status]] += 1

    for candidate in parsed["events"]:
        business_ids: list[str] = []
        for business_name in candidate["business_names"]:
            matches = businesses.get(normalize_brand_name(business_name), [])
            if len(matches) != 1:
                unmatched_brands.add(str(business_name))
                business_ids = []
                break
            business_ids.append(str(matches[0]["id"]))
        if not business_ids:
            continue
        status, _ = db.import_google_sheet_event(
            source_ref=str(candidate["source_ref"]),
            title=str(candidate["title"]),
            event_type=str(candidate["event_type"]),
            starts_at=str(candidate["starts_at"]),
            business_ids=business_ids,
            notes=str(candidate["notes"]),
        )
        counts[{
            "created": "created_events",
            "unchanged": "unchanged_events",
            "conflict": "conflicting_events",
        }[status]] += 1

    posting_plan_counts = {"created": 0, "updated": 0}
    if posting_plan["available"]:
        business_ids_by_name: dict[str, str] = {}
        for normalized_name, matches in businesses.items():
            if len(matches) == 1:
                business_ids_by_name[normalized_name] = str(matches[0]["id"])
        posting_plan_counts = db.sync_brand_posting_plans(
            posting_plan["plans"],
            str(posting_plan["rules"]),
            spreadsheet_id,
            business_ids_by_name,
        )

    db.record_google_sheet_sync()
    conflicts = (
        counts["conflicting_tasks"] + counts["conflicting_events"] + plan_conflicts
    )
    sync_status = "success" if not (unmatched_brands or missing_departments or conflicts) else "partial"
    db.record_publishing_sync(
        spreadsheet_id=spreadsheet_id,
        status=sync_status,
        brands_synced=master_plan_rows_synced,
        tasks_synced=counts["created_tasks"] + counts["unchanged_tasks"],
        events_synced=counts["created_events"] + counts["unchanged_events"],
        conflicts=conflicts,
        message=(
            f"{len(unmatched_brands)} unmatched brands, "
            f"{len(missing_departments)} missing departments"
        ),
        actor_user_id=str(actor["id"]),
    )
    return {
        **counts,
        "posting_plan_available": bool(posting_plan["available"]),
        "posting_plans_created": posting_plan_counts["created"],
        "posting_plans_updated": posting_plan_counts["updated"],
        "master_plan_rows_synced": master_plan_rows_synced,
        "plan_conflicts": plan_conflicts,
        "unmatched_brands": sorted(unmatched_brands),
        "missing_departments": sorted(missing_departments),
        "skipped_event_notes": len(parsed["skipped_event_notes"]),
        "event_note_samples": [
            item["text"] for item in parsed["skipped_event_notes"][:5]
        ],
        "spreadsheet_url": (
            f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"
        ),
    }


@app.get("/api/google/drive")
def google_drive(
    request: Request,
    max_results: int = 10,
) -> dict[str, Any]:
    user = auth.require_super_admin(request)
    from app.integrations.google_drive import fetch_recent_drive_files
    from googleapiclient.errors import HttpError
    import httplib2

    try:
        files = fetch_recent_drive_files(
            str(user["id"]),
            max_results=max(1, min(max_results, 10)),
        )
    except RuntimeError as exc:
        raise HTTPException(400, str(exc)) from exc
    except HttpError as exc:
        status_code = getattr(exc.resp, "status", 502)
        if status_code == 403:
            detail = "Google Drive access was denied. Reconnect Google and approve the Drive read-only permission."
        else:
            detail = f"Google Drive request failed (HTTP {status_code}). Try again or reconnect Google."
        raise HTTPException(502, detail) from exc
    except (httplib2.HttpLib2Error, OSError) as exc:
        raise HTTPException(
            502,
            "Google Drive could not be reached right now. Try again shortly.",
        ) from exc

    db.record_google_pull(
        str(user["id"]),
        drive_count=len(files),
    )
    return {"files": files, "count": len(files)}


@app.post("/api/google/drive/import")
def import_google_drive_brands(request: Request) -> dict[str, Any]:
    user = auth.require_super_admin(request)
    from app.integrations.google_drive import fetch_brand_drive_files
    from googleapiclient.errors import HttpError
    import httplib2

    businesses = db.list_businesses(active_only=False)
    from app.integrations.google_drive import verify_drive_access

    access = verify_drive_access(str(user["id"]))
    if access["drive_status"] != "verified":
        db.record_google_drive_sync(
            str(user["id"]),
            [
                {
                    "business_id": business["id"],
                    "status": "failed",
                    "files": [],
                    "error": access["drive_error"],
                }
                for business in businesses
            ],
        )
        status_code = (
            403
            if access["drive_status"] == "permission_missing"
            else 400
        )
        raise HTTPException(status_code, access["drive_error"])

    try:
        drive_brands = fetch_brand_drive_files(
            str(user["id"]),
            businesses,
            portfolio_folder_id=settings.google_drive_portfolio_folder_id,
            folder_mappings=settings.google_drive_brand_folder_map,
            file_mappings=settings.google_drive_brand_file_map,
        )
    except RuntimeError as exc:
        db.record_google_drive_sync(
            str(user["id"]),
            [
                {
                    "business_id": business["id"],
                    "status": "failed",
                    "files": [],
                    "error": str(exc),
                }
                for business in businesses
            ],
        )
        raise HTTPException(400, str(exc)) from exc
    except HttpError as exc:
        status_code = getattr(exc.resp, "status", 502)
        if status_code == 403:
            detail = "Google Drive access was denied. Reconnect Google and approve the Drive read-only permission."
        else:
            detail = f"Google Drive request failed (HTTP {status_code}). Try again or reconnect Google."
        db.record_google_drive_sync(
            str(user["id"]),
            [
                {
                    "business_id": business["id"],
                    "status": "failed",
                    "files": [],
                    "error": detail,
                }
                for business in businesses
            ],
        )
        raise HTTPException(502, detail) from exc
    except (httplib2.HttpLib2Error, OSError) as exc:
        message = "Google Drive could not be reached right now. Try again shortly."
        db.record_google_drive_sync(
            str(user["id"]),
            [
                {
                    "business_id": business["id"],
                    "status": "failed",
                    "files": [],
                    "error": message,
                }
                for business in businesses
            ],
        )
        raise HTTPException(502, message) from exc

    results = []
    sync_records = []
    total_files = 0
    updated_count = 0
    for business in businesses:
        result = drive_brands[str(business["id"])]
        status = result["status"]
        files = result.get("files", [])
        total_files += len(files)
        if status in ("matched", "incomplete") and files:
            context = merge_drive_context(
                business.get("context_md", ""),
                files,
            )
            if context != business.get("context_md", ""):
                db.update_business(business["id"], context_md=context)
                updated_count += 1
            if status != "incomplete":
                status = (
                    "imported"
                    if context != business.get("context_md", "")
                    else "unchanged"
                )
        elif status == "matched":
            status = "no_files"

        sync_records.append(
            {
                "business_id": business["id"],
                "folder_id": result.get("folder_id"),
                "status": status,
                "files": files,
                "error": result.get("error"),
            }
        )

        errors = []
        if result.get("error"):
            errors.append(
                {
                    "file_name": result.get("folder_name") or "Drive folder",
                    "reason": result["error"],
                }
            )
        if result.get("truncated"):
            errors.append(
                {
                    "file_name": result.get("folder_name") or "Drive folder",
                    "reason": (
                        "The per-brand file limit was reached; the folder is not "
                        "fully synchronized."
                    ),
                }
            )
        results.append(
            {
                "business_id": business["id"],
                "business_name": business["name"],
                "status": status,
                "file_count": len(files),
                "linked_count": len(files),
                "folder_name": result.get("folder_name"),
                "folder_link": result.get("folder_link"),
                "folder_candidates": result.get("folder_candidates", []),
                "folder_error": result.get("error"),
                "truncated": result.get("truncated", False),
                "errors": errors,
            }
        )

    db.record_google_drive_sync(str(user["id"]), sync_records)
    db.record_google_pull(str(user["id"]), drive_count=total_files)
    return {
        "sync_mode": "links_only",
        "brands": results,
        "brand_count": len(results),
        "updated_count": updated_count,
        "file_count": total_files,
    }


@app.post("/api/google/ingest-proposals")
def ingest_proposals(
    request: Request,
) -> dict[str, Any]:
    """Create draft follow-up tasks from email signals into the first business (demo hook)."""

    user = auth.require_task_manager(request)

    try:
        emails = _google().fetch_recent_emails(
            user["id"],
            max_results=20,
        )
    except RuntimeError as e:
        raise HTTPException(
            400,
            str(e),
        ) from e

    proposals = _google().propose_tasks_from_email(
        emails
    )

    visible_business_ids = _visible_business_ids(user)
    businesses = [
        business for business in db.list_businesses()
        if business["id"] in visible_business_ids
    ]

    if not businesses:
        raise HTTPException(
            400,
            "Add a business first",
        )

    default_biz = businesses[0]["id"]
    created = []

    for p in proposals[:10]:
        t = db.create_task(
            business_id=default_biz,
            title=p["title"],
            category=p.get(
                "category",
                "follow_up",
            ),
            priority=p.get(
                "priority",
                "P2",
            ),
            notes=p.get(
                "notes",
                "",
            ),
            source="gmail",
            source_ref=p.get(
                "source_ref",
                "",
            ),
            status="open",
        )

        created.append(t)

    return {
        "created": created,
        "count": len(created),
    }


# ── UI ──────────────────────────────────────────────────────


app.mount(
    "/static",
    StaticFiles(directory=str(STATIC)),
    name="static",
)
PUBLIC_DIR = Path(__file__).parent.parent / "public"
if PUBLIC_DIR.is_dir():
    app.mount("/public", StaticFiles(directory=str(PUBLIC_DIR)), name="public")
app.mount(
    "/uploads/brands",
    StaticFiles(directory=str(BRAND_UPLOADS)),
    name="brand-logos",
)
app.mount(
    "/uploads/profiles",
    StaticFiles(directory=str(PROFILE_UPLOADS)),
    name="profile-photos",
)


@app.get("/service-worker.js")
def service_worker() -> FileResponse:
    return FileResponse(
        STATIC / "service-worker.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/"},
    )


@app.get("/")
def index():
    return FileResponse(
        STATIC / "index.html"
    )