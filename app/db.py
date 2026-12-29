"""SQLite persistence for businesses, tasks, notes, approvals, chat."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional
from zoneinfo import ZoneInfo
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings

TASK_STATUSES = (
    "open",
    "in_progress",
    "paused",
    "waiting_on",
    "pending_approval",
    "changes_requested",
    "approved",
    "delegated",
    "blocked",
    "done",
    "cancelled",
)

TIMER_STATUSES = ("in_progress",)

CLOSED_STATUSES = ("done", "cancelled")

# Kanban columns and the raw task statuses each one groups.
STATUS_GROUPS = {
    "todo": ("open",),
    "in_progress": ("in_progress", "delegated", "paused"),
    "review": ("waiting_on", "blocked", "pending_approval", "changes_requested"),
    "completed": CLOSED_STATUSES,
}

DEFAULT_DEPARTMENTS = (
    (
        "Content Writing & Planning",
        "content-writing-planning",
        "Captions, product descriptions, content calendars, copywriting, and content strategy.",
        "#7c5cff",
        "✍️",
    ),
    (
        "Graphic Designing",
        "graphic-designing",
        "Banners, promotional graphics, social media creatives, product images, and campaign designs.",
        "#ec4899",
        "🎨",
    ),
    (
        "Social Media & Web Maintenance",
        "social-media-web-maintenance",
        "Scheduled posts, community management, SEO, website maintenance, Shopify updates, and social media operations.",
        "#0ea5e9",
        "🌐",
    ),
    (
        "Ads Management",
        "ads-management",
        "Meta Ads, Google Ads, campaign setup, optimization, performance monitoring, and advertising reports.",
        "#f59e0b",
        "📈",
    ),
    (
        "Web Development",
        "web-development",
        "Shopify theme customization, Liquid/CSS/JavaScript development, integrations, debugging, and dashboard development.",
        "#10b981",
        "💻",
    ),
)

PRIORITIES = ("P0", "P1", "P2", "P3")

CATEGORIES = (
    "npd",
    "new_line_form",
    "supplier",
    "client",
    "retailer_outreach",
    "distributor_outreach",
    "follow_up",
    "meeting_action",
    "decision",
    "waiting_on",
    "delegated",
    "opportunity",
    "other",
)

APPROVAL_TYPES = (
    "commercial_outreach",
    "pricing",
    "commitment",
    "external_email",
    "other",
)

_GOOGLE_SECRET_PREFIX = "enc:v1:"
_GOOGLE_SECRET_FIELDS = ("token", "refresh_token", "client_secret")


def _google_token_cipher() -> Fernet:
    if not settings.auth_secret:
        raise RuntimeError(
            "AUTH_SECRET must be configured to protect stored Google credentials."
        )
    key = base64.urlsafe_b64encode(
        hashlib.sha256(
            ("google-token-storage:" + settings.auth_secret).encode("utf-8")
        ).digest()
    )
    return Fernet(key)


def _encrypt_google_secret(value: Optional[str]) -> Optional[str]:
    if not value or value.startswith(_GOOGLE_SECRET_PREFIX):
        return value
    encrypted = _google_token_cipher().encrypt(value.encode("utf-8")).decode("ascii")
    return _GOOGLE_SECRET_PREFIX + encrypted


def _decrypt_google_secret(value: Optional[str]) -> Optional[str]:
    if not value or not value.startswith(_GOOGLE_SECRET_PREFIX):
        return value
    try:
        decrypted = _google_token_cipher().decrypt(
            value[len(_GOOGLE_SECRET_PREFIX) :].encode("ascii")
        )
    except InvalidToken as exc:
        raise RuntimeError(
            "Stored Google credentials cannot be decrypted. Restore the original "
            "AUTH_SECRET before reconnecting Google."
        ) from exc
    return decrypted.decode("utf-8")


def encrypt_google_token_data(data: dict[str, Any]) -> dict[str, Any]:
    encrypted = dict(data)
    for field in _GOOGLE_SECRET_FIELDS:
        value = encrypted.get(field)
        if value is not None:
            encrypted[field] = _encrypt_google_secret(str(value))
    return encrypted


def decrypt_google_token_data(data: dict[str, Any]) -> dict[str, Any]:
    decrypted = dict(data)
    for field in _GOOGLE_SECRET_FIELDS:
        value = decrypted.get(field)
        if value is not None:
            decrypted[field] = _decrypt_google_secret(str(value))
    return decrypted


def _now() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def normalize_task_due_at(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    raw = value.strip()
    try:
        if len(raw) == 10:
            local_date = date.fromisoformat(raw)
            parsed = datetime.combine(
                local_date, time(23, 59, 59), tzinfo=ZoneInfo("Asia/Karachi")
            )
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=ZoneInfo("Asia/Karachi"))
    except ValueError as exc:
        raise ValueError("due_at must be an ISO date or datetime") from exc
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def _uid() -> str:
    return uuid4().hex[:12]


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    Path(settings.data_dir).mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def compact_database() -> dict[str, int]:
    path = settings.db_path
    before_bytes = path.stat().st_size if path.exists() else 0
    with connect() as conn:
        conn.execute("VACUUM")
    after_bytes = path.stat().st_size if path.exists() else 0
    return {"before_bytes": before_bytes, "after_bytes": after_bytes}


def init_db() -> None:
    _backup_before_workspace_migration()
    with connect() as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if str(journal_mode).casefold() != "wal":
            conn.execute("PRAGMA journal_mode = WAL")
    with connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS businesses (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                description TEXT DEFAULT '',
                context_md TEXT DEFAULT '',
                status TEXT DEFAULT 'active',
                logo_url TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS brand_links (
                id TEXT PRIMARY KEY,
                business_id TEXT NOT NULL REFERENCES businesses(id),
                kind TEXT DEFAULT 'other',
                label TEXT DEFAULT '',
                url TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                business_id TEXT NOT NULL REFERENCES businesses(id),
                title TEXT NOT NULL,
                category TEXT DEFAULT 'other',
                owner TEXT DEFAULT 'me',
                priority TEXT DEFAULT 'P2',
                deadline TEXT,
                status TEXT DEFAULT 'open',
                next_follow_up TEXT,
                waiting_on TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                source TEXT DEFAULT 'manual',
                source_ref TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS knowledge_notes (
                id TEXT PRIMARY KEY,
                business_id TEXT REFERENCES businesses(id),
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                tags TEXT DEFAULT '[]',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS approvals (
                id TEXT PRIMARY KEY,
                business_id TEXT REFERENCES businesses(id),
                task_id TEXT REFERENCES tasks(id),
                action_type TEXT NOT NULL,
                summary TEXT NOT NULL,
                payload_json TEXT DEFAULT '{}',
                status TEXT DEFAULT 'pending',
                created_at TEXT NOT NULL,
                decided_at TEXT
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id TEXT PRIMARY KEY,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                meta_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS whatsapp_messages (
                id TEXT PRIMARY KEY,
                provider_message_id TEXT UNIQUE,
                user_id TEXT NOT NULL REFERENCES users(id),
                sender_phone TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'received',
                error TEXT DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS email_signals (
                id TEXT PRIMARY KEY,
                gmail_id TEXT UNIQUE,
                thread_id TEXT,
                subject TEXT,
                from_addr TEXT,
                snippet TEXT,
                received_at TEXT,
                business_id TEXT REFERENCES businesses(id),
                proposed_task_json TEXT,
                status TEXT DEFAULT 'new',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name TEXT DEFAULT '',
                preferred_name TEXT DEFAULT '',
                designation TEXT DEFAULT '',
                profile_photo_url TEXT DEFAULT '',
                timezone TEXT DEFAULT 'UTC',
                role TEXT DEFAULT 'operator',
                status TEXT DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS task_comments (
                id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(id),
                author_user_id TEXT NOT NULL REFERENCES users(id),
                content TEXT NOT NULL,
                mentioned_user_ids TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS notifications (
                id TEXT PRIMARY KEY,
                recipient_user_id TEXT NOT NULL REFERENCES users(id),
                actor_user_id TEXT REFERENCES users(id),
                notification_type TEXT NOT NULL,
                source_id TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL DEFAULT '',
                target_url TEXT NOT NULL,
                created_at TEXT NOT NULL,
                read_at TEXT,
                UNIQUE (recipient_user_id, notification_type, source_id)
            );
            CREATE INDEX IF NOT EXISTS idx_notifications_recipient_created
                ON notifications (recipient_user_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS notification_preferences (
                user_id TEXT PRIMARY KEY REFERENCES users(id),
                sound_enabled INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS google_tokens (
                user_id TEXT PRIMARY KEY REFERENCES users(id),
                token TEXT,
                refresh_token TEXT,
                token_uri TEXT,
                client_id TEXT,
                client_secret TEXT,
                scopes TEXT DEFAULT '[]',
                email TEXT DEFAULT '',
                last_email_pull_at TEXT,
                last_calendar_pull_at TEXT,
                last_email_count INTEGER DEFAULT 0,
                last_calendar_count INTEGER DEFAULT 0,
                last_drive_pull_at TEXT,
                last_drive_count INTEGER DEFAULT 0,
                expiry TEXT,
                connection_status TEXT DEFAULT 'unknown',
                connection_error TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS google_drive_brand_sync (
                user_id TEXT NOT NULL REFERENCES users(id),
                business_id TEXT NOT NULL REFERENCES businesses(id),
                folder_id TEXT,
                status TEXT NOT NULL,
                files_seen INTEGER DEFAULT 0,
                files_read INTEGER DEFAULT 0,
                error_count INTEGER DEFAULT 0,
                error TEXT DEFAULT '',
                last_successful_at TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, business_id)
            );

            CREATE TABLE IF NOT EXISTS google_drive_sources (
                user_id TEXT NOT NULL REFERENCES users(id),
                business_id TEXT NOT NULL REFERENCES businesses(id),
                file_id TEXT NOT NULL,
                name TEXT NOT NULL,
                mime_type TEXT DEFAULT '',
                modified_time TEXT,
                parent_id TEXT,
                web_view_link TEXT,
                content_status TEXT NOT NULL,
                content_error TEXT DEFAULT '',
                content TEXT DEFAULT '',
                content_truncated INTEGER DEFAULT 0,
                synced_at TEXT NOT NULL,
                PRIMARY KEY (user_id, file_id)
            );
            """
        )
        _migrate_schema(conn)
        _migrate_workspace(conn)
        _migrate_attendance(conn)
        _migrate_requested_workflows(conn)
        _migrate_web_push(conn)


def _migrate_web_push(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS web_push_subscriptions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            endpoint TEXT NOT NULL UNIQUE,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_web_push_subscriptions_user
            ON web_push_subscriptions(user_id);

        CREATE TABLE IF NOT EXISTS web_push_outbox (
            id TEXT PRIMARY KEY,
            subscription_id TEXT NOT NULL REFERENCES web_push_subscriptions(id) ON DELETE CASCADE,
            notification_id TEXT NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            next_attempt_at TEXT NOT NULL,
            lease_until TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            sent_at TEXT,
            UNIQUE(subscription_id, notification_id)
        );
        CREATE INDEX IF NOT EXISTS idx_web_push_outbox_pending
            ON web_push_outbox(sent_at, next_attempt_at, lease_until);

        CREATE TRIGGER IF NOT EXISTS notifications_queue_web_push
        AFTER INSERT ON notifications
        BEGIN
            INSERT OR IGNORE INTO web_push_outbox
                (id, subscription_id, notification_id, created_at, next_attempt_at)
            SELECT lower(hex(randomblob(16))), s.id, NEW.id,
                   strftime('%Y-%m-%dT%H:%M:%SZ', 'now'),
                   strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            FROM web_push_subscriptions s
            WHERE s.user_id = NEW.recipient_user_id;
        END;
        """
    )


def _migrate_requested_workflows(conn: sqlite3.Connection) -> None:
    """Additive tables and columns for production, event, and approval workflows."""
    task_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()
    }
    for column, declaration in (
        ("creatives_required", "INTEGER NOT NULL DEFAULT 0"),
        ("creatives_created", "INTEGER NOT NULL DEFAULT 0"),
        ("creatives_created_by", "TEXT REFERENCES users(id) ON DELETE SET NULL"),
        ("creatives_completed_at", "TEXT"),
        ("is_verbal_assignment", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in task_cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {declaration}")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS publishing_due_date_requests (
            id TEXT PRIMARY KEY,
            brand_key TEXT NOT NULL,
            brand_name TEXT NOT NULL,
            field_name TEXT NOT NULL,
            previous_date TEXT NOT NULL,
            new_date TEXT NOT NULL,
            requester_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            approver_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            requester_name_snapshot TEXT NOT NULL DEFAULT '',
            approver_name_snapshot TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected')),
            decision_reason TEXT NOT NULL DEFAULT '',
            requested_at TEXT NOT NULL,
            decided_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_due_date_requests_status
            ON publishing_due_date_requests(status, requested_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_due_date_requests_pending_field
            ON publishing_due_date_requests(brand_key, field_name)
            WHERE status = 'pending';

        CREATE TABLE IF NOT EXISTS verbal_task_requests (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            business_id TEXT NOT NULL REFERENCES businesses(id),
            department_id TEXT NOT NULL REFERENCES departments(id),
            verbally_assigned_by TEXT NOT NULL,
            intended_assignee_id TEXT REFERENCES users(id) ON DELETE SET NULL,
            received_date TEXT NOT NULL,
            due_date TEXT,
            priority TEXT NOT NULL DEFAULT 'P2',
            notes TEXT NOT NULL DEFAULT '',
            requested_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            requested_by_name TEXT NOT NULL DEFAULT '',
            intended_assignee_name TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'rejected')),
            decision_reason TEXT NOT NULL DEFAULT '',
            decided_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            requested_at TEXT NOT NULL,
            decided_at TEXT,
            task_id TEXT UNIQUE REFERENCES tasks(id) ON DELETE SET NULL
        );
        CREATE INDEX IF NOT EXISTS idx_verbal_task_requests_status
            ON verbal_task_requests(status, requested_at DESC);

        CREATE TABLE IF NOT EXISTS international_days (
            id TEXT PRIMARY KEY,
            source_key TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL,
            event_date TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'Observance',
            description TEXT NOT NULL DEFAULT '',
            source_url TEXT NOT NULL DEFAULT '',
            source_name TEXT NOT NULL DEFAULT '',
            is_manual INTEGER NOT NULL DEFAULT 0,
            created_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            updated_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_international_days_date
            ON international_days(event_date);
        CREATE TABLE IF NOT EXISTS international_day_brands (
            day_id TEXT NOT NULL REFERENCES international_days(id) ON DELETE CASCADE,
            business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
            PRIMARY KEY (day_id, business_id)
        );
        CREATE TABLE IF NOT EXISTS international_day_plan_brands (
            day_id TEXT NOT NULL REFERENCES international_days(id) ON DELETE CASCADE,
            brand_key TEXT NOT NULL,
            brand_name TEXT NOT NULL,
            PRIMARY KEY (day_id, brand_key)
        );
        CREATE TABLE IF NOT EXISTS international_day_tasks (
            day_id TEXT NOT NULL REFERENCES international_days(id) ON DELETE CASCADE,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            PRIMARY KEY (day_id, task_id)
        );
        CREATE TABLE IF NOT EXISTS international_day_campaigns (
            day_id TEXT NOT NULL REFERENCES international_days(id) ON DELETE CASCADE,
            event_id TEXT NOT NULL REFERENCES workspace_events(id) ON DELETE CASCADE,
            PRIMARY KEY (day_id, event_id)
        );
        CREATE TABLE IF NOT EXISTS brand_manual_tabs (
            brand_key TEXT PRIMARY KEY,
            brand_name TEXT NOT NULL,
            tab_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS brand_manual_cache (
            cache_id INTEGER PRIMARY KEY CHECK (cache_id = 1),
            document_id TEXT NOT NULL,
            source_url TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            synced_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            modified_time TEXT NOT NULL DEFAULT '',
            checked_at TEXT,
            synced_at TEXT,
            updated_at TEXT NOT NULL
        );
        """
    )
    international_day_cols = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(international_days)"
        ).fetchall()
    }
    if "category" not in international_day_cols:
        conn.execute(
            "ALTER TABLE international_days ADD COLUMN "
            "category TEXT NOT NULL DEFAULT 'Observance'"
        )
    brand_manual_cols = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(brand_manual_cache)"
        ).fetchall()
    }
    if "modified_time" not in brand_manual_cols:
        conn.execute(
            "ALTER TABLE brand_manual_cache ADD COLUMN "
            "modified_time TEXT NOT NULL DEFAULT ''"
        )
    if "checked_at" not in brand_manual_cols:
        conn.execute("ALTER TABLE brand_manual_cache ADD COLUMN checked_at TEXT")
    due_request_cols = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(publishing_due_date_requests)"
        ).fetchall()
    }
    for column in ("requester_name_snapshot", "approver_name_snapshot"):
        if column not in due_request_cols:
            conn.execute(
                f"ALTER TABLE publishing_due_date_requests ADD COLUMN "
                f"{column} TEXT NOT NULL DEFAULT ''"
            )
    if "assigned_approver_user_id" not in due_request_cols:
        conn.execute(
            "ALTER TABLE publishing_due_date_requests ADD COLUMN "
            "assigned_approver_user_id TEXT REFERENCES users(id) ON DELETE SET NULL"
        )
    verbal_request_cols = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(verbal_task_requests)"
        ).fetchall()
    }
    if "assigned_approver_user_id" not in verbal_request_cols:
        conn.execute(
            "ALTER TABLE verbal_task_requests ADD COLUMN "
            "assigned_approver_user_id TEXT REFERENCES users(id) ON DELETE SET NULL"
        )
    for column in ("requested_by_name", "intended_assignee_name"):
        if column not in verbal_request_cols:
            conn.execute(
                f"ALTER TABLE verbal_task_requests ADD COLUMN "
                f"{column} TEXT NOT NULL DEFAULT ''"
            )


