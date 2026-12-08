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

After uploading, install the requirements in the configured virtualenv as
described below, then click **Reload** in the PythonAnywhere **Web** tab.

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
```

Use your actual PythonAnywhere username and URL. The WSGI entry point refuses to
start if the default auth secret/password remain or secure cookies are disabled.
Never commit or share this `.env` file.

If preserving an existing database that already contains encrypted Google
credentials, use the same `AUTH_SECRET` that encrypted those credentials.
Changing it makes those saved credentials unreadable; users can reconnect
Google afterward if necessary.

## 4. Install dependencies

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

In particular, `ModuleNotFoundError: No module named 'pydantic_settings'` means
the configured virtualenv is missing a declared dependency. Install the
requirements into the virtualenv selected in the **Web** tab, then reload the
web app. Installing a package into a different Python environment will not fix
the web app.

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
5. **Publishing Plan** works as a standalone dashboard. Super admins can add,
   edit, and remove brands and manage deadlines, sale status, reviewers, and
   requests directly in the dashboard; no Google Sheet is required. Other users
   can view and filter the tracker but cannot change it. Existing installations
   can optionally sync the public Google Sheet from **Settings & Integrations**
   to seed the tracker; dashboard edits take priority and removals stay hidden
   after later syncs. Data is stored in `data/cos.db`, so keep the existing
   production database when deploying code updates. The dashboard is a planning
   tool, not automatic social-media publishing.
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

## 7. Sessions, notifications, and workspace cleanup

The default signed-in session lasts up to 30 days (`AUTH_SESSION_HOURS=720`);
the app stores a signed session cookie, not the user's password. Existing
`.env` values override defaults, so update `AUTH_SESSION_HOURS` in the
PythonAnywhere `.env` if it is set to a shorter duration. Sign out on shared
devices.

Notifications refresh every 10 seconds across workspace pages while the user is
signed in and has the workspace open. Task reminders appear as brief,
non-blocking in-app toasts and remain in the persistent notification center
until read, archived, or resolved. Reminder toasts are deduplicated across tabs;
notifications do not arrive after sign-out or when the browser/workspace is
closed.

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
