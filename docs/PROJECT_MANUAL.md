# The Social Links (TSL) — Project Manual

## Document scope

This manual describes the application source in the supplied
`TSL-pythonanywhere-deploy (2).zip` deployment snapshot. It is an operator and
developer reference for the features present in that snapshot, not a claim that
every optional integration is configured in production. The archive does not
contain the production `.env`, database, uploaded files, or deployment virtual
environment. Keep those separate from source control.

The manual is based on the code and documentation in that archive. The
deployment date and the live PythonAnywhere environment were not independently
verified.

## 1. Product overview

The Social Links is a browser-based team workspace for brands, operational
tasks, schedules, attendance, and communications. It includes a Gemini-powered
Chief of Staff (CoS) assistant which can read business context, identify work
that needs attention, and use approved application tools to manage records.

The core model is:

1. A **business** is a portfolio brand and its board.
2. A **task** is a piece of work associated with a business and, optionally, a
   department and one or more assignees.
3. **Events**, **SOPs**, links, and publishing-plan rows provide supporting
   context around brands and work.
4. The CoS assistant and optional integrations use the same application data,
   subject to server-side access checks.

The application is a human-in-the-loop work system. It does not autonomously
send commercial email, make pricing or contractual commitments, publish social
media, or complete an external new-line form.

## 2. Technology stack

| Area | Technology | Purpose |
|---|---|---|
| Language/runtime | Python 3.12+ (PythonAnywhere instructions use 3.12) | Backend application and integrations |
| Web/API framework | FastAPI, Starlette, Pydantic | REST API, validation, sessions, middleware, and static UI delivery |
| Hosting adapter | `a2wsgi` | Adapts the ASGI application to PythonAnywhere's WSGI interface |
| Local ASGI server | Uvicorn | Local development and ASGI hosting |
| Database | SQLite | Persistent application records in `data/cos.db`; WAL mode and startup migrations are used |
| Frontend | HTML, CSS, vanilla JavaScript | Single-page workspace, admin UI, task boards, and integration views |
| Installable client | Web App Manifest, service worker, Web Push | PWA installation, static-shell/offline support, and optional system notifications |
| AI | Gemini API through the OpenAI Python client | CoS natural-language responses and structured tool calls |
| Google integrations | Google OAuth libraries and Google API client | Gmail signals/drafts, Calendar reads, Drive search/import, and Sheets integration |
| Slack and WhatsApp | `httpx`, Slack Web API, Meta WhatsApp Cloud API or 360dialog | Per-user Slack workspace tools and one configured WhatsApp-to-user entry point |
| Security/identity | Starlette signed sessions, PBKDF2-HMAC-SHA256, Fernet, cryptography | Login sessions, password hashes, and encryption of stored Google secrets |
| Other document/data support | `pypdf`, `openpyxl`, `python-pptx`, `python-docx` | Reading/importing selected document formats and generating or handling Office data |
| Tests | Python `unittest` | Backend and integration behavior tests in `tests/` |

There is no separate JavaScript framework or separate application server for
the frontend. FastAPI serves the static workspace and handles its JSON API.

## 3. Repository layout

| Path | Responsibility |
|---|---|
| `app/main.py` | FastAPI application, HTTP routes, authentication gates, request validation, and background loops |
| `app/auth.py` | User lookup, session authentication, role checks, password hashing, and public user fields |
| `app/config.py` | Environment-backed settings, paths, and derived Google/Slack configuration |
| `app/db.py` | SQLite schema, migrations, queries, writes, access scoping, reports, notifications, and seed data |
| `app/attendance.py` | Attendance sessions, policy, reports, exceptions, and audit support |
| `app/agent/` | Gemini system instructions, tool definitions, tool execution, and conversation orchestration |
| `app/integrations/google_services.py` | Google OAuth, Gmail, Calendar, and Sheets services |
| `app/integrations/google_drive.py` | Drive search and supported file-content retrieval |
| `app/integrations/google_sheet_import.py` | Google Sheet import and mapping into workspace records |
| `app/integrations/slack.py` | Slack OAuth and conversations, messages, files, reactions, and unread checks |
| `app/integrations/whatsapp.py` | Meta/360dialog webhook validation, sender binding, agent calls, and replies |
| `app/integrations/web_push.py` | VAPID key setup, push subscription validation, and queued delivery |
| `app/integrations/popular_observances.py`, `un_observances.py` | External observance feeds |
| `app/static/` | HTML, CSS, JavaScript, manifest, and service worker |
| `a2wsgi/` | Included ASGI-to-WSGI adapter used for PythonAnywhere |
| `public/` | Public brand and image assets |
| `data/` | Runtime SQLite database, uploaded brand logos/profile photos, push key, and backups; do not commit production data |
| `docs/` | System, feature, and hosting documentation |
| `tests/` | Automated tests; run against the same source baseline before release |
| `scripts/` | Administrative and migration utilities; inspect commands before running them against production data |