def _migrate_attendance(conn: sqlite3.Connection) -> None:
    """Create persistent office-attendance records independently of task timers."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS attendance_policy (
            policy_id TEXT PRIMARY KEY CHECK (policy_id = 'default'),
            timezone TEXT NOT NULL DEFAULT 'Asia/Karachi',
            heartbeat_interval_seconds INTEGER NOT NULL DEFAULT 45,
            inactivity_timeout_seconds INTEGER NOT NULL DEFAULT 180,
            work_start TEXT NOT NULL DEFAULT '09:00',
            work_end TEXT NOT NULL DEFAULT '18:00',
            late_grace_minutes INTEGER NOT NULL DEFAULT 15,
            overtime_enabled INTEGER NOT NULL DEFAULT 0,
            overtime_grace_minutes INTEGER NOT NULL DEFAULT 30,
            working_days_json TEXT NOT NULL DEFAULT '[0,1,2,3,4]',
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS attendance_sessions (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id),
            status TEXT NOT NULL CHECK (status IN ('checked_in', 'paused', 'checked_out')),
            checked_in_at TEXT NOT NULL,
            checked_out_at TEXT,
            last_heartbeat_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            CHECK (checked_out_at IS NULL OR checked_out_at >= checked_in_at)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_attendance_one_active_session
            ON attendance_sessions(user_id) WHERE checked_out_at IS NULL;
        CREATE INDEX IF NOT EXISTS idx_attendance_sessions_user_date
            ON attendance_sessions(user_id, checked_in_at DESC);

        CREATE TABLE IF NOT EXISTS attendance_intervals (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES attendance_sessions(id) ON DELETE CASCADE,
            started_at TEXT NOT NULL,
            ended_at TEXT,
            CHECK (ended_at IS NULL OR ended_at >= started_at)
        );
        CREATE INDEX IF NOT EXISTS idx_attendance_intervals_session
            ON attendance_intervals(session_id, started_at);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_attendance_one_open_interval
            ON attendance_intervals(session_id) WHERE ended_at IS NULL;

        CREATE TABLE IF NOT EXISTS attendance_heartbeats (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES attendance_sessions(id) ON DELETE CASCADE,
            request_id TEXT NOT NULL,
            received_at TEXT NOT NULL,
            UNIQUE(session_id, request_id)
        );
        CREATE INDEX IF NOT EXISTS idx_attendance_heartbeats_session
            ON attendance_heartbeats(session_id, received_at);

        CREATE TABLE IF NOT EXISTS attendance_events (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES attendance_sessions(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            event_key TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '{}',
            reviewed_at TEXT,
            reviewed_by TEXT REFERENCES users(id),
            resolution_note TEXT NOT NULL DEFAULT '',
            UNIQUE(session_id, event_type, event_key)
        );
        CREATE INDEX IF NOT EXISTS idx_attendance_events_session
            ON attendance_events(session_id, occurred_at);

        CREATE TABLE IF NOT EXISTS attendance_corrections (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES attendance_sessions(id),
            actor_user_id TEXT NOT NULL REFERENCES users(id),
            delta_seconds INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_attendance_corrections_session
            ON attendance_corrections(session_id, created_at);

        CREATE TABLE IF NOT EXISTS attendance_audit (
            id TEXT PRIMARY KEY,
            actor_user_id TEXT NOT NULL REFERENCES users(id),
            action TEXT NOT NULL,
            session_id TEXT REFERENCES attendance_sessions(id),
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_attendance_audit_session
            ON attendance_audit(session_id, created_at);
        """
    )
    existing_policy_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(attendance_policy)").fetchall()
    }
    if "overtime_enabled" not in existing_policy_cols:
        conn.execute(
            "ALTER TABLE attendance_policy ADD COLUMN overtime_enabled INTEGER NOT NULL DEFAULT 0"
        )
    if "overtime_grace_minutes" not in existing_policy_cols:
        conn.execute(
            "ALTER TABLE attendance_policy ADD COLUMN overtime_grace_minutes INTEGER NOT NULL DEFAULT 30"
        )
    for column, default in (
        ("allowed_half_leaves", 1),
        ("allowed_days_off", 2),
        ("allowed_late_checkins", 3),
        ("allowed_early_offs", 3),
    ):
        if column not in existing_policy_cols:
            conn.execute(
                f"ALTER TABLE attendance_policy ADD COLUMN {column} INTEGER NOT NULL DEFAULT {default}"
            )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS attendance_leaves (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id),
            leave_date TEXT NOT NULL,
            leave_type TEXT NOT NULL CHECK (leave_type IN ('half', 'full')),
            reason TEXT NOT NULL DEFAULT '',
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_attendance_leave_day
            ON attendance_leaves(user_id, leave_date);
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO attendance_policy (policy_id, updated_at)
        VALUES ('default', ?)
        """,
        (_now(),),
    )


def _backup_before_workspace_migration() -> None:
    """Copy an existing database aside before the first department migration runs."""
    path = settings.db_path
    if not path.is_file() or path.stat().st_size == 0:
        return
    probe = sqlite3.connect(path)
    try:
        tables = {r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        probe.close()
    if "tasks" not in tables or "departments" in tables:
        return
    backups = path.parent / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    shutil.copy2(path, backups / f"cos-before-departments-{stamp}.db")


def _migrate_workspace(conn: sqlite3.Connection) -> None:
    """Departments, memberships, task assignees and notification/time-log links."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS departments (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            slug TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '#6366f1',
            icon TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS department_members (
            department_id TEXT NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            added_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (department_id, user_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_department_members_user ON department_members(user_id)"
    )
    assignees_existed = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_assignees'"
        ).fetchone()
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_assignees (
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            assigned_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            assigned_at TEXT NOT NULL,
            PRIMARY KEY (task_id, user_id)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_assignees_user ON task_assignees(user_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_reads (
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            last_read_at TEXT NOT NULL,
            PRIMARY KEY (user_id, task_id)
        )
        """
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS task_assignment_history (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            assigned_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            assigned_at TEXT NOT NULL,
            unassigned_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_task_assignment_history_task
            ON task_assignment_history(task_id, assigned_at);
        CREATE TABLE IF NOT EXISTS task_acknowledgements (
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            acknowledged_at TEXT NOT NULL,
            PRIMARY KEY (task_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_task_acknowledgements_user
            ON task_acknowledgements(user_id, acknowledged_at);
        CREATE TABLE IF NOT EXISTS task_events (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            actor_user_id TEXT REFERENCES users(id),
            event_type TEXT NOT NULL,
            previous_status TEXT,
            new_status TEXT,
            previous_deadline TEXT,
            new_deadline TEXT,
            comment TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_task_events_task
            ON task_events(task_id, created_at);
        CREATE TABLE IF NOT EXISTS announcements (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            content TEXT NOT NULL DEFAULT '',
            importance TEXT NOT NULL DEFAULT 'normal',
            audience TEXT NOT NULL DEFAULT 'all',
            pinned INTEGER NOT NULL DEFAULT 0,
            attachment_url TEXT NOT NULL DEFAULT '',
            publish_at TEXT,
            expires_at TEXT,
            created_by TEXT REFERENCES users(id),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_announcements_publish
            ON announcements(publish_at, expires_at);
        CREATE TABLE IF NOT EXISTS announcement_departments (
            announcement_id TEXT NOT NULL REFERENCES announcements(id) ON DELETE CASCADE,
            department_id TEXT NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
            PRIMARY KEY (announcement_id, department_id)
        );
        CREATE TABLE IF NOT EXISTS announcement_users (
            announcement_id TEXT NOT NULL REFERENCES announcements(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            received_at TEXT NOT NULL,
            read_at TEXT,
            acknowledged_at TEXT,
            PRIMARY KEY (announcement_id, user_id)
        );
        CREATE INDEX IF NOT EXISTS idx_announcement_users_user
            ON announcement_users(user_id, acknowledged_at);
        CREATE TABLE IF NOT EXISTS authorized_emails (
            email TEXT PRIMARY KEY COLLATE NOCASE,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'approved', 'deactivated')),
            added_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS auth_email_tokens (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT NOT NULL UNIQUE,
            purpose TEXT NOT NULL CHECK (purpose IN ('verify_email', 'password_reset')),
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            used_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_auth_email_tokens_user_purpose
            ON auth_email_tokens(user_id, purpose, used_at);
        CREATE TABLE IF NOT EXISTS announcement_dismissals (
            announcement_id TEXT NOT NULL REFERENCES announcements(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            dismissed_at TEXT NOT NULL,
            PRIMARY KEY (announcement_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS task_checklist_items (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            label TEXT NOT NULL,
            is_checked INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_task_checklist_items_task_position
            ON task_checklist_items(task_id, position);
        """
    )

    def add_columns(table: str, columns: dict[str, str]) -> None:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, ddl in columns.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    add_columns("departments", {"lead_user_id": "TEXT REFERENCES users(id) ON DELETE SET NULL"})
    existing_user_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
    }
    had_email_column = "email" in existing_user_cols
    add_columns(
        "users",
        {
            "email": "TEXT",
            "email_verified": "INTEGER NOT NULL DEFAULT 1",
        },
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique "
        "ON users(email COLLATE NOCASE) WHERE email IS NOT NULL"
    )
    if not had_email_column:
        conn.execute(
            """
            INSERT OR IGNORE INTO authorized_emails
                (email, status, added_by, created_at, updated_at)
            SELECT lower(trim(email)), 'approved', NULL, created_at, updated_at
            FROM users
            WHERE email IS NOT NULL AND trim(email) != ''
            """
        )
    add_columns(
        "tasks",
        {
            "department_id": "TEXT REFERENCES departments(id)",
            "created_by": "TEXT REFERENCES users(id)",
            "checklist_json": "TEXT NOT NULL DEFAULT '[]'",
            "links_json": "TEXT NOT NULL DEFAULT '[]'",
            "due_at": "TEXT",
            "triage_status": "TEXT NOT NULL DEFAULT 'approved'",
            "triage_comment": "TEXT NOT NULL DEFAULT ''",
        },
    )
    for row in conn.execute(
        "SELECT id, deadline, checklist_json FROM tasks"
    ).fetchall():
        if row["deadline"] and not conn.execute(
            "SELECT 1 FROM tasks WHERE id = ? AND due_at IS NOT NULL", (row["id"],)
        ).fetchone():
            conn.execute(
                "UPDATE tasks SET due_at = ? WHERE id = ?",
                (normalize_task_due_at(row["deadline"]), row["id"]),
            )
        if conn.execute(
            "SELECT 1 FROM task_checklist_items WHERE task_id = ? LIMIT 1",
            (row["id"],),
        ).fetchone():
            continue
        try:
            legacy_items = json.loads(row["checklist_json"] or "[]")
        except (TypeError, ValueError):
            legacy_items = []
        if not isinstance(legacy_items, list):
            continue
        for position, item in enumerate(legacy_items):
            if not isinstance(item, dict):
                continue
            label = str(item.get("text") or item.get("label") or "").strip()[:300]
            if not label:
                continue
            conn.execute(
                """
                INSERT INTO task_checklist_items (id, task_id, label, is_checked, position)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    _uid(), row["id"], label,
                    1 if item.get("done", item.get("checked", False)) else 0,
                    position,
                ),
            )
    add_columns(
        "task_events",
        {
            "previous_deadline": "TEXT",
            "new_deadline": "TEXT",
        },
    )
    add_columns("task_comments", {"edited_at": "TEXT"})
    add_columns(
        "approvals",
        {
            "approver_user_id": "TEXT REFERENCES users(id)",
            "previous_status": "TEXT",
            "new_status": "TEXT",
            "decision_comment": "TEXT NOT NULL DEFAULT ''",
            "decided_by": "TEXT REFERENCES users(id)",
        },
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approvals_approver_status "
        "ON approvals(approver_user_id, status)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS approval_history (
            id TEXT PRIMARY KEY,
            approval_id TEXT NOT NULL REFERENCES approvals(id) ON DELETE CASCADE,
            actor_user_id TEXT REFERENCES users(id),
            action TEXT NOT NULL,
            comment TEXT NOT NULL DEFAULT '',
            previous_status TEXT,
            new_status TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_approval_history_approval "
        "ON approval_history(approval_id, created_at)"
    )
    add_columns("task_time_entries", {"department_id": "TEXT REFERENCES departments(id)"})
    add_columns(
        "notifications",
        {
            "task_id": "TEXT REFERENCES tasks(id) ON DELETE CASCADE",
            "department_id": "TEXT REFERENCES departments(id)",
            "department_name": "TEXT NOT NULL DEFAULT ''",
            "dismissed_at": "TEXT",
        },
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notifications_recipient_active "
        "ON notifications (recipient_user_id, dismissed_at, read_at, created_at DESC)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_department ON tasks(department_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_business ON tasks(business_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_updated ON tasks(updated_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments(task_id, created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_comments_author ON task_comments(author_user_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notifications_task ON notifications(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chat_messages_created ON chat_messages(created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_workspace_event_brands_event ON workspace_event_brands(event_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_time_entries_department ON task_time_entries(department_id)"
    )
    # One running timer per person per task, even under duplicate requests.
    try:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_time_entries_one_running "
            "ON task_time_entries(task_id, user_id) WHERE ended_at IS NULL"
        )
    except sqlite3.IntegrityError:
        # Pre-existing duplicate running timers: keep the data and rely on the application check.
        pass

    if conn.execute("SELECT COUNT(*) FROM departments").fetchone()[0] == 0:
        now = _now()
        for order, (name, slug, description, color, icon) in enumerate(DEFAULT_DEPARTMENTS):
            conn.execute(
                """
                INSERT INTO departments
                    (id, name, slug, description, color, icon, sort_order, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (_uid(), name, slug, description, color, icon, order, now, now),
            )

    if not assignees_existed:
        # The legacy free-text owner becomes a real assignment only when it names an existing user.
        conn.execute(
            """
            INSERT OR IGNORE INTO task_assignees (task_id, user_id, assigned_by, assigned_at)
            SELECT t.id, u.id, NULL, t.updated_at
            FROM tasks t JOIN users u ON u.username = t.owner COLLATE NOCASE
            WHERE t.owner IS NOT NULL AND t.owner != '' AND t.owner != 'me'
            """
        )


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Idempotent column/table upgrades for existing DBs."""
    user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "role" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN role TEXT DEFAULT 'operator'")
        # Existing single-tenant installs become super_admins
        conn.execute("UPDATE users SET role = 'super_admin'")
    for column in ("preferred_name", "designation", "profile_photo_url"):
        if column not in user_cols:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} TEXT DEFAULT ''")
    if "timezone" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN timezone TEXT DEFAULT 'UTC'")

    business_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(businesses)").fetchall()
    }
    if "logo_url" not in business_cols:
        conn.execute("ALTER TABLE businesses ADD COLUMN logo_url TEXT DEFAULT ''")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_time_entries (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id),
            started_at TEXT NOT NULL,
            ended_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_time_entries_task ON task_time_entries(task_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_time_entries_user_start ON task_time_entries(user_id, started_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS brand_sops (
            id TEXT PRIMARY KEY,
            business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            content TEXT DEFAULT '',
            url TEXT DEFAULT '',
            created_by TEXT REFERENCES users(id),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brand_sops_business ON brand_sops(business_id)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS brand_sop_checklist_items (
            id TEXT PRIMARY KEY,
            sop_id TEXT NOT NULL REFERENCES brand_sops(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            completed INTEGER NOT NULL DEFAULT 0,
            completed_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            completed_at TEXT,
            created_by TEXT REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_brand_sop_checklist_items "
        "ON brand_sop_checklist_items(sop_id, position, created_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS slack_tokens (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            access_token TEXT NOT NULL,
            slack_user_id TEXT NOT NULL,
            team_id TEXT DEFAULT '',
            team_name TEXT DEFAULT '',
            scopes TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS brand_preferences (
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
            starred INTEGER NOT NULL DEFAULT 0,
            last_visited_at TEXT,
            PRIMARY KEY (user_id, business_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS workspace_events (
            id TEXT PRIMARY KEY,
            business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'event',
            starts_at TEXT NOT NULL,
            notes TEXT DEFAULT '',
            source_ref TEXT NOT NULL DEFAULT '',
            created_by TEXT REFERENCES users(id),
            created_at TEXT NOT NULL
        )
        """
    )
    event_cols = {
        row[1] for row in conn.execute("PRAGMA table_info(workspace_events)").fetchall()
    }
    if "ends_at" not in event_cols:
        conn.execute("ALTER TABLE workspace_events ADD COLUMN ends_at TEXT")
    if "source_ref" not in event_cols:
        conn.execute(
            "ALTER TABLE workspace_events ADD COLUMN source_ref TEXT NOT NULL DEFAULT ''"
        )
    if "status" not in event_cols:
        conn.execute(
            "ALTER TABLE workspace_events ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS workspace_event_brands (
            event_id TEXT NOT NULL REFERENCES workspace_events(id) ON DELETE CASCADE,
            business_id TEXT NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
            PRIMARY KEY (event_id, business_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS publishing_event_brands (
            event_id TEXT NOT NULL REFERENCES workspace_events(id) ON DELETE CASCADE,
            brand_key TEXT NOT NULL,
            brand_name TEXT NOT NULL,
            PRIMARY KEY (event_id, brand_key)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_publishing_event_brands_event "
        "ON publishing_event_brands(event_id)"
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO workspace_event_brands (event_id, business_id)
        SELECT id, business_id FROM workspace_events
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_workspace_events_start "
        "ON workspace_events (starts_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_workspace_events_business_start "
        "ON workspace_events (business_id, starts_at)"
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_google_sheet_event_source
        ON workspace_events(source_ref)
        WHERE source_ref != ''
        """
    )
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS task_reminder_settings (
            setting_id INTEGER PRIMARY KEY CHECK (setting_id = 1),
            interval_minutes INTEGER NOT NULL DEFAULT 60
                CHECK (interval_minutes BETWEEN 5 AND 1440),
            updated_by TEXT REFERENCES users(id),
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS task_reminder_history (
            id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            assignment_at TEXT NOT NULL,
            interval_minutes INTEGER NOT NULL,
            interval_index INTEGER NOT NULL,
            reminded_at TEXT NOT NULL,
            UNIQUE (task_id, user_id, assignment_at, interval_minutes, interval_index)
        );
        CREATE INDEX IF NOT EXISTS idx_task_reminder_history_task_user
            ON task_reminder_history(task_id, user_id, reminded_at);
        CREATE TABLE IF NOT EXISTS google_sheet_sync_settings (
            setting_id INTEGER PRIMARY KEY CHECK (setting_id = 1),
            spreadsheet_id TEXT NOT NULL,
            updated_by TEXT REFERENCES users(id),
            updated_at TEXT NOT NULL,
            last_synced_at TEXT
        );
        CREATE TABLE IF NOT EXISTS brand_posting_plans (
            brand_key TEXT PRIMARY KEY,
            brand_name TEXT NOT NULL,
            business_id TEXT REFERENCES businesses(id) ON DELETE SET NULL,
            status TEXT NOT NULL CHECK (status IN ('active', 'closed')),
            posting_times TEXT NOT NULL DEFAULT '{}',
            social_links TEXT NOT NULL DEFAULT '{}',
            no_post_days TEXT NOT NULL DEFAULT '',
            competitors TEXT NOT NULL DEFAULT '',
            source_spreadsheet_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS brand_posting_plan_settings (
            setting_id INTEGER PRIMARY KEY CHECK (setting_id = 1),
            rules TEXT NOT NULL DEFAULT '',
            source_spreadsheet_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS master_plan_rows (
            brand_key TEXT PRIMARY KEY,
            brand_name TEXT NOT NULL,
            row_json TEXT NOT NULL,
            source_spreadsheet_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS master_plan_manual_rows (
            brand_key TEXT PRIMARY KEY,
            brand_name TEXT NOT NULL,
            row_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS publishing_due_date_history (
            id TEXT PRIMARY KEY,
            brand_key TEXT NOT NULL,
            brand_name TEXT NOT NULL,
            field_name TEXT NOT NULL,
            previous_date TEXT NOT NULL,
            new_date TEXT NOT NULL,
            actor_user_id TEXT REFERENCES users(id),
            reason TEXT NOT NULL,
            changed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_publishing_due_history_brand
            ON publishing_due_date_history(brand_key, changed_at DESC);
        CREATE TABLE IF NOT EXISTS publishing_sync_log (
            id TEXT PRIMARY KEY,
            spreadsheet_id TEXT NOT NULL,
            status TEXT NOT NULL,
            brands_synced INTEGER NOT NULL DEFAULT 0,
            tasks_synced INTEGER NOT NULL DEFAULT 0,
            events_synced INTEGER NOT NULL DEFAULT 0,
            conflicts INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            actor_user_id TEXT REFERENCES users(id),
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_publishing_sync_log_created
            ON publishing_sync_log(created_at DESC);
        CREATE TABLE IF NOT EXISTS publishing_sheet_conflicts (
            id TEXT PRIMARY KEY,
            brand_key TEXT NOT NULL,
            brand_name TEXT NOT NULL,
            field_name TEXT NOT NULL,
            sheet_value TEXT NOT NULL DEFAULT '',
            dashboard_value TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'resolved')),
            resolution TEXT NOT NULL DEFAULT '',
            detected_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_by TEXT REFERENCES users(id) ON DELETE SET NULL
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_publishing_sheet_conflict_pending
            ON publishing_sheet_conflicts(brand_key, field_name)
            WHERE status = 'pending';
        CREATE INDEX IF NOT EXISTS idx_publishing_sheet_conflict_status
            ON publishing_sheet_conflicts(status, detected_at DESC);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_google_sheet_task_source
            ON tasks(source_ref)
            WHERE source = 'google_sheet' AND source_ref != '';
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO task_reminder_settings
            (setting_id, interval_minutes, updated_at)
        VALUES (1, 60, ?)
        """,
        (_now(),),
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS google_tokens (
            user_id TEXT PRIMARY KEY REFERENCES users(id),
            token TEXT,
            refresh_token TEXT,
            token_uri TEXT,
            client_id TEXT,
            client_secret TEXT,
            scopes TEXT DEFAULT '[]',
            email TEXT DEFAULT '',
            last_email_pull_at TEXT,
            last_calendar_pull_at TEXT,
            last_email_count INTEGER DEFAULT 0,
            last_calendar_count INTEGER DEFAULT 0,
            last_drive_pull_at TEXT,
            last_drive_count INTEGER DEFAULT 0,
            expiry TEXT,
            connection_status TEXT DEFAULT 'unknown',
            connection_error TEXT DEFAULT '',
            updated_at TEXT NOT NULL
        )
        """
    )
    gt_cols = {row[1] for row in conn.execute("PRAGMA table_info(google_tokens)").fetchall()}
    for col, decl in (
        ("email", "TEXT DEFAULT ''"),
        ("last_email_pull_at", "TEXT"),
        ("last_calendar_pull_at", "TEXT"),
        ("last_email_count", "INTEGER DEFAULT 0"),
        ("last_calendar_count", "INTEGER DEFAULT 0"),
        ("last_drive_pull_at", "TEXT"),
        ("last_drive_count", "INTEGER DEFAULT 0"),
        ("expiry", "TEXT"),
        ("connection_status", "TEXT DEFAULT 'unknown'"),
        ("connection_error", "TEXT DEFAULT ''"),
    ):
        if col not in gt_cols:
            conn.execute(f"ALTER TABLE google_tokens ADD COLUMN {col} {decl}")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS google_drive_brand_sync (
            user_id TEXT NOT NULL REFERENCES users(id),
            business_id TEXT NOT NULL REFERENCES businesses(id),
            folder_id TEXT,
            status TEXT NOT NULL,
            files_seen INTEGER DEFAULT 0,
            files_read INTEGER DEFAULT 0,
            error_count INTEGER DEFAULT 0,
            error TEXT DEFAULT '',
            last_successful_at TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (user_id, business_id)
        )
        """
    )
    sync_cols = {
        row[1]
        for row in conn.execute(
            "PRAGMA table_info(google_drive_brand_sync)"
        ).fetchall()
    }
    if "error" not in sync_cols:
        conn.execute(
            "ALTER TABLE google_drive_brand_sync ADD COLUMN error TEXT DEFAULT ''"
        )
    if "last_successful_at" not in sync_cols:
        conn.execute(
            "ALTER TABLE google_drive_brand_sync ADD COLUMN last_successful_at TEXT"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS google_drive_sources (
            user_id TEXT NOT NULL REFERENCES users(id),
            business_id TEXT NOT NULL REFERENCES businesses(id),
            file_id TEXT NOT NULL,
            name TEXT NOT NULL,
            mime_type TEXT DEFAULT '',
            modified_time TEXT,
            parent_id TEXT,
            web_view_link TEXT,
            content_status TEXT NOT NULL,
            content_error TEXT DEFAULT '',
            content TEXT DEFAULT '',
            content_truncated INTEGER DEFAULT 0,
            synced_at TEXT NOT NULL,
            PRIMARY KEY (user_id, file_id)
        )
        """
    )
    source_cols = {
        row[1]
        for row in conn.execute(
            "PRAGMA table_info(google_drive_sources)"
        ).fetchall()
    }
    if "content" not in source_cols:
        conn.execute(
            "ALTER TABLE google_drive_sources ADD COLUMN content TEXT DEFAULT ''"
        )
    if "content_truncated" not in source_cols:
        conn.execute(
            "ALTER TABLE google_drive_sources ADD COLUMN content_truncated INTEGER DEFAULT 0"
        )


def row_to_dict(row: sqlite3.Row | None) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    return dict(row)


# ── Users / auth ─────────────────────────────────────────────

USER_ROLES = ("super_admin", "admin", "operator")


def count_users() -> int:
    with connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()
        return int(row["n"] if row else 0)


def get_user(user_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return row_to_dict(row)


def get_user_by_username(username: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
            (username.strip(),),
        ).fetchone()
    return row_to_dict(row)


def list_users(include_inactive: bool = True) -> list[dict[str, Any]]:
    q = "SELECT * FROM users"
    if not include_inactive:
        q += " WHERE status = 'active'"
    q += " ORDER BY role, username"
    with connect() as conn:
        return [dict(r) for r in conn.execute(q).fetchall()]


def is_email_authorized(email: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM authorized_emails WHERE email = ? COLLATE NOCASE "
            "AND status = 'approved'",
            (email.strip(),),
        ).fetchone()
    return row is not None


def list_authorized_emails() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT email, status, added_by, created_at, updated_at
            FROM authorized_emails
            ORDER BY email COLLATE NOCASE
            """
        ).fetchall()
    return [dict(row) for row in rows]


def add_authorized_email(email: str, status: str, actor_user_id: str) -> dict[str, Any]:
    if status not in ("pending", "approved", "deactivated"):
        raise ValueError("Invalid authorized email status")
    now = _now()
    normalized = email.strip().lower()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO authorized_emails (email, status, added_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (normalized, status, actor_user_id, now, now),
        )
        row = conn.execute(
            "SELECT email, status, added_by, created_at, updated_at "
            "FROM authorized_emails WHERE email = ?",
            (normalized,),
        ).fetchone()
    return dict(row) if row else {}


def update_authorized_email(email: str, status: str) -> Optional[dict[str, Any]]:
    if status not in ("pending", "approved", "deactivated"):
        raise ValueError("Invalid authorized email status")
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE authorized_emails SET status = ?, updated_at = ?
            WHERE email = ? COLLATE NOCASE
            """,
            (status, _now(), email.strip()),
        )
        if not cursor.rowcount:
            return None
        row = conn.execute(
            "SELECT email, status, added_by, created_at, updated_at "
            "FROM authorized_emails WHERE email = ? COLLATE NOCASE",
            (email.strip(),),
        ).fetchone()
    return dict(row) if row else None


def delete_authorized_email(email: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "DELETE FROM authorized_emails WHERE email = ? COLLATE NOCASE",
            (email.strip(),),
        )
    return cursor.rowcount == 1


def create_registered_user(
    email: str,
    display_name: str,
    password_hash: str,
) -> dict[str, Any]:
    normalized = email.strip().lower()
    now = _now()
    user_id = _uid()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute(
            "SELECT 1 FROM authorized_emails WHERE email = ? COLLATE NOCASE "
            "AND status = 'approved'",
            (normalized,),
        ).fetchone():
            raise ValueError("This email is not approved for registration.")
        if conn.execute(
            "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE "
            "OR email = ? COLLATE NOCASE",
            (normalized, normalized),
        ).fetchone():
            raise ValueError("An account already exists for this email.")
        conn.execute(
            """
            INSERT INTO users
                (id, username, email, email_verified, password_hash, display_name,
                 role, status, created_at, updated_at)
            VALUES (?, ?, ?, 0, ?, ?, 'operator', 'pending_verification', ?, ?)
            """,
            (
                user_id, normalized, normalized, password_hash,
                display_name.strip(), now, now,
            ),
        )
    return get_user(user_id) or {}


def create_auth_email_token(
    user_id: str,
    token_hash: str,
    purpose: str,
    expires_at: str,
) -> None:
    if purpose not in ("verify_email", "password_reset"):
        raise ValueError("Invalid authentication token purpose")
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE auth_email_tokens SET used_at = ?
            WHERE user_id = ? AND purpose = ? AND used_at IS NULL
            """,
            (now, user_id, purpose),
        )
        conn.execute(
            """
            INSERT INTO auth_email_tokens
                (id, user_id, token_hash, purpose, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_uid(), user_id, token_hash, purpose, expires_at, now),
        )


def get_user_for_email_action(token_hash: str, purpose: str) -> Optional[dict[str, Any]]:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with connect() as conn:
        row = conn.execute(
            """
            SELECT u.* FROM auth_email_tokens t
            JOIN users u ON u.id = t.user_id
            WHERE t.token_hash = ? AND t.purpose = ? AND t.used_at IS NULL
              AND t.expires_at > ?
            """,
            (token_hash, purpose, now),
        ).fetchone()
    return row_to_dict(row)


def consume_email_verification_token(token_hash: str) -> Optional[dict[str, Any]]:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT t.id AS token_id, u.id AS user_id, u.email
            FROM auth_email_tokens t JOIN users u ON u.id = t.user_id
            JOIN authorized_emails a ON a.email = u.email COLLATE NOCASE
            WHERE t.token_hash = ? AND t.purpose = 'verify_email'
              AND t.used_at IS NULL AND t.expires_at > ?
              AND a.status = 'approved'
            """,
            (token_hash, now),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            """
            UPDATE users SET email_verified = 1, status = 'active', updated_at = ?
            WHERE id = ?
            """,
            (now, row["user_id"]),
        )
        conn.execute(
            "UPDATE auth_email_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (now, row["token_id"]),
        )
        user = conn.execute(
            "SELECT * FROM users WHERE id = ?", (row["user_id"],)
        ).fetchone()
    return row_to_dict(user)


def reset_password_with_email_token(
    token_hash: str,
    password_hash: str,
) -> Optional[dict[str, Any]]:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """
            SELECT t.id AS token_id, u.id AS user_id
            FROM auth_email_tokens t JOIN users u ON u.id = t.user_id
            JOIN authorized_emails a ON a.email = u.email COLLATE NOCASE
            WHERE t.token_hash = ? AND t.purpose = 'password_reset'
              AND t.used_at IS NULL AND t.expires_at > ?
              AND a.status = 'approved' AND u.status = 'active'
              AND u.email_verified = 1
            """,
            (token_hash, now),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (password_hash, now, row["user_id"]),
        )
        conn.execute(
            "UPDATE auth_email_tokens SET used_at = ? WHERE id = ? AND used_at IS NULL",
            (now, row["token_id"]),
        )
        user = conn.execute(
            "SELECT * FROM users WHERE id = ?", (row["user_id"],)
        ).fetchone()
    return row_to_dict(user)


def get_user_for_password_reset(email: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT u.* FROM users u
            JOIN authorized_emails a ON a.email = u.email COLLATE NOCASE
            WHERE u.email = ? COLLATE NOCASE AND u.email_verified = 1
              AND u.status = 'active' AND a.status = 'approved'
            """,
            (email.strip(),),
        ).fetchone()
    return row_to_dict(row)


def create_user(
    username: str,
    password_hash: str,
    display_name: str = "",
    role: str = "operator",
) -> dict[str, Any]:
    if role not in USER_ROLES:
        role = "operator"
    uid = _uid()
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO users (id, username, password_hash, display_name, role, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (uid, username.strip(), password_hash, display_name or username.strip(), role, now, now),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    return row_to_dict(row) or {}


def update_user(user_id: str, **fields: Any) -> Optional[dict[str, Any]]:
    allowed = {
        "display_name", "preferred_name", "designation", "profile_photo_url",
        "timezone",
        "role", "status", "password_hash",
    }
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "role" in updates and updates["role"] not in USER_ROLES:
        raise ValueError("Invalid role")
    if not updates:
        return get_user(user_id)
    updates["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in updates)
    vals = list(updates.values()) + [user_id]
    with connect() as conn:
        conn.execute(f"UPDATE users SET {cols} WHERE id = ?", vals)
        if updates.get("status") == "disabled":
            conn.execute(
                "UPDATE task_time_entries SET ended_at = ? WHERE user_id = ? AND ended_at IS NULL",
                (_now(), user_id),
            )
    return get_user(user_id)


def delete_user(user_id: str, actor_user_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            return None
        if user_id == actor_user_id:
            raise ValueError("Cannot delete your own account")
        if user["role"] == "super_admin" and user["status"] == "active":
            active_super_admins = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'super_admin' AND status = 'active'"
            ).fetchone()[0]
            if active_super_admins <= 1:
                raise ValueError("At least one active super admin must remain")

        conn.execute(
            "UPDATE tasks SET owner = 'me' WHERE owner = ? COLLATE NOCASE",
            (user["username"],),
        )
        tables = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            if table == "users":
                continue
            quoted_table = '"' + table.replace('"', '""') + '"'
            foreign_keys = conn.execute(
                f"PRAGMA foreign_key_list({quoted_table})"
            ).fetchall()
            user_columns = [
                fk["from"]
                for fk in foreign_keys
                if fk["table"] == "users"
            ]
            if not user_columns:
                continue
            columns = {
                row["name"]: row
                for row in conn.execute(f"PRAGMA table_info({quoted_table})").fetchall()
            }
            nullable = [
                column
                for column in user_columns
                if not columns[column]["notnull"] and not columns[column]["pk"]
            ]
            required = [column for column in user_columns if column not in nullable]
            for column in nullable:
                quoted_column = '"' + column.replace('"', '""') + '"'
                conn.execute(
                    f"UPDATE {quoted_table} SET {quoted_column} = NULL "
                    f"WHERE {quoted_column} = ?",
                    (user_id,),
                )
            if required:
                where = " OR ".join(
                    '"' + column.replace('"', '""') + '" = ?'
                    for column in required
                )
                conn.execute(
                    f"DELETE FROM {quoted_table} WHERE {where}",
                    (user_id,) * len(required),
                )

        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return dict(user)


def ensure_bootstrap_admin(username: str, password: str, password_hasher) -> Optional[dict[str, Any]]:
    """Create the first super_admin from .env when the users table is empty."""
    if not username or not password:
        return None
    if count_users() > 0:
        return None
    return create_user(
        username=username,
        password_hash=password_hasher(password),
        display_name=username,
        role="super_admin",
    )


def save_google_token(user_id: str, data: dict[str, Any]) -> None:
    now = _now()
    scopes = data.get("scopes") or []
    scopes_json = json.dumps(list(scopes))
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO google_tokens (
                user_id, token, refresh_token, token_uri, client_id, client_secret, scopes,
                email, last_email_pull_at, last_calendar_pull_at, last_email_count, last_calendar_count,
                last_drive_pull_at, last_drive_count, expiry, connection_status, connection_error,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                token = excluded.token,
                refresh_token = COALESCE(NULLIF(excluded.refresh_token, ''), google_tokens.refresh_token),
                token_uri = excluded.token_uri,
                client_id = excluded.client_id,
                client_secret = excluded.client_secret,
                scopes = excluded.scopes,
                expiry = COALESCE(excluded.expiry, google_tokens.expiry),
                connection_status = CASE
                    WHEN excluded.connection_status != 'unknown' THEN excluded.connection_status
                    ELSE google_tokens.connection_status
                END,
                connection_error = CASE
                    WHEN excluded.connection_status != 'unknown' THEN excluded.connection_error
                    ELSE google_tokens.connection_error
                END,
                email = CASE
                    WHEN excluded.email IS NOT NULL AND excluded.email != '' THEN excluded.email
                    ELSE google_tokens.email
                END,
                last_email_pull_at = COALESCE(excluded.last_email_pull_at, google_tokens.last_email_pull_at),
                last_calendar_pull_at = COALESCE(excluded.last_calendar_pull_at, google_tokens.last_calendar_pull_at),
                last_email_count = COALESCE(excluded.last_email_count, google_tokens.last_email_count),
                last_calendar_count = COALESCE(excluded.last_calendar_count, google_tokens.last_calendar_count),
                last_drive_pull_at = COALESCE(excluded.last_drive_pull_at, google_tokens.last_drive_pull_at),
                last_drive_count = COALESCE(excluded.last_drive_count, google_tokens.last_drive_count),
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                _encrypt_google_secret(data.get("token")),
                _encrypt_google_secret(data.get("refresh_token")),
                data.get("token_uri"),
                data.get("client_id"),
                _encrypt_google_secret(data.get("client_secret")),
                scopes_json,
                data.get("email") or "",
                data.get("last_email_pull_at"),
                data.get("last_calendar_pull_at"),
                data.get("last_email_count"),
                data.get("last_calendar_count"),
                data.get("last_drive_pull_at"),
                data.get("last_drive_count"),
                data.get("expiry"),
                data.get("connection_status") or "unknown",
                data.get("connection_error") or "",
                now,
            ),
        )


def set_google_connection_state(
    user_id: str,
    status: str,
    error: str = "",
) -> None:
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            UPDATE google_tokens
            SET connection_status = ?, connection_error = ?, updated_at = ?
            WHERE user_id = ?
            """,
            (status, error, now, user_id),
        )


