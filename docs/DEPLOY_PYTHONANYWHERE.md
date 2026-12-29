# Deploy on PythonAnywhere Free

This deployment runs the existing FastAPI app through its included ASGI-to-WSGI
adapter. It keeps the SQLite database and uploaded files on PythonAnywhere's
persistent home-directory storage; no Cloudflare port or ngrok tunnel is needed.

PythonAnywhere Free is limited: one web app, 100 CPU-seconds per day, and
restricted outbound HTTP(S) access. Google API domains are on its free-account
allowlist, but other integrations may require an allowlist exception or a paid
host. Check the current limits before relying on this for a business-critical
service.

## 1. Create a free account and web app

1. Create a PythonAnywhere **Beginner** account. This is the free account; do not
   choose a paid plan if you need to stay at $0.
2. In **Web**, choose **Add a new web app**.
3. Choose **Manual configuration** and Python **3.12**.
4. Note your account name and the app URL, normally
   `https://<username>.pythonanywhere.com`.

## 2. Upload the project

Upload or clone the project into a directory such as:

```text
/home/<username>/TSL
```

Include `app/`, `a2wsgi/`, `public/`, `docs/`, `requirements.txt`, and
`pythonanywhere_wsgi.py`. Do not upload `.venv/`, local temporary files, or a
local `.env`.

If you want to keep your current workspace data, separately upload your existing
`data/cos.db`, `data/brand_logos/`, and `data/profile_photos/` into the matching
locations. Keep a safe backup of the database first. Do not upload the database
if you want a clean, empty workspace.

### Updating an existing deployment without replacing its data

The PythonAnywhere update archive contains the full project source but excludes
`data/`, `.env`, virtual environments, and local caches. Extract its contents
over `/home/<username>/TSL` and keep the existing `data/` directory and `.env`
untouched. This preserves brands, boards, uploaded logos/photos, users,
notifications, and saved Slack/Google credentials. Do not run first-time setup
or upload a local database over the live one.

The `TSL-pythonanywhere-deploy.zip` update archive excludes `data/`, `.env`,
virtual environments, and local caches. It does not change existing package
versions or the configured Python runtime. It adds the pinned `pywebpush`
dependency for optional background notifications; see the update steps below.
The migration command backs up the production database before applying
additive schema changes and never clears tasks.

## 3. Create the production `.env`

Create `/home/<username>/TSL/.env` using the PythonAnywhere **Files** tab. Set
at least:

```env
AUTH_SECRET=replace-with-a-long-unique-random-secret
AUTH_USERNAME=your-admin-login
AUTH_PASSWORD=replace-with-a-strong-unique-password
AUTH_COOKIE_SECURE=true
AUTH_SESSION_HOURS=720
PUBLIC_BASE_URL=https://<username>.pythonanywhere.com
DATA_DIR=/home/<username>/TSL/data
GEMINI_API_KEY=your-gemini-api-key
EMAIL_SMTP_HOST=smtp.your-company.example
EMAIL_SMTP_PORT=587
EMAIL_SMTP_USERNAME=your-mailbox
EMAIL_SMTP_PASSWORD=your-mailbox-password
EMAIL_SMTP_FROM="TSL Dashboard <no-reply@your-company.example>"
EMAIL_SMTP_SSL=false
```

Use your actual PythonAnywhere username and URL. The WSGI entry point refuses to
start if the default auth secret/password remain or secure cookies are disabled.
Never commit or share this `.env` file.

If preserving an existing database that already contains encrypted Google
credentials, use the same `AUTH_SECRET` that encrypted those credentials.
Changing it makes those saved credentials unreadable; users can reconnect
Google afterward if necessary.

Configure an SMTP sender and HTTPS `PUBLIC_BASE_URL` before inviting staff to
register. A Super Admin adds and approves company email addresses in
**Admin → Authorized Emails**. Employees then register with their own name,
company email, and password and verify the link delivered by email; the app
does not issue shared passwords. Existing accounts and their roles, department
memberships, and assigned work remain in the existing database.
Department leads can publish and manage announcements only for departments they
lead or selected active members in those departments; they can also publish to
the Leads audience. Only Super Admins can publish to all employees. Dismissing
an announcement hides it for that user only.

## 4. Install dependencies