## 4. Architecture and request flow

### Browser request

1. The browser loads the static workspace from FastAPI.
2. JavaScript calls JSON endpoints under `/api/`.
3. The session/authentication middleware checks the signed session cookie.
4. Route handlers validate input and enforce role, department, assignment, and
   record-specific rules.
5. `app/db.py` reads or writes SQLite records.
6. The route returns JSON; the frontend updates the page and may refresh the
   notification count or affected view.

The UI is not the security boundary. Permissions are checked in the API and
database-facing service functions; hiding a button does not grant or revoke
server access.

### Chief of Staff request

1. The signed-in user sends a prompt to `POST /api/chat`.
2. The agent loads the viewer-specific attention brief and portfolio context.
3. It sends the request to the configured Gemini-compatible API endpoint.
4. Gemini may request a declared tool, such as listing tasks or creating a
   draft task.
5. The agent runs that tool through application/database or integration
   functions, with the current user identity and role available for checks.
6. Tool results are returned to Gemini for a final response; browser chat
   history is stored separately from WhatsApp history.

The agent has a bounded tool-call loop and does not have a general-purpose
shell, database, or email-send tool.

### Startup and persistence

On startup, the app initializes/migrates the SQLite schema, ensures a bootstrap
Super Admin exists when configured and the user table is empty, seeds the
portfolio records used by the app, and starts background scheduling for task
reminders, observance reminders, Slack unread checks, and queued Web Push.
Schema initialization is designed to be repeatable. Keep a database backup
before deploying code that changes schema behavior.

## 5. Users, roles, and access

All accounts are created and administered by a Super Admin. Users have an
active/inactive status, username, password hash, display/preferred name,
designation, optional profile photo, time zone, and role. A signed session
cookie identifies the logged-in user; the application does not store a
reversible plain-text password.

| Role | Main capabilities |
|---|---|
| **Super Admin** | Organization-wide user and role administration; create/retire departments and manage membership/leads; create and manage businesses/brands; manage integrations and application settings; view organization-wide reports; manage announcements, approvals, and attendance policy/audit/corrections; perform administrative deletion and database compaction. |
| **Admin** | Manage work within their department membership: create and maintain department tasks, manage task assignment and review, and access department-scoped work/reporting. This role does not administer user accounts or replace Super Admin controls. |
| **Operator** | View work available in their department scope and their own assigned/personal work; request work and update the status/progress of eligible assigned tasks. They cannot administer users, departments, or brands. |
| **Department lead** | A department assignment, not a separate user role. The lead receives department task-request notifications and gets read-only department attendance/time reports. A lead's write powers still come from their underlying role. |

Task access is scoped. Super Admins can view all tasks. Other users can view
tasks in departments where they are members, plus applicable personal tasks
they created or were assigned, and their own pending task requests. Task
assignees must be active members of the selected department. A task without a
department is not generally visible to all employees.

Additional access rules:

- Operators can submit a task request for themselves in one of their
  departments. A department lead/manager reviews it; rejection requires a
  reason. Approval turns it into normal work.
- Admins manage work only within their department scope. Department membership
  and lead assignment are managed by a Super Admin.
- Comments can be added by users who can access that task. Users may edit their
  own comments; managers can edit comments as authorized by the backend.
- Task time reports are scoped to assigned or department-visible work, except
  Super Admin reports which can cover the organization.
- A Super Admin cannot delete their own account, and the last active Super
  Admin cannot be removed.
- Access checks happen on every protected API request; logging out clears the
  session.

## 6. Main features and how to use them

### 6.1 Login and profile

Open the application URL and sign in with the account provisioned by a Super
Admin. On the first deployment, `AUTH_USERNAME` and `AUTH_PASSWORD` are used to
bootstrap the first Super Admin if there are no users in the database.

From the account menu, a user can set their display/preferred name,
designation, IANA time zone, and profile photo. The selected time zone affects
how task deadlines and time information are displayed. Profile images are
stored in `data/profile_photos/`; logos are stored in `data/brand_logos/`.

