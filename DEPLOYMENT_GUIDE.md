# Deployment Guide (Turso + Google Cloud Run + Vercel)

This guide covers the zero-cost deployment stack for the Finance A/R system using **Turso (libSQL)** for the cloud database, **Google Cloud Run** for the FastAPI backend (handles uploads up to 32 MB and wakes up fast), and **Vercel** for the React/Vite frontend.

## The Stack

1. **Database:** **Turso (libSQL)** — generous free SQLite-compatible cloud storage, zero Postgres connection-pool bloat.
2. **Backend (FastAPI):** **Google Cloud Run** — containerized Python `3.12` service (`backend/Dockerfile`), scales to zero when idle so monthly usage stays within Google Cloud's Always Free tier.
3. **Frontend (React/Vite):** **Vercel** — static SPA hosting with `frontend/vercel.json` routing rewrites.

---

## Step 1: Create Your Turso Database & Migrate Empty Schema Only

1. Install the Turso CLI (or use the Turso Dashboard) and create a database:
   ```bash
   turso db create finance-ar
   turso db show --url finance-ar
   turso db tokens create finance-ar
   ```
2. Set `TURSO_DATABASE_URL` and `TURSO_AUTH_TOKEN` in your local `backend/.env` (see `backend/.env.example`), plus `SEED_ADMIN_PW` and `SEED_EDITOR_PW` if you want initial accounts seeded.
3. Run the **schema-only** migration script from the `backend/` folder (creates all **14 tables**, indexes, `ref_counter`, and default `system_configs` with **zero student or transaction data**):
   ```powershell
   cd backend
   python init_turso_schema.py
   ```
   *(Tip: pass `--dry-run` first to preview the SQLite/libSQL DDL without touching the database. On Windows Python 3.14 where `libsql-experimental` has no binary wheel, `init_turso_schema.py` automatically executes the DDL over Turso's HTTPS `/v2/pipeline` API using `requests`.)*

---

## Step 2: Deploy the Backend on Google Cloud Run (Click-by-Click, No CLI Needed)

1. Go to [Google Cloud Console](https://console.cloud.google.com/) and create or select a project (make sure a billing account is linked; Google gives an Always Free monthly Cloud Run allowance of 2M requests, 180,000 vCPU-seconds, and 360,000 GiB-seconds).
   - **Safety tip:** Open **Billing -> Budgets & alerts** and create a **\$1 Budget Alert** so you get notified long before any charges could happen.
2. Search for **Cloud Run** in the top search bar, open it, and click **Deploy container** -> **Service**.
3. Choose **Continuously deploy from a repository (source or function)** and click **Set up with Cloud Build**:
   - Connect your **GitHub** account and select your repository and branch (e.g., `main`).
   - **Build Configuration:**
     - **Build Type:** `Dockerfile`
     - **Source location:** `/backend/Dockerfile` *(if prompted for build context, set `/backend`)*
4. Configure the service settings:
   - **Service name:** e.g. `finance-ar-api`
   - **Region:** **`europe-west1` (Belgium)** — Tier 1 pricing (stretches the free tier furthest) and close to the Frankfurt (`aws-eu-central-1`) Turso database for low latency.
   - **Authentication:** Select **Allow unauthenticated invocations** *(required so your browser frontend can reach the API; app logins and permissions are enforced by JWT authentication)*.
   - **Scaling:**
     - **Minimum number of instances:** `0` *(keeps cost \$0 when nobody is using the app)*
     - **Maximum number of instances:** `2` *(cost guardrail)*
   - **Containers, Volumes, Networking, Security -> Container(s):**
     - **Container port:** `8080`
     - **Memory:** `1 GiB` *(choose `2 GiB` if you regularly upload very large Excel sheets)*
     - **Request timeout:** `300` seconds
5. Under **Variables & Secrets**, add these **Environment Variables**:
   - `TURSO_DATABASE_URL` = `libsql://your-db-name-your-org.turso.io`
   - `TURSO_AUTH_TOKEN` = *(your Turso auth token from `backend/.env`)*
   - `AUTH_TURSO_DATABASE_URL` = `libsql://your-fawry-query-db.turso.io` *(Fawry Query's Turso DB — single source of truth for unified users, roles, `student_master`, `closed_periods`, and live Fawry payments)*
   - `AUTH_TURSO_AUTH_TOKEN` = *(Fawry Query's Turso auth token)*
   - `PRIMARY_ADMIN_EMAIL` = `admin@your-domain.example`
   - `SSO_HANDOFF_SECRET` = *(a long random secret shared with Fawry Query's `SSO_HANDOFF_SECRET` on Vercel for one-click SSO switching)*
   - `FAWRY_APP_URL` = `https://your-fawry-query-app.vercel.app` *(Fawry Query URL for the topbar switcher & student deep links)*
   - `JWT_SECRET` = *(a long random secret string)*
   - `CORS_ORIGINS` = `https://your-vercel-app.vercel.app,http://localhost:5173`
   - `ORIGIN_SECRET` = *(a long random value, e.g. `openssl rand -hex 32`; the same value goes on Vercel in Step 3)*
   - `SEED_ADMIN_PW` / `SEED_EDITOR_PW` = *(only used in local SQLite mode when `AUTH_TURSO_DATABASE_URL` is unset)*
6. Click **Create**. Wait a couple of minutes for Cloud Build to build and start the container, then copy your new Cloud Run URL (e.g. `https://finance-ar-api-xxxx-ew.a.run.app`).

---

## Step 3: Deploy the Frontend on Vercel.com

1. Go to [Vercel.com](https://vercel.com) -> **Add New...** -> **Project** and import the repository.
2. Set **Root Directory** to `frontend`.
3. Add **Environment Variables**:
   - `VITE_API_BASE_URL` = `https://finance-ar-api-xxxx-ew.a.run.app` *(your Cloud Run URL from Step 2, without a trailing slash; used only for long calls such as bulk uploads, which go straight to Cloud Run)*
   - `ORIGIN_SECRET` = *(the same value as `ORIGIN_SECRET` on Cloud Run)*
4. In `frontend/vercel.json`, set the `/api/(.*)` route's `dest` to your Cloud Run host (already set to this project's Cloud Run host; change it if the service moves). The app calls `/api/...` on its own domain and Vercel proxies it to Cloud Run, so the sign-in cookie is first-party. Vercel stops waiting after 120 seconds, which is why longer calls skip the proxy.
5. Click **Deploy**.
6. Once Vercel gives you your live website URL (e.g. `https://your-app.vercel.app`), make sure `CORS_ORIGINS` on Cloud Run includes that exact URL (**Edit & deploy new revision** in Cloud Run if you change it). Direct calls for bulk uploads still need it.

### How sign-in works

- Signing in sets an httpOnly `ar_session` cookie (path `/api`, SameSite=Strict, Secure on https). Page scripts never see the token; the browser keeps only the expiry time and role names.
- Requests that use the cookie must also send `X-AR-Client: 1` (the app always does). Another site can't add that header without a CORS preflight, which the API refuses.
- Bulk uploads, PowerCampus, Fawry Live Sync, recalculation and the registration upload fetch a 10-minute ticket from `/api/auth/direct-ticket` and send it as a Bearer token straight to Cloud Run.
- Before the first deploy, try it on a Vercel **preview** deployment: sign in, open a few pages, run one bulk upload, and sign out.

---

## Step 4: Student Attachments (Cloudflare R2 — Free 10 GB)

Student profile attachments (invoices, payment receipts, scholarships, clearance forms) are stored as private objects in **Cloudflare R2** (10 GB free storage + \$0 egress), while Turso stores only lightweight metadata rows.

1. In the **Cloudflare Dashboard**, open **R2 Object Storage** and create a **private** bucket (for example, `finance-ar-attachments`).
2. On the R2 overview page, click **Manage R2 API Tokens** -> **Create API token**:
   - **Permissions:** `Object Read & Write`
   - **Specify bucket(s):** Apply only to `finance-ar-attachments`
   - Copy the **Access Key ID**, **Secret Access Key**, and your Cloudflare **Account ID**.
3. Add these environment variables to your Cloud Run service (**Edit & deploy new revision**) and local `backend/.env`:
   - `R2_ACCOUNT_ID` = *(your Cloudflare Account ID)*
   - `R2_ACCESS_KEY_ID` = *(your R2 Access Key ID)*
   - `R2_SECRET_ACCESS_KEY` = *(your R2 Secret Access Key)*
   - `R2_BUCKET_NAME` = `finance-ar-attachments`