These commands are for a new deployment or an environment that is missing
declared packages. For an existing installation receiving a source update,
retain its configured Python version and virtualenv; do not reinstall the full
requirements or upgrade existing packages.

Open a **Bash** console and run:

```bash
cd /home/<username>/TSL
python3.12 -m venv /home/<username>/.virtualenvs/tsl
/home/<username>/.virtualenvs/tsl/bin/pip install -r requirements.txt
```

In the **Web** tab, enter this virtualenv path:

```text
/home/<username>/.virtualenvs/tsl
```

If the virtualenv already exists, install the project requirements into that
same environment:

```bash
cd /home/<username>/TSL
/home/<username>/.virtualenvs/tsl/bin/pip install -r requirements.txt
```

An existing installation needs only the newly added Web Push package and any
missing dependencies. Check the virtualenv selected in the **Web** tab, then
install the pinned package into that same environment:

```bash
/home/<username>/.virtualenvs/tsl/bin/python -m pip install --upgrade-strategy only-if-needed "pywebpush==2.0.3"
```

Do not run `pip install -r requirements.txt` for an existing installation.
Installing a package into a different Python environment will not fix the web
app.

## 5. Configure the WSGI file

In the **Web** tab, open the WSGI configuration file link. Replace its contents
with the following, changing `<username>`:

```python
import sys

project_home = "/home/<username>/TSL"
if project_home not in sys.path:
    sys.path.insert(0, project_home)

from pythonanywhere_wsgi import application
```

Save the WSGI file, then click **Reload** in the Web tab.

## 6. Verify and configure integrations

1. Open `https://<username>.pythonanywhere.com`; the login page should load.
2. Sign in with `AUTH_USERNAME` and `AUTH_PASSWORD`.
3. Test basic workspace operations, then test Gemini separately.
4. For Google OAuth, add this exact authorized redirect URI in Google Cloud:
   `https://<username>.pythonanywhere.com/api/google/callback`
5. **Publishing Plan** displays the verified `Master Plan 26` workbook fields
   in a compact, sortable table. Search, status, event, reviewer, department,
   and date filters use the source data; brands remain distinct from departments,
   employees, events, and tasks. Super admins can add, edit, and remove
   dashboard plan rows. When a Google Sheet is connected, **Sync sheet
   changes** pulls source updates and dashboard edits are written back. If both
   sides changed the same field, both values remain until a super admin selects
   **Use Sheet** or **Use Dashboard** in conflict review. Pulls are manual
   rather than a background job, which is safer for PythonAnywhere WSGI
   workers. Dashboard-to-sheet writes use the acting super admin's Google
   connection and require the Google Sheets edit scope. Data is stored in
   `data/cos.db`; keep the existing production database when deploying.