### 6.2 Dashboard and portfolio

The Dashboard summarizes the portfolio, open work, recent activity, and
attention areas. Brand Boards represent the businesses already in the
portfolio. A brand page can include description/context, tasks, event schedule,
brand SOPs/checklists, and reference links. Users can star and revisit brands.
Super Admins create and maintain brands and can import portfolio information
from supported sources.

The `General`/unassigned work context is used for work that does not belong to
a specific brand; permissions still apply to the task itself.

### 6.3 Tasks, departments, assignments, and requests

Tasks can be created by an Admin/Super Admin, or submitted as a request by an
Operator. A task may include:

- business/brand and department;
- title, category, notes/description, source, and references;
- priority (`P0` through `P3`);
- deadline, next follow-up, and waiting-on detail;
- one or more active department-member assignees;
- approval requirements, approver, checklist, and links where applicable.

Task categories include NPD, new-line form, supplier/client work, retailer or
distributor outreach, follow-up, meeting action, decision, waiting-on,
delegated, opportunity, and other. The new-line-form category is only a way to
classify/track a task; no external form template or submission process is
implemented.

The workspace provides My Tasks, all visible work, unassigned, completed, and
overdue views plus department boards. Kanban groups organize statuses into
To Do, In Progress, Review, and Completed. Stored statuses include open,
in-progress, paused, waiting-on, pending approval, changes requested,
approved, delegated, blocked, done, and cancelled.

Normal flow:

1. A manager creates work, selects a department and eligible assignees, and
   sets the deadline/priority.
2. New assignees receive assignment notifications.
3. An assignee acknowledges the task before starting it.
4. Start/pause/resume actions update status and task time entries.
5. The assignee/manager updates status, checklist, notes, or due date as
   permitted; task events provide a record of changes.
6. Completion or cancellation stops reminders and closes active task timing.

An Operator-submitted task is initially pending review and is not executable
work until the lead/manager approves it. Separately, a verbally assigned task
can be submitted as a verbal-task request with the task description, verbal
assigner, intended assignee, received/due dates, and priority. The designated
approver decides it; accepted work becomes a task and the requester/assignee
are notified.

Tasks may also require an explicit approver. Rejection or requested changes
follow the task approval workflow; commercial actions use the separate
approval queue described below.

### 6.4 Comments, task activity, notifications

Task comments are stored with authorship and timestamps. The UI can recognize
`@username` mentions, but a mention is not itself a notification. Assignment,
review, approval, acknowledgement, administrative, Slack, and other
application events can generate persistent notifications.

The notification center supports unread/read state, archive/restore, and a
per-user sound preference (off by default). Open pages poll at a bounded
interval rather than holding a permanent server event stream. On supported
HTTPS browsers, users can opt in to Web Push system notifications. Persistent
in-app notifications remain the source of truth; system push is best-effort.

### 6.5 Time logs and office attendance

**Task time** is distinct from **office attendance**:

- Task time is associated with work moved into In Progress. The timer belongs
  to the user who starts the task, not the task creator. Reports can be viewed
  by permitted users and department leads.
- Office Attendance is an explicit check-in/check-out workflow, stored in
  separate attendance tables. Browser heartbeats inform the server that the
  page is active; they do not prove physical presence or operating-system
  sleep/wake state.

The attendance policy includes an organization time zone, working schedule,
grace period, heartbeat interval, inactivity timeout, and optional overtime
calculation. A Super Admin configures policy, reviews exceptions, enters
reason-required corrections, and views the audit history. Admin report access
is scoped to their department; employees see their own information. The code
does not infer leave, holidays, or approved breaks if those records are
unavailable.

### 6.6 Events and calendar

Workspace Events can represent launches, meetings, shoots, deadlines, or other
brand schedule items. Events may be linked to one or more businesses and can be
created, edited, archived, restored, or deleted according to role. Task
filtering by event is a derived view: it selects tasks for the event's brands
whose due dates fall inside the event date range. Tasks are not directly
foreign-key-linked to an event.

Google Calendar is a separate, optional read-only signal source. It can supply
upcoming external calendar events to the workspace/assistant; it does not
replace workspace events or write calendar changes.

### 6.7 Publishing Plan and Google Sheets

Publishing Plan is a planning dashboard for brand content and deadlines. It
can operate with its own local database records without a connected Google
Sheet. A Super Admin can manage the plan; other users can view/filter it.

