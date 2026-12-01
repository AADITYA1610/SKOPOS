# Deploying TADAA (API + frontend) and using the cloud for data

This document summarizes how **email + OTP auth** is configured, how to **deploy** the stack, and how to move **persistent data** off a single server disk into managed cloud services.

## Local development (Windows PowerShell)

Run the backend from one terminal:

```powershell
Set-Location backend
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$env:TADAA_JWT_SECRET = (python -c "import secrets; print(secrets.token_urlsafe(32))")
$env:TADAA_DEV_LOG_OTP = "1"
uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

Keep the JWT secret stable while the backend is running; changing it invalidates existing sessions. `TADAA_DEV_LOG_OTP=1` is for local development only and prints signup codes to the backend terminal.

Run the frontend from a second terminal:

```powershell
Set-Location frontend
npm ci
$env:VITE_API_URL = "http://127.0.0.1:8000"
npm run dev -- --host localhost
```

Open `http://localhost:5173`, then sign in or register. The default CORS origin already allows that frontend URL. To store external API credentials, also set a persistent `SKOPOS_INTEGRATION_ENCRYPTION_KEY` in the backend process environment; generate a Fernet key with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` and keep the same key across restarts. A GitHub Public Events integration uses external API authentication mode **None** and does not require this encryption key.

## 1. Email + OTP (how it works)

1. **Request code** — `POST /auth/signup/request-otp` with `{ "email": "..." }`  
   - Creates a short-lived row in `email_otps`, hashes the 6-digit code, sends mail.
2. **Verify code** — `POST /auth/signup/verify-otp` with `{ "email", "code" }`  
   - Returns a **signup JWT** (`signup_token`, ~15 minutes).
3. **Set password** — `POST /auth/signup/complete` with `{ "signup_token", "password" }`  
   - Creates the user and returns a normal **session JWT**.

### Configure outbound email (production)

Pick **one** path:

| Method | Environment variables |
|--------|------------------------|
| **Resend** (simple HTTP API) | `RESEND_API_KEY`, `RESEND_FROM` (e.g. `TADAA <onboarding@resend.dev>` or your verified domain) |
| **SMTP** (Gmail, SendGrid SMTP, etc.) | `SMTP_HOST`, `SMTP_PORT` (usually `587`), `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` |
| **Local dev only** | `TADAA_DEV_LOG_OTP=1` — prints the OTP in the API process **stdout** (never enable this in production) |

If none of these are set, `request-otp` returns **503** with a clear message.

### Other secrets

- **`TADAA_JWT_SECRET`** — long random string; required in production for JWT signing.
- **`CORS_ALLOW_ORIGINS`** — comma-separated list, e.g. `https://app.example.com,http://localhost:5173`.

### Frontend

- Build with **`VITE_API_URL=https://api.yourdomain.com`** so the browser calls your deployed API.

---

## 2. How to deploy this kind of app

Typical split:

| Piece | Role | Common options |
|-------|------|----------------|
| **Frontend** | Static SPA after `npm run build` | Vercel, Netlify, Cloudflare Pages, S3 + CloudFront, Azure Static Web Apps |
| **Backend** | FastAPI + Uvicorn | Railway, Render, Fly.io, Google Cloud Run, AWS ECS/Fargate, Azure Container Apps, a VPS + Docker |
| **Process** | One container or one process | `uvicorn main:app --host 0.0.0.0 --port $PORT` |

**Checklist**

1. Set env vars on the host (`TADAA_JWT_SECRET`, email provider, `CORS_ALLOW_ORIGINS`, `VITE_API_URL` at build time for the frontend).
2. Expose HTTPS for the API; point the SPA’s `VITE_API_URL` at that URL.
3. Health check: `GET /` on the API.

---

## 3. Saving data “in the cloud”

Today, **users, OTP rows, and activity** live in **SQLite** at `backend/data/tadaa.db` on the API server. That is fine for a single instance and demos; for production you usually want:

### A. Managed relational database (recommended for users + activity)

- **Neon**, **Supabase (Postgres)**, **PlanetScale (MySQL)**, **AWS RDS**, **Azure Database for PostgreSQL**, etc.
- Point the app at **`DATABASE_URL`** (or split host/user/password) and replace raw `sqlite3` usage with:
  - **SQLAlchemy 2.x** + Alembic migrations, or
  - **`psycopg`** (Postgres) with parameterized queries.