6. Slack requires each user to authorize their own connection from **Team
   Chat** after the app is configured. Slack redirects the browser back to the
   app, but the app server must also reach `slack.com` to exchange the OAuth
   code and use Slack APIs. PythonAnywhere Free routes outbound requests
   through an allowlist; `slack.com` is not on the current allowlist. Request
   that PythonAnywhere add `slack.com` or use hosting with unrestricted
   outbound access. Registering the callback URL in Slack does not bypass this
   network restriction. See [PythonAnywhere's outbound-network
   guide](https://help.pythonanywhere.com/pages/403ForbiddenError/) and
   [allowlist request
   instructions](https://help.pythonanywhere.com/pages/RequestingAllowlistAdditions/).
   After access is available, check the Slack status in **Team Chat** and
   reconnect if the saved token cannot be decrypted; restoring the original
   `AUTH_SECRET` also restores access to tokens encrypted with that secret.
7. **Brand Manual** displays the source Google Doc text in the dashboard,
   preserving heading, paragraph, list, and table order. Its cache checks the
   source modification time every five minutes and fetches the content only
   when it changes. A Super Admin can use **Sync content now** for an immediate
   refresh. Both automatic refresh and manual sync require an authorized
   Google Drive read-only connection; if the source cannot be reached, the
   dashboard shows an error and identifies any last-synced copy rather than
   presenting invented content as current. The Publishing Plan spreadsheet and
   Brand Manual document have separate source IDs, sync routes, and cached
   content; neither page reads content from the other's source. Both can use
   the same user's Google OAuth connection, with Sheets edit access for plan
   writes and Drive read-only access for the manual.
   If Google connection logs show `OSError` with no HTTP status, the server
   could not complete its outbound request; this alone does not mean the saved
   token is invalid. From a PythonAnywhere Bash console, check whether the
   Google endpoints are reachable:

   ```bash
   for url in \
     'https://oauth2.googleapis.com/token' \
     'https://gmail.googleapis.com/gmail/v1/users/me/profile' \
     'https://www.googleapis.com/drive/v3/about?fields=user'; do
     curl -sS -o /dev/null --connect-timeout 10 \
       -w '%{http_code} %{url_effective}\n' "$url" || echo "request failed: $url"
   done
   ```

   An HTTP response (including `400` or `401` from unauthenticated checks)
   confirms the host reached Google; it does not verify OAuth credentials.
   If curl also reports a connection/DNS/write error, check PythonAnywhere
   outbound networking or ask its support team to verify access to those Google
   API hosts before reconnecting the account. A `401` or `403` in the
   application logs instead points to expired credentials or missing
   permissions.
8. **International Days** refreshes daily from Days Of The Year and the
   official United Nations observance calendar. Events include a category,
   source, date, and description, and upcoming events are grouped by month.
   The daily schedule and two-day reminders use `Asia/Karachi`. PythonAnywhere
   may block outbound requests to either host; a failed source keeps its
   previously stored events, and the dashboard reports manual refresh errors.
   The sources do not guarantee every observance worldwide, and no fabricated
   event list is substituted.
9. Brand-board SOP checklist items and their checked state are stored in the
   production SQLite database. Checklist progress is shared across employees;
   super admins manage the steps, while users with brand access can mark them
   complete or incomplete.

## 7. Sessions, notifications, and workspace cleanup

The default signed-in session lasts up to 30 days (`AUTH_SESSION_HOURS=720`);
the app stores a signed session cookie, not the user's password. Existing
`.env` values override defaults, so update `AUTH_SESSION_HOURS` in the
PythonAnywhere `.env` if it is set to a shorter duration. Sign out on shared
devices.

Notifications refresh every 10 seconds across workspace and admin pages while
the user is signed in and has the page open. Unread notifications appear as
brief, non-blocking in-app banners and remain in the persistent notification
center until read, archived, or resolved. Banner delivery is deduplicated across
tabs and the unread count remains visible. For devices with an enabled Web Push
subscription, background delivery is queued durably and retried with bounded
backoff; unread items already present when a device subscribes are queued too.
Slack unread messages are checked in the background every five minutes for each
connected account and are delivered through the same notification center and
Web Push queue. The open page reads the latest cached results instead of
starting its own Slack API scan. PythonAnywhere must be able to reach
`slack.com` for these checks; free-account outbound restrictions can prevent
Slack messages from being detected.
If the login API itself takes more than two seconds, application logs report
the request time split between the SQLite user lookup and password verification;
the log does not include the username or password.
The app uses short-lived in-memory caching for ordinary GET requests, clears it
after changes, and excludes live notification, attendance, time, and integration
status data. It renders a selected page before loading unrelated dashboard data.
Notifications use bounded polling rather than a permanently open event stream,
so they do not hold a PythonAnywhere WSGI worker open.
In-app polling stops after sign-out or when the workspace is closed; configured
PWA push can still deliver background system alerts on supported devices, but
delivery is best-effort as described below.

The workspace is installable as a PWA. On first startup, if no VAPID settings
are supplied, the app automatically creates a P-256 private key at
`data/webpush-vapid-private.pem` with owner-only permissions and derives its
public key. It uses `PUBLIC_BASE_URL` as the VAPID subject. The key stays in the
persistent `data/` directory and is not included in the update ZIP. Keep that
file with your production data and do not replace it after devices subscribe.
If you set any `WEB_PUSH_VAPID_*` values manually, set all three.

After reloading the app, install it from a supported HTTPS browser, sign in,
open the notification bell, and choose **Enable system notifications** on each
device. Browser permission is required; the app cannot grant OS permission
silently.
Push is best-effort: browser/OS permission, battery settings, and PythonAnywhere
outbound allowlisting can delay or block it. The persistent notification center
and unread count remain the source of truth; push delivery is not a guarantee.
If a push endpoint is blocked, ask PythonAnywhere about allowlisting that
provider or use a host with the required outbound access. On iPhone/iPad, add
the site to the Home Screen from Safari before enabling push.

Super admins can permanently delete users from **Admin → Users**. Deleting a
user removes their account, assignments, comments, attendance records, and
account connections; existing tasks remain, but the deleted user's assignments
are removed. The current super admin cannot delete their own account, and the
last active super admin cannot be removed.

Super admins can permanently delete a task or delete a brand with its tasks
and related records from the brand workspace. Removing a row from the
Publishing Plan only removes that planning entry. Deletions remove database
records, but SQLite may keep the file's unused pages; use **Reports → Reclaim
database space** to compact it. Compaction can pause the app briefly, so keep a
database backup before cleanup.

The app and data remain on PythonAnywhere when your computer is off. Back up
`data/cos.db` and uploaded files periodically; free hosting is not a substitute
for an independent backup or an uptime guarantee.

## 8. Deploy the feature update archive

Upload `TSL-pythonanywhere-deploy.zip` in the PythonAnywhere **Files** tab to:

```text
/home/thesociallinks/TSL-pythonanywhere-deploy.zip
```

Before extraction, make a private backup of the current production database,
environment file, and PythonAnywhere WSGI configuration. The SQLite backup
uses SQLite's online backup API so it is consistent with a running app:

```bash
cd /home/thesociallinks
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
BACKUP_DIR="/home/thesociallinks/TSL-backups/$STAMP"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
cp -p /home/thesociallinks/TSL/.env "$BACKUP_DIR/.env"
cp -p /var/www/thesociallinks_pythonanywhere_com_wsgi.py "$BACKUP_DIR/"
/home/thesociallinks/.virtualenvs/tsl/bin/python - "$BACKUP_DIR/cos.db" <<'PY'
import sqlite3
import sys

source = sqlite3.connect("/home/thesociallinks/TSL/data/cos.db")
destination = sqlite3.connect(sys.argv[1])
source.backup(destination)
destination.close()
source.close()
PY
chmod 600 "$BACKUP_DIR/.env" "$BACKUP_DIR/cos.db"
```

Upload the ZIP in the PythonAnywhere **Files** tab to
`/home/thesociallinks/TSL-pythonanywhere-deploy.zip`, then verify and extract it.
This archive contains source and migration code only; it excludes `.env`,
`data/`, databases, uploads, credentials, virtual environments, caches, logs,
and temporary files. It does not replace the live database, uploads, WSGI
configuration, Python version, or installed packages.

```bash
cd /home/thesociallinks
unzip -t TSL-pythonanywhere-deploy.zip
unzip -o TSL-pythonanywhere-deploy.zip -d /home/thesociallinks/TSL
cd /home/thesociallinks/TSL
/home/thesociallinks/.virtualenvs/tsl/bin/python scripts/migrate.py
```

If the Web tab uses a different virtualenv path, replace only the Python
executable path with the one already configured there; do not create a new
virtualenv or change Python versions for this update. The migration command
also makes an integrity-checked database backup under `data/backups/`. Confirm
that it prints both the backup location and `Migration complete`, then click
**Reload** in the PythonAnywhere Web tab. Keep the ZIP, pre-update backup, and
migration backup until you have verified login, registration email delivery,
Publishing Plan, announcements, and Brand Manual content.

This update's migration is additive: it preserves existing task/announcement
records, copies legacy task checklist JSON into ordered checklist rows, and
backfills `due_at` from existing deadlines using `Asia/Karachi` for date-only
values. New tasks submitted through the dashboard must include a non-empty
checklist, and completion is rejected until every checklist item is checked.

### Optional: permanently clear all tasks

The feature migration preserves all tasks. If you have explicitly decided to
remove every task, run the separate purge command only after reviewing its task
count. It first creates and integrity-checks a SQLite backup. The first command
is a dry run and changes nothing; the second permanently removes tasks,
assignments, comments, time entries, task reminders, approvals, and
task-associated notifications. Verbal-task request audit records are retained
with their task links cleared.

```bash
cd /home/thesociallinks/TSL
/home/thesociallinks/.virtualenvs/tsl/bin/python scripts/clear_all_tasks.py
/home/thesociallinks/.virtualenvs/tsl/bin/python scripts/clear_all_tasks.py --confirm-delete-all-tasks
```

Keep the generated `data/backups/cos-before-task-purge-*.db` backup until you
have verified the result. This command is separate from normal deployment and
is not run automatically.