When configured, a Google Sheet can be synchronized manually. Dashboard
changes can be written back using the acting Super Admin's Google connection
and required Sheets scope. If both the dashboard and sheet changed the same
field, the system retains a conflict for a Super Admin to resolve by selecting
the Sheet or Dashboard value. Sync is manual rather than a continuously
running background job. It is a planning tracker, not a social-media
publishing engine.

The app also supports brand-manual links and refreshing document tab metadata
from Google Drive. It links to the configured document; it does not generate
or invent the manual's content.

### 6.8 International Days

The application can store upcoming observances from Days Of The Year and the
United Nations source. It groups them by date/month and can issue reminders.
Sources are external and may be incomplete or unavailable. Failed refreshes
must not be treated as proof that no observances exist; the app retains stored
events rather than fabricating a replacement list.

### 6.9 AI Chief of Staff

The AI Assistant accepts natural-language questions about portfolio context,
tasks, attention, and connected sources. Examples include asking what is
overdue, requesting a business summary, or asking to create/update a task.

The agent's declared tools include:

- attention brief and business listing/context;
- create/update business context (Super Admin controlled);
- list/create/update tasks with role and department checks;
- add durable knowledge notes;
- create/list approval requests;
- read recent Gmail, create a Gmail draft, read upcoming Calendar events, and
  search supported Drive files for a connected account.

The assistant should report uncertainty and tool failures. It does not send
Gmail, approve commercial requests by itself, change prices, make binding
commitments, or write Calendar events. A Gmail draft operation only creates a
draft after the recipient, subject, and body are known.

### 6.10 Google connection

Each user connects their own Google account via OAuth. The configured scopes
cover Gmail read-only, Gmail draft creation, Calendar read-only, Drive
read-only, and Sheets access. Google account tokens are encrypted at rest using
the application `AUTH_SECRET`. Changing that secret can make existing stored
tokens unreadable; users may need to reconnect.

Google capabilities are optional and require Google Cloud OAuth credentials,
an exact redirect URI, appropriate consent, and network access from the host.
An HTTP failure may be caused by host egress restrictions rather than invalid
credentials.

### 6.11 Slack Team Chat

Each user can authorize their Slack account from Team Chat. The workspace
supports listing conversations, reading/sending messages, replies, reactions,
and file operations within the app's requested Slack scopes. Slack unread
checks can feed application notifications. Slack OAuth and API calls require
outbound connectivity to `slack.com`; PythonAnywhere free accounts may require
an allowlist change or a host with suitable outbound access.

Slack credentials are per-user and encrypted in the application database.
Disconnect/reconnect is available when credentials expire or scopes change.

### 6.12 WhatsApp CoS

WhatsApp is an optional inbound front door to the same agent. The configured
provider is Meta WhatsApp Cloud API or 360dialog. A deployment binds one
explicitly allowlisted phone number to one active TSL username. Inbound
webhooks are verified according to provider configuration; duplicate provider
message IDs are ignored. The mapped user's Google connection is used for
Google-related assistant tools.

WhatsApp conversation history is persisted separately from browser chat
history, although both use the same agent and portfolio records. Replies are
sent as WhatsApp text messages. This is not a general multi-sender account
system; adding senders requires explicit server-side mapping.

### 6.13 Announcements and administration

Super Admins can publish announcements for all users, selected departments, or
selected users; set importance, visibility dates, pinning, and an attachment
link; and inspect/manage records. Users can mark announcements read.

The Admin interface includes organization overview, users, businesses, open
work, approvals, Google connection/sync information, and settings such as the
task-reminder interval. User deletion has related cleanup effects and should
be treated as a permanent administrative operation.

## 7. Data model

The canonical store is `data/cos.db` (SQLite). Key data groups include:

| Entity group | Representative records and purpose |
|---|---|
| Portfolio | `businesses`, `brand_links`, brand preferences, logo paths, brand SOPs/checklist items, and business context |
| Work | `tasks`, departments, department memberships/leads, task assignees, assignment history, task events, acknowledgements, task reads, and task time entries |
| Collaboration | Task comments, announcements and their target audiences, notifications, per-user notification preferences |
| Governance | Approvals and approval history, task triage, verbal-task requests, reminder settings/history |
| Calendar/planning | Workspace events and linked businesses, publishing-plan rows, Sheets sync log/conflicts, due-date requests/history |
| Attendance | Policy, sessions, intervals, heartbeats, exceptions/events, corrections, audit records, and any supported leave records |
| AI and messaging | Browser `chat_messages`, separate `whatsapp_messages`, knowledge notes, email signals |
| Integrations | Encrypted Google/Slack connection records, Drive sync/source caches, Web Push subscriptions/outbox |
| Observances | International days and their linked brands/plan items/tasks/campaigns |