**Migration path:** export SQLite → import into Postgres, or run a one-off script; then ship code that talks to Postgres only in production (`if os.getenv("DATABASE_URL")` …).

### B. Object storage for uploaded CSVs (optional next step)

- **S3**, **GCS**, **Azure Blob**, **R2**, etc.
- Flow: upload file → store blob under `user_id/session_id/...` → pass a **presigned URL** or server-side path into existing pandas logic instead of only keeping files in memory.

### C. Multi-instance APIs

- If you run **more than one** API replica, **do not** rely on SQLite on local disk (each instance has its own file). Use **Postgres** (or another shared DB) and optionally **Redis** for OTP rate limits / ephemeral OTP storage.

---

## 4. Quick local dev with OTP

```bash
set TADAA_DEV_LOG_OTP=1
uvicorn main:app --reload --app-dir backend
```

Watch the terminal for `[TADAA DEV OTP] to=... code=...` when you register.

---

## 5. Security notes

- Use **HTTPS** everywhere in production.
- Rotate **`TADAA_JWT_SECRET`** if leaked; all sessions invalidate.
- Restrict **CORS** to your real frontend origin(s).
- For Resend/SMTP, use **domain verification** and SPF/DKIM as your provider requires.

## 6. User-configured API integrations

The Live Stream page supports multiple user-owned REST polling integrations. Each source independently polls a `GET` or `POST` endpoint, selects a JSON object/array using a collection path, maps source fields, and optionally preprocesses records. Paths support dot-separated keys and numeric array indexes (for example `data.items`, `current.temperature_2m`, or `events.0.created_at`). An empty collection path selects a root array or treats a root object as one record.

The connector supports no external authentication, Bearer tokens, and API keys in headers or query parameters. This is separate from the SCOPOS account login required to create, test, view, or manage integrations. Credentials and private request headers, query parameters, and bodies are encrypted in SQLite. Set one stable Fernet key in the backend environment before saving those values. Generate a key once:

```powershell
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Save that output in a password manager or secret manager, then set the same value each time the backend starts:

```powershell
$env:SKOPOS_INTEGRATION_ENCRYPTION_KEY = "<saved-fernet-key>"
```

Do not generate a new key on every start. Losing or rotating the key without re-encrypting stored values prevents SKOPOS from decrypting them. API responses and previews do not return configured secrets. Authenticated external API requests require HTTPS.

Timestamp mapping offers source-time and ingestion-time strategies. Source timestamps accept ISO 8601 offsets, Unix seconds, or Unix milliseconds. Naive source timestamps require an explicit IANA source timezone or a mapped timezone field; they are never assigned a guessed timezone. Ingestion time is explicitly marked and does not overwrite the original source timestamp. JSONPlaceholder-style records with no source timestamp should use the ingestion-time strategy.

Preprocessing is configured per integration and per target field. Available missing-value strategies are flag/leave unchanged, forward fill, rolling mean/median, and a configured constant. Numeric conversion and range, rolling Z-score, and rolling IQR checks are supported; invalid values are retained and reported, and outliers can be retained, flagged, or quarantined. Transformation reasons and raw/processed records are auditable. Quality scores weight completeness 35%, validity 25%, uniqueness 15%, schema consistency 15%, and timestamp validity 10%; raw and processed scores are stored separately.

The integration event audit stores up to 10,000 records per integration in SQLite. Stream readings are a bounded in-memory window and clear on restart; enabled integrations resume with fresh in-memory rolling state and their saved schema baseline. Run one backend process for this polling/streaming version.

Connector limits are a 5-second minimum and 1-hour maximum poll interval, 10-second request timeout, 1 MB response, 500 records per poll, and 25 concurrently active integrations per backend process. Redirects are disabled, DNS results must all be globally routable, and private/local network destinations are rejected to limit SSRF. Requests use direct connections and do not inherit proxy environment variables; deployments with untrusted endpoint owners should also enforce outbound network policy to mitigate DNS-rebinding risks. Failures are isolated per integration and retried with bounded backoff; this is REST polling, not event-driven streaming. For local deterministic dirty-data tests, use the backend mocked-response regression tests rather than exposing a local mock server to the connector.
