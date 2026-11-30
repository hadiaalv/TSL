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

## 3. Create the production `.env`

Create `/home/<username>/TSL/.env` using the PythonAnywhere **Files** tab. Set
at least:

```env
AUTH_SECRET=replace-with-a-long-unique-random-secret
AUTH_USERNAME=your-admin-login
AUTH_PASSWORD=replace-with-a-strong-unique-password
AUTH_COOKIE_SECURE=true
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
5. Test each optional integration you use. PythonAnywhere Free restricts
   outbound connections to allowlisted domains, so integrations beyond Google
   may not connect on the free account.

The app and data remain on PythonAnywhere when your computer is off. Back up
`data/cos.db` and uploaded files periodically; free hosting is not a substitute
for an independent backup or an uptime guarantee.