Task records use text status/category/priority fields with server validation.
Assignees, department membership, approvals, and comments are represented as
related records rather than being encoded only in the task title. SQLite
foreign keys and indexes support links and common list/report operations.

The app creates and evolves its schema through initialization/migration code
in `app/db.py`; it also includes `scripts/migrate.py` for an explicit
migration run. Never replace a live `cos.db` with a development database just
to deploy source code. Preserve `data/` during source updates.

## 8. API map

All application APIs are rooted at `/api/`. The backend exposes route families
for:

- `/api/auth/*`, `/api/admin/*`, `/api/health`
- `/api/businesses/*`, `/api/tasks/*`, `/api/departments/*`,
  `/api/team/members`
- `/api/events/*`, `/api/brand-manual/*`, `/api/international-days/*`
- `/api/attendance/*`, `/api/time/report`, `/api/reports/overview`
- `/api/notifications/*`, `/api/push/*`, `/api/announcements/*`
- `/api/approvals/*`, `/api/verbal-task-requests/*`
- `/api/chat`, `/api/chat/history`
- `/api/google/*`, `/api/publishing-plan/*`, `/api/slack/*`,
  `/api/whatsapp/webhook`

Examples of key operations are login/logout/profile, task list/create/update,
task start/pause/resume/acknowledge, department membership/lead management,
attendance check-in/heartbeat/check-out, approval decisions, Google and Slack
OAuth callbacks, publishing-plan sync/conflict resolution, and push
subscription management. For request/response field definitions and exact
authorization behavior, the route models and handlers in `app/main.py` are
authoritative.

## 9. Configuration and secrets

Settings are read from environment variables and a project-root `.env` file.
Use `.env.example` as the safe starting template. Never commit production
secrets or include them in a public manual.

| Setting family | Examples | Notes |
|---|---|---|
| App/runtime | `APP_HOST`, `APP_PORT`, `DATA_DIR`, `SEED_DEMO` | Data directory must be persistent in production. |
| Login/session | `AUTH_SECRET`, `AUTH_USERNAME`, `AUTH_PASSWORD`, `AUTH_COOKIE_SECURE`, `AUTH_SESSION_HOURS`, `AUTH_BYPASS_LOCAL` | Use a unique secret/password; secure cookies on HTTPS. Local auth bypass is only for loopback development. |
| Public URL | `PUBLIC_BASE_URL` | Used to construct OAuth redirect URLs and Web Push subject. |
| Gemini | `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_BASE_URL` | Required for AI chat; never expose key to the browser. |
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI`, Drive folder/file mapping settings | Optional; redirect URI must exactly match OAuth client configuration. |
| Slack | `SLACK_CLIENT_ID`, `SLACK_CLIENT_SECRET`, `SLACK_REDIRECT_URI` | Optional; users connect their own accounts. |
| Web Push | `WEB_PUSH_VAPID_PUBLIC_KEY`, `WEB_PUSH_VAPID_PRIVATE_KEY`, `WEB_PUSH_VAPID_SUBJECT` | Set all three or none. With none set, the app can create a persistent P-256 key under `data/`. |
| WhatsApp | `WHATSAPP_PROVIDER`, Meta `WHATSAPP_*`, or `D360_*` settings | Optional; configure one provider, exact allowed sender, and active account mapping. |

Other integrations can expose settings in the app/admin UI or use additional
provider-specific environment variables. Check `app/config.py` and the
integration documentation before changing deployment configuration.

## 10. Run locally and test

From the repository root, use Python 3.12+:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Set at least a unique local `AUTH_SECRET`, local admin login, and `GEMINI_API_KEY`
if testing AI chat. Start the server:

```bash
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. A development-only login bypass can be enabled
only when both app and client are loopback and no public base URL is set. Do
not enable it on an exposed host.

Run the automated tests with:

```bash
python -m unittest discover -s tests
```

Tests that call external services should use the existing mocks/configuration
and should not require production credentials.

## 11. PythonAnywhere deployment and maintenance

The supplied deployment instructions are in `docs/DEPLOY_PYTHONANYWHERE.md`.
The intended path is PythonAnywhere manual configuration on Python 3.12, with
the project in a persistent home directory and the included
`pythonanywhere_wsgi.py` entry point. The WSGI configuration imports
`pythonanywhere_wsgi.application`. That module loads `.env`, checks that a
non-default auth secret/password and secure cookies are configured, starts the
FastAPI lifespan setup, and wraps the app with `a2wsgi`.