def record_google_pull(
    user_id: str,
    *,
    email_count: Optional[int] = None,
    calendar_count: Optional[int] = None,
    drive_count: Optional[int] = None,
) -> None:
    now = _now()
    with connect() as conn:
        if email_count is not None:
            conn.execute(
                """
                UPDATE google_tokens
                SET last_email_pull_at = ?, last_email_count = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (now, int(email_count), now, user_id),
            )
        if calendar_count is not None:
            conn.execute(
                """
                UPDATE google_tokens
                SET last_calendar_pull_at = ?, last_calendar_count = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (now, int(calendar_count), now, user_id),
            )
        if drive_count is not None:
            conn.execute(
                """
                UPDATE google_tokens
                SET last_drive_pull_at = ?, last_drive_count = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (now, int(drive_count), now, user_id),
            )


def get_google_token(user_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM google_tokens WHERE user_id = ?", (user_id,)
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        values_to_migrate: dict[str, str] = {}
        for field in _GOOGLE_SECRET_FIELDS:
            value = data.get(field)
            data[field] = _decrypt_google_secret(value)
            if value and not value.startswith(_GOOGLE_SECRET_PREFIX):
                values_to_migrate[field] = _encrypt_google_secret(value) or ""
        if values_to_migrate:
            assignments = ", ".join(
                f"{field} = ?" for field in values_to_migrate
            )
            conn.execute(
                f"UPDATE google_tokens SET {assignments} WHERE user_id = ?",
                (*values_to_migrate.values(), user_id),
            )
    try:
        data["scopes"] = json.loads(data.get("scopes") or "[]")
    except json.JSONDecodeError:
        data["scopes"] = []
    return data


def get_google_token_summary(user_id: str) -> Optional[dict[str, Any]]:
    """Return non-secret Google connection details without decrypting credentials."""
    with connect() as conn:
        row = conn.execute(
            """
            SELECT
                CASE WHEN token IS NOT NULL AND token != '' THEN 1 ELSE 0 END AS connected,
                email, last_email_pull_at, last_calendar_pull_at,
                last_email_count, last_calendar_count, last_drive_pull_at,
                last_drive_count
            FROM google_tokens
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchone()
    return row_to_dict(row)


def record_google_drive_sync(
    user_id: str,
    results: list[dict[str, Any]],
) -> None:
    now = _now()
    with connect() as conn:
        for result in results:
            business_id = str(result["business_id"])
            files = result.get("files") or []
            files_read = sum(
                file.get("content_status") in ("read", "cached")
                for file in files
            )
            error_count = sum(
                file.get("content_status") in ("error", "unsupported", "metadata_only")
                for file in files
            )
            conn.execute(
                """
                INSERT INTO google_drive_brand_sync (
                    user_id, business_id, folder_id, status, files_seen,
                    files_read, error_count, error, last_successful_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, business_id) DO UPDATE SET
                    folder_id = excluded.folder_id,
                    status = excluded.status,
                    files_seen = excluded.files_seen,
                    files_read = excluded.files_read,
                    error_count = excluded.error_count,
                    error = excluded.error,
                    last_successful_at = CASE
                        WHEN excluded.status IN ('imported', 'unchanged', 'no_files')
                        THEN excluded.updated_at
                        ELSE google_drive_brand_sync.last_successful_at
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    user_id,
                    business_id,
                    result.get("folder_id"),
                    result["status"],
                    len(files),
                    files_read,
                    error_count,
                    result.get("error")
                    or "; ".join(
                        f"{file.get('name') or '(untitled)'}: "
                        f"{file.get('content_error')}"
                        for file in files
                        if file.get("content_status")
                        in ("error", "unsupported", "metadata_only")
                    )[:1000],
                    now if result["status"] in ("imported", "unchanged", "no_files") else None,
                    now,
                ),
            )
            for file in files:
                if not file.get("id"):
                    continue
                conn.execute(
                    """
                    INSERT INTO google_drive_sources (
                        user_id, business_id, file_id, name, mime_type,
                        modified_time, parent_id, web_view_link, content_status,
                        content_error, content, content_truncated, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id, file_id) DO UPDATE SET
                        business_id = excluded.business_id,
                        name = excluded.name,
                        mime_type = excluded.mime_type,
                        modified_time = excluded.modified_time,
                        parent_id = excluded.parent_id,
                        web_view_link = excluded.web_view_link,
                        content_status = excluded.content_status,
                        content_error = excluded.content_error,
                        content = CASE
                            WHEN excluded.content_status IN ('read', 'cached')
                            THEN excluded.content
                            ELSE google_drive_sources.content
                        END,
                        content_truncated = CASE
                            WHEN excluded.content_status IN ('read', 'cached')
                            THEN excluded.content_truncated
                            ELSE google_drive_sources.content_truncated
                        END,
                        synced_at = excluded.synced_at
                    """,
                    (
                        user_id,
                        business_id,
                        str(file["id"]),
                        file.get("name") or "(untitled)",
                        file.get("mime_type") or "",
                        file.get("modified_time"),
                        (file.get("parent_ids") or [None])[0],
                        file.get("web_view_link"),
                        file.get("content_status") or "unknown",
                        file.get("content_error") or "",
                        file.get("content") or "",
                        bool(file.get("content_truncated")),
                        now,
                    ),
                )


def get_google_drive_business_sync(
    user_id: str,
    business_id: str,
) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT status, folder_id, files_seen, files_read, error_count,
                   error, last_successful_at, updated_at
            FROM google_drive_brand_sync
            WHERE user_id = ? AND business_id = ?
            """,
            (user_id, business_id),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["sources"] = [
            dict(source)
            for source in conn.execute(
                """
                SELECT file_id, name, mime_type, modified_time, parent_id,
                       web_view_link, content_status, content_error,
                       content_truncated, synced_at
                FROM google_drive_sources
                WHERE user_id = ? AND business_id = ?
                ORDER BY name COLLATE NOCASE, file_id
                """,
                (user_id, business_id),
            ).fetchall()
        ]
    return result


def get_google_drive_file_cache(
    user_id: str,
) -> dict[str, dict[str, dict[str, Any]]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT business_id, file_id, modified_time, content, content_truncated
            FROM google_drive_sources
            WHERE user_id = ?
              AND content_status IN ('read', 'cached')
              AND content IS NOT NULL
              AND content != ''
            """,
            (user_id,),
        ).fetchall()
    cache: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        cache.setdefault(row["business_id"], {})[row["file_id"]] = {
            "modified_time": row["modified_time"],
            "content": row["content"],
            "content_truncated": bool(row["content_truncated"]),
        }
    return cache


def delete_google_token(user_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM google_tokens WHERE user_id = ?", (user_id,))


def google_token_user_ids() -> list[str]:
    with connect() as conn:
        return [r[0] for r in conn.execute("SELECT user_id FROM google_tokens").fetchall()]


# ── Businesses ──────────────────────────────────────────────


def create_business(
    name: str,
    description: str = "",
    context_md: str = "",
    slug: Optional[str] = None,
    status: str = "active",
    logo_url: str = "",
) -> dict[str, Any]:
    bid = _uid()
    now = _now()
    base_slug = slug or name.lower().replace(" ", "-").replace("/", "-")[:40] or "brand"
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        candidate_slug = base_slug
        suffix = 2
        while conn.execute(
            "SELECT 1 FROM businesses WHERE slug = ?", (candidate_slug,)
        ).fetchone():
            ending = f"-{suffix}"
            candidate_slug = (
                f"{base_slug[:40 - len(ending)]}{ending}"
                if not slug
                else f"{base_slug}{ending}"
            )
            suffix += 1
        conn.execute(
            """
            INSERT INTO businesses (id, name, slug, description, context_md, status, logo_url, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (bid, name, candidate_slug, description, context_md, status, logo_url, now, now),
        )
    return get_business(bid)  # type: ignore


def list_businesses(active_only: bool = True) -> list[dict[str, Any]]:
    q = "SELECT * FROM businesses"
    if active_only:
        q += " WHERE status NOT IN ('archived', 'inactive')"
    q += " ORDER BY name"
    with connect() as conn:
        return [dict(r) for r in conn.execute(q).fetchall()]


def get_business(business_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        return row_to_dict(
            conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()
        )


def delete_business(business_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        business = conn.execute(
            "SELECT * FROM businesses WHERE id = ?", (business_id,)
        ).fetchone()
        if not business:
            return None

        task_ids = "SELECT id FROM tasks WHERE business_id = ?"
        conn.execute(
            f"DELETE FROM approvals WHERE task_id IN ({task_ids})",
            (business_id,),
        )
        conn.execute(
            f"DELETE FROM task_comments WHERE task_id IN ({task_ids})",
            (business_id,),
        )
        conn.execute(
            f"DELETE FROM notifications WHERE source_id IN ({task_ids})",
            (business_id,),
        )
        conn.execute(
            """
            DELETE FROM notifications
            WHERE notification_type IN ('event', 'event_update')
              AND source_id IN (
                  SELECT id FROM workspace_events WHERE business_id = ?
              )
            """,
            (business_id,),
        )
        conn.execute("DELETE FROM tasks WHERE business_id = ?", (business_id,))

        conn.execute("DELETE FROM approvals WHERE business_id = ?", (business_id,))
        brand_key = " ".join(str(business["name"]).casefold().split())
        for table in (
            "brand_links",
            "knowledge_notes",
            "email_signals",
            "google_drive_brand_sync",
            "google_drive_sources",
        ):
            conn.execute(f"DELETE FROM {table} WHERE business_id = ?", (business_id,))
        conn.execute(
            "DELETE FROM brand_posting_plans WHERE brand_key = ? OR business_id = ?",
            (brand_key, business_id),
        )

        deleted_plan_row = {
            "brand_name": business["name"],
            "_deleted": True,
            "manual_entry": True,
        }
        conn.execute("DELETE FROM master_plan_rows WHERE brand_key = ?", (brand_key,))
        conn.execute(
            """
            INSERT INTO master_plan_manual_rows (brand_key, brand_name, row_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(brand_key) DO UPDATE SET
                brand_name = excluded.brand_name,
                row_json = excluded.row_json,
                updated_at = excluded.updated_at
            """,
            (brand_key, business["name"], json.dumps(deleted_plan_row), _now()),
        )
        conn.execute("DELETE FROM businesses WHERE id = ?", (business_id,))
        return dict(business)


def get_business_by_slug(slug: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        return row_to_dict(
            conn.execute("SELECT * FROM businesses WHERE slug = ?", (slug,)).fetchone()
        )


def list_brand_links(business_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM brand_links WHERE business_id = ? ORDER BY created_at, id",
            (business_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def add_brand_link(business_id: str, kind: str, label: str, url: str) -> dict[str, Any]:
    link = {
        "id": _uid(),
        "business_id": business_id,
        "kind": kind,
        "label": label,
        "url": url,
        "created_at": _now(),
    }
    with connect() as conn:
        conn.execute(
            "INSERT INTO brand_links (id, business_id, kind, label, url, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            tuple(link.values()),
        )
    return link


def delete_brand_link(business_id: str, link_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM brand_links WHERE id = ? AND business_id = ?", (link_id, business_id)
        )
    return cur.rowcount > 0


def list_brand_sops(business_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT s.*,
                   i.id AS checklist_item_id, i.title AS checklist_item_title,
                   i.position AS checklist_item_position,
                   i.completed AS checklist_item_completed,
                   i.completed_by AS checklist_item_completed_by,
                   i.completed_at AS checklist_item_completed_at,
                   COALESCE(NULLIF(u.display_name, ''), u.username, '') AS checklist_completed_by_name
            FROM brand_sops s
            LEFT JOIN brand_sop_checklist_items i ON i.sop_id = s.id
            LEFT JOIN users u ON u.id = i.completed_by
            WHERE s.business_id = ?
            ORDER BY s.created_at, s.id, i.position, i.created_at, i.id
            """,
            (business_id,),
        ).fetchall()
    sops: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        sop_id = str(item["id"])
        if sop_id not in sops:
            sops[sop_id] = {
                key: value
                for key, value in item.items()
                if not key.startswith("checklist_item_")
                and key != "checklist_completed_by_name"
            }
            sops[sop_id]["checklist"] = []
        if item["checklist_item_id"]:
            sops[sop_id]["checklist"].append({
                "id": item["checklist_item_id"],
                "title": item["checklist_item_title"],
                "position": item["checklist_item_position"],
                "completed": bool(item["checklist_item_completed"]),
                "completed_by": item["checklist_item_completed_by"],
                "completed_at": item["checklist_item_completed_at"],
                "completed_by_name": item["checklist_completed_by_name"],
            })
    return list(sops.values())


def get_brand_sop(business_id: str, sop_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM brand_sops WHERE id = ? AND business_id = ?",
            (sop_id, business_id),
        ).fetchone()
    return row_to_dict(row)


def add_brand_sop(
    business_id: str,
    title: str,
    content: str = "",
    url: str = "",
    created_by: Optional[str] = None,
) -> dict[str, Any]:
    now = _now()
    sop_id = _uid()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO brand_sops (id, business_id, title, content, url, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sop_id, business_id, title, content, url, created_by, now, now),
        )
    return get_brand_sop(business_id, sop_id)  # type: ignore


def update_brand_sop(business_id: str, sop_id: str, **fields: Any) -> Optional[dict[str, Any]]:
    updates = {
        k: v for k, v in fields.items() if k in {"title", "content", "url"} and v is not None
    }
    if updates:
        updates["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with connect() as conn:
            conn.execute(
                f"UPDATE brand_sops SET {cols} WHERE id = ? AND business_id = ?",
                (*updates.values(), sop_id, business_id),
            )
    return get_brand_sop(business_id, sop_id)


def delete_brand_sop(business_id: str, sop_id: str) -> bool:
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM brand_sops WHERE id = ? AND business_id = ?", (sop_id, business_id)
        )
    return cur.rowcount > 0


def add_brand_sop_checklist_item(
    business_id: str,
    sop_id: str,
    title: str,
    *,
    created_by: str,
) -> Optional[dict[str, Any]]:
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        sop = conn.execute(
            "SELECT 1 FROM brand_sops WHERE id = ? AND business_id = ?",
            (sop_id, business_id),
        ).fetchone()
        if not sop:
            return None
        duplicate = conn.execute(
            """
            SELECT id FROM brand_sop_checklist_items
            WHERE sop_id = ? AND title = ? COLLATE NOCASE
            ORDER BY position, created_at, id
            LIMIT 1
            """,
            (sop_id, title),
        ).fetchone()
        if duplicate:
            item_id = str(duplicate["id"])
        else:
            item_id = _uid()
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 FROM brand_sop_checklist_items WHERE sop_id = ?",
                (sop_id,),
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO brand_sop_checklist_items
                    (id, sop_id, title, position, created_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (item_id, sop_id, title, position, created_by, now, now),
            )
    return get_brand_sop_checklist_item(business_id, sop_id, item_id)


def get_brand_sop_checklist_item(
    business_id: str,
    sop_id: str,
    item_id: str,
) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT i.*,
                   COALESCE(NULLIF(u.display_name, ''), u.username, '') AS completed_by_name
            FROM brand_sop_checklist_items i
            JOIN brand_sops s ON s.id = i.sop_id
            LEFT JOIN users u ON u.id = i.completed_by
            WHERE s.business_id = ? AND i.sop_id = ? AND i.id = ?
            """,
            (business_id, sop_id, item_id),
        ).fetchone()
    result = row_to_dict(row)
    if result:
        result["completed"] = bool(result["completed"])
    return result


def update_brand_sop_checklist_item(
    business_id: str,
    sop_id: str,
    item_id: str,
    *,
    title: Optional[str] = None,
    completed: Optional[bool] = None,
    position: Optional[int] = None,
    actor_user_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    updates: dict[str, Any] = {"updated_at": _now()}
    if title is not None:
        updates["title"] = title
    if completed is not None:
        updates.update(
            completed=int(completed),
            completed_by=actor_user_id if completed else None,
            completed_at=_now() if completed else None,
        )
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if position is not None:
            rows = conn.execute(
                """
                SELECT i.id FROM brand_sop_checklist_items i
                JOIN brand_sops s ON s.id = i.sop_id
                WHERE s.business_id = ? AND i.sop_id = ?
                ORDER BY i.position, i.created_at, i.id
                """,
                (business_id, sop_id),
            ).fetchall()
            ordered_ids = [str(row["id"]) for row in rows]
            if item_id not in ordered_ids:
                return None
            current_position = ordered_ids.index(item_id)
            target_position = max(0, min(position, len(ordered_ids) - 1))
            if current_position != target_position:
                ordered_ids.insert(target_position, ordered_ids.pop(current_position))
                conn.executemany(
                    """
                    UPDATE brand_sop_checklist_items
                    SET position = ?, updated_at = ?
                    WHERE id = ? AND sop_id = ?
                    """,
                    [
                        (index, updates["updated_at"], ordered_id, sop_id)
                        for index, ordered_id in enumerate(ordered_ids)
                    ],
                )
        columns = ", ".join(f"{key} = ?" for key in updates)
        conn.execute(
            f"""
            UPDATE brand_sop_checklist_items SET {columns}
            WHERE id = ? AND sop_id = ? AND EXISTS (
                SELECT 1 FROM brand_sops s
                WHERE s.id = brand_sop_checklist_items.sop_id AND s.business_id = ?
            )
            """,
            (*updates.values(), item_id, sop_id, business_id),
        )
    return get_brand_sop_checklist_item(business_id, sop_id, item_id)


def delete_brand_sop_checklist_item(
    business_id: str,
    sop_id: str,
    item_id: str,
) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            """
            DELETE FROM brand_sop_checklist_items
            WHERE id = ? AND sop_id = ? AND EXISTS (
                SELECT 1 FROM brand_sops s
                WHERE s.id = brand_sop_checklist_items.sop_id AND s.business_id = ?
            )
            """,
            (item_id, sop_id, business_id),
        )
    return cursor.rowcount > 0


def update_business(business_id: str, **fields: Any) -> Optional[dict[str, Any]]:
    allowed = {"name", "description", "context_md", "status", "slug", "logo_url"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not updates:
        return get_business(business_id)
    updates["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in updates)
    with connect() as conn:
        conn.execute(
            f"UPDATE businesses SET {cols} WHERE id = ?",
            (*updates.values(), business_id),
        )
    return get_business(business_id)


def set_brand_starred(user_id: str, business_id: str, starred: bool) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO brand_preferences (user_id, business_id, starred)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, business_id)
            DO UPDATE SET starred = excluded.starred
            """,
            (user_id, business_id, int(starred)),
        )


def record_brand_visit(user_id: str, business_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO brand_preferences (user_id, business_id, last_visited_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id, business_id)
            DO UPDATE SET last_visited_at = excluded.last_visited_at
            """,
            (user_id, business_id, _now()),
        )


def list_brand_preferences(user_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT business_id, starred, last_visited_at
            FROM brand_preferences
            WHERE user_id = ?
            """,
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def _plan_brand_key(name: str) -> str:
    return " ".join(str(name or "").casefold().split())


def _international_day_links(conn: sqlite3.Connection, day_ids: list[str]) -> dict[str, dict[str, list[Any]]]:
    if not day_ids:
        return {}
    marks = ",".join("?" * len(day_ids))
    result = {
        day_id: {"business_ids": [], "business_names": [], "plan_brand_names": [],
                 "campaign_event_ids": [], "task_ids": []}
        for day_id in day_ids
    }
    for row in conn.execute(
        f"SELECT l.day_id, b.id, b.name FROM international_day_brands l "
        f"JOIN businesses b ON b.id = l.business_id WHERE l.day_id IN ({marks}) ORDER BY b.name",
        day_ids,
    ):
        result[row["day_id"]]["business_ids"].append(row["id"])
        result[row["day_id"]]["business_names"].append(row["name"])
    for row in conn.execute(
        f"SELECT day_id, brand_name FROM international_day_plan_brands "
        f"WHERE day_id IN ({marks}) ORDER BY brand_name COLLATE NOCASE",
        day_ids,
    ):
        result[row["day_id"]]["plan_brand_names"].append(row["brand_name"])
    for row in conn.execute(
        f"SELECT day_id, event_id FROM international_day_campaigns WHERE day_id IN ({marks})",
        day_ids,
    ):
        result[row["day_id"]]["campaign_event_ids"].append(row["event_id"])
    for row in conn.execute(
        f"SELECT day_id, task_id FROM international_day_tasks WHERE day_id IN ({marks})",
        day_ids,
    ):
        result[row["day_id"]]["task_ids"].append(row["task_id"])
    return result


def list_international_days(
    *,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    limit: int = 250,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if from_date:
        clauses.append("event_date >= ?")
        params.append(from_date)
    if to_date:
        clauses.append("event_date <= ?")
        params.append(to_date)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))
    with connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM international_days {where} "
            "ORDER BY event_date, title COLLATE NOCASE LIMIT ?",
            params,
        ).fetchall()
        links = _international_day_links(conn, [row["id"] for row in rows])
    return [{**dict(row), **links[row["id"]]} for row in rows]


def upsert_international_day_sources(items: list[dict[str, str]]) -> dict[str, int]:
    now = _now()
    inserted = updated = 0
    with connect() as conn:
        for item in items:
            existing = conn.execute(
                "SELECT id, source_key, is_manual FROM international_days WHERE source_key = ?",
                (item["source_key"],),
            ).fetchone()
            if not existing:
                existing = conn.execute(
                    """
                    SELECT id, source_key, is_manual
                    FROM international_days
                    WHERE event_date = ? AND lower(trim(title)) = lower(trim(?))
                    ORDER BY is_manual DESC
                    LIMIT 1
                    """,
                    (item["event_date"], item["title"]),
                ).fetchone()
            if existing and existing["is_manual"]:
                continue
            if existing and existing["source_key"] != item["source_key"]:
                conn.execute(
                    """
                    UPDATE international_days
                    SET title = ?, event_date = ?, category = ?, description = ?,
                        source_url = ?, source_name = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        item["title"], item["event_date"],
                        item.get("category", "Observance"),
                        item.get("description", ""), item.get("source_url", ""),
                        item.get("source_name", "United Nations"), now, existing["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO international_days
                        (id, source_key, title, event_date, category, description, source_url,
                         source_name, is_manual, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    ON CONFLICT(source_key) DO UPDATE SET
                        title = excluded.title,
                        event_date = excluded.event_date,
                        category = excluded.category,
                        description = excluded.description,
                        source_url = excluded.source_url,
                        source_name = excluded.source_name,
                        updated_at = excluded.updated_at
                    """,
                    (
                        _uid(), item["source_key"], item["title"], item["event_date"],
                        item.get("category", "Observance"),
                        item.get("description", ""), item.get("source_url", ""),
                        item.get("source_name", "United Nations"), now, now,
                    ),
                )
            if existing:
                updated += 1
            else:
                inserted += 1
    return {"created": inserted, "updated": updated}


def save_international_day(
    *,
    title: str,
    event_date: str,
    description: str,
    source_url: str,
    source_name: str,
    category: str = "Observance",
    actor_user_id: str,
    business_ids: list[str],
    plan_brand_names: list[str],
    campaign_event_ids: list[str],
    task_ids: list[str],
    day_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    now = _now()
    normalized_title = " ".join(title.casefold().split())
    with connect() as conn:
        if day_id:
            existing = conn.execute(
                "SELECT * FROM international_days WHERE id = ? AND is_manual = 1",
                (day_id,),
            ).fetchone()
            if not existing:
                return None
            duplicate = conn.execute(
                """
                SELECT id FROM international_days
                WHERE id != ? AND event_date = ? AND lower(trim(title)) = ?
                """,
                (day_id, event_date, normalized_title),
            ).fetchone()
            if duplicate:
                raise ValueError("An international day with this title and date already exists.")
            conn.execute(
                """
                UPDATE international_days
                SET title = ?, event_date = ?, category = ?, description = ?, source_url = ?,
                    source_name = ?, updated_by = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    title, event_date, category, description, source_url,
                    source_name, actor_user_id, now, day_id,
                ),
            )
        else:
            duplicate = conn.execute(
                """
                SELECT id FROM international_days
                WHERE event_date = ? AND lower(trim(title)) = ?
                """,
                (event_date, normalized_title),
            ).fetchone()
            if duplicate:
                raise ValueError("An international day with this title and date already exists.")
            day_id = _uid()
            conn.execute(
                """
                INSERT INTO international_days
                    (id, source_key, title, event_date, category, description, source_url,
                     source_name, is_manual, created_by, updated_by, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                """,
                (
                    day_id, f"manual:{day_id}", title, event_date, category,
                    description, source_url, source_name or "Manual",
                    actor_user_id, actor_user_id, now, now,
                ),
            )
        for table in (
            "international_day_brands", "international_day_plan_brands",
            "international_day_campaigns", "international_day_tasks",
        ):
            conn.execute(f"DELETE FROM {table} WHERE day_id = ?", (day_id,))
        conn.executemany(
            "INSERT INTO international_day_brands (day_id, business_id) VALUES (?, ?)",
            [(day_id, value) for value in dict.fromkeys(business_ids)],
        )
        conn.executemany(
            "INSERT INTO international_day_plan_brands (day_id, brand_key, brand_name) VALUES (?, ?, ?)",
            [
                (day_id, _plan_brand_key(value), value.strip())
                for value in dict.fromkeys(plan_brand_names) if value.strip()
            ],
        )
        conn.executemany(
            "INSERT INTO international_day_campaigns (day_id, event_id) VALUES (?, ?)",
            [(day_id, value) for value in dict.fromkeys(campaign_event_ids)],
        )
        conn.executemany(
            "INSERT INTO international_day_tasks (day_id, task_id) VALUES (?, ?)",
            [(day_id, value) for value in dict.fromkeys(task_ids)],
        )
    return next((row for row in list_international_days(limit=500) if row["id"] == day_id), None)


def delete_manual_international_day(day_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "DELETE FROM international_days WHERE id = ? AND is_manual = 1",
            (day_id,),
        )
    return cursor.rowcount == 1


def process_international_day_reminders(now: Optional[datetime] = None) -> int:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    today = current.astimezone(ZoneInfo("Asia/Karachi")).date()
    through = (today + timedelta(days=2)).isoformat()
    created = 0
    with connect() as conn:
        days = conn.execute(
            """
            SELECT id, title, event_date FROM international_days
            WHERE event_date = ?
            """,
            (through,),
        ).fetchall()
        for day in days:
            days_remaining = (date.fromisoformat(day["event_date"]) - today).days
            recipients = conn.execute(
                "SELECT id FROM users WHERE status = 'active'"
            ).fetchall()
            for recipient in recipients:
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO notifications
                        (id, recipient_user_id, notification_type, source_id, title, body,
                         target_url, created_at)
                    VALUES (?, ?, 'event', ?, ?, ?, ?, ?)
                    """,
                    (
                        _uid(), recipient["id"],
                        f"international-day:{day['id']}:{day['event_date']}:2day-reminder",
                        f"International day in {days_remaining} day(s): {day['title']}",
                        f"{day['event_date']} · Review the linked brand, campaign, publishing plan, or task.",
                        f"/#calendar/international-days/{day['id']}",
                        _now(),
                    ),
                )
                created += cursor.rowcount
    return created


def _replace_publishing_event_brands(
    conn: sqlite3.Connection,
    event_id: str,
    brand_names: Optional[list[str]],
) -> None:
    conn.execute(
        "DELETE FROM publishing_event_brands WHERE event_id = ?", (event_id,)
    )
    seen: set[str] = set()
    for name in brand_names or []:
        display = str(name).strip()
        key = _plan_brand_key(display)
        if not display or key in seen:
            continue
        seen.add(key)
        conn.execute(
            "INSERT OR IGNORE INTO publishing_event_brands (event_id, brand_key, brand_name) "
            "VALUES (?, ?, ?)",
            (event_id, key, display),
        )


def _publishing_event_brands_map(
    conn: sqlite3.Connection, event_ids: list[str]
) -> dict[str, list[str]]:
    if not event_ids:
        return {}
    marks = ",".join("?" * len(event_ids))
    rows = conn.execute(
        f"""
        SELECT event_id, brand_name FROM publishing_event_brands
        WHERE event_id IN ({marks}) ORDER BY brand_name COLLATE NOCASE
        """,
        event_ids,
    ).fetchall()
    result: dict[str, list[str]] = {}
    for row in rows:
        result.setdefault(row["event_id"], []).append(row["brand_name"])
    return result


def create_workspace_event(
    business_id: str,
    title: str,
    event_type: str,
    starts_at: str,
    notes: str = "",
    created_by: Optional[str] = None,
    business_ids: Optional[list[str]] = None,
    ends_at: Optional[str] = None,
    plan_brand_names: Optional[list[str]] = None,
) -> dict[str, Any]:
    event_id = _uid()
    businesses = list(dict.fromkeys(business_ids or [business_id]))
    if not businesses:
        raise ValueError("An event must have at least one participating brand.")
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO workspace_events
                (id, business_id, title, event_type, starts_at, ends_at, notes, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id, businesses[0], title, event_type, starts_at, ends_at,
                notes, created_by, now,
            ),
        )
        conn.executemany(
            "INSERT INTO workspace_event_brands (event_id, business_id) VALUES (?, ?)",
            [(event_id, item) for item in businesses],
        )
        _replace_publishing_event_brands(conn, event_id, plan_brand_names)
        _notify_event_recipients(
            conn,
            event_id=event_id,
            title=title,
            starts_at=starts_at,
            ends_at=ends_at,
            actor_id=created_by,
            now=now,
            update=False,
        )
    return get_workspace_event(event_id) or {}


def update_workspace_event(
    event_id: str,
    *,
    business_ids: list[str],
    title: str,
    event_type: str,
    starts_at: str,
    ends_at: Optional[str],
    notes: str,
    updated_by: Optional[str],
    plan_brand_names: Optional[list[str]] = None,
) -> Optional[dict[str, Any]]:
    businesses = list(dict.fromkeys(business_ids))
    if not businesses:
        raise ValueError("An event must have at least one participating brand.")
    now = _now()
    with connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM workspace_events WHERE id = ?", (event_id,)
        ).fetchone():
            return None
        conn.execute(
            """
            UPDATE workspace_events
            SET business_id = ?, title = ?, event_type = ?, starts_at = ?,
                ends_at = ?, notes = ?
            WHERE id = ?
            """,
            (
                businesses[0], title, event_type, starts_at, ends_at, notes, event_id,
            ),
        )
        conn.execute(
            "DELETE FROM workspace_event_brands WHERE event_id = ?", (event_id,)
        )
        conn.executemany(
            "INSERT INTO workspace_event_brands (event_id, business_id) VALUES (?, ?)",
            [(event_id, item) for item in businesses],
        )
        if plan_brand_names is not None:
            _replace_publishing_event_brands(conn, event_id, plan_brand_names)
        _notify_event_recipients(
            conn,
            event_id=event_id,
            title=title,
            starts_at=starts_at,
            ends_at=ends_at,
            actor_id=updated_by,
            now=now,
            update=True,
        )
    return get_workspace_event(event_id)


def _notify_event_recipients(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    title: str,
    starts_at: str,
    ends_at: Optional[str],
    actor_id: Optional[str],
    now: str,
    update: bool,
) -> None:
    event_label = "Event updated" if update else "New event"
    source_id = f"{event_id}:update:{_uid()}" if update else event_id
    date_text = f"{starts_at}" if not ends_at else f"{starts_at} – {ends_at}"
    conn.execute(
        """
        INSERT OR IGNORE INTO notifications
            (id, recipient_user_id, actor_user_id, notification_type, source_id,
             title, body, target_url, created_at)
        SELECT lower(hex(randomblob(6))), id, ?, ?, ?, ?, ?, ?, ?
        FROM users WHERE status = 'active'
        """,
        (
            actor_id,
            "event_update" if update else "event",
            source_id,
            f"{event_label}: {title}",
            date_text,
            f"/?event={event_id}",
            now,
        ),
    )


def delete_workspace_event(event_id: str) -> bool:
    with connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM workspace_events WHERE id = ?", (event_id,)
        ).fetchone():
            return False
        conn.execute(
            """
            DELETE FROM notifications
            WHERE source_id = ? OR source_id LIKE ?
            """,
            (event_id, f"{event_id}:update:%"),
        )
        conn.execute("DELETE FROM workspace_events WHERE id = ?", (event_id,))
    return True


def set_workspace_event_status(event_id: str, status: str) -> Optional[dict[str, Any]]:
    """Archive or restore an event without deleting its history."""
    if status not in ("active", "archived"):
        raise ValueError("status must be active or archived")
    with connect() as conn:
        cur = conn.execute(
            "UPDATE workspace_events SET status = ? WHERE id = ?",
            (status, event_id),
        )
        if not cur.rowcount:
            return None
    return get_workspace_event(event_id)


def get_workspace_event(event_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT e.*, b.name AS business_name, b.logo_url AS business_logo_url
            FROM workspace_events e
            JOIN businesses b ON b.id = e.business_id
            WHERE e.id = ?
            """,
            (event_id,),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["status"] = result.get("status") or "active"
        result["plan_brand_names"] = _publishing_event_brands_map(conn, [event_id]).get(event_id, [])
        related = conn.execute(
            """
            SELECT eb.business_id, b.name
            FROM workspace_event_brands eb
            JOIN businesses b ON b.id = eb.business_id
            WHERE eb.event_id = ?
            ORDER BY b.name
            """,
            (event_id,),
        ).fetchall()
    if not related:
        result["business_ids"] = [result["business_id"]]
        result["business_names"] = [result["business_name"]]
    else:
        result["business_ids"] = [item["business_id"] for item in related]
        result["business_names"] = [item["name"] for item in related]
    return result


def import_google_sheet_event(
    *,
    source_ref: str,
    title: str,
    event_type: str,
    starts_at: str,
    business_ids: list[str],
    notes: str,
) -> tuple[str, str]:
    brands = list(dict.fromkeys(business_ids))
    if not brands:
        raise ValueError("An imported event must have at least one participating brand.")
    with connect() as conn:
        existing = conn.execute(
            "SELECT * FROM workspace_events WHERE source_ref = ?",
            (source_ref,),
        ).fetchone()
        if existing:
            current_brands = [
                row["business_id"]
                for row in conn.execute(
                    "SELECT business_id FROM workspace_event_brands WHERE event_id = ?",
                    (existing["id"],),
                ).fetchall()
            ]
            same = (
                existing["title"] == title
                and existing["event_type"] == event_type
                and existing["starts_at"] == starts_at
                and existing["notes"] == notes
                and set(current_brands) == set(brands)
            )
            return ("unchanged" if same else "conflict", existing["id"])

        event_id = _uid()
        now = _now()
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO workspace_events
                (id, business_id, title, event_type, starts_at, ends_at, notes,
                 source_ref, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, NULL, ?, ?, NULL, ?)
            """,
            (
                event_id,
                brands[0],
                title,
                event_type,
                starts_at,
                notes,
                source_ref,
                now,
            ),
        )
        if not inserted.rowcount:
            existing = conn.execute(
                "SELECT id FROM workspace_events WHERE source_ref = ?",
                (source_ref,),
            ).fetchone()
            return ("conflict", existing["id"]) if existing else ("conflict", "")
        conn.executemany(
            "INSERT INTO workspace_event_brands (event_id, business_id) VALUES (?, ?)",
            [(event_id, business_id) for business_id in brands],
        )
    return "created", event_id


def list_workspace_events(
    *,
    business_id: Optional[str] = None,
    business_ids: Optional[list[str]] = None,
    from_time: Optional[str] = None,
    limit: int = 100,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if not include_archived:
        clauses.append("e.status != 'archived'")
    if business_id:
        clauses.append(
            "EXISTS (SELECT 1 FROM workspace_event_brands eb WHERE eb.event_id = e.id AND eb.business_id = ?)"
        )
        params.append(business_id)
    if business_ids is not None:
        if not business_ids:
            return []
        clauses.append(
            "EXISTS (SELECT 1 FROM workspace_event_brands eb "
            f"WHERE eb.event_id = e.id AND eb.business_id IN ({','.join('?' * len(business_ids))}))"
        )
        params.extend(business_ids)
    if from_time:
        clauses.append("COALESCE(e.ends_at, e.starts_at) >= ?")
        params.append(from_time)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    params.append(limit)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT e.*, b.name AS business_name, b.logo_url AS business_logo_url
            FROM workspace_events e
            JOIN businesses b ON b.id = e.business_id
            {where}
            ORDER BY e.starts_at ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        result = [dict(row) for row in rows]
        if result:
            ids = [row["id"] for row in result]
            brand_rows = conn.execute(
                f"""
                SELECT eb.event_id, eb.business_id, b.name
                FROM workspace_event_brands eb
                JOIN businesses b ON b.id = eb.business_id
                WHERE eb.event_id IN ({','.join('?' * len(ids))})
                ORDER BY b.name
                """,
                ids,
            ).fetchall()
        else:
            brand_rows = []
    brands_by_event: dict[str, list[dict[str, str]]] = {}
    for brand in brand_rows:
        brands_by_event.setdefault(brand["event_id"], []).append(
            {"id": brand["business_id"], "name": brand["name"]}
        )
    with connect() as conn:
        plan_brands_by_event = _publishing_event_brands_map(
            conn, [row["id"] for row in result]
        )
    for event in result:
        brands = brands_by_event.get(event["id"], [])
        if not brands:
            brands = [{"id": event["business_id"], "name": event["business_name"]}]
        event["business_ids"] = [brand["id"] for brand in brands]
        event["business_names"] = [brand["name"] for brand in brands]
        event["status"] = event.get("status") or "active"
        event["plan_brand_names"] = plan_brands_by_event.get(event["id"], [])
    return result


def list_recent_activity(
    limit: int = 8,
    viewer: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    vis, vis_params = _visibility_clause(viewer)
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.status, t.updated_at, b.id AS business_id,
                   b.name AS business_name, b.logo_url AS business_logo_url
            FROM tasks t
            JOIN businesses b ON b.id = t.business_id
            LEFT JOIN departments d ON d.id = t.department_id
            WHERE 1 = 1
              {visibility}
            ORDER BY t.updated_at DESC
            LIMIT ?
            """.format(visibility=f"AND {vis}" if vis else ""),
            [*vis_params, limit],
        ).fetchall()
    return [dict(row) for row in rows]


# ── Departments ─────────────────────────────────────────────


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "department"


def get_department(department_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM departments WHERE id = ?", (department_id,)).fetchone()
    return row_to_dict(row)


def list_departments(
    viewer: Optional[dict[str, Any]] = None,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    """List departments visible to the viewer, with scoped task counts."""
    clauses = []
    params: list[Any] = []
    if not include_inactive:
        clauses.append("d.status = 'active'")
    if viewer and viewer.get("role") != "super_admin":
        clauses.append(
            "d.id IN (SELECT department_id FROM department_members WHERE user_id = ?)"
        )
        params.append(str(viewer["id"]))
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    with connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                f"""
                SELECT d.*,
                       (SELECT COALESCE(NULLIF(lu.display_name, ''), lu.username)
                        FROM users lu WHERE lu.id = d.lead_user_id) AS lead_name,
                       (SELECT COUNT(*) FROM department_members m
                             JOIN users u ON u.id = m.user_id
                             WHERE m.department_id = d.id AND u.status = 'active') AS member_count
                FROM departments d {where} ORDER BY d.sort_order, d.name
                """,
                params,
            )
        ]
    vis, vis_params = _visibility_clause(viewer)
    today = date.today().isoformat()
    with connect() as conn:
        counts = {
            r["department_id"]: r
            for r in conn.execute(
                f"""
                SELECT t.department_id,
                  COUNT(*) AS open_count,
                  SUM(CASE WHEN t.deadline IS NOT NULL AND t.deadline != ''
                           AND substr(t.deadline, 1, 10) < ? THEN 1 ELSE 0 END) AS overdue_count,
                  SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM task_assignees ua WHERE ua.task_id = t.id)
                           THEN 1 ELSE 0 END) AS unassigned_count
                FROM tasks t LEFT JOIN departments d ON d.id = t.department_id
                WHERE t.department_id IS NOT NULL AND t.status NOT IN ('done', 'cancelled')
                {('AND ' + vis) if vis else ''}
                GROUP BY t.department_id
                """,
                [today, *vis_params],
            )
        }
    for row in rows:
        c = counts.get(row["id"])
        row["open_count"] = int(c["open_count"]) if c else 0
        row["overdue_count"] = int(c["overdue_count"] or 0) if c else 0
        row["unassigned_count"] = int(c["unassigned_count"] or 0) if c else 0
    return rows


def create_department(
    name: str, description: str = "", color: str = "#6366f1", icon: str = ""
) -> dict[str, Any]:
    name = name.strip()
    base = _slugify(name)
    slug = base
    with connect() as conn:
        if conn.execute("SELECT 1 FROM departments WHERE name = ? COLLATE NOCASE", (name,)).fetchone():
            raise ValueError("A department with that name already exists.")
        suffix = 2
        while conn.execute("SELECT 1 FROM departments WHERE slug = ?", (slug,)).fetchone():
            slug = f"{base}-{suffix}"
            suffix += 1
        order = conn.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 FROM departments").fetchone()[0]
        did = _uid()
        now = _now()
        conn.execute(
            """
            INSERT INTO departments
                (id, name, slug, description, color, icon, sort_order, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (did, name, slug, description.strip(), color, icon.strip(), order, now, now),
        )
    return get_department(did) or {}


def update_department(department_id: str, **fields: Any) -> Optional[dict[str, Any]]:
    allowed = {"name", "description", "color", "icon", "sort_order", "status"}
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "name" in updates:
        updates["name"] = str(updates["name"]).strip()
        with connect() as conn:
            clash = conn.execute(
                "SELECT 1 FROM departments WHERE name = ? COLLATE NOCASE AND id != ?",
                (updates["name"], department_id),
            ).fetchone()
        if clash:
            raise ValueError("A department with that name already exists.")
    if not updates:
        return get_department(department_id)
    updates["updated_at"] = _now()
    cols = ", ".join(f"{k} = ?" for k in updates)
    with connect() as conn:
        conn.execute(f"UPDATE departments SET {cols} WHERE id = ?", (*updates.values(), department_id))
    return get_department(department_id)


def list_department_members(department_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.username, COALESCE(NULLIF(u.display_name, ''), u.username) AS display_name,
                   u.role, u.status, m.created_at AS joined_at
            FROM department_members m JOIN users u ON u.id = m.user_id
            WHERE m.department_id = ? ORDER BY display_name COLLATE NOCASE
            """,
            (department_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def add_department_member(department_id: str, user_id: str, added_by: Optional[str]) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO department_members (department_id, user_id, added_by, created_at) "
            "VALUES (?, ?, ?, ?)",
            (department_id, user_id, added_by, _now()),
        )


def remove_department_member(department_id: str, user_id: str) -> bool:
    """Only membership is removed; assignments, comments and time logs stay as history."""
    with connect() as conn:
        cur = conn.execute(
            "DELETE FROM department_members WHERE department_id = ? AND user_id = ?",
            (department_id, user_id),
        )
        conn.execute(
            "UPDATE departments SET lead_user_id = NULL, updated_at = ? "
            "WHERE id = ? AND lead_user_id = ?",
            (_now(), department_id, user_id),
        )
    return cur.rowcount == 1


def set_department_lead(department_id: str, user_id: Optional[str]) -> Optional[dict[str, Any]]:
    """Assign, change (user_id) or remove (None) the lead; the lead must be an active member."""
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM departments WHERE id = ?", (department_id,)).fetchone():
            return None
        if user_id is not None:
            ok = conn.execute(
                """
                SELECT 1 FROM department_members m JOIN users u ON u.id = m.user_id
                WHERE m.department_id = ? AND m.user_id = ? AND u.status = 'active'
                """,
                (department_id, user_id),
            ).fetchone()
            if not ok:
                raise ValueError("The lead must be an active employee of this department.")
        conn.execute(
            "UPDATE departments SET lead_user_id = ?, updated_at = ? WHERE id = ?",
            (user_id, _now(), department_id),
        )
    return get_department(department_id)


def led_department_ids(user_id: str) -> list[str]:
    """Active departments this user currently leads (and still belongs to)."""
    with connect() as conn:
        return [
            r["id"]
            for r in conn.execute(
                """
                SELECT d.id FROM departments d
                JOIN department_members m ON m.department_id = d.id AND m.user_id = d.lead_user_id
                WHERE d.lead_user_id = ? AND d.status = 'active'
                """,
                (user_id,),
            )
        ]


def department_lead_user_ids() -> list[str]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT d.lead_user_id
            FROM departments d
            JOIN users u ON u.id = d.lead_user_id AND u.status = 'active'
            JOIN department_members m
              ON m.department_id = d.id AND m.user_id = d.lead_user_id
            WHERE d.status = 'active'
            ORDER BY d.lead_user_id
            """
        ).fetchall()
    return [str(row["lead_user_id"]) for row in rows]


def user_department_ids(user_id: str) -> list[str]:
    with connect() as conn:
        return [
            r["department_id"]
            for r in conn.execute(
                "SELECT department_id FROM department_members WHERE user_id = ?", (user_id,)
            )
        ]


def users_department_map() -> dict[str, list[str]]:
    with connect() as conn:
        result: dict[str, list[str]] = {}
        for r in conn.execute("SELECT department_id, user_id FROM department_members"):
            result.setdefault(r["user_id"], []).append(r["department_id"])
    return result


# ── Tasks ───────────────────────────────────────────────────


def create_task(
    business_id: str,
    title: str,
    category: str = "other",
    owner: str = "me",
    priority: str = "P2",
    deadline: Optional[str] = None,
    due_at: Optional[str] = None,
    status: str = "open",
    next_follow_up: Optional[str] = None,
    waiting_on: str = "",
    notes: str = "",
    source: str = "manual",
    source_ref: str = "",
    actor_user_id: Optional[str] = None,
    department_id: Optional[str] = None,
    assignee_ids: Optional[list[str]] = None,
    checklist: Optional[list[dict[str, Any]]] = None,
    links: Optional[list[dict[str, Any]]] = None,
    requires_approval: bool = False,
    approver_user_id: Optional[str] = None,
    triage_status: str = "approved",
    creatives_required: int = 0,
    is_verbal_assignment: bool = False,
) -> dict[str, Any]:
    """Insert a task. `owner` is a legacy username; a matching user becomes the assignee."""
    tid = _uid()
    now = _now()
    ids = list(assignee_ids or [])
    if not ids and owner and owner != "me":
        legacy_owner = get_user_by_username(owner)
        if legacy_owner:
            ids = [legacy_owner["id"]]
    ids = _active_user_ids(ids)
    owner_name = _owner_label(ids) if ids else (owner or "me")
    normalized_due_at = normalize_task_due_at(due_at or deadline)
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                id, business_id, title, category, owner, priority, deadline, status,
                next_follow_up, waiting_on, notes, source, source_ref, created_at, updated_at,
                department_id, created_by, checklist_json, links_json, triage_status, due_at,
                creatives_required, is_verbal_assignment
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                business_id,
                title,
                category,
                owner_name,
                priority,
                deadline,
                status,
                next_follow_up,
                waiting_on,
                notes,
                source,
                source_ref,
                now,
                now,
                department_id,
                actor_user_id,
                json.dumps(checklist or []),
                json.dumps(links or []),
                triage_status,
                normalized_due_at,
                max(0, int(creatives_required or 0)),
                1 if is_verbal_assignment else 0,
            ),
        )
        _store_task_checklist(conn, tid, checklist or [])
        for user_id in ids:
            conn.execute(
                "INSERT OR IGNORE INTO task_assignees (task_id, user_id, assigned_by, assigned_at) "
                "VALUES (?, ?, ?, ?)",
                (tid, user_id, actor_user_id, now),
            )
            conn.execute(
                """
                INSERT INTO task_assignment_history
                    (id, task_id, user_id, assigned_by, assigned_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (_uid(), tid, user_id, actor_user_id, now),
            )
            conn.execute(
                """
                INSERT INTO task_events
                    (id, task_id, actor_user_id, event_type, created_at)
                VALUES (?, ?, ?, 'assigned', ?)
                """,
                (_uid(), tid, actor_user_id, now),
            )
        conn.execute(
            """
            INSERT INTO task_events
                (id, task_id, actor_user_id, event_type, new_status, created_at)
            VALUES (?, ?, ?, 'created', ?, ?)
            """,
            (_uid(), tid, actor_user_id, status, now),
        )
        if triage_status == "pending":
            conn.execute(
                """
                INSERT INTO task_events
                    (id, task_id, actor_user_id, event_type, comment, created_at)
                VALUES (?, ?, ?, 'triage_requested', 'Employee task request submitted', ?)
                """,
                (_uid(), tid, actor_user_id, now),
            )
    task = get_task(tid)
    if task and task["status"] in TIMER_STATUSES:
        start_task_timer(task, actor_user_id)
    return get_task(tid)  # type: ignore


def create_verbal_task_request(
    *,
    title: str,
    description: str,
    business_id: str,
    department_id: str,
    verbally_assigned_by: str,
    intended_assignee_id: str,
    received_date: str,
    due_date: Optional[str],
    priority: str,
    notes: str,
    requested_by: str,
    assigned_approver_user_id: Optional[str] = None,
) -> dict[str, Any]:
    request_id = _uid()
    now = _now()
    with connect() as conn:
        requester = conn.execute(
            "SELECT COALESCE(NULLIF(display_name, ''), username) AS name FROM users WHERE id = ?",
            (requested_by,),
        ).fetchone()
        assignee = conn.execute(
            "SELECT COALESCE(NULLIF(display_name, ''), username) AS name FROM users WHERE id = ?",
            (intended_assignee_id,),
        ).fetchone()
        conn.execute(
            """
            INSERT INTO verbal_task_requests
                (id, title, description, business_id, department_id,
                 verbally_assigned_by, intended_assignee_id, received_date, due_date,
                 priority, notes, requested_by, requested_by_name,
                 intended_assignee_name, assigned_approver_user_id, requested_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                request_id, title, description, business_id, department_id,
                verbally_assigned_by, intended_assignee_id, received_date, due_date,
                priority, notes, requested_by, requester["name"] if requester else "",
                assignee["name"] if assignee else "", assigned_approver_user_id, now,
            ),
        )
    return get_verbal_task_request(request_id) or {}


def _verbal_task_request_dict(
    conn: sqlite3.Connection, request_id: str
) -> Optional[dict[str, Any]]:
    row = conn.execute(
        """
        SELECT r.*, b.name AS business_name, d.name AS department_name,
               COALESCE(NULLIF(r.requested_by_name, ''), requester.display_name, requester.username, 'Unknown') AS requester_name,
               COALESCE(NULLIF(r.intended_assignee_name, ''), assignee.display_name, assignee.username, 'Unknown') AS intended_assignee_name,
               COALESCE(decider.display_name, decider.username, '') AS decided_by_name,
               COALESCE(approver.display_name, approver.username, '') AS assigned_approver_name
        FROM verbal_task_requests r
        JOIN businesses b ON b.id = r.business_id
        JOIN departments d ON d.id = r.department_id
        LEFT JOIN users requester ON requester.id = r.requested_by
        LEFT JOIN users assignee ON assignee.id = r.intended_assignee_id
        LEFT JOIN users decider ON decider.id = r.decided_by
        LEFT JOIN users approver ON approver.id = r.assigned_approver_user_id
        WHERE r.id = ?
        """,
        (request_id,),
    ).fetchone()
    return dict(row) if row else None


def get_verbal_task_request(request_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        return _verbal_task_request_dict(conn, request_id)


def list_verbal_task_requests(
    *,
    status: Optional[str] = None,
    requested_by: Optional[str] = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("r.status = ?")
        params.append(status)
    if requested_by:
        clauses.append("r.requested_by = ?")
        params.append(requested_by)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT r.*, b.name AS business_name, d.name AS department_name,
                   COALESCE(NULLIF(r.requested_by_name, ''), requester.display_name, requester.username, 'Unknown') AS requester_name,
                   COALESCE(NULLIF(r.intended_assignee_name, ''), assignee.display_name, assignee.username, 'Unknown') AS intended_assignee_name,
                   COALESCE(decider.display_name, decider.username, '') AS decided_by_name,
                   COALESCE(approver.display_name, approver.username, '') AS assigned_approver_name
            FROM verbal_task_requests r
            JOIN businesses b ON b.id = r.business_id
            JOIN departments d ON d.id = r.department_id
            LEFT JOIN users requester ON requester.id = r.requested_by
            LEFT JOIN users assignee ON assignee.id = r.intended_assignee_id
            LEFT JOIN users decider ON decider.id = r.decided_by
            LEFT JOIN users approver ON approver.id = r.assigned_approver_user_id
            {where}
            ORDER BY r.requested_at DESC, r.id DESC
            LIMIT 500
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def decide_verbal_task_request(
    request_id: str,
    *,
    actor_user_id: str,
    action: str,
    reason: str,
) -> Optional[dict[str, Any]]:
    if action not in ("approve", "reject"):
        raise ValueError("Choose approve or reject.")
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT * FROM verbal_task_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
        if not request:
            return None
        if request["status"] != "pending":
            raise ValueError("This verbal task request has already been decided.")
        if action == "approve":
            assignee = conn.execute(
                """
                SELECT u.id, u.username FROM users u
                JOIN department_members dm ON dm.user_id = u.id
                WHERE u.id = ? AND u.status = 'active' AND dm.department_id = ?
                """,
                (request["intended_assignee_id"], request["department_id"]),
            ).fetchone()
            if not assignee:
                raise ValueError("The intended assignee is no longer active in this department.")
            task_id = _uid()
            task_title = request["title"]
            task_notes = (
                f"{request['description']}\n\nVerbal assignment details\n"
                f"Verbally assigned by: {request['verbally_assigned_by']}\n"
                f"Received date: {request['received_date']}\n"
                f"Notes: {request['notes']}"
            ).strip()
            conn.execute(
                """
                INSERT INTO tasks
                    (id, business_id, title, category, owner, priority, deadline, due_at, status,
                     notes, source, source_ref, created_at, updated_at, department_id,
                     created_by, triage_status, is_verbal_assignment)
                VALUES (?, ?, ?, 'verbal_assignment', ?, ?, ?, ?, 'open', ?,
                        'verbal_assignment', ?, ?, ?, ?, ?, 'approved', 1)
                """,
                (
                    task_id, request["business_id"], task_title, assignee["username"],
                    request["priority"], request["due_date"],
                    normalize_task_due_at(request["due_date"]), task_notes,
                    f"verbal-request:{request_id}", now, now, request["department_id"],
                    actor_user_id,
                ),
            )
            conn.execute(
                """
                INSERT INTO task_assignees
                    (task_id, user_id, assigned_by, assigned_at)
                VALUES (?, ?, ?, ?)
                """,
                (task_id, assignee["id"], actor_user_id, now),
            )
            conn.execute(
                """
                INSERT INTO task_assignment_history
                    (id, task_id, user_id, assigned_by, assigned_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (_uid(), task_id, assignee["id"], actor_user_id, now),
            )
            conn.execute(
                """
                INSERT INTO task_events
                    (id, task_id, actor_user_id, event_type, comment, created_at)
                VALUES (?, ?, ?, 'created', ?, ?)
                """,
                (_uid(), task_id, actor_user_id, f"Approved verbal assignment request {request_id}", now),
            )
        else:
            task_id = None
        cursor = conn.execute(
            """
            UPDATE verbal_task_requests
            SET status = ?, decision_reason = ?, decided_by = ?, decided_at = ?, task_id = ?
            WHERE id = ? AND status = 'pending'
            """,
            (
                "approved" if action == "approve" else "rejected",
                reason.strip(), actor_user_id, now, task_id, request_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("This verbal task request has already been decided.")
        return _verbal_task_request_dict(conn, request_id)


def _active_user_ids(user_ids: list[str]) -> list[str]:
    """Deduplicated ids of existing active users, in the order given."""
    unique = list(dict.fromkeys(str(u) for u in user_ids if u))
    if not unique:
        return []
    marks = ",".join("?" * len(unique))
    with connect() as conn:
        found = {
            r["id"]
            for r in conn.execute(
                f"SELECT id FROM users WHERE status = 'active' AND id IN ({marks})", unique
            )
        }
    return [u for u in unique if u in found]


def _owner_label(user_ids: list[str]) -> str:
    """Legacy `owner` column: username of the first assignee."""
    if not user_ids:
        return "me"
    user = get_user(user_ids[0])
    return user["username"] if user else "me"


def _json_list(raw: Any) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _store_task_checklist(
    conn: sqlite3.Connection, task_id: str, checklist: list[dict[str, Any]]
) -> None:
    conn.execute("DELETE FROM task_checklist_items WHERE task_id = ?", (task_id,))
    for position, item in enumerate(checklist):
        label = str(item.get("text") or item.get("label") or "").strip()
        if not label:
            continue
        conn.execute(
            """
            INSERT INTO task_checklist_items (id, task_id, label, is_checked, position)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                _uid(), task_id, label[:300],
                1 if item.get("done", item.get("checked", False)) else 0,
                position,
            ),
        )


_TASK_SELECT = """
    SELECT t.*, b.name AS business_name, b.slug AS business_slug,
      d.name AS department_name, d.slug AS department_slug,
      d.color AS department_color, d.icon AS department_icon,
      d.status AS department_status,
      COALESCE(cu.display_name, cu.username) AS created_by_name,
      (SELECT COALESCE(SUM(strftime('%s', e.ended_at) - strftime('%s', e.started_at)), 0)
         FROM task_time_entries e
         WHERE e.task_id = t.id AND e.ended_at IS NOT NULL) AS tracked_seconds,
      (SELECT MIN(e.started_at) FROM task_time_entries e
         WHERE e.task_id = t.id AND e.ended_at IS NULL) AS timer_started_at
    FROM tasks t
    JOIN businesses b ON b.id = t.business_id
    LEFT JOIN departments d ON d.id = t.department_id
    LEFT JOIN users cu ON cu.id = t.created_by
"""


def _visibility_clause(viewer: Optional[dict[str, Any]]) -> tuple[str, list[Any]]:
    if viewer is None or viewer.get("role") == "super_admin":
        return "", []
    user_id = str(viewer["id"])
    department_member = (
        "EXISTS (SELECT 1 FROM department_members visible_member "
        "WHERE visible_member.department_id = t.department_id "
        "AND visible_member.user_id = ?)"
    )
    personal_task = (
        "t.department_id IS NULL AND (t.created_by = ? OR EXISTS "
        "(SELECT 1 FROM task_assignees visible_assignee "
        "WHERE visible_assignee.task_id = t.id AND visible_assignee.user_id = ?))"
    )
    own_request = "(t.created_by = ? AND t.triage_status = 'pending')"
    return f"({department_member} OR {personal_task} OR {own_request})", [
        user_id, user_id, user_id, user_id,
    ]


def _time_visibility_clause(viewer: Optional[dict[str, Any]]) -> tuple[str, list[Any]]:
    """Keep time-entry visibility scoped even though task details are workspace-wide."""
    if viewer is None or viewer.get("role") == "super_admin":
        return "", []
    uid = viewer["id"]
    return (
        "(EXISTS (SELECT 1 FROM task_assignees va WHERE va.task_id = t.id AND va.user_id = ?) "
        "OR (d.status = 'active' AND t.department_id IN "
        "(SELECT dm.department_id FROM department_members dm WHERE dm.user_id = ?)))",
        [uid, uid],
    )


def _status_clause(status: str) -> tuple[str, list[Any]]:
    values = STATUS_GROUPS.get(status, (status,))
    return f"t.status IN ({','.join('?' * len(values))})", list(values)


def _enrich_tasks(
    conn: sqlite3.Connection,
    rows: list[sqlite3.Row],
    viewer_id: Optional[str],
) -> list[dict[str, Any]]:
    tasks = [dict(r) for r in rows]
    if not tasks:
        return tasks
    ids = [t["id"] for t in tasks]
    marks = ",".join("?" * len(ids))
    acknowledged_at: dict[str, str] = {}
    if viewer_id:
        acknowledged_at = {
            r["task_id"]: r["acknowledged_at"]
            for r in conn.execute(
                f"SELECT task_id, acknowledged_at FROM task_acknowledgements "
                f"WHERE user_id = ? AND task_id IN ({marks})",
                [viewer_id, *ids],
            )
        }
    for task in tasks:
        task["acknowledged_at"] = acknowledged_at.get(task["id"])
        task["acknowledged"] = task["acknowledged_at"] is not None
        task["acknowledgement_status"] = (
            "acknowledged" if task["acknowledged"] else "awaiting_acknowledgement"
        )
    assignees: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute(
        f"""
        SELECT a.task_id, u.id, u.username, COALESCE(NULLIF(u.display_name, ''), u.username) AS display_name,
               u.status, a.assigned_at, ak.acknowledged_at
        FROM task_assignees a JOIN users u ON u.id = a.user_id
        LEFT JOIN task_acknowledgements ak ON ak.task_id = a.task_id AND ak.user_id = a.user_id
        WHERE a.task_id IN ({marks}) ORDER BY a.assigned_at, u.username
        """,
        ids,
    ):
        assignees.setdefault(r["task_id"], []).append(
            {
                "id": r["id"],
                "username": r["username"],
                "display_name": r["display_name"],
                "status": r["status"],
                "assigned_at": r["assigned_at"],
                "acknowledged_at": r["acknowledged_at"],
            }
        )
    approvals = {
        r["task_id"]: dict(r)
        for r in conn.execute(
            f"""
            SELECT a.task_id, a.status AS approval_status, a.approver_user_id,
                   COALESCE(u.display_name, u.username) AS approver_display_name
            FROM approvals a
            LEFT JOIN users u ON u.id = a.approver_user_id
            WHERE a.task_id IN ({marks}) AND a.status = 'pending'
            ORDER BY a.created_at DESC
            """,
            ids,
        )
    }
    comment_counts = {
        r["task_id"]: r["n"]
        for r in conn.execute(
            f"SELECT task_id, COUNT(*) AS n FROM task_comments WHERE task_id IN ({marks}) GROUP BY task_id",
            ids,
        )
    }
    unread: dict[str, int] = {}
    if viewer_id:
        unread = {
            r["task_id"]: r["n"]
            for r in conn.execute(
                f"""
                SELECT c.task_id, COUNT(*) AS n
                FROM task_comments c
                LEFT JOIN task_reads r ON r.task_id = c.task_id AND r.user_id = ?
                WHERE c.task_id IN ({marks}) AND c.author_user_id != ?
                  AND (r.last_read_at IS NULL OR c.created_at > r.last_read_at)
                GROUP BY c.task_id
                """,
                [viewer_id, *ids, viewer_id],
            )
        }
    running: dict[str, list[dict[str, str]]] = {}
    for r in conn.execute(
        f"SELECT task_id, user_id, started_at FROM task_time_entries "
        f"WHERE ended_at IS NULL AND task_id IN ({marks})",
        ids,
    ):
        running.setdefault(r["task_id"], []).append(
            {"user_id": r["user_id"], "started_at": r["started_at"]}
        )
    for task in tasks:
        task["assignees"] = assignees.get(task["id"], [])
        task["assignee_ids"] = [a["id"] for a in task["assignees"]]
        task.update(approvals.get(task["id"], {"approval_status": None}))
        task["comment_count"] = comment_counts.get(task["id"], 0)
        task["unread_comments"] = unread.get(task["id"], 0)
        task["running_timers"] = running.get(task["id"], [])
        task["description"] = task.get("notes") or ""
    checklist_items: dict[str, list[dict[str, Any]]] = {}
    for row in conn.execute(
        f"""
        SELECT task_id, id, label, is_checked, position
        FROM task_checklist_items
        WHERE task_id IN ({marks})
        ORDER BY task_id, position, id
        """,
        ids,
    ):
        checklist_items.setdefault(row["task_id"], []).append(
            {
                "id": row["id"],
                "label": row["label"],
                "text": row["label"],
                "is_checked": bool(row["is_checked"]),
                "checked": bool(row["is_checked"]),
                "done": bool(row["is_checked"]),
                "position": row["position"],
            }
        )
    for task in tasks:
        legacy_checklist = _json_list(task.pop("checklist_json", "[]"))
        task["checklist"] = checklist_items.get(task["id"], legacy_checklist)
        task["links"] = _json_list(task.pop("links_json", "[]"))
    return tasks


def get_task(
    task_id: str, viewer: Optional[dict[str, Any]] = None
) -> Optional[dict[str, Any]]:
    """Fetch a task. With `viewer`, returns None unless that user may see it."""
    vis, vis_params = _visibility_clause(viewer)
    where = "WHERE t.id = ?" + (f" AND {vis}" if vis else "")
    with connect() as conn:
        viewer_id = viewer["id"] if viewer else None
        rows = conn.execute(
            f"{_TASK_SELECT} {where}",
            [task_id, *vis_params],
        ).fetchall()
        found = _enrich_tasks(conn, rows, viewer["id"] if viewer else None)
    return found[0] if found else None


def list_tasks(
    business_id: Optional[str] = None,
    status: Optional[str] = None,
    open_only: bool = False,
    limit: int = 200,
    *,
    business_ids: Optional[list[str]] = None,
    department_id: Optional[str] = None,
    assignee_id: Optional[str] = None,
    priority: Optional[str] = None,
    view: Optional[str] = None,
    viewer: Optional[dict[str, Any]] = None,
    created_from: Optional[str] = None,
    window: Optional[tuple[str, str]] = None,
    search: Optional[str] = None,
    creator_id: Optional[str] = None,
    assigned_from: Optional[str] = None,
    assigned_to: Optional[str] = None,
    due_from: Optional[str] = None,
    due_to: Optional[str] = None,
    acknowledgement: Optional[str] = None,
    overdue: bool = False,
) -> list[dict[str, Any]]:
    """List tasks.

    view: mine | unassigned | completed | overdue (default: everything visible).
    department_id: a department id, or "none" for uncategorized tasks.
    window: (start, end) keeps tasks that existed during the window and were either
    still open or last changed inside it.
    """
    clauses: list[str] = []
    params: list[Any] = []
    vis, vis_params = _visibility_clause(viewer)
    if vis:
        clauses.append(vis)
        params += vis_params
    if business_id:
        clauses.append("t.business_id = ?")
        params.append(business_id)
    if business_ids is not None:
        if not business_ids:
            return []
        clauses.append(
            f"t.business_id IN ({','.join('?' * len(business_ids))})"
        )
        params.extend(business_ids)
    if status:
        clause, values = _status_clause(status)
        clauses.append(clause)
        params += values
    if open_only:
        clauses.append("t.status NOT IN ('done', 'cancelled')")
    if department_id == "none":
        clauses.append("t.department_id IS NULL")
    elif department_id:
        clauses.append("t.department_id = ?")
        params.append(department_id)
    if priority:
        clauses.append("t.priority = ?")
        params.append(priority)
    if search:
        clauses.append("(t.title LIKE ? OR t.notes LIKE ? OR b.name LIKE ?)")
        search_value = f"%{search}%"
        params.extend([search_value, search_value, search_value])
    if creator_id:
        clauses.append("t.created_by = ?")
        params.append(creator_id)
    if assigned_from:
        clauses.append(
            "EXISTS (SELECT 1 FROM task_assignment_history af "
            "WHERE af.task_id = t.id AND af.assigned_at >= ?)"
        )
        params.append(assigned_from)
    if assigned_to:
        clauses.append(
            "EXISTS (SELECT 1 FROM task_assignment_history at "
            "WHERE at.task_id = t.id AND at.assigned_at <= ?)"
        )
        params.append(assigned_to)
    if due_from:
        clauses.append("t.deadline IS NOT NULL AND substr(t.deadline, 1, 10) >= ?")
        params.append(due_from)
    if due_to:
        clauses.append("t.deadline IS NOT NULL AND substr(t.deadline, 1, 10) <= ?")
        params.append(due_to)
    if assignee_id:
        clauses.append("EXISTS (SELECT 1 FROM task_assignees fa WHERE fa.task_id = t.id AND fa.user_id = ?)")
        params.append(assignee_id)
    if view == "mine":
        if not viewer:
            return []
        clauses.append("EXISTS (SELECT 1 FROM task_assignees ma WHERE ma.task_id = t.id AND ma.user_id = ?)")
        params.append(viewer["id"])
    elif view == "unassigned":
        clauses.append("NOT EXISTS (SELECT 1 FROM task_assignees ua WHERE ua.task_id = t.id)")
        clauses.append("t.status NOT IN ('done', 'cancelled')")
    elif view == "completed":
        clauses.append("t.status IN ('done', 'cancelled')")
    elif view == "overdue" or overdue:
        clauses.append("t.deadline IS NOT NULL AND t.deadline != '' AND substr(t.deadline, 1, 10) < ?")
        params.append(date.today().isoformat())
        clauses.append("t.status NOT IN ('done', 'cancelled')")
    if acknowledgement in ("acknowledged", "unacknowledged"):
        if not viewer:
            return []
        exists = (
            "EXISTS" if acknowledgement == "acknowledged" else "NOT EXISTS"
        )
        clauses.append(
            f"{exists} (SELECT 1 FROM task_acknowledgements ta "
            "WHERE ta.task_id = t.id AND ta.user_id = ?)"
        )
        params.append(viewer["id"])
    if created_from:
        clauses.append("t.created_at >= ?")
        params.append(created_from)
    if window:
        clauses.append(
            "t.created_at < ? AND (t.status NOT IN ('done', 'cancelled') OR t.updated_at >= ?)"
        )
        params += [window[1], window[0]]
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(limit)
    with connect() as conn:
        rows = conn.execute(
            f"""
            {_TASK_SELECT}
            {where}
            ORDER BY
              COALESCE(t.deadline, '9999'),
              t.updated_at DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return _enrich_tasks(conn, rows, viewer["id"] if viewer else None)


def user_is_task_assignee(user_id: str, task_id: str) -> bool:
    with connect() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM task_assignees WHERE task_id = ? AND user_id = ?",
                (task_id, user_id),
            ).fetchone()
        )


def validate_task_assignees(department_id: Optional[str], user_ids: list[str]) -> list[str]:
    """Return assignee ids that are active members of the department; raise ValueError otherwise."""
    ids = list(dict.fromkeys(user_ids))
    if not ids:
        return []
    if not department_id:
        raise ValueError("Choose a department before assigning people to a task.")
    department = get_department(department_id)
    if not department or department["status"] != "active":
        raise ValueError("The selected department is not available.")
    marks = ",".join("?" * len(ids))
    with connect() as conn:
        valid = {
            r["id"]
            for r in conn.execute(
                f"""
                SELECT u.id FROM users u
                JOIN department_members dm ON dm.user_id = u.id AND dm.department_id = ?
                WHERE u.status = 'active' AND u.id IN ({marks})
                """,
                [department_id, *ids],
            )
        }
    invalid = [u for u in ids if u not in valid]
    if invalid:
        raise ValueError("Every assignee must be an active member of the selected department.")
    return ids


def set_task_assignees(
    task_id: str, user_ids: list[str], assigned_by: Optional[str]
) -> tuple[list[str], list[str]]:
    """Replace the assignee set. Returns (added_ids, removed_ids)."""
    wanted = list(dict.fromkeys(user_ids))
    now = _now()
    with connect() as conn:
        current = [
            r["user_id"]
            for r in conn.execute("SELECT user_id FROM task_assignees WHERE task_id = ?", (task_id,))
        ]
        added = [u for u in wanted if u not in current]
        removed = [u for u in current if u not in wanted]
        for user_id in added:
            conn.execute(
                "INSERT INTO task_assignees (task_id, user_id, assigned_by, assigned_at) VALUES (?, ?, ?, ?)",
                (task_id, user_id, assigned_by, now),
            )
            conn.execute(
                """
                INSERT INTO task_assignment_history
                    (id, task_id, user_id, assigned_by, assigned_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (_uid(), task_id, user_id, assigned_by, now),
            )
            conn.execute(
                """
                INSERT INTO task_events
                    (id, task_id, actor_user_id, event_type, created_at)
                VALUES (?, ?, ?, 'assigned', ?)
                """,
                (_uid(), task_id, assigned_by, now),
            )
        for user_id in removed:
            conn.execute(
                "DELETE FROM task_assignees WHERE task_id = ? AND user_id = ?", (task_id, user_id)
            )
            conn.execute(
                "UPDATE task_time_entries SET ended_at = ? "
                "WHERE task_id = ? AND user_id = ? AND ended_at IS NULL",
                (now, task_id, user_id),
            )
            conn.execute(
                """
                UPDATE task_assignment_history
                SET unassigned_at = ?
                WHERE task_id = ? AND user_id = ? AND unassigned_at IS NULL
                """,
                (now, task_id, user_id),
            )
            conn.execute(
                """
                INSERT INTO task_events
                    (id, task_id, actor_user_id, event_type, created_at)
                VALUES (?, ?, ?, 'unassigned', ?)
                """,
                (_uid(), task_id, assigned_by, now),
            )
        if added or removed:
            first = wanted[0] if wanted else None
            owner = "me"
            if first:
                row = conn.execute("SELECT username FROM users WHERE id = ?", (first,)).fetchone()
                owner = row["username"] if row else "me"
            conn.execute(
                "UPDATE tasks SET owner = ?, updated_at = ? WHERE id = ?", (owner, now, task_id)
            )
    return added, removed


def task_reminder_interval_minutes() -> int:
    with connect() as conn:
        row = conn.execute(
            "SELECT interval_minutes FROM task_reminder_settings WHERE setting_id = 1"
        ).fetchone()
    return int(row["interval_minutes"]) if row else 60


def set_task_reminder_interval_minutes(interval_minutes: int, updated_by: str) -> int:
    if not 5 <= interval_minutes <= 1440:
        raise ValueError("Reminder interval must be between 5 and 1440 minutes.")
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO task_reminder_settings
                (setting_id, interval_minutes, updated_by, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(setting_id) DO UPDATE SET
                interval_minutes = excluded.interval_minutes,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (interval_minutes, updated_by, now),
        )
    return interval_minutes


def google_sheet_sync_settings() -> dict[str, Optional[str]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT spreadsheet_id, last_synced_at
            FROM google_sheet_sync_settings
            WHERE setting_id = 1
            """
        ).fetchone()
    return (
        {"spreadsheet_id": row["spreadsheet_id"], "last_synced_at": row["last_synced_at"]}
        if row
        else {"spreadsheet_id": "", "last_synced_at": None}
    )


def set_google_sheet_sync_settings(spreadsheet_id: str, updated_by: str) -> None:
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO google_sheet_sync_settings
                (setting_id, spreadsheet_id, updated_by, updated_at, last_synced_at)
            VALUES (1, ?, ?, ?, NULL)
            ON CONFLICT(setting_id) DO UPDATE SET
                spreadsheet_id = excluded.spreadsheet_id,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at,
                last_synced_at = NULL
            """,
            (spreadsheet_id, updated_by, now),
        )


def record_google_sheet_sync() -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE google_sheet_sync_settings
            SET last_synced_at = ?
            WHERE setting_id = 1
            """,
            (_now(),),
        )


def record_publishing_sync(
    *,
    spreadsheet_id: str,
    status: str,
    brands_synced: int = 0,
    tasks_synced: int = 0,
    events_synced: int = 0,
    conflicts: int = 0,
    message: str = "",
    actor_user_id: Optional[str] = None,
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO publishing_sync_log
                (id, spreadsheet_id, status, brands_synced, tasks_synced,
                 events_synced, conflicts, message, actor_user_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _uid(), spreadsheet_id, status, brands_synced, tasks_synced,
                events_synced, conflicts, message[:500], actor_user_id, _now(),
            ),
        )


def list_publishing_sync_log(limit: int = 20) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT l.*, COALESCE(u.display_name, u.username, 'System') AS actor_name
            FROM publishing_sync_log l
            LEFT JOIN users u ON u.id = l.actor_user_id
            ORDER BY l.created_at DESC, l.id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def save_publishing_sheet_conflicts(
    brand_name: str,
    conflicts: list[dict[str, str]],
) -> int:
    brand_key = _plan_brand_key(brand_name)
    now = _now()
    saved = 0
    with connect() as conn:
        for conflict in conflicts:
            conn.execute(
                """
                INSERT INTO publishing_sheet_conflicts
                    (id, brand_key, brand_name, field_name, sheet_value,
                     dashboard_value, detected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(brand_key, field_name) WHERE status = 'pending'
                DO UPDATE SET sheet_value = excluded.sheet_value,
                              dashboard_value = excluded.dashboard_value,
                              detected_at = excluded.detected_at
                """,
                (
                    _uid(), brand_key, brand_name, conflict["field_name"],
                    conflict.get("sheet_value", ""), conflict.get("dashboard_value", ""),
                    now,
                ),
            )
            saved += 1
    return saved


def list_publishing_sheet_conflicts(*, pending_only: bool = True) -> list[dict[str, Any]]:
    where = "WHERE c.status = 'pending'" if pending_only else ""
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT c.*, COALESCE(u.display_name, u.username, '') AS resolved_by_name
            FROM publishing_sheet_conflicts c
            LEFT JOIN users u ON u.id = c.resolved_by
            {where}
            ORDER BY c.detected_at DESC, c.id DESC
            LIMIT 500
            """
        ).fetchall()
    return [dict(row) for row in rows]


def resolve_publishing_sheet_conflict(
    conflict_id: str,
    *,
    choice: str,
    actor_user_id: str,
) -> Optional[dict[str, Any]]:
    if choice not in ("dashboard", "sheet"):
        raise ValueError("Choose either the dashboard or sheet value.")
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conflict = conn.execute(
            "SELECT * FROM publishing_sheet_conflicts WHERE id = ?",
            (conflict_id,),
        ).fetchone()
        if not conflict:
            return None
        if conflict["status"] != "pending":
            raise ValueError("This sync conflict has already been resolved.")
        if choice == "sheet":
            source = conn.execute(
                "SELECT row_json FROM master_plan_rows WHERE brand_key = ?",
                (conflict["brand_key"],),
            ).fetchone()
            source_row = json.loads(source["row_json"]) if source else {
                "brand_name": conflict["brand_name"]
            }
            field_name = conflict["field_name"]
            source_row[field_name] = conflict["sheet_value"]
            if field_name.endswith("_iso"):
                source_row[field_name.removesuffix("_iso")] = conflict["sheet_value"]
            conn.execute(
                """
                INSERT INTO master_plan_rows
                    (brand_key, brand_name, row_json, source_spreadsheet_id, updated_at)
                VALUES (?, ?, ?, COALESCE((SELECT spreadsheet_id
                    FROM google_sheet_sync_settings WHERE setting_id = 1), ''), ?)
                ON CONFLICT(brand_key) DO UPDATE SET
                    row_json = excluded.row_json,
                    updated_at = excluded.updated_at
                """,
                (
                    conflict["brand_key"], conflict["brand_name"],
                    json.dumps(source_row, ensure_ascii=False), now,
                ),
            )
            manual = conn.execute(
                "SELECT row_json FROM master_plan_manual_rows WHERE brand_key = ?",
                (conflict["brand_key"],),
            ).fetchone()
            if manual:
                manual_row = json.loads(manual["row_json"])
                manual_row.pop(field_name, None)
                if field_name.endswith("_iso"):
                    manual_row.pop(field_name.removesuffix("_iso"), None)
                conn.execute(
                    "UPDATE master_plan_manual_rows SET row_json = ?, updated_at = ? WHERE brand_key = ?",
                    (json.dumps(manual_row, ensure_ascii=False), now, conflict["brand_key"]),
                )
        conn.execute(
            """
            UPDATE publishing_sheet_conflicts
            SET status = 'resolved', resolution = ?, resolved_at = ?, resolved_by = ?
            WHERE id = ? AND status = 'pending'
            """,
            (choice, now, actor_user_id, conflict_id),
        )
        row = conn.execute(
            "SELECT * FROM publishing_sheet_conflicts WHERE id = ?",
            (conflict_id,),
        ).fetchone()
    return dict(row) if row else None


def sync_brand_posting_plans(
    plans: list[dict[str, Any]],
    rules: str,
    spreadsheet_id: str,
    business_ids_by_name: dict[str, str],
) -> dict[str, int]:
    now = _now()
    created = 0
    updated = 0
    with connect() as conn:
        for plan in plans:
            brand_name = str(plan["brand_name"]).strip()
            brand_key = " ".join(brand_name.casefold().split())
            existing = conn.execute(
                "SELECT 1 FROM brand_posting_plans WHERE brand_key = ?",
                (brand_key,),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO brand_posting_plans (
                    brand_key, brand_name, business_id, status, posting_times,
                    social_links, no_post_days, competitors, source_spreadsheet_id,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(brand_key) DO UPDATE SET
                    brand_name = excluded.brand_name,
                    business_id = excluded.business_id,
                    status = excluded.status,
                    posting_times = excluded.posting_times,
                    social_links = excluded.social_links,
                    no_post_days = excluded.no_post_days,
                    competitors = excluded.competitors,
                    source_spreadsheet_id = excluded.source_spreadsheet_id,
                    updated_at = excluded.updated_at
                """,
                (
                    brand_key,
                    brand_name,
                    business_ids_by_name.get(brand_key),
                    str(plan["status"]),
                    json.dumps(plan["posting_times"], ensure_ascii=False),
                    json.dumps(plan["social_links"], ensure_ascii=False),
                    str(plan.get("no_post_days") or ""),
                    str(plan.get("competitors") or ""),
                    spreadsheet_id,
                    now,
                ),
            )
            if existing:
                updated += 1
            else:
                created += 1

        conn.execute(
            """
            INSERT INTO brand_posting_plan_settings
                (setting_id, rules, source_spreadsheet_id, updated_at)
            VALUES (1, ?, ?, ?)
            ON CONFLICT(setting_id) DO UPDATE SET
                rules = excluded.rules,
                source_spreadsheet_id = excluded.source_spreadsheet_id,
                updated_at = excluded.updated_at
            """,
            (rules, spreadsheet_id, now),
        )
    return {"created": created, "updated": updated}


def list_brand_posting_plans(status: Optional[str] = None) -> list[dict[str, Any]]:
    query = """
        SELECT plan.*, business.name AS business_name
        FROM brand_posting_plans AS plan
        LEFT JOIN businesses AS business ON business.id = plan.business_id
    """
    params: list[Any] = []
    if status:
        query += " WHERE plan.status = ?"
        params.append(status)
    query += " ORDER BY CASE plan.status WHEN 'active' THEN 0 ELSE 1 END, plan.brand_name COLLATE NOCASE"
    with connect() as conn:
        rows = conn.execute(query, params).fetchall()
    plans = []
    for row in rows:
        item = dict(row)
        item["posting_times"] = json.loads(item["posting_times"])
        item["social_links"] = json.loads(item["social_links"])
        plans.append(item)
    return plans


def brand_posting_plan_settings() -> dict[str, Optional[str]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT rules, source_spreadsheet_id, updated_at
            FROM brand_posting_plan_settings
            WHERE setting_id = 1
            """
        ).fetchone()
    return (
        {
            "rules": row["rules"],
            "source_spreadsheet_id": row["source_spreadsheet_id"],
            "updated_at": row["updated_at"],
        }
        if row
        else {"rules": "", "source_spreadsheet_id": None, "updated_at": None}
    )


def sync_master_plan_rows(
    rows: list[dict[str, Any]],
    spreadsheet_id: str,
) -> int:
    now = _now()
    with connect() as conn:
        for row in rows:
            brand_name = str(row["brand_name"]).strip()
            brand_key = " ".join(brand_name.casefold().split())
            conn.execute(
                """
                INSERT INTO master_plan_rows (
                    brand_key, brand_name, row_json, source_spreadsheet_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(brand_key) DO UPDATE SET
                    brand_name = excluded.brand_name,
                    row_json = excluded.row_json,
                    source_spreadsheet_id = excluded.source_spreadsheet_id,
                    updated_at = excluded.updated_at
                """,
                (
                    brand_key,
                    brand_name,
                    json.dumps(row, ensure_ascii=False),
                    spreadsheet_id,
                    now,
                ),
            )
    return len(rows)


def list_master_plan_rows() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT row_json, updated_at
            FROM master_plan_rows
            ORDER BY brand_name COLLATE NOCASE
            """
        ).fetchall()
    return [
        {**json.loads(row["row_json"]), "last_updated_at": row["updated_at"]}
        for row in rows
    ]


def get_master_plan_row(brand_name: str) -> Optional[dict[str, Any]]:
    brand_key = " ".join(brand_name.casefold().split())
    with connect() as conn:
        source = conn.execute(
            "SELECT row_json FROM master_plan_rows WHERE brand_key = ?", (brand_key,)
        ).fetchone()
        manual = conn.execute(
            "SELECT row_json FROM master_plan_manual_rows WHERE brand_key = ?", (brand_key,)
        ).fetchone()
    row = json.loads(source["row_json"]) if source else {}
    if manual:
        override = json.loads(manual["row_json"])
        if override.get("_deleted"):
            return None
        row.update(override)
    return row or None


def upsert_master_plan_manual_row(
    row: dict[str, Any],
    *,
    due_date_changes: Optional[list[dict[str, str]]] = None,
    actor_user_id: Optional[str] = None,
) -> None:
    brand_name = str(row["brand_name"]).strip()
    brand_key = " ".join(brand_name.casefold().split())
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO master_plan_manual_rows (brand_key, brand_name, row_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(brand_key) DO UPDATE SET
                brand_name = excluded.brand_name,
                row_json = excluded.row_json,
                updated_at = excluded.updated_at
            """,
            (brand_key, brand_name, json.dumps(row, ensure_ascii=False), now),
        )
        for change in due_date_changes or []:
            conn.execute(
                """
                INSERT INTO publishing_due_date_history
                    (id, brand_key, brand_name, field_name, previous_date, new_date,
                     actor_user_id, reason, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _uid(), brand_key, brand_name, change["field_name"],
                    change["previous_date"], change["new_date"], actor_user_id,
                    change["reason"], now,
                ),
            )


def list_publishing_due_date_history(brand_name: str) -> list[dict[str, Any]]:
    brand_key = " ".join(brand_name.casefold().split())
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT h.*, COALESCE(u.display_name, u.username, 'Unknown') AS actor_name
            FROM publishing_due_date_history h
            LEFT JOIN users u ON u.id = h.actor_user_id
            WHERE h.brand_key = ?
            ORDER BY h.changed_at DESC, h.id DESC
            """,
            (brand_key,),
        ).fetchall()
    return [dict(row) for row in rows]


def get_brand_manual_cache() -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM brand_manual_cache WHERE cache_id = 1"
        ).fetchone()
    return row_to_dict(row)


def save_brand_manual_cache(
    *,
    document_id: str,
    source_url: str,
    title: str,
    content: str,
    synced_by: str,
    modified_time: str = "",
) -> dict[str, Any]:
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO brand_manual_cache
                (cache_id, document_id, source_url, title, content, synced_by,
                 modified_time, checked_at, synced_at, updated_at)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(cache_id) DO UPDATE SET
                document_id = excluded.document_id,
                source_url = excluded.source_url,
                title = excluded.title,
                content = excluded.content,
                synced_by = excluded.synced_by,
                modified_time = excluded.modified_time,
                checked_at = excluded.checked_at,
                synced_at = excluded.synced_at,
                updated_at = excluded.updated_at
            """,
            (
                document_id, source_url, title, content, synced_by,
                modified_time, now, now, now,
            ),
        )
    return get_brand_manual_cache() or {}


def touch_brand_manual_cache_check() -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE brand_manual_cache SET checked_at = ? WHERE cache_id = 1",
            (_now(),),
        )


def save_brand_manual_tabs(tabs: list[dict[str, str]]) -> None:
    now = _now()
    with connect() as conn:
        conn.execute("DELETE FROM brand_manual_tabs")
        for tab in tabs:
            brand_name = str(tab.get("title") or "").strip()
            tab_id = str(tab.get("tab_id") or "").strip()
            if not brand_name or not tab_id:
                continue
            brand_key = " ".join(brand_name.casefold().split())
            conn.execute(
                """
                INSERT INTO brand_manual_tabs (brand_key, brand_name, tab_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(brand_key) DO UPDATE SET
                    brand_name = excluded.brand_name,
                    tab_id = excluded.tab_id,
                    updated_at = excluded.updated_at
                """,
                (brand_key, brand_name, tab_id, now),
            )


def get_brand_manual_tab(brand_name: str) -> Optional[dict[str, str]]:
    brand_key = " ".join(brand_name.casefold().split())
    with connect() as conn:
        row = conn.execute(
            "SELECT brand_name, tab_id FROM brand_manual_tabs WHERE brand_key = ?",
            (brand_key,),
        ).fetchone()
    return dict(row) if row else None


def _due_date_request_dict(conn: sqlite3.Connection, request_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        """
        SELECT r.*,
               COALESCE(NULLIF(r.requester_name_snapshot, ''), requester.display_name, requester.username, 'Unknown') AS requester_name,
               COALESCE(NULLIF(r.approver_name_snapshot, ''), approver.display_name, approver.username, '') AS approver_name,
               COALESCE(NULLIF(assigned.display_name, ''), assigned.username, '') AS assigned_approver_name
        FROM publishing_due_date_requests r
        LEFT JOIN users requester ON requester.id = r.requester_user_id
        LEFT JOIN users approver ON approver.id = r.approver_user_id
        LEFT JOIN users assigned ON assigned.id = r.assigned_approver_user_id
        WHERE r.id = ?
        """,
        (request_id,),
    ).fetchone()
    return dict(row) if row else None


def create_publishing_due_date_request(
    *,
    brand_name: str,
    field_name: str,
    previous_date: str,
    new_date: str,
    requester_user_id: str,
    assigned_approver_user_id: str,
    reason: str,
) -> dict[str, Any]:
    request_id = _uid()
    now = _now()
    with connect() as conn:
        requester = conn.execute(
            "SELECT COALESCE(NULLIF(display_name, ''), username) AS name FROM users WHERE id = ?",
            (requester_user_id,),
        ).fetchone()
        try:
            conn.execute(
                """
                INSERT INTO publishing_due_date_requests
                    (id, brand_key, brand_name, field_name, previous_date, new_date,
                     requester_user_id, assigned_approver_user_id,
                     requester_name_snapshot, reason, requested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id, _plan_brand_key(brand_name), brand_name.strip(), field_name,
                    previous_date, new_date, requester_user_id, assigned_approver_user_id,
                    requester["name"] if requester else "", reason.strip(), now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("A pending request already exists for this brand and due date.") from exc
        return _due_date_request_dict(conn, request_id) or {}


def list_publishing_due_date_requests(
    *,
    status: Optional[str] = None,
    requester_user_id: Optional[str] = None,
    assigned_approver_user_id: Optional[str] = None,
    requested_from: Optional[str] = None,
    requested_to: Optional[str] = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    for field, value, operator in (
        ("status", status, "="),
        ("requester_user_id", requester_user_id, "="),
        ("assigned_approver_user_id", assigned_approver_user_id, "="),
        ("requested_at", requested_from, ">="),
        ("requested_at", requested_to, "<="),
    ):
        if value:
            clauses.append(f"r.{field} {operator} ?")
            params.append(value)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT r.*,
                   COALESCE(NULLIF(r.requester_name_snapshot, ''), requester.display_name, requester.username, 'Unknown') AS requester_name,
                   COALESCE(NULLIF(r.approver_name_snapshot, ''), approver.display_name, approver.username, '') AS approver_name,
                   COALESCE(NULLIF(assigned.display_name, ''), assigned.username, '') AS assigned_approver_name
            FROM publishing_due_date_requests r
            LEFT JOIN users requester ON requester.id = r.requester_user_id
            LEFT JOIN users approver ON approver.id = r.approver_user_id
            LEFT JOIN users assigned ON assigned.id = r.assigned_approver_user_id
            {where}
            ORDER BY r.requested_at DESC, r.id DESC
            LIMIT 500
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def decide_publishing_due_date_request(
    request_id: str,
    *,
    approver_user_id: str,
    action: str,
    decision_reason: str,
) -> Optional[dict[str, Any]]:
    if action not in ("approve", "reject"):
        raise ValueError("Choose approve or reject.")
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        request = conn.execute(
            "SELECT * FROM publishing_due_date_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
        if not request:
            return None
        if request["status"] != "pending":
            raise ValueError("This due-date request has already been decided.")
        approver = conn.execute(
            "SELECT COALESCE(NULLIF(display_name, ''), username) AS name FROM users WHERE id = ?",
            (approver_user_id,),
        ).fetchone()
        if action == "approve":
            base = conn.execute(
                "SELECT row_json FROM master_plan_rows WHERE brand_key = ?",
                (request["brand_key"],),
            ).fetchone()
            manual = conn.execute(
                "SELECT row_json FROM master_plan_manual_rows WHERE brand_key = ?",
                (request["brand_key"],),
            ).fetchone()
            row = json.loads(base["row_json"]) if base else {}
            if manual:
                row.update(json.loads(manual["row_json"]))
            if str(row.get(request["field_name"]) or "") != request["previous_date"]:
                raise ValueError("The due date changed after this request was submitted.")
            row[request["field_name"]] = request["new_date"]
            alias = request["field_name"].removesuffix("_iso")
            if alias != request["field_name"]:
                row[alias] = request["new_date"]
            row.update(brand_name=request["brand_name"], manual_entry=True)
            conn.execute(
                """
                INSERT INTO master_plan_manual_rows (brand_key, brand_name, row_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(brand_key) DO UPDATE SET
                    brand_name = excluded.brand_name,
                    row_json = excluded.row_json,
                    updated_at = excluded.updated_at
                """,
                (
                    request["brand_key"], request["brand_name"],
                    json.dumps(row, ensure_ascii=False), now,
                ),
            )
            conn.execute(
                """
                INSERT INTO publishing_due_date_history
                    (id, brand_key, brand_name, field_name, previous_date, new_date,
                     actor_user_id, reason, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _uid(), request["brand_key"], request["brand_name"],
                    request["field_name"], request["previous_date"], request["new_date"],
                    approver_user_id, request["reason"], now,
                ),
            )
        cursor = conn.execute(
            """
            UPDATE publishing_due_date_requests
            SET status = ?, approver_user_id = ?, approver_name_snapshot = ?,
                decision_reason = ?, decided_at = ?
            WHERE id = ? AND status = 'pending'
            """,
            (
                "approved" if action == "approve" else "rejected",
                approver_user_id, approver["name"] if approver else "",
                decision_reason.strip(), now, request_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError("This due-date request has already been decided.")
        return _due_date_request_dict(conn, request_id)


def delete_master_plan_row(brand_name: str) -> None:
    brand_name = brand_name.strip()
    brand_key = " ".join(brand_name.casefold().split())
    row = {"brand_name": brand_name, "_deleted": True, "manual_entry": True}
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO master_plan_manual_rows (brand_key, brand_name, row_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(brand_key) DO UPDATE SET
                brand_name = excluded.brand_name,
                row_json = excluded.row_json,
                updated_at = excluded.updated_at
            """,
            (brand_key, brand_name, json.dumps(row, ensure_ascii=False), _now()),
        )


def list_master_plan_manual_rows() -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT row_json, updated_at
            FROM master_plan_manual_rows
            ORDER BY brand_name COLLATE NOCASE
            """
        ).fetchall()
    return [
        {**json.loads(row["row_json"]), "last_updated_at": row["updated_at"]}
        for row in rows
    ]


def import_google_sheet_task(
    *,
    source_ref: str,
    business_id: str,
    title: str,
    deadline: str,
    department_id: Optional[str],
    notes: str,
    actor_user_id: str,
) -> tuple[str, str]:
    now = _now()
    with connect() as conn:
        existing = conn.execute(
            """
            SELECT id, business_id, title, deadline, department_id, notes
            FROM tasks
            WHERE source = 'google_sheet' AND source_ref = ?
            """,
            (source_ref,),
        ).fetchone()
        if existing:
            same = (
                existing["business_id"] == business_id
                and existing["title"] == title
                and existing["deadline"] == deadline
                and existing["department_id"] == department_id
                and existing["notes"] == notes
            )
            return ("unchanged" if same else "conflict", existing["id"])

        task_id = _uid()
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO tasks (
                id, business_id, title, category, owner, priority, deadline, due_at, status,
                next_follow_up, waiting_on, notes, source, source_ref, created_at,
                updated_at, department_id, created_by, checklist_json, links_json
            ) VALUES (?, ?, ?, 'other', 'me', 'P2', ?, ?, 'open', NULL, '', ?,
                      'google_sheet', ?, ?, ?, ?, ?, '[]', '[]')
            """,
            (
                task_id,
                business_id,
                title,
                deadline,
                normalize_task_due_at(deadline),
                notes,
                source_ref,
                now,
                now,
                department_id,
                actor_user_id,
            ),
        )
        if not inserted.rowcount:
            existing = conn.execute(
                """
                SELECT id, business_id, title, deadline, department_id, notes
                FROM tasks
                WHERE source = 'google_sheet' AND source_ref = ?
                """,
                (source_ref,),
            ).fetchone()
            return ("conflict", existing["id"]) if existing else ("conflict", "")
        conn.execute(
            """
            INSERT INTO task_events
                (id, task_id, actor_user_id, event_type, comment, created_at)
            VALUES (?, ?, ?, 'imported', 'Imported from Google Sheets Master Plan 26', ?)
            """,
            (_uid(), task_id, actor_user_id, now),
        )
    return "created", task_id


def _reminder_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _reminder_duration(hours: int) -> str:
    days, remaining_hours = divmod(hours, 24)
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if remaining_hours:
        parts.append(f"{remaining_hours} hour{'s' if remaining_hours != 1 else ''}")
    return " and ".join(parts) or "less than 1 hour"


def _format_reminder_deadline(deadline: Optional[str], timezone_name: Optional[str]) -> str:
    if not deadline:
        return "not set"
    try:
        zone = ZoneInfo(timezone_name or "UTC")
    except (TypeError, ZoneInfoNotFoundError):
        logging.getLogger(__name__).warning(
            "Invalid user timezone for task reminder; using UTC timezone=%r",
            timezone_name,
        )
        zone = timezone.utc
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", deadline):
            return date.fromisoformat(deadline).strftime("%b %d, %Y")
        localized = _reminder_datetime(deadline).astimezone(zone)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning(
            "Invalid task deadline while formatting reminder"
        )
        return "unavailable"
    return localized.strftime("%b %d, %Y %I:%M %p %Z")


def _task_deadline_reminder(deadline: Optional[str], now: datetime) -> str:
    if not deadline:
        return "No deadline set"
    seconds = (_reminder_datetime(deadline) - now).total_seconds()
    if seconds >= 0:
        if seconds < 3600:
            minutes = max(1, int((seconds + 59) // 60))
            return f"Due in {minutes} minute{'s' if minutes != 1 else ''}"
        hours = int(seconds // 3600)
        return f"{_reminder_duration(hours)} left"
    if seconds > -3600:
        minutes = max(1, int((abs(seconds) + 59) // 60))
        return f"Overdue by {minutes} minute{'s' if minutes != 1 else ''}"
    hours_overdue = max(1, int(abs(seconds) // 3600))
    return f"Overdue by {_reminder_duration(hours_overdue)}"


def process_task_reminders(now: Optional[datetime] = None) -> int:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    now_text = current.isoformat(timespec="seconds")
    interval_minutes = task_reminder_interval_minutes()
    interval_seconds = interval_minutes * 60
    reminder_count = 0

    with connect() as conn:
        conn.execute(
            """
            UPDATE notifications SET dismissed_at = ?
            WHERE notification_type = 'task_reminder' AND dismissed_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM tasks t
                  JOIN task_assignees a ON a.task_id = t.id
                  WHERE t.id = notifications.task_id
                    AND a.user_id = notifications.recipient_user_id
                    AND t.status NOT IN ('done', 'cancelled', 'archived')
              )
            """,
            (now_text,),
        )
        rows = conn.execute(
            """
            SELECT t.id, t.title, t.deadline, t.status, t.department_id,
                   t.business_id, b.name AS business_name, d.name AS department_name,
                   a.user_id, a.assigned_at, u.timezone AS timezone_name
            FROM tasks t
            JOIN task_assignees a ON a.task_id = t.id
            JOIN users u ON u.id = a.user_id AND u.status = 'active'
            JOIN businesses b ON b.id = t.business_id
            LEFT JOIN departments d ON d.id = t.department_id
            WHERE t.status NOT IN ('done', 'cancelled', 'archived')
            """
        ).fetchall()
        for row in rows:
            try:
                assigned_at = _reminder_datetime(row["assigned_at"])
            except (TypeError, ValueError):
                logging.getLogger(__name__).warning(
                    "Skipping task reminder with invalid assignment timestamp task_id=%s",
                    row["id"],
                )
                continue
            elapsed = (current - assigned_at).total_seconds()
            interval_index = int(elapsed // interval_seconds)
            if interval_index < 1:
                continue
            history_id = _uid()
            inserted = conn.execute(
                """
                INSERT OR IGNORE INTO task_reminder_history
                    (id, task_id, user_id, assignment_at, interval_minutes,
                     interval_index, reminded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    history_id, row["id"], row["user_id"], row["assigned_at"],
                    interval_minutes, interval_index, now_text,
                ),
            )
            if not inserted.rowcount:
                continue
            due_text = _task_deadline_reminder(row["deadline"], current)
            if due_text.startswith("Overdue by"):
                reminder_title = f"Task overdue: {row['title']}"
            elif due_text.startswith("Due in"):
                minutes_remaining = int(due_text.split()[2])
                urgency = "due now" if minutes_remaining <= 5 else "due soon"
                reminder_title = f"Task {urgency}: {row['title']}"
            elif due_text != "No deadline set":
                reminder_title = f"Task approaching deadline: {row['title']}"
            else:
                reminder_title = f"Task reminder: {row['title']}"
            department = row["department_name"] or "No department"
            deadline_text = _format_reminder_deadline(row["deadline"], row["timezone_name"])
            reminder_source_id = f"{row['id']}:{row['user_id']}:{row['assigned_at']}"
            conn.execute(
                """
                UPDATE notifications SET dismissed_at = ?
                WHERE recipient_user_id = ? AND task_id = ?
                  AND notification_type = 'task_reminder' AND source_id != ?
                  AND dismissed_at IS NULL
                """,
                (now_text, row["user_id"], row["id"], reminder_source_id),
            )
            conn.execute(
                """
                INSERT INTO notifications
                    (id, recipient_user_id, notification_type, source_id, title,
                     body, target_url, created_at, task_id, department_id, department_name)
                VALUES (?, ?, 'task_reminder', ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(recipient_user_id, notification_type, source_id) DO UPDATE SET
                    title = excluded.title,
                    body = excluded.body,
                    target_url = excluded.target_url,
                    created_at = excluded.created_at,
                    read_at = NULL,
                    task_id = excluded.task_id,
                    department_id = excluded.department_id,
                    department_name = excluded.department_name
                """,
                (
                    _uid(), row["user_id"], reminder_source_id,
                    reminder_title,
                    f'"{row["title"]}" for {row["business_name"]} · {department}. '
                    f"{due_text}. Deadline: {deadline_text}.",
                    f"/?task={row['id']}", now_text, row["id"], row["department_id"],
                    row["department_name"] or "",
                ),
            )
            notification = conn.execute(
                """
                SELECT id FROM notifications
                WHERE recipient_user_id = ? AND notification_type = 'task_reminder'
                  AND source_id = ?
                """,
                (row["user_id"], reminder_source_id),
            ).fetchone()
            if notification:
                _queue_web_push_notification(
                    conn,
                    str(row["user_id"]),
                    str(notification["id"]),
                    now_text,
                )
            reminder_count += 1
    return reminder_count


def mark_task_read(user_id: str, task_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO task_reads (user_id, task_id, last_read_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id, task_id) DO UPDATE SET last_read_at = excluded.last_read_at
            """,
            (user_id, task_id, _now()),
        )


def update_task(
    task_id: str,
    *,
    actor_user_id: Optional[str] = None,
    **fields: Any,
) -> Optional[dict[str, Any]]:
    """Update a task. Authorization is the caller's job (see auth.authorize_task_update).

    `assignee_ids` replaces the assignee set; `department_id`, `deadline` and
    `next_follow_up` may be None to clear them.
    """
    allowed = {
        "title",
        "category",
        "owner",
        "priority",
        "deadline",
        "status",
        "next_follow_up",
        "waiting_on",
        "notes",
        "source",
        "source_ref",
        "business_id",
        "creatives_required",
        "creatives_created",
        "creatives_created_by",
        "creatives_completed_at",
        "is_verbal_assignment",
    }
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    for key in ("deadline", "next_follow_up", "department_id"):
        if key in fields:
            updates[key] = fields[key] or None
    if fields.get("description") is not None:
        updates["notes"] = fields["description"]
    if fields.get("checklist") is not None:
        updates["checklist_json"] = json.dumps(fields["checklist"])
    if fields.get("links") is not None:
        updates["links_json"] = json.dumps(fields["links"])
    assignee_ids = fields.get("assignee_ids")
    if assignee_ids is None and fields.get("owner") not in (None, "", "me"):
        legacy_owner = get_user_by_username(fields["owner"])
        if legacy_owner:
            assignee_ids = [legacy_owner["id"]]
    updates.pop("owner", None)
    if "due_at" in fields:
        updates["due_at"] = normalize_task_due_at(fields["due_at"])
    elif "deadline" in fields:
        updates["due_at"] = normalize_task_due_at(fields["deadline"])
    deadline_change_reason = str(fields.get("deadline_change_reason") or "").strip()
    previous = get_task(task_id) if ({"status", "priority", "deadline"} & set(updates)) else None
    if updates:
        updates["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with connect() as conn:
            conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", (*updates.values(), task_id))
            if fields.get("checklist") is not None:
                _store_task_checklist(conn, task_id, fields["checklist"])
    if assignee_ids is not None:
        set_task_assignees(task_id, _active_user_ids(assignee_ids), actor_user_id)
    elif fields.get("owner") == "me":
        set_task_assignees(task_id, [], actor_user_id)
    task = get_task(task_id)
    if previous and task:
        if previous.get("deadline") != task.get("deadline"):
            with connect() as conn:
                conn.execute(
                    """
                    INSERT INTO task_events
                        (id, task_id, actor_user_id, event_type, previous_deadline,
                         new_deadline, comment, created_at)
                    VALUES (?, ?, ?, 'deadline_changed', ?, ?, ?, ?)
                    """,
                    (
                        _uid(),
                        task_id,
                        actor_user_id,
                        previous.get("deadline"),
                        task.get("deadline"),
                        deadline_change_reason,
                        _now(),
                    ),
                )
        if previous.get("priority") != task.get("priority"):
            with connect() as conn:
                conn.execute(
                    """
                    INSERT INTO task_events
                        (id, task_id, actor_user_id, event_type, comment, created_at)
                    VALUES (?, ?, ?, 'priority_changed', ?, ?)
                    """,
                    (_uid(), task_id, actor_user_id,
                     f"{previous.get('priority')}->{task.get('priority')}", _now()),
                )
        if previous["status"] != task["status"]:
            with connect() as conn:
                conn.execute(
                    """
                    INSERT INTO task_events
                        (id, task_id, actor_user_id, event_type,
                         previous_status, new_status, created_at)
                    VALUES (?, ?, ?, 'status_changed', ?, ?, ?)
                    """,
                    (
                        _uid(),
                        task_id,
                        actor_user_id,
                        previous["status"],
                        task["status"],
                        _now(),
                    ),
                )
        was_running = previous["status"] in TIMER_STATUSES
        is_running = task["status"] in TIMER_STATUSES
        if is_running and not was_running:
            start_task_timer(task, actor_user_id)
        elif was_running and not is_running:
            stop_task_timers(task_id)
    return get_task(task_id) if task else task


def delete_task(task_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task_id,))
        if not cursor.fetchone():
            return False
        conn.execute("DELETE FROM notifications WHERE source_id = ?", (task_id,))
        conn.execute("DELETE FROM approvals WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM task_comments WHERE task_id = ?", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return True


def delete_all_tasks() -> int:
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        count = int(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0])
        if not count:
            return 0
        task_ids = "(SELECT id FROM tasks)"
        conn.execute(
            f"DELETE FROM notifications WHERE source_id IN {task_ids} "
            f"OR task_id IN {task_ids}"
        )
        conn.execute(f"DELETE FROM approvals WHERE task_id IN {task_ids}")
        conn.execute(f"DELETE FROM task_comments WHERE task_id IN {task_ids}")
        conn.execute("DELETE FROM tasks")
        return count


def resolve_task_triage(
    task_id: str,
    actor_user_id: str,
    *,
    action: str,
    comment: str = "",
) -> Optional[dict[str, Any]]:
    if action not in ("approve", "reject"):
        raise ValueError("Invalid task triage action")
    now = _now()
    with connect() as conn:
        task = conn.execute(
            "SELECT triage_status, status FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not task:
            return None
        if task["triage_status"] != "pending":
            raise ValueError("Task request has already been reviewed")
        status = "approved" if action == "approve" else "rejected"
        task_status = task["status"] if action == "approve" else "cancelled"
        conn.execute(
            """
            UPDATE tasks
            SET triage_status = ?, triage_comment = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (status, comment.strip(), task_status, now, task_id),
        )
        conn.execute(
            """
            INSERT INTO task_events
                (id, task_id, actor_user_id, event_type, comment, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                _uid(),
                task_id,
                actor_user_id,
                f"triage_{status}",
                comment.strip(),
                now,
            ),
        )
    return get_task(task_id)


def acknowledge_task(task_id: str, user_id: str) -> Optional[dict[str, Any]]:
    """Record an explicit acknowledgement once for an active assignee."""
    now = _now()
    with connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM task_assignees WHERE task_id = ? AND user_id = ?",
            (task_id, user_id),
        ).fetchone():
            return None
        inserted = conn.execute(
            """
            INSERT OR IGNORE INTO task_acknowledgements
                (task_id, user_id, acknowledged_at)
            VALUES (?, ?, ?)
            """,
            (task_id, user_id, now),
        )
        if inserted.rowcount:
            conn.execute(
                """
                INSERT INTO task_events
                    (id, task_id, actor_user_id, event_type, created_at)
                VALUES (?, ?, ?, 'acknowledged', ?)
                """,
                (_uid(), task_id, user_id, now),
            )
    return get_task(task_id, viewer=get_user(user_id))


def list_task_events(task_id: str, viewer: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    task = get_task(task_id, viewer=viewer)
    if not task:
        return []
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT e.*, COALESCE(u.display_name, u.username) AS actor_name
            FROM task_events e
            LEFT JOIN users u ON u.id = e.actor_user_id
            WHERE e.task_id = ?
            ORDER BY e.created_at, e.id
            """,
            (task_id,),
        ).fetchall()
    return [dict(row) for row in rows]


# ── Task time tracking ───────────────────────────────────────


def start_task_timer(task: dict[str, Any], actor_user_id: Optional[str]) -> None:
    """Start the acting user's timer, but only when that user is an assignee of the task.

    Time is never attributed to the task creator, the owner field, or whoever
    happens to drag the card — only to the assignee who actually moved it.
    """
    if not actor_user_id or not user_is_task_assignee(actor_user_id, task["id"]):
        return
    actor = get_user(actor_user_id)
    if not actor or actor.get("status") != "active":
        return
    with connect() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO task_time_entries (id, task_id, user_id, department_id, started_at)
            SELECT ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM task_time_entries
                WHERE task_id = ? AND user_id = ? AND ended_at IS NULL
            )
            """,
            (_uid(), task["id"], actor_user_id, task.get("department_id"), _now(), task["id"], actor_user_id),
        )


def stop_task_timers(task_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE task_time_entries SET ended_at = ? WHERE task_id = ? AND ended_at IS NULL",
            (_now(), task_id),
        )


def _parse_utc(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def time_report(
    start: str,
    end: str,
    user_id: Optional[str] = None,
    department_id: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    viewer: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Time entries overlapping [start, end), clipped to that window.

    Running timers are counted up to now. `worked_seconds` merges overlapping
    entries so working on several cards at once is not double counted.
    """
    now = _now()
    clauses = ["e.started_at < ?", "COALESCE(e.ended_at, ?) > ?"]
    params: list[Any] = [end, now, start]
    if user_id:
        clauses.append("e.user_id = ?")
        params.append(user_id)
    if department_id == "none":
        clauses.append("COALESCE(e.department_id, t.department_id) IS NULL")
    elif department_id:
        clauses.append("COALESCE(e.department_id, t.department_id) = ?")
        params.append(department_id)
    if status:
        clause, values = _status_clause(status)
        clauses.append(clause)
        params += values
    if priority:
        clauses.append("t.priority = ?")
        params.append(priority)
    vis, vis_params = _time_visibility_clause(viewer)
    if vis:
        clauses.append(vis)
        params.extend(vis_params)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT e.id, e.task_id, e.user_id, e.started_at, e.ended_at,
                   t.title AS task_title, t.status AS task_status,
                   b.name AS business_name,
                   d.id AS department_id, d.name AS department_name,
                   COALESCE(u.display_name, u.username) AS user_name
            FROM task_time_entries e
            JOIN tasks t ON t.id = e.task_id
            JOIN businesses b ON b.id = t.business_id
            JOIN users u ON u.id = e.user_id
            LEFT JOIN departments d ON d.id = COALESCE(e.department_id, t.department_id)
            WHERE {" AND ".join(clauses)}
            ORDER BY e.started_at
            """,
            params,
        ).fetchall()

    window_start, window_end, now_dt = _parse_utc(start), _parse_utc(end), _parse_utc(now)
    entries: list[dict[str, Any]] = []
    tasks: dict[str, dict[str, Any]] = {}
    intervals: dict[str, list[tuple[datetime, datetime]]] = {}
    for row in rows:
        entry_start = max(_parse_utc(row["started_at"]), window_start)
        running = row["ended_at"] is None
        entry_end = min(_parse_utc(row["ended_at"]) if not running else now_dt, window_end)
        seconds = max(0, int((entry_end - entry_start).total_seconds()))
        intervals.setdefault(row["user_id"], []).append((entry_start, entry_end))
        entries.append(
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "task_title": row["task_title"],
                "business_name": row["business_name"],
                "department_id": row["department_id"],
                "department_name": row["department_name"] or "",
                "user_id": row["user_id"],
                "user_name": row["user_name"],
                "started_at": entry_start.isoformat().replace("+00:00", "Z"),
                "ended_at": None if running and entry_end >= now_dt else entry_end.isoformat().replace("+00:00", "Z"),
                "running": running and entry_end >= now_dt,
                "seconds": seconds,
            }
        )
        summary = tasks.setdefault(
            row["task_id"],
            {
                "people": [],
                "task_id": row["task_id"],
                "task_title": row["task_title"],
                "business_name": row["business_name"],
                "department_id": row["department_id"],
                "department_name": row["department_name"] or "",
                "task_status": row["task_status"],
                "seconds": 0,
                "sessions": 0,
                "running": False,
            },
        )
        if row["user_name"] not in summary["people"]:
            summary["people"].append(row["user_name"])
        summary["seconds"] += seconds
        summary["sessions"] += 1
        summary["running"] = summary["running"] or entries[-1]["running"]

    # Overlap is merged per person; different people's time is added together.
    worked = 0
    for user_intervals in intervals.values():
        cursor: Optional[datetime] = None
        for entry_start, entry_end in sorted(user_intervals):
            if cursor is None or entry_start > cursor:
                worked += int((entry_end - entry_start).total_seconds())
                cursor = entry_end
            elif entry_end > cursor:
                worked += int((entry_end - cursor).total_seconds())
                cursor = entry_end

    return {
        "start": start,
        "end": end,
        "total_seconds": sum(e["seconds"] for e in entries),
        "worked_seconds": worked,
        "tasks": sorted(tasks.values(), key=lambda item: -item["seconds"]),
        "entries": entries,
    }


def member_task_activity(
    user_ids: list[str], departments_scope: list[str], day_start: str, limit_per_user: int = 40
) -> dict[str, dict[str, Any]]:
    """Per-user assigned tasks (within the given departments) with recorded time; read-only."""
    if not user_ids or not departments_scope:
        return {}
    umarks = ",".join("?" * len(user_ids))
    dmarks = ",".join("?" * len(departments_scope))
    now = _now()
    result: dict[str, dict[str, Any]] = {uid: {"tasks": [], "seconds_today": 0} for uid in user_ids}
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT a.user_id, t.id, t.title, t.notes AS description, t.status, t.priority,
                   t.deadline, t.updated_at, b.name AS business_name,
                   COALESCE((SELECT SUM(
                        MAX(0, CAST(strftime('%s', COALESCE(e.ended_at, ?)) AS INTEGER)
                             - CAST(strftime('%s', e.started_at) AS INTEGER)))
                        FROM task_time_entries e
                        WHERE e.task_id = t.id AND e.user_id = a.user_id), 0) AS tracked_seconds,
                   EXISTS (SELECT 1 FROM task_time_entries e
                           WHERE e.task_id = t.id AND e.user_id = a.user_id
                             AND e.ended_at IS NULL) AS running
            FROM task_assignees a
            JOIN tasks t ON t.id = a.task_id
            JOIN businesses b ON b.id = t.business_id
            WHERE a.user_id IN ({umarks}) AND t.department_id IN ({dmarks})
            ORDER BY running DESC, t.updated_at DESC
            """,
            [now, *user_ids, *departments_scope],
        ).fetchall()
        for row in rows:
            bucket = result[row["user_id"]]
            if len(bucket["tasks"]) < limit_per_user:
                bucket["tasks"].append({**{k: row[k] for k in row.keys() if k != "user_id"}, "running": bool(row["running"])})
        for row in conn.execute(
            f"""
            SELECT e.user_id,
                   SUM(MAX(0, CAST(strftime('%s', COALESCE(e.ended_at, ?)) AS INTEGER)
                        - CAST(strftime('%s', MAX(e.started_at, ?)) AS INTEGER))) AS secs
            FROM task_time_entries e JOIN tasks t ON t.id = e.task_id
            WHERE e.user_id IN ({umarks}) AND t.department_id IN ({dmarks})
              AND COALESCE(e.ended_at, ?) > ?
            GROUP BY e.user_id
            """,
            [now, day_start, *user_ids, *departments_scope, now, day_start],
        ):
            result[row["user_id"]]["seconds_today"] = int(row["secs"] or 0)
    return result


def _active_comment_mentions(conn: sqlite3.Connection, user_ids: set[str]) -> set[str]:
    """Return active IDs from a candidate set."""
    if not user_ids:
        return set()
    ids = list(user_ids)
    marks = ",".join("?" * len(ids))
    rows = conn.execute(
        f"""
        SELECT u.id FROM users u
        WHERE u.status = 'active' AND u.id IN ({marks})
        """,
        ids,
    ).fetchall()
    return {r["id"] for r in rows}


def _insert_notification(
    conn: sqlite3.Connection,
    *,
    recipient_id: str,
    actor_id: Optional[str],
    event_type: str,
    source_id: str,
    title: str,
    task: dict[str, Any],
    now: str,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO notifications
            (id, recipient_user_id, actor_user_id, notification_type, source_id, title, body,
             target_url, created_at, task_id, department_id, department_name)
        SELECT ?, u.id, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        FROM users u WHERE u.id = ? AND u.status = 'active'
        """,
        (
            _uid(),
            actor_id,
            event_type,
            source_id,
            title,
            f"{task.get('department_name') or 'No department'} · {task['business_name']}",
            f"/?task={task['id']}",
            now,
            task["id"],
            task.get("department_id"),
            task.get("department_name") or "",
            recipient_id,
        ),
    )


def notify_super_admins(
    event_type: str,
    title: str,
    body: str,
    actor_user_id: Optional[str],
    *,
    source_id: Optional[str] = None,
    task_id: Optional[str] = None,
    target_url: str = "/admin",
) -> int:
    """Notify active super admins about approval and administration events."""
    if event_type not in ("approval", "admin", "task_request"):
        raise ValueError("Unsupported super-admin notification type")
    now = _now()
    notification_source = source_id or _uid()
    recipients = 0
    with connect() as conn:
        rows = conn.execute(
            "SELECT id FROM users WHERE role = 'super_admin' AND status = 'active' AND id != ?",
            (actor_user_id,),
        ).fetchall()
        for row in rows:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO notifications
                    (id, recipient_user_id, actor_user_id, notification_type, source_id,
                     title, body, target_url, created_at, task_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _uid(),
                    row["id"],
                    actor_user_id,
                    event_type,
                    notification_source,
                    title,
                    body,
                    target_url,
                    now,
                    task_id,
                ),
            )
            recipients += cursor.rowcount
    return recipients


def notify_user(
    recipient_user_id: str,
    event_type: str,
    title: str,
    body: str,
    actor_user_id: Optional[str],
    *,
    source_id: Optional[str] = None,
    task_id: Optional[str] = None,
    target_url: str = "/",
) -> bool:
    if event_type not in (
        "approval", "admin", "priority", "acknowledgement",
        "task_update", "deadline", "announcement", "event", "event_update",
        "task_reminder", "task_request",
    ):
        raise ValueError("Unsupported user notification type")
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM users WHERE id = ? AND status = 'active'",
            (recipient_user_id,),
        ).fetchone()
        if not row or recipient_user_id == actor_user_id:
            return False
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO notifications
                (id, recipient_user_id, actor_user_id, notification_type, source_id,
                 title, body, target_url, created_at, task_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _uid(),
                recipient_user_id,
                actor_user_id,
                event_type,
                source_id or _uid(),
                title,
                body,
                target_url,
                _now(),
                task_id,
            ),
        )
        return cursor.rowcount == 1


def notify_task_event(
    task_id: str,
    event_type: str,
    recipient_ids: list[str],
    actor_user_id: Optional[str],
) -> int:
    """Notify task assignees about assignments or review requests."""
    if event_type not in ("assignment", "review"):
        return 0
    task = get_task(task_id)
    if not task:
        return 0
    actor = get_user(actor_user_id) if actor_user_id else None
    actor_name = (actor.get("display_name") or actor["username"]) if actor else "Someone"
    business_name = task.get("business_name") or "General"
    title = (
        f"{actor_name} requested your review: {task['title']} · {business_name}"
        if event_type == "review"
        else f"{actor_name} assigned you: {task['title']} · {business_name}"
    )
    now = _now()
    sent = 0
    with connect() as conn:
        for recipient_id in dict.fromkeys(recipient_ids):
            if recipient_id == actor_user_id:
                continue
            cur = conn.execute("SELECT 1 FROM users WHERE id = ? AND status = 'active'", (recipient_id,))
            if not cur.fetchone():
                continue
            _insert_notification(
                conn,
                recipient_id=recipient_id,
                actor_id=actor_user_id,
                event_type=event_type,
                source_id=_uid(),
                title=title,
                task=task,
                now=now,
            )
            sent += 1
    return sent


def create_task_comment(
    task_id: str,
    author_user_id: str,
    content: str,
    mentioned_user_ids: list[str],
) -> Optional[dict[str, Any]]:
    """Persist a comment and notify assignees and mentioned users."""
    comment_id = _uid()
    now = _now()
    task = get_task(task_id)
    if not task:
        return None
    with connect() as conn:
        author = conn.execute(
            "SELECT username, display_name FROM users WHERE id = ? AND status = 'active'",
            (author_user_id,),
        ).fetchone()
        if not author:
            return None
        active_mentions = _active_comment_mentions(conn, set(mentioned_user_ids))
        mentioned_ids = [user_id for user_id in dict.fromkeys(mentioned_user_ids) if user_id in active_mentions]
        assignee_ids = {
            row["user_id"]
            for row in conn.execute(
                """
                SELECT a.user_id FROM task_assignees a
                JOIN users u ON u.id = a.user_id
                WHERE a.task_id = ? AND u.status = 'active'
                """,
                (task_id,),
            ).fetchall()
        }
        conn.execute(
            """
            INSERT INTO task_comments
                (id, task_id, author_user_id, content, mentioned_user_ids, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (comment_id, task_id, author_user_id, content, json.dumps(mentioned_ids), now),
        )
        conn.execute(
            """
            INSERT INTO task_reads (user_id, task_id, last_read_at) VALUES (?, ?, ?)
            ON CONFLICT(user_id, task_id) DO UPDATE SET last_read_at = excluded.last_read_at
            """,
            (author_user_id, task_id, now),
        )
        row = conn.execute(
            """
            SELECT c.*, u.username AS author_username,
                   u.display_name AS author_display_name
            FROM task_comments c JOIN users u ON u.id = c.author_user_id
            WHERE c.id = ?
            """,
            (comment_id,),
        ).fetchone()
        author_name = author["display_name"] or author["username"]
        business_name = task.get("business_name") or "General"
        notified_mentions = set(mentioned_ids) - {author_user_id}
        notified_assignees = assignee_ids - notified_mentions - {author_user_id}
        for recipient_id in notified_mentions:
            _insert_notification(
                conn,
                recipient_id=recipient_id,
                actor_id=author_user_id,
                event_type="mention",
                source_id=comment_id,
                title=f"{author_name} mentioned you on {task['title']} · {business_name}",
                task=task,
                now=now,
            )
        for recipient_id in notified_assignees:
            _insert_notification(
                conn,
                recipient_id=recipient_id,
                actor_id=author_user_id,
                event_type="comment",
                source_id=comment_id,
                title=f"{author_name} commented on {task['title']} · {business_name}",
                task=task,
                now=now,
            )
    return row_to_dict(row)


def list_task_comments(task_id: str) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT c.*, u.username AS author_username,
                   u.display_name AS author_display_name
            FROM task_comments c JOIN users u ON u.id = c.author_user_id
            WHERE c.task_id = ?
            ORDER BY c.created_at, c.id
            """,
            (task_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def edit_task_comment(
    task_id: str,
    comment_id: str,
    actor_user_id: str,
    content: str,
) -> Optional[dict[str, Any]]:
    task = get_task(task_id)
    if not task:
        return None
    now = _now()
    edit_event_id = _uid()
    with connect() as conn:
        actor = conn.execute(
            "SELECT username, display_name FROM users WHERE id = ? AND status = 'active'",
            (actor_user_id,),
        ).fetchone()
        comment = conn.execute(
            "SELECT id FROM task_comments WHERE id = ? AND task_id = ?",
            (comment_id, task_id),
        ).fetchone()
        if not actor or not comment:
            return None
        conn.execute(
            "UPDATE task_comments SET content = ?, edited_at = ? WHERE id = ? AND task_id = ?",
            (content, now, comment_id, task_id),
        )
        row = conn.execute(
            """
            SELECT c.*, u.username AS author_username,
                   u.display_name AS author_display_name
            FROM task_comments c JOIN users u ON u.id = c.author_user_id
            WHERE c.id = ? AND c.task_id = ?
            """,
            (comment_id, task_id),
        ).fetchone()
        participants = {
            item["user_id"]
            for item in conn.execute(
                "SELECT user_id FROM task_assignees WHERE task_id = ?",
                (task_id,),
            ).fetchall()
        }
        participants.update(
            item["author_user_id"]
            for item in conn.execute(
                "SELECT DISTINCT author_user_id FROM task_comments WHERE task_id = ?",
                (task_id,),
            ).fetchall()
        )
        if task.get("created_by"):
            participants.add(str(task["created_by"]))
        actor_name = actor["display_name"] or actor["username"]
        title = f"Comment edited on Task: {task['title']} by {actor_name}"
        for recipient_id in participants - {actor_user_id}:
            _insert_notification(
                conn,
                recipient_id=recipient_id,
                actor_id=actor_user_id,
                event_type="comment_edited",
                source_id=f"{comment_id}:edit:{edit_event_id}",
                title=title,
                task=task,
                now=now,
            )
    return row_to_dict(row)


def create_slack_notification(
    user_id: str, source_id: str, title: str, body: str
) -> Optional[dict[str, Any]]:
    notification_id = _uid()
    with connect() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO notifications
                (id, recipient_user_id, actor_user_id, notification_type,
                 source_id, title, body, target_url, created_at)
            VALUES (?, ?, NULL, 'slack', ?, ?, ?, '/#chat', ?)
            """,
            (notification_id, user_id, source_id, title, body, _now()),
        )
        if not cur.rowcount:
            return None
    return get_notification(notification_id, user_id)


def create_announcement(
    *,
    title: str,
    content: str = "",
    importance: str = "normal",
    audience: str = "all",
    department_ids: Optional[list[str]] = None,
    user_ids: Optional[list[str]] = None,
    attachment_url: str = "",
    publish_at: Optional[str] = None,
    expires_at: Optional[str] = None,
    pinned: bool = False,
    created_by: str,
) -> dict[str, Any]:
    aid = _uid()
    now = _now()
    publish_at = publish_at or now
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO announcements
                (id, title, content, importance, audience, pinned, attachment_url,
                 publish_at, expires_at, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (aid, title, content, importance, audience, 1 if pinned else 0,
             attachment_url, publish_at, expires_at, created_by, now, now),
        )
        targeted: list[str] = []
        if audience == "departments":
            marks = ",".join("?" * len(set(department_ids or [])))
            if marks:
                for dept_id in dict.fromkeys(department_ids or []):
                    conn.execute(
                        "INSERT OR IGNORE INTO announcement_departments (announcement_id, department_id) "
                        "VALUES (?, ?)",
                        (aid, dept_id),
                    )
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT dm.user_id FROM department_members dm
                    JOIN users u ON u.id = dm.user_id
                    WHERE dm.department_id IN ({marks}) AND u.status = 'active'
                    """,
                    list(dict.fromkeys(department_ids or [])),
                ).fetchall()
                targeted = [r["user_id"] for r in rows]
        elif audience == "users":
            for uid in dict.fromkeys(user_ids or []):
                conn.execute(
                    "INSERT OR IGNORE INTO announcement_users "
                    "(announcement_id, user_id, received_at) VALUES (?, ?, ?)",
                    (aid, uid, now),
                )
            targeted = list(dict.fromkeys(user_ids or []))
        elif audience == "leads":
            rows = conn.execute(
                """
                SELECT DISTINCT d.lead_user_id AS id
                FROM departments d
                JOIN users u ON u.id = d.lead_user_id AND u.status = 'active'
                JOIN department_members m
                  ON m.department_id = d.id AND m.user_id = d.lead_user_id
                WHERE d.status = 'active'
                """
            ).fetchall()
            targeted = [row["id"] for row in rows]
        else:
            audience = "all"
            rows = conn.execute(
                "SELECT id FROM users WHERE status = 'active'"
            ).fetchall()
            targeted = [r["id"] for r in rows]
        for uid in targeted:
            conn.execute(
                "INSERT OR IGNORE INTO announcement_users "
                "(announcement_id, user_id, received_at) VALUES (?, ?, ?)",
                (aid, uid, now),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO notifications
                    (id, recipient_user_id, actor_user_id, notification_type, source_id,
                     title, body, target_url, created_at)
                VALUES (?, ?, ?, 'announcement', ?, ?, ?, ?, ?)
                """,
                (_uid(), uid, created_by, aid, f"Announcement: {title}",
                 content[:500], f"/?announcement={aid}", now),
            )
    return get_announcement(aid)


def get_announcement(announcement_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM announcements WHERE id = ?", (announcement_id,)
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result["department_ids"] = [
            r["department_id"] for r in conn.execute(
                "SELECT department_id FROM announcement_departments WHERE announcement_id = ?",
                (announcement_id,),
            )
        ]
        result["user_ids"] = [
            r["user_id"] for r in conn.execute(
                "SELECT user_id FROM announcement_users WHERE announcement_id = ?",
                (announcement_id,),
            )
        ]
        result["recipient_stats"] = announcement_recipient_stats(announcement_id)
    return result


def update_announcement(
    announcement_id: str,
    *,
    title: str,
    content: str = "",
    importance: str = "normal",
    audience: str = "all",
    department_ids: Optional[list[str]] = None,
    user_ids: Optional[list[str]] = None,
    attachment_url: str = "",
    publish_at: Optional[str] = None,
    expires_at: Optional[str] = None,
    pinned: bool = False,
    updated_by: str,
) -> Optional[dict[str, Any]]:
    now = _now()
    publish_at = publish_at or now
    department_ids = list(dict.fromkeys(department_ids or []))
    user_ids = list(dict.fromkeys(user_ids or []))

    with connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM announcements WHERE id = ?", (announcement_id,)
        ).fetchone():
            return None

        conn.execute(
            """
            UPDATE announcements
            SET title = ?, content = ?, importance = ?, audience = ?, pinned = ?,
                attachment_url = ?, publish_at = ?, expires_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                title, content, importance, audience, 1 if pinned else 0,
                attachment_url, publish_at, expires_at, now, announcement_id,
            ),
        )
        conn.execute(
            "DELETE FROM announcement_departments WHERE announcement_id = ?",
            (announcement_id,),
        )
        for department_id in department_ids:
            conn.execute(
                "INSERT OR IGNORE INTO announcement_departments (announcement_id, department_id) VALUES (?, ?)",
                (announcement_id, department_id),
            )

        if audience == "departments":
            if department_ids:
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT dm.user_id FROM department_members dm
                    JOIN users u ON u.id = dm.user_id
                    WHERE dm.department_id IN ({','.join('?' * len(department_ids))})
                      AND u.status = 'active'
                    """,
                    department_ids,
                ).fetchall()
                targeted = {row["user_id"] for row in rows}
            else:
                targeted = set()
        elif audience == "users":
            targeted = set(user_ids)
        elif audience == "leads":
            rows = conn.execute(
                """
                SELECT DISTINCT d.lead_user_id AS id
                FROM departments d
                JOIN users u ON u.id = d.lead_user_id AND u.status = 'active'
                JOIN department_members m
                  ON m.department_id = d.id AND m.user_id = d.lead_user_id
                WHERE d.status = 'active'
                """
            ).fetchall()
            targeted = {row["id"] for row in rows}
        else:
            rows = conn.execute(
                "SELECT id FROM users WHERE status = 'active'"
            ).fetchall()
            targeted = {row["id"] for row in rows}

        current_rows = conn.execute(
            "SELECT user_id FROM announcement_users WHERE announcement_id = ?",
            (announcement_id,),
        ).fetchall()
        current = {row["user_id"] for row in current_rows}
        removed = current - targeted
        if removed:
            conn.execute(
                f"""
                DELETE FROM announcement_users
                WHERE announcement_id = ?
                  AND user_id IN ({','.join('?' * len(removed))})
                """,
                [announcement_id, *removed],
            )
            conn.execute(
                f"""
                DELETE FROM notifications
                WHERE notification_type = 'announcement' AND source_id = ?
                  AND recipient_user_id IN ({','.join('?' * len(removed))})
                """,
                [announcement_id, *removed],
            )

        for user_id in targeted:
            if user_id not in current:
                conn.execute(
                    """
                    INSERT INTO announcement_users
                        (announcement_id, user_id, received_at)
                    VALUES (?, ?, ?)
                    """,
                    (announcement_id, user_id, now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO notifications
                        (id, recipient_user_id, actor_user_id, notification_type,
                         source_id, title, body, target_url, created_at)
                    VALUES (?, ?, ?, 'announcement', ?, ?, ?, ?, ?)
                    """,
                    (
                        _uid(), user_id, updated_by, announcement_id,
                        f"Announcement: {title}", content[:500],
                        f"/?announcement={announcement_id}", now,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE notifications
                    SET title = ?, body = ?, target_url = ?
                    WHERE recipient_user_id = ? AND notification_type = 'announcement'
                      AND source_id = ?
                    """,
                    (
                        f"Announcement: {title}", content[:500],
                        f"/?announcement={announcement_id}", user_id, announcement_id,
                    ),
                )

    return get_announcement(announcement_id)


def delete_announcement(announcement_id: str) -> bool:
    with connect() as conn:
        if not conn.execute(
            "SELECT 1 FROM announcements WHERE id = ?", (announcement_id,)
        ).fetchone():
            return False
        conn.execute(
            "DELETE FROM notifications WHERE notification_type = 'announcement' AND source_id = ?",
            (announcement_id,),
        )
        conn.execute("DELETE FROM announcements WHERE id = ?", (announcement_id,))
    return True


def list_announcements(viewer: dict[str, Any]) -> list[dict[str, Any]]:
    uid = viewer["id"]
    with connect() as conn:
        if viewer.get("role") == "super_admin":
            rows = conn.execute(
                """
                SELECT a.*, NULL AS received_at, NULL AS read_at,
                       NULL AS acknowledged_at,
                       COALESCE(NULLIF(u.display_name, ''), u.username, 'Unknown') AS author_name
                FROM announcements a
                LEFT JOIN users u ON u.id = a.created_by
                WHERE (a.publish_at IS NULL OR a.publish_at <= ?)
                  AND (a.expires_at IS NULL OR a.expires_at >= ?)
                ORDER BY a.pinned DESC, a.publish_at DESC
                """,
                (_now(), _now()),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT a.*, au.received_at, au.read_at, au.acknowledged_at,
                       COALESCE(NULLIF(u.display_name, ''), u.username, 'Unknown') AS author_name
                FROM announcements a
                JOIN announcement_users au ON au.announcement_id = a.id AND au.user_id = ?
                LEFT JOIN users u ON u.id = a.created_by
                WHERE (a.publish_at IS NULL OR a.publish_at <= ?)
                  AND (a.expires_at IS NULL OR a.expires_at >= ?)
                                    AND (a.audience != 'departments' OR EXISTS (
                                            SELECT 1 FROM announcement_departments ad
                                            JOIN department_members dm ON dm.department_id = ad.department_id
                                            WHERE ad.announcement_id = a.id AND dm.user_id = ?
                                    ))
                ORDER BY a.pinned DESC, a.publish_at DESC
                """,
                                (uid, _now(), _now(), uid),
            ).fetchall()
    result = [dict(r) for r in rows]
    if result:
        with connect() as conn:
            dismissals = {
                row["announcement_id"]: row["dismissed_at"]
                for row in conn.execute(
                    f"""
                    SELECT announcement_id, dismissed_at FROM announcement_dismissals
                    WHERE user_id = ? AND announcement_id IN ({','.join('?' * len(result))})
                    """,
                    [uid, *[item["id"] for item in result]],
                )
            }
            for item in result:
                item["department_ids"] = [
                    row["department_id"]
                    for row in conn.execute(
                        "SELECT department_id FROM announcement_departments WHERE announcement_id = ?",
                        (item["id"],),
                    )
                ]
                item["user_ids"] = [
                    row["user_id"]
                    for row in conn.execute(
                        "SELECT user_id FROM announcement_users WHERE announcement_id = ?",
                        (item["id"],),
                    )
                ]
        for item in result:
            item["dismissed_at"] = dismissals.get(item["id"])
    if viewer.get("role") == "super_admin":
        for item in result:
            item["recipient_stats"] = announcement_recipient_stats(item["id"])
    return result


def dismiss_announcement(announcement_id: str, user_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO announcement_dismissals (announcement_id, user_id, dismissed_at)
            VALUES (?, ?, ?)
            ON CONFLICT(announcement_id, user_id)
            DO UPDATE SET dismissed_at = excluded.dismissed_at
            """,
            (announcement_id, user_id, _now()),
        )


def acknowledge_announcement(announcement_id: str, user_id: str) -> bool:
    now = _now()
    with connect() as conn:
        cur = conn.execute(
            """
            UPDATE announcement_users
            SET read_at = COALESCE(read_at, ?), acknowledged_at = COALESCE(acknowledged_at, ?)
            WHERE announcement_id = ? AND user_id = ?
                            AND EXISTS (
                                    SELECT 1 FROM announcements a
                                    WHERE a.id = announcement_users.announcement_id
                                        AND (a.audience != 'departments' OR EXISTS (
                                                SELECT 1 FROM announcement_departments ad
                                                JOIN department_members dm ON dm.department_id = ad.department_id
                                                WHERE ad.announcement_id = a.id AND dm.user_id = ?
                                        ))
                            )
            """,
                        (now, now, announcement_id, user_id, user_id),
        )
        return cur.rowcount == 1


def announcement_recipient_stats(announcement_id: str) -> dict[str, Any]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT au.*, COALESCE(u.display_name, u.username) AS user_name
            FROM announcement_users au
            JOIN users u ON u.id = au.user_id
            WHERE au.announcement_id = ?
            ORDER BY user_name
            """,
            (announcement_id,),
        ).fetchall()
    recipients = [dict(r) for r in rows]
    read = sum(bool(r["acknowledged_at"] or r["read_at"]) for r in recipients)
    acknowledged = sum(bool(r["acknowledged_at"]) for r in recipients)
    return {
        "targeted": len(recipients),
        "read": read,
        "acknowledged": acknowledged,
        "unread": len(recipients) - read,
        "employees": recipients,
    }


def create_task_assignment_notification(
    task_id: str,
    owner_username: str,
    actor_user_id: str,
) -> Optional[dict[str, Any]]:
    """Legacy helper: notify a username about an assignment."""
    recipient = get_user_by_username(owner_username)
    if not recipient:
        return None
    notify_task_event(task_id, "assignment", [recipient["id"]], actor_user_id)
    with connect() as conn:
        row = conn.execute(
            """
            SELECT id FROM notifications
            WHERE recipient_user_id = ? AND task_id = ? AND notification_type = 'assignment'
            ORDER BY created_at DESC LIMIT 1
            """,
            (recipient["id"], task_id),
        ).fetchone()
    return get_notification(row["id"], recipient["id"]) if row else None


def _notification_visibility_clause(
    viewer: Optional[dict[str, Any]],
) -> tuple[str, list[Any]]:
    if not viewer or viewer.get("role") == "super_admin":
        return "", []
    task_visibility, params = _visibility_clause(viewer)
    return (
        "AND (n.task_id IS NULL OR EXISTS ("
        f"SELECT 1 FROM tasks t WHERE t.id = n.task_id AND {task_visibility})) "
        "AND (n.notification_type != 'announcement' "
        "OR NOT EXISTS (SELECT 1 FROM announcement_departments ad "
        "WHERE ad.announcement_id = n.source_id) "
        "OR EXISTS (SELECT 1 FROM announcement_departments ad "
        "JOIN department_members dm ON dm.department_id = ad.department_id "
        "WHERE ad.announcement_id = n.source_id AND dm.user_id = ?))",
        [*params, str(viewer["id"])],
    )


def list_notifications(
    user_id: str,
    *,
    limit: int = 30,
    unread_only: bool = False,
    read_filter: str = "all",
    viewer: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    clauses = [
        "n.recipient_user_id = ?",
        "n.notification_type IN ('assignment', 'review', 'comment', 'comment_edited', 'mention', 'approval', 'admin', 'slack', 'task_request', "
        "'priority', 'acknowledgement', 'task_update', 'deadline', 'announcement', "
        "'event', 'event_update', 'task_reminder')",
    ]
    params: list[Any] = [user_id]
    visibility, visibility_params = _notification_visibility_clause(viewer)
    if visibility:
        clauses.append(visibility.removeprefix("AND "))
        params.extend(visibility_params)
    if read_filter == "archived":
        clauses.append("n.dismissed_at IS NOT NULL")
    else:
        clauses.append("n.dismissed_at IS NULL")
    if unread_only or read_filter == "unread":
        clauses.append("n.read_at IS NULL")
    elif read_filter == "read":
        clauses.append("n.read_at IS NOT NULL")
    params.append(max(1, min(limit, 200)))
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT n.*, COALESCE(a.display_name, a.username) AS actor_name,
                   COALESCE(t.title, '') AS task_title
            FROM notifications n
            LEFT JOIN users a ON a.id = n.actor_user_id
            LEFT JOIN tasks t ON t.id = n.task_id
            WHERE {' AND '.join(clauses)}
            ORDER BY n.created_at DESC, n.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def mark_notification_unread(notification_id: str, user_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE notifications SET read_at = NULL WHERE id = ? AND recipient_user_id = ? AND dismissed_at IS NULL",
            (notification_id, user_id),
        )
    return cursor.rowcount == 1


def mark_all_notifications_read(
    user_id: str,
    viewer: Optional[dict[str, Any]] = None,
) -> int:
    visibility, visibility_params = _notification_visibility_clause(viewer)
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE notifications SET read_at = ?
            WHERE recipient_user_id = ? AND read_at IS NULL AND dismissed_at IS NULL
              AND notification_type IN (
                  'assignment', 'review', 'comment', 'comment_edited', 'mention', 'approval', 'admin', 'slack',
                  'priority', 'acknowledgement', 'task_update', 'deadline', 'announcement', 'task_request',
                  'event', 'event_update', 'task_reminder'
              )
              AND id IN (
                  SELECT n.id FROM notifications n WHERE n.recipient_user_id = ?
                  {visibility}
              )
            """.format(visibility=visibility),
            (_now(), user_id, user_id, *visibility_params),
        )
    return cursor.rowcount


def count_unread_notifications(
    user_id: str,
    viewer: Optional[dict[str, Any]] = None,
) -> int:
    visibility, visibility_params = _notification_visibility_clause(viewer)
    with connect() as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS total FROM notifications n
            WHERE recipient_user_id = ? AND dismissed_at IS NULL
              AND notification_type IN (
                  'assignment', 'review', 'comment', 'comment_edited', 'mention', 'approval', 'admin', 'slack',
                  'priority', 'acknowledgement', 'task_update', 'deadline', 'announcement', 'task_request',
                  'event', 'event_update', 'task_reminder'
              )
              AND read_at IS NULL
                            {visibility}
            """,
                        (user_id, *visibility_params),
        ).fetchone()
    return int(row["total"] if row else 0)


def count_unread_notifications_by_type(
    user_id: str,
    viewer: Optional[dict[str, Any]] = None,
) -> dict[str, int]:
    visibility, visibility_params = _notification_visibility_clause(viewer)
    with connect() as conn:
        rows = conn.execute(
            f"""
            SELECT notification_type, COUNT(*) AS total
            FROM notifications n
            WHERE recipient_user_id = ? AND read_at IS NULL AND dismissed_at IS NULL
              AND notification_type IN (
                  'assignment', 'review', 'comment', 'comment_edited', 'mention', 'approval', 'admin', 'slack',
                  'priority', 'acknowledgement', 'task_update', 'deadline', 'announcement', 'task_request',
                  'event', 'event_update', 'task_reminder'
              )
                            {visibility}
            GROUP BY notification_type
            """,
                        (user_id, *visibility_params),
        ).fetchall()
    return {row["notification_type"]: int(row["total"]) for row in rows}


_NOTIFICATION_TYPES = (
    "'assignment', 'review', 'comment', 'comment_edited', 'mention', 'approval', 'admin', 'slack', "
    "'priority', 'acknowledgement', 'task_update', 'deadline', 'announcement', 'task_request', "
    "'event', 'event_update', 'task_reminder'"
)


def notifications_version(
    user_id: str,
    viewer: Optional[dict[str, Any]] = None,
) -> str:
    """Cheap fingerprint of a user's visible inbox for change detection (SSE/polling)."""
    visibility, visibility_params = _notification_visibility_clause(viewer)
    with connect() as conn:
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   COALESCE(MAX(n.created_at), '') AS latest,
                   COALESCE(SUM(CASE WHEN n.read_at IS NULL THEN 1 ELSE 0 END), 0) AS unread,
                   COALESCE(SUM(CASE WHEN n.dismissed_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS archived
            FROM notifications n
            WHERE n.recipient_user_id = ?
              AND n.notification_type IN ({_NOTIFICATION_TYPES})
              {visibility}
            """,
            (user_id, *visibility_params),
        ).fetchone()
    if not row:
        return "0||0|0"
    return f"{row['total']}|{row['latest']}|{row['unread']}|{row['archived']}"


def get_notification(notification_id: str, user_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            """
            SELECT * FROM notifications
            WHERE id = ? AND recipient_user_id = ?
            """,
            (notification_id, user_id),
        ).fetchone()
    return row_to_dict(row)


def mark_notification_read(notification_id: str, user_id: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            """
            UPDATE notifications SET read_at = ?
            WHERE id = ? AND recipient_user_id = ? AND read_at IS NULL AND dismissed_at IS NULL
            """,
            (_now(), notification_id, user_id),
        )
    return cursor.rowcount == 1


def archive_notification(notification_id: str, user_id: str, *, archived: bool = True) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "UPDATE notifications SET dismissed_at = ? WHERE id = ? AND recipient_user_id = ?",
            (_now() if archived else None, notification_id, user_id),
        )
    return cursor.rowcount == 1


def notification_sound_enabled(user_id: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT sound_enabled FROM notification_preferences WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    return bool(row["sound_enabled"]) if row else False


def set_notification_sound_enabled(user_id: str, enabled: bool) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO notification_preferences (user_id, sound_enabled, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                sound_enabled = excluded.sound_enabled,
                updated_at = excluded.updated_at
            """,
            (user_id, int(enabled), _now()),
        )


def save_web_push_subscription(
    user_id: str,
    endpoint: str,
    p256dh: str,
    auth: str,
) -> None:
    now = _now()
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id, user_id FROM web_push_subscriptions WHERE endpoint = ?",
            (endpoint,),
        ).fetchone()
        should_backfill = existing is None or existing["user_id"] != user_id
        if existing:
            subscription_id = str(existing["id"])
            if existing["user_id"] != user_id:
                count = conn.execute(
                    "SELECT COUNT(*) FROM web_push_subscriptions WHERE user_id = ?",
                    (user_id,),
                ).fetchone()[0]
                if count >= 10:
                    raise ValueError("This account already has 10 registered devices.")
                conn.execute(
                    "DELETE FROM web_push_outbox WHERE subscription_id = ?",
                    (subscription_id,),
                )
            conn.execute(
                """
                UPDATE web_push_subscriptions
                SET user_id = ?, p256dh = ?, auth = ?, created_at = ?
                WHERE id = ?
                """,
                (user_id, p256dh, auth, now, subscription_id),
            )
        else:
            count = conn.execute(
                "SELECT COUNT(*) FROM web_push_subscriptions WHERE user_id = ?",
                (user_id,),
            ).fetchone()[0]
            if count >= 10:
                raise ValueError("This account already has 10 registered devices.")
            subscription_id = _uid()
            conn.execute(
                """
                INSERT INTO web_push_subscriptions
                    (id, user_id, endpoint, p256dh, auth, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (subscription_id, user_id, endpoint, p256dh, auth, now),
            )
        if should_backfill:
            conn.execute(
                """
                INSERT OR IGNORE INTO web_push_outbox
                    (id, subscription_id, notification_id, created_at, next_attempt_at)
                SELECT lower(hex(randomblob(16))), ?, n.id, ?, ?
                FROM notifications n
                WHERE n.recipient_user_id = ?
                  AND n.read_at IS NULL
                  AND n.dismissed_at IS NULL
                ORDER BY n.created_at
                """,
                (subscription_id, now, now, user_id),
            )


def has_web_push_subscription(user_id: str, endpoint: str) -> bool:
    with connect() as conn:
        return conn.execute(
            """
            SELECT 1 FROM web_push_subscriptions
            WHERE user_id = ? AND endpoint = ?
            """,
            (user_id, endpoint),
        ).fetchone() is not None


def delete_web_push_subscription(user_id: str, endpoint: str) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            "DELETE FROM web_push_subscriptions WHERE user_id = ? AND endpoint = ?",
            (user_id, endpoint),
        )
        return cursor.rowcount == 1


def delete_web_push_subscription_by_id(subscription_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "DELETE FROM web_push_subscriptions WHERE id = ?",
            (subscription_id,),
        )


def _queue_web_push_notification(
    conn: sqlite3.Connection,
    user_id: str,
    notification_id: str,
    created_at: str,
) -> None:
    conn.execute(
        """
        INSERT INTO web_push_outbox
            (id, subscription_id, notification_id, created_at, next_attempt_at)
        SELECT lower(hex(randomblob(16))), id, ?, ?, ?
        FROM web_push_subscriptions
        WHERE user_id = ?
        ON CONFLICT(subscription_id, notification_id) DO UPDATE SET
            created_at = excluded.created_at,
            next_attempt_at = excluded.next_attempt_at,
            lease_until = NULL,
            attempts = 0,
            last_error = '',
            sent_at = NULL
        """,
        (notification_id, created_at, created_at, user_id),
    )


def claim_web_push_outbox(limit: int = 5) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    now_text = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    lease_text = (now + timedelta(seconds=60)).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute(
            """
            SELECT q.id AS outbox_id, s.id AS subscription_id,
                   s.endpoint, s.p256dh, s.auth,
                   n.id AS notification_id, n.title, n.body, n.target_url,
                   n.created_at,
                   COALESCE(a.display_name, a.username, '') AS actor_name,
                   COALESCE(t.title, '') AS task_title
            FROM web_push_outbox q
            JOIN web_push_subscriptions s ON s.id = q.subscription_id
            JOIN notifications n ON n.id = q.notification_id
            JOIN users u ON u.id = s.user_id
            LEFT JOIN users a ON a.id = n.actor_user_id
            LEFT JOIN tasks t ON t.id = n.task_id
            WHERE q.sent_at IS NULL
              AND q.next_attempt_at <= ?
              AND (q.lease_until IS NULL OR q.lease_until <= ?)
              AND n.read_at IS NULL
              AND n.dismissed_at IS NULL
              AND u.status = 'active'
            ORDER BY q.created_at
            LIMIT ?
            """,
            (now_text, now_text, max(1, min(int(limit), 20))),
        ).fetchall()
        if rows:
            conn.executemany(
                "UPDATE web_push_outbox SET lease_until = ? WHERE id = ?",
                [(lease_text, row["outbox_id"]) for row in rows],
            )
        return [dict(row) for row in rows]


def mark_web_push_sent(outbox_id: str) -> None:
    with connect() as conn:
        conn.execute(
            """
            UPDATE web_push_outbox
            SET sent_at = ?, lease_until = NULL, last_error = ''
            WHERE id = ?
            """,
            (_now(), outbox_id),
        )


def retry_web_push(outbox_id: str, error_code: str) -> bool:
    with connect() as conn:
        row = conn.execute(
            "SELECT attempts FROM web_push_outbox WHERE id = ?",
            (outbox_id,),
        ).fetchone()
        if not row:
            return False
        attempts = int(row["attempts"]) + 1
        delay_seconds = min(60 * (2 ** min(attempts, 10)), 3600)
        next_attempt = (
            datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
        ).isoformat(timespec="seconds").replace("+00:00", "Z")
        conn.execute(
            """
            UPDATE web_push_outbox
            SET attempts = ?, next_attempt_at = ?, lease_until = NULL, last_error = ?
            WHERE id = ?
            """,
            (attempts, next_attempt, error_code[:80], outbox_id),
        )
        return True


# ── Knowledge ───────────────────────────────────────────────


def add_note(
    title: str,
    body: str,
    business_id: Optional[str] = None,
    tags: Optional[list[str]] = None,
) -> dict[str, Any]:
    nid = _uid()
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO knowledge_notes (id, business_id, title, body, tags, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (nid, business_id, title, body, json.dumps(tags or []), now, now),
        )
        row = conn.execute("SELECT * FROM knowledge_notes WHERE id = ?", (nid,)).fetchone()
        return dict(row)


def list_notes(business_id: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
    with connect() as conn:
        if business_id:
            rows = conn.execute(
                "SELECT * FROM knowledge_notes WHERE business_id = ? OR business_id IS NULL ORDER BY updated_at DESC LIMIT ?",
                (business_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM knowledge_notes ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


# ── Approvals ───────────────────────────────────────────────


def create_approval(
    summary: str,
    action_type: str = "other",
    business_id: Optional[str] = None,
    task_id: Optional[str] = None,
    payload: Optional[dict] = None,
    approver_user_id: Optional[str] = None,
    actor_user_id: Optional[str] = None,
    previous_status: Optional[str] = None,
) -> dict[str, Any]:
    aid = _uid()
    now = _now()
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO approvals
                (id, business_id, task_id, action_type, summary, payload_json, status,
                 previous_status, approver_user_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
            """,
            (
                aid,
                business_id,
                task_id,
                action_type,
                summary,
                json.dumps(payload or {}),
                previous_status,
                approver_user_id,
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO approval_history
                (id, approval_id, actor_user_id, action, previous_status, new_status, created_at)
            VALUES (?, ?, ?, 'requested', ?, 'pending', ?)
            """,
            (_uid(), aid, actor_user_id, previous_status, now),
        )
    return get_approval(aid)  # type: ignore


def _approval_dict(row: sqlite3.Row) -> dict[str, Any]:
    approval = dict(row)
    try:
        payload = json.loads(approval.get("payload_json") or "{}")
    except (TypeError, ValueError):
        payload = {}
    approval["approver_name"] = payload.get("approver_name", "") if isinstance(payload, dict) else ""
    approval["is_assigned_approver"] = bool(approval.get("approver_user_id"))
    return approval


def get_approval(approval_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    return _approval_dict(row) if row else None


def get_pending_task_approval(task_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE task_id = ? AND status = 'pending' "
            "ORDER BY created_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    return _approval_dict(row) if row else None


def reassign_approval(
    approval_id: str,
    actor_user_id: str,
    approver_user_id: str,
) -> Optional[dict[str, Any]]:
    now = _now()
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE id = ? AND status = 'pending'",
            (approval_id,),
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE approvals SET approver_user_id = ? WHERE id = ?",
            (approver_user_id, approval_id),
        )
        conn.execute(
            """
            INSERT INTO approval_history
                (id, approval_id, actor_user_id, action, comment,
                 previous_status, new_status, created_at)
            VALUES (?, ?, ?, 'reassigned', ?, 'pending', 'pending', ?)
            """,
            (_uid(), approval_id, actor_user_id, f"Assigned to {approver_user_id}", now),
        )
    return get_approval(approval_id)


def list_approvals(
    status: str = "pending",
    *,
    viewer_user_id: Optional[str] = None,
    include_all: bool = True,
) -> list[dict[str, Any]]:
    clauses = ["a.status = ?"]
    params: list[Any] = [status]
    if viewer_user_id and not include_all:
        clauses.append("a.approver_user_id = ?")
        params.append(viewer_user_id)
    with connect() as conn:
        rows = conn.execute(
            f"SELECT a.*, COALESCE(u.display_name, u.username) AS approver_display_name "
            f"FROM approvals a LEFT JOIN users u ON u.id = a.approver_user_id "
            f"WHERE {' AND '.join(clauses)} ORDER BY a.created_at DESC",
            params,
        ).fetchall()
    return [_approval_dict(row) for row in rows]


def decide_approval(
    approval_id: str,
    actor_user_id: str,
    *,
    action: str,
    comment: str = "",
    override: bool = False,
) -> Optional[dict[str, Any]]:
    if action not in ("approve", "reject", "request_changes"):
        raise ValueError("Invalid approval action")
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM approvals WHERE id = ?", (approval_id,)
        ).fetchone()
        if not row:
            return None
        if row["status"] != "pending":
            raise ValueError("Approval has already been decided")
        assigned = row["approver_user_id"]
        if assigned and assigned != actor_user_id and not override:
            raise PermissionError("Only the assigned approver can decide this approval")
        if action in ("reject", "request_changes") and not comment.strip():
            raise ValueError("A reason is required for this approval action")
        status = {
            "approve": "approved",
            "reject": "rejected",
            "request_changes": "changes_requested",
        }[action]
        now = _now()
        conn.execute(
            """
            UPDATE approvals
            SET status = ?, decided_at = ?, decided_by = ?, decision_comment = ?,
                new_status = ?
            WHERE id = ?
            """,
            (status, now, actor_user_id, comment.strip(), status, approval_id),
        )
        if row["task_id"]:
            task_status = "approved" if action == "approve" else (
                "changes_requested" if action == "request_changes" else "in_progress"
            )
            conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (task_status, now, row["task_id"]),
            )
            conn.execute(
                """
                INSERT INTO approval_history
                    (id, approval_id, actor_user_id, action, comment,
                     previous_status, new_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _uid(),
                    approval_id,
                    actor_user_id,
                    action,
                    comment.strip(),
                    row["status"],
                    status,
                    now,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO approval_history
                    (id, approval_id, actor_user_id, action, comment,
                     previous_status, new_status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _uid(),
                    approval_id,
                    actor_user_id,
                    action,
                    comment.strip(),
                    row["status"],
                    status,
                    now,
                ),
            )
    return get_approval(approval_id)


# ── Chat ────────────────────────────────────────────────────


def save_message(role: str, content: str, meta: Optional[dict] = None) -> None:
    with connect() as conn:
        conn.execute(
            "INSERT INTO chat_messages (id, role, content, meta_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (_uid(), role, content, json.dumps(meta or {}), _now()),
        )


def recent_messages(limit: int = 40) -> list[dict[str, Any]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM chat_messages ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return list(reversed([dict(r) for r in rows]))


def add_whatsapp_message(
    user_id: str,
    sender_phone: str,
    role: str,
    content: str,
    provider_message_id: Optional[str] = None,
    status: str = "received",
    error: str = "",
) -> bool:
    with connect() as conn:
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO whatsapp_messages
                (id, provider_message_id, user_id, sender_phone, role, content, status, error, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _uid(),
                provider_message_id,
                user_id,
                sender_phone,
                role,
                content,
                status,
                error,
                _now(),
            ),
        )
        return cursor.rowcount == 1


def update_whatsapp_message_status(
    provider_message_id: str,
    status: str,
    error: str = "",
) -> None:
    with connect() as conn:
        conn.execute(
            "UPDATE whatsapp_messages SET status = ?, error = ? WHERE provider_message_id = ?",
            (status, error, provider_message_id),
        )


def whatsapp_history(
    user_id: str,
    sender_phone: str,
    limit: int = 32,
) -> list[dict[str, str]]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT role, content FROM whatsapp_messages
            WHERE user_id = ? AND sender_phone = ? AND role IN ('user', 'assistant')
            ORDER BY rowid DESC LIMIT ?
            """,
            (user_id, sender_phone, limit),
        ).fetchall()
    return [
        {"role": row["role"], "content": row["content"]}
        for row in reversed(rows)
    ]


# ── Attention brief ─────────────────────────────────────────


def reports_overview(
    start: str,
    end: str,
    *,
    viewer: Optional[dict[str, Any]] = None,
    department_id: Optional[str] = None,
    business_ids: Optional[list[str]] = None,
    due_from: Optional[str] = None,
    due_to: Optional[str] = None,
    user_id: Optional[str] = None,
    status: Optional[str] = None,
    priority: Optional[str] = None,
    completion: Optional[str] = None,
) -> dict[str, Any]:
    """Report shared task data while keeping time entries scoped by role and filters."""
    is_sa = viewer is None or viewer.get("role") == "super_admin"
    is_admin = bool(viewer) and viewer.get("role") == "admin"
    if not is_sa and not is_admin:
        user_id = viewer["id"]
    tasks = list_tasks(
        business_ids=business_ids,
        department_id=department_id,
        assignee_id=user_id,
        status=status,
        priority=priority,
        viewer=viewer,
        window=(start, end),
        due_from=due_from,
        due_to=due_to,
        limit=5000,
    )
    if completion == "completed":
        tasks = [t for t in tasks if t["status"] in CLOSED_STATUSES]
    elif completion == "pending":
        tasks = [t for t in tasks if t["status"] not in CLOSED_STATUSES]
    today = date.today().isoformat()
    done = [t for t in tasks if t["status"] == "done"]
    open_tasks = [t for t in tasks if t["status"] not in CLOSED_STATUSES]
    overdue = [t for t in open_tasks if t.get("deadline") and t["deadline"][:10] < today]
    unassigned = [t for t in open_tasks if not t.get("assignee_ids")]

    time = time_report(
        start,
        end,
        user_id=user_id,
        department_id=department_id,
        status=status,
        priority=priority,
        viewer=viewer,
    )
    timed_tasks = {task["task_id"]: task for task in time["tasks"]}
    visible_ids = {t["id"] for t in tasks}
    entries = [
        e for e in time["entries"]
        if (business_ids is None or e["task_id"] in visible_ids)
        and (is_sa or (viewer and (e["user_id"] == viewer["id"] or e["task_id"] in visible_ids)))
    ]

    by_dept: dict[str, dict[str, Any]] = {}

    def dept_bucket(dept_id: Optional[str], name: str) -> dict[str, Any]:
        key = dept_id or "none"
        return by_dept.setdefault(
            key,
            {"department_id": dept_id, "department_name": name or "Uncategorized", "total": 0,
             "completed": 0, "pending": 0, "overdue": 0, "unassigned": 0, "seconds": 0},
        )

    for t in tasks:
        b = dept_bucket(t.get("department_id"), t.get("department_name") or "")
        b["total"] += 1
        if t["status"] in CLOSED_STATUSES:
            b["completed"] += 1
        else:
            b["pending"] += 1
            if t.get("deadline") and t["deadline"][:10] < today:
                b["overdue"] += 1
            if not t.get("assignee_ids"):
                b["unassigned"] += 1
    by_emp: dict[str, dict[str, Any]] = {}
    workload: dict[str, dict[str, int]] = {}
    seconds_by_user_task: dict[str, dict[str, int]] = {}
    employee_tasks: dict[str, dict[str, dict[str, Any]]] = {}

    def employee_bucket(user_id: str, user_name: str) -> dict[str, Any]:
        return by_emp.setdefault(
            user_id,
            {
                "user_id": user_id,
                "user_name": user_name,
                "seconds": 0,
                "assigned_tasks": 0,
                "open_tasks": 0,
                "completed_tasks": 0,
                "overdue_tasks": 0,
                "tasks_with_time": 0,
                "tasks_without_time": 0,
            },
        )

    for e in entries:
        dept_bucket(e.get("department_id"), e.get("department_name") or "")["seconds"] += e["seconds"]
        emp = employee_bucket(e["user_id"], e["user_name"])
        emp["seconds"] += e["seconds"]
        task_seconds = seconds_by_user_task.setdefault(e["user_id"], {})
        task_seconds[e["task_id"]] = task_seconds.get(e["task_id"], 0) + e["seconds"]
        details = employee_tasks.setdefault(e["user_id"], {})
        detail = details.setdefault(
            e["task_id"],
            {
                "id": e["task_id"],
                "title": e["task_title"],
                "business_name": e["business_name"],
                "status": timed_tasks.get(e["task_id"], {}).get("task_status", ""),
                "deadline": "",
                "department_name": (
                    e.get("department_name")
                    or timed_tasks.get(e["task_id"], {}).get("department_name")
                    or ""
                ),
                "assigned": False,
                "seconds": 0,
            },
        )
        detail["seconds"] += e["seconds"]
    for t in tasks:
        for a in t.get("assignees", []):
            emp = employee_bucket(
                a["id"], a.get("display_name") or a.get("username") or "Employee"
            )
            emp["assigned_tasks"] += 1
            emp["completed_tasks" if t["status"] in CLOSED_STATUSES else "open_tasks"] += 1
            if (
                t["status"] not in CLOSED_STATUSES
                and t.get("deadline")
                and t["deadline"][:10] < today
            ):
                emp["overdue_tasks"] += 1
            if seconds_by_user_task.get(a["id"], {}).get(t["id"], 0) > 0:
                emp["tasks_with_time"] += 1
            else:
                emp["tasks_without_time"] += 1
            if t["status"] not in CLOSED_STATUSES:
                key = t.get("department_name") or "Uncategorized"
                workload.setdefault(a["id"], {})
                workload[a["id"]][key] = workload[a["id"]].get(key, 0) + 1
            details = employee_tasks.setdefault(a["id"], {})
            detail = details.setdefault(
                t["id"],
                {
                    "id": t["id"],
                    "title": t["title"],
                    "business_name": t.get("business_name") or "General",
                    "status": t["status"],
                    "deadline": t.get("deadline") or "",
                    "department_name": t.get("department_name") or "",
                    "assigned": True,
                    "seconds": seconds_by_user_task.get(a["id"], {}).get(t["id"], 0),
                },
            )
            detail["assigned"] = True
            detail["status"] = t["status"]
            detail["deadline"] = t.get("deadline") or ""
            detail["department_name"] = t.get("department_name") or ""
    for emp in by_emp.values():
        emp["workload"] = workload.get(emp["user_id"], {})
        emp["tasks"] = sorted(
            employee_tasks.get(emp["user_id"], {}).values(),
            key=lambda task: (task["status"] in CLOSED_STATUSES, task["deadline"] or "9999", task["title"].casefold()),
        )
        emp["creatives_required"] = 0
        emp["creatives_created"] = 0
    start_dt = _parse_utc(start)
    end_dt = _parse_utc(end)
    produced_tasks = [
        task for task in tasks
        if task.get("creatives_completed_at")
        and start_dt <= _parse_utc(task["creatives_completed_at"]) < end_dt
    ]
    producer_ids = {
        str(task["creatives_created_by"])
        for task in produced_tasks if task.get("creatives_created_by")
    }
    with connect() as conn:
        producers = {
            row["id"]: row["name"]
            for row in conn.execute(
                f"""
                SELECT id, COALESCE(NULLIF(display_name, ''), username) AS name
                FROM users WHERE id IN ({','.join('?' * len(producer_ids))})
                """,
                list(producer_ids),
            ).fetchall()
        } if producer_ids else {}

    creative_by_brand: dict[str, dict[str, Any]] = {}
    creative_by_date: dict[str, dict[str, int]] = {}
    required_total = produced_total = 0
    for task in tasks:
        required = max(0, int(task.get("creatives_required") or 0))
        brand_key = str(task.get("business_id") or "")
        brand = creative_by_brand.setdefault(
            brand_key,
            {"business_id": brand_key, "business_name": task.get("business_name") or "General",
             "required": 0, "produced": 0, "remaining": 0, "completion_percentage": 0},
        )
        brand["required"] += required
        required_total += required
        department = dept_bucket(task.get("department_id"), task.get("department_name") or "")
        department["creatives_required"] = department.get("creatives_required", 0) + required
        required_date = (task.get("deadline") or task.get("created_at") or "")[:10]
        if required_date:
            day_bucket = creative_by_date.setdefault(required_date, {"required": 0, "produced": 0})
            day_bucket["required"] += required
        assignee_ids = task.get("assignee_ids") or []
        if required and assignee_ids:
            assignee_id = str(assignee_ids[0])
            if assignee_id not in by_emp:
                assignee = next((item for item in task.get("assignees", []) if item["id"] == assignee_id), {})
                employee_bucket(
                    assignee_id,
                    assignee.get("display_name") or assignee.get("username") or "Employee",
                )
                by_emp[assignee_id]["creatives_required"] = 0
                by_emp[assignee_id]["creatives_created"] = 0
            by_emp[assignee_id]["creatives_required"] += required
    for task in produced_tasks:
        produced = max(0, int(task.get("creatives_created") or 0))
        produced_total += produced
        brand = creative_by_brand.setdefault(
            str(task.get("business_id") or ""),
            {"business_id": task.get("business_id"), "business_name": task.get("business_name") or "General",
             "required": 0, "produced": 0, "remaining": 0, "completion_percentage": 0},
        )
        brand["produced"] += produced
        dept = dept_bucket(task.get("department_id"), task.get("department_name") or "")
        dept["creatives_created"] = dept.get("creatives_created", 0) + produced
        producer_id = str(task.get("creatives_created_by") or "")
        if producer_id:
            if producer_id not in by_emp:
                employee_bucket(producer_id, producers.get(producer_id, "Employee"))
                by_emp[producer_id]["creatives_required"] = 0
                by_emp[producer_id]["creatives_created"] = 0
            by_emp[producer_id]["creatives_created"] += produced
        completed_date = str(task.get("creatives_completed_at") or "")[:10]
        if completed_date:
            day_bucket = creative_by_date.setdefault(
                completed_date, {"required": 0, "produced": 0}
            )
            day_bucket["produced"] += produced
    for item in creative_by_brand.values():
        item["remaining"] = max(0, item["required"] - item["produced"])
        item["completion_percentage"] = (
            round(100 * item["produced"] / item["required"]) if item["required"] else 0
        )
    for item in by_emp.values():
        item["creatives_remaining"] = max(
            0, item["creatives_required"] - item["creatives_created"]
        )
        item["creative_completion_percentage"] = (
            round(100 * item["creatives_created"] / item["creatives_required"])
            if item["creatives_required"] else 0
        )
    for item in by_dept.values():
        item["creatives_required"] = item.get("creatives_required", 0)
        item["creatives_created"] = item.get("creatives_created", 0)
        item["creatives_remaining"] = max(
            0, item["creatives_required"] - item["creatives_created"]
        )
        item["creative_completion_percentage"] = (
            round(100 * item["creatives_created"] / item["creatives_required"])
            if item["creatives_required"] else 0
        )
    for item in creative_by_date.values():
        item["remaining"] = max(0, item["required"] - item["produced"])
        item["completion_percentage"] = (
            round(100 * item["produced"] / item["required"]) if item["required"] else 0
        )
    verbal_count = sum(bool(task.get("is_verbal_assignment")) for task in tasks)
    due_date_requests = list_publishing_due_date_requests(
        requester_user_id=(
            None if is_sa
            else str(user_id or viewer["id"])
        ),
        requested_from=start,
        requested_to=end,
    )
    departments = list(by_dept.values())
    for b in departments:
        b["completion_rate"] = round(100 * b["completed"] / b["total"]) if b["total"] else 0
    return {
        "start": start,
        "end": end,
        "totals": {
            "tasks": len(tasks),
            "completed": len(done),
            "pending": len(open_tasks),
            "overdue": len(overdue),
            "unassigned": len(unassigned),
            "completion_rate": round(100 * len([t for t in tasks if t["status"] in CLOSED_STATUSES]) / len(tasks)) if tasks else 0,
            "seconds": sum(e["seconds"] for e in entries),
            "normal_tasks": len(tasks) - verbal_count,
            "verbal_tasks": verbal_count,
            "creatives_required": required_total,
            "creatives_created": produced_total,
            "creatives_remaining": max(0, required_total - produced_total),
            "creative_completion_percentage": (
                round(100 * produced_total / required_total) if required_total else 0
            ),
        },
        "by_department": sorted(departments, key=lambda b: -b["total"]),
        "by_employee": sorted(by_emp.values(), key=lambda e: -e["seconds"]),
        "creative_by_brand": sorted(
            creative_by_brand.values(), key=lambda item: item["business_name"].casefold()
        ),
        "creative_by_date": [
            {"date": key, **value} for key, value in sorted(creative_by_date.items())
        ],
        "due_date_requests": due_date_requests,
        "task_types": {"normal": len(tasks) - verbal_count, "verbal": verbal_count},
        "overdue": overdue[:50],
        "unassigned": unassigned[:50],
    }


def attention_brief(today: Optional[str] = None, viewer: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    today_d = date.fromisoformat(today) if today else date.today()
    today_s = today_d.isoformat()
    soon = (today_d + timedelta(days=3)).isoformat()

    tasks = list_tasks(open_only=True, limit=500, viewer=viewer)
    vis, vis_params = _visibility_clause(viewer)
    visibility = f"AND {vis}" if vis else ""
    with connect() as conn:
        metrics = dict(
            conn.execute(
                f"""
                SELECT
                  SUM(CASE WHEN t.status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END) AS open_tasks,
                  SUM(CASE WHEN t.status NOT IN ('done', 'cancelled', 'in_progress', 'delegated') THEN 1 ELSE 0 END) AS pending_tasks,
                  SUM(CASE WHEN t.status IN ('in_progress', 'delegated') THEN 1 ELSE 0 END) AS in_progress_tasks,
                  SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END) AS completed_tasks,
                  SUM(CASE WHEN t.status NOT IN ('done', 'cancelled')
                            AND t.deadline IS NOT NULL AND t.deadline != ''
                            AND substr(t.deadline, 1, 10) < ? THEN 1 ELSE 0 END) AS overdue,
                  SUM(CASE WHEN t.status NOT IN ('done', 'cancelled')
                            AND substr(t.deadline, 1, 10) = ? THEN 1 ELSE 0 END) AS due_today,
                  SUM(CASE WHEN t.status = 'waiting_on' OR t.waiting_on != '' THEN 1 ELSE 0 END) AS waiting_on,
                  SUM(CASE WHEN t.category = 'decision' THEN 1 ELSE 0 END) AS decisions,
                  SUM(CASE WHEN t.priority = 'P0' THEN 1 ELSE 0 END) AS p0
                FROM tasks t
                LEFT JOIN departments d ON d.id = t.department_id
                WHERE 1 = 1 {visibility}
                """,
                [today_s, today_s, *vis_params],
            ).fetchone()
        )
        brand_workload = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT b.id, b.name, b.logo_url,
                       SUM(CASE WHEN t.status NOT IN ('done', 'cancelled')
                                AND t.status NOT IN ('in_progress', 'delegated') THEN 1 ELSE 0 END) AS pending_tasks,
                       SUM(CASE WHEN t.status IN ('in_progress', 'delegated') THEN 1 ELSE 0 END) AS in_progress_tasks,
                       SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END) AS completed_tasks,
                       SUM(CASE WHEN t.status NOT IN ('done', 'cancelled')
                                 AND t.deadline IS NOT NULL AND t.deadline != ''
                                 AND substr(t.deadline, 1, 10) < ? THEN 1 ELSE 0 END) AS overdue_tasks,
                       SUM(CASE WHEN t.status NOT IN ('done', 'cancelled') AND t.priority = 'P0'
                                THEN 1 ELSE 0 END) AS high_priority_tasks
                FROM tasks t
                JOIN businesses b ON b.id = t.business_id
                LEFT JOIN departments d ON d.id = t.department_id
                WHERE 1 = 1 {visibility}
                GROUP BY b.id, b.name, b.logo_url
                ORDER BY overdue_tasks DESC,
                         pending_tasks DESC, b.name COLLATE NOCASE ASC
                """,
                [today_s, *vis_params],
            )
        ]
    overdue = [t for t in tasks if t.get("deadline") and t["deadline"][:10] < today_s]
    due_today = [t for t in tasks if t.get("deadline") and t["deadline"][:10] == today_s]
    due_soon = [
        t
        for t in tasks
        if t.get("deadline") and today_s < t["deadline"][:10] <= soon
    ]
    followups_due = [
        t
        for t in tasks
        if t.get("next_follow_up") and t["next_follow_up"][:10] <= today_s
    ]
    waiting = [t for t in tasks if t["status"] == "waiting_on" or t.get("waiting_on")]
    decisions = [t for t in tasks if t["category"] == "decision"]
    p0 = [t for t in tasks if t["priority"] == "P0"]
    pending_approvals = (
        list_approvals("pending")
        if viewer is None or viewer.get("role") in ("admin", "super_admin")
        else []
    )

    by_business: dict[str, int] = {}
    for t in tasks:
        name = t.get("business_name") or t["business_id"]
        by_business[name] = by_business.get(name, 0) + 1

    return {
        "as_of": today_s,
        "summary": {
            "open_tasks": metrics["open_tasks"] or 0,
            "pending_tasks": metrics["pending_tasks"] or 0,
            "in_progress_tasks": metrics["in_progress_tasks"] or 0,
            "completed_tasks": metrics["completed_tasks"] or 0,
            "overdue": metrics["overdue"] or 0,
            "due_today": metrics["due_today"] or 0,
            "due_soon": len(due_soon),
            "followups_due": len(followups_due),
            "waiting_on": metrics["waiting_on"] or 0,
            "decisions": metrics["decisions"] or 0,
            "p0": metrics["p0"] or 0,
            "pending_approvals": len(pending_approvals),
        },
        "by_business": by_business,
        "brand_workload": brand_workload,
        "overdue": overdue[:20],
        "due_today": due_today[:20],
        "due_soon": due_soon[:20],
        "followups_due": followups_due[:20],
        "waiting_on": waiting[:20],
        "decisions": decisions[:20],
        "p0": p0[:20],
        "pending_approvals": pending_approvals,
    }


def seed_ncc_brand_portfolio() -> dict[str, Any]:
    """Ensure NCC businesses exist and refresh only the managed pack snapshot block."""
    from app.ncc_portfolio import NCC_BRAND_DEFINITIONS, NCC_BRAND_SNAPSHOTS

    start_marker = "<!-- NCC_PACK_SNAPSHOT_START -->"
    end_marker = "<!-- NCC_PACK_SNAPSHOT_END -->"
    existing = {b["slug"]: b for b in list_businesses(active_only=False)}
    created_slugs: list[str] = []
    updated_slugs: list[str] = []

    for brand in NCC_BRAND_DEFINITIONS:
        slug = brand["slug"]
        snapshot = NCC_BRAND_SNAPSHOTS.get(slug, "").strip()
        managed_block = f"{start_marker}\n{snapshot}\n{end_marker}"
        current = existing.get(slug)

        if current is None:
            create_business(
                name=brand["name"],
                description=brand["description"],
                context_md=f"{brand['context_md'].rstrip()}\n\n{managed_block}",
                slug=slug,
                status=brand["status"],
            )
            created_slugs.append(slug)
            continue

        context = current.get("context_md") or ""
        if start_marker in context and end_marker in context:
            before, remainder = context.split(start_marker, 1)
            _, after = remainder.split(end_marker, 1)
            refreshed = f"{before.rstrip()}\n\n{managed_block}{after}"
        else:
            refreshed = f"{context.rstrip()}\n\n{managed_block}" if context else managed_block

        if refreshed != context:
            update_business(current["id"], context_md=refreshed)
            updated_slugs.append(slug)

    if created_slugs or updated_slugs:
        return {
            "seeded": bool(created_slugs),
            "created_count": len(created_slugs),
            "created_slugs": created_slugs,
            "updated_count": len(updated_slugs),
            "updated_slugs": updated_slugs,
            "status": "ok",
        }
    return {
        "seeded": False,
        "created_count": 0,
        "created_slugs": [],
        "updated_count": 0,
        "updated_slugs": [],
        "status": "already_seeded",
    }


def seed_demo_data() -> dict[str, Any]:
    """Idempotent-ish seed: only if no businesses exist."""
    if list_businesses(active_only=False):
        return {"seeded": False, "reason": "already has businesses"}

    alpha = create_business(
        "Alpha Consulting",
        description="Strategy & go-to-market consulting practice.",
        context_md=(
            "# Alpha Consulting\n"
            "Focus: mid-market CPG brands entering retail.\n"
            "Key clients: Northwind Foods, Harbor Retail Group.\n"
            "Owner preference: weekly decision batches on Fridays.\n"
        ),
        slug="alpha-consulting",
    )
    beta = create_business(
        "Beta Portfolio Brand",
        description="Own-brand product line / NPD pipeline.",
        context_md=(
            "# Beta Portfolio Brand\n"
            "Category: specialty beverages.\n"
            "Active NPD: citrus adaptogen SKU, glass bottle redesign.\n"
            "Key suppliers: GlassCo, FlavorWorks.\n"
        ),
        slug="beta-brand",
    )
    gamma = create_business(
        "Gamma Distribution Ops",
        description="Distributor & retailer outreach tracker.",
        context_md=(
            "# Gamma Distribution Ops\n"
            "Target: regional specialty distributors in UK/EU.\n"
            "Do not send commercial outreach without approval.\n"
        ),
        slug="gamma-dist",
    )

    today = date.today()
    create_task(
        alpha["id"],
        "Send revised proposal to Northwind Foods",
        category="client",
        priority="P0",
        deadline=(today - timedelta(days=1)).isoformat(),
        status="open",
        next_follow_up=today.isoformat(),
        notes="Waiting on final pricing confirmation from us.",
        source="manual",
    )
    create_task(
        alpha["id"],
        "Decide: retain Harbor retainer at current rate?",
        category="decision",
        priority="P1",
        deadline=(today + timedelta(days=2)).isoformat(),
        status="open",
        notes="Finance model in notes; needs owner call.",
        source="meeting",
    )
    create_task(
        beta["id"],
        "Complete new line form for citrus adaptogen SKU",
        category="new_line_form",
        priority="P1",
        deadline=(today + timedelta(days=5)).isoformat(),
        status="in_progress",
        next_follow_up=(today + timedelta(days=2)).isoformat(),
        notes="Need nutrition panel from lab.",
        source="manual",
    )
    create_task(
        beta["id"],
        "Follow up GlassCo on MOQ quote",
        category="supplier",
        priority="P2",
        deadline=(today + timedelta(days=1)).isoformat(),
        status="waiting_on",
        waiting_on="GlassCo — procurement lead",
        next_follow_up=today.isoformat(),
        source="email",
    )
    create_task(
        gamma["id"],
        "Outreach: Midlands Specialty Distributors intro",
        category="distributor_outreach",
        priority="P1",
        deadline=(today + timedelta(days=3)).isoformat(),
        status="open",
        notes="Draft ready — requires commercial approval before send.",
        source="manual",
    )
    create_task(
        gamma["id"],
        "Retailer call actions: list 3 pilot stores",
        category="meeting_action",
        priority="P2",
        deadline=(today + timedelta(days=4)).isoformat(),
        status="delegated",
        owner="ops_assistant",
        waiting_on="ops_assistant",
        source="meeting",
    )

    add_note(
        "Portfolio operating rules",
        "Commercial outreach and pricing commitments require approval.\n"
        "P0 = same-day attention. Decisions batch Fridays unless blocking.\n"
        "Email is an input signal — convert to tasks, do not live in inbox.",
        tags=["portfolio", "rules"],
    )
    create_approval(
        summary="Send intro email to Midlands Specialty Distributors with pricing range",
        action_type="commercial_outreach",
        business_id=gamma["id"],
        payload={"to": "buyers@midlands-specialty.example", "draft": "Intro + range"},
    )

    return {
        "seeded": True,
        "businesses": [alpha["slug"], beta["slug"], gamma["slug"]],
    }


def save_slack_token(
    user_id: str,
    access_token: str,
    slack_user_id: str,
    team_id: str = "",
    team_name: str = "",
    scopes: str = "",
) -> None:
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO slack_tokens
                (user_id, access_token, slack_user_id, team_id, team_name, scopes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                access_token = excluded.access_token,
                slack_user_id = excluded.slack_user_id,
                team_id = excluded.team_id,
                team_name = excluded.team_name,
                scopes = excluded.scopes,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                _encrypt_google_secret(access_token),
                slack_user_id,
                team_id,
                team_name,
                scopes,
                _now(),
            ),
        )


def get_slack_token(user_id: str) -> Optional[dict[str, Any]]:
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM slack_tokens WHERE user_id = ?", (user_id,)
        ).fetchone()
    if not row:
        return None
    data = dict(row)
    data["access_token"] = _decrypt_google_secret(data["access_token"])
    return data


def delete_slack_token(user_id: str) -> None:
    with connect() as conn:
        conn.execute("DELETE FROM slack_tokens WHERE user_id = ?", (user_id,))


def list_slack_user_ids() -> list[str]:
    with connect() as conn:
        rows = conn.execute(
            """
            SELECT s.user_id FROM slack_tokens s
            JOIN users u ON u.id = s.user_id
            WHERE u.status = 'active'
            ORDER BY s.user_id
            """
        ).fetchall()
    return [str(row["user_id"]) for row in rows]