For a first deployment:

1. Upload source files, install `requirements.txt` in the same virtualenv
   selected by the PythonAnywhere Web tab, and configure the WSGI entry point.
2. Create `.env` on the server with strong unique credentials and persistent
   `DATA_DIR`.
3. Set the Google/Slack/WhatsApp credentials only if those integrations are
   required.
4. Configure the Web tab to use HTTPS and secure cookies, then reload.
5. Confirm the login page, sign in, and verify ordinary task/dashboard use
   before testing optional external services.

For source updates, keep the production `.env`, `data/cos.db`, upload
directories, and VAPID private key. Use a database backup and preserve the
configured Python/virtualenv version. Do not copy a local database over
production. PythonAnywhere Free has CPU and outbound-network limits; Slack,
WhatsApp, push providers, and observance feeds can require egress support.

Back up at minimum:

- `data/cos.db`;
- `data/brand_logos/` and `data/profile_photos/`;
- `data/webpush-vapid-private.pem` if push subscribers exist;
- the production `.env` securely and separately from the source archive.

A backup should be stored away from the same host and periodically tested by
restoring to a non-production location. Keep a second copy before database
compaction, data cleanup, or destructive user/brand/task actions.

## 12. Security and operational boundaries

- Keep all API keys, OAuth client secrets, auth secrets, provider tokens, and
  webhook credentials on the server.
- Keep HTTPS enabled in production and use `AUTH_COOKIE_SECURE=true`.
- Preserve the same `AUTH_SECRET` when retaining encrypted Google/Slack
  connection records.
- Access to task records and management actions is checked server-side.
- WhatsApp sender binding and webhook validation are required; do not make a
  webhook public without its provider verification.
- Gmail integration reads messages and creates drafts only. There is no
  application email-send operation.
- Google Calendar and Drive access are read-only; Sheet syncing is a separate
  explicitly configured feature.
- Web Push delivery is best-effort. In-app unread state is authoritative.
- Attendance heartbeats report browser activity, not physical presence or OS
  state.
- Free-host egress, provider scopes, OAuth consent, browser notification
  permissions, and mobile PWA support can limit optional features.

## 13. Known limits and non-goals

- No full autonomous company operation; humans review consequential actions.
- No email sending, automatic social publishing, pricing changes, invoice
  editing, agreement signing, or commercial commitment execution.
- No implemented template or external submission workflow for new-line forms.
- No board invitation/private-board model; department/role/assignment rules
  define access.
- WhatsApp supports one configured sender-to-user mapping per deployment.
- Attendance is browser-based and cannot prove that a person is physically in
  the office.
- Google Calendar is read-only. Publishing Plan is a tracker, not a publisher.
- External observance data is not guaranteed complete.

## 14. Troubleshooting checklist

| Symptom | First checks |
|---|---|
| Application fails during WSGI import | Check Web tab virtualenv, project path, requirements, `.env`, non-default `AUTH_SECRET`/`AUTH_PASSWORD`, and `AUTH_COOKIE_SECURE=true`. Review PythonAnywhere error log. |
| Login redirects or rejects credentials | Confirm active user, username, password, session cookie settings, HTTPS, and `AUTH_SESSION_HOURS`. Bootstrap only applies when there are no users. |
| AI chat fails | Confirm `GEMINI_API_KEY`, configured model/base URL, outbound access, and application logs. Test ordinary API/UI separately from Gemini. |
| Google connect fails | Verify Google OAuth redirect URI, client credentials, scopes/consent, system clock, outbound access, and whether the same `AUTH_SECRET` is retained. |
| Slack cannot connect or sync | Confirm OAuth app scopes/callback and host outbound reachability to `slack.com`; PythonAnywhere Free may block it. |
| Push does not appear | Check HTTPS, browser permission, installed PWA support, active subscription, intact VAPID key, and host egress to the browser push provider. Check the in-app notification center for source state. |
| Data disappears after deploy | Confirm `DATA_DIR` points to persistent storage and that the deployment did not overwrite/remove `data/cos.db`. |
| Some tasks are not visible | Check active status, task department membership, assignee list, and role. Task visibility is intentionally scoped. |

For feature-specific instructions, also see `docs/SYSTEM.md`,
`docs/ATTENDANCE.md`, `docs/WHATSAPP.md`, and the deployment guides in `docs/`.
