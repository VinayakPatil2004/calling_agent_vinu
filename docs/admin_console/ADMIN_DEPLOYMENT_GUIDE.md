# CityLinc AI — Admin Console Deployment Guide

**Implementation Status:** Implemented & Verified  

---

## 1. Prerequisites

- Python 3.11+ (verified on Python 3.14.7)
- Dependencies from `requirements-base.txt` (`fastapi`, `uvicorn`, `python-jose`, `pydantic`, etc.)
- Node.js 20+ / npm 10+ (for building `frontend/`)
- Optional: Redis server for multi-worker Pub/Sub (falls back cleanly to standalone mode if absent)

---

## 2. Environment Variables

Configure via `backend/.env` or `.env`:

| Variable | Development Default | Production / Staging Requirement |
|:---|:---|:---|
| `ENVIRONMENT` | `development` | `production` or `staging` |
| `ADMIN_JWT_SECRET` | Deterministic dev fallback | **REQUIRED:** Strong random string (>= 16 chars) |
| `ADMIN_TOKEN_EXPIRE_MINUTES` | `480` | Recommended `60`–`480` |
| `ADMIN_BOOTSTRAP_ENABLED` | `True` | Set `True` only during initial seeding |
| `ADMIN_BOOTSTRAP_USERNAME` | `admin` | Operator username |
| `ADMIN_BOOTSTRAP_PASSWORD` | `ADMIN_BOOTSTRAP_PASSWORD` / dev default | Strong initial password (rotate after first login) |
| `POLICY_ADMIN_API_KEY` | Dev fallback | **REQUIRED:** Strong random key (>= 16 chars) |
| `ALLOWED_ORIGINS` | Explicit / dev Vite `localhost:5173` | Explicit HTTPS origins (no `*` in production) |
| `PILOT_MODE_ENABLED` | `False` | Keep `False` until human authorization |

---

## 3. Building the React Frontend

```bash
cd frontend
npm install
npm run build
```

This runs TypeScript type-checking (`tsc -b`) and bundles the SPA cleanly into `backend/app/static/admin/`.

---

## 4. Starting the Integrated Server

```bash
python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --workers 4
```

- **Admin Operations Console URL:** `http://127.0.0.1:8000/admin/`
- **Admin REST API Root:** `http://127.0.0.1:8000/api/admin/`
- **Existing Calling Agent UI:** `http://127.0.0.1:8000/` (unchanged)
- **Telemetry / Health Probes:** `http://127.0.0.1:8000/health/live`, `/health/ready`, `/metrics`

---

## 5. Production Security Checklist

1. Verify `ADMIN_JWT_SECRET` and `POLICY_ADMIN_API_KEY` are strong non-default secrets (startup enforces this automatically in `production`/`staging`).
2. Verify `ALLOWED_ORIGINS` excludes `*` in `production`.
3. Rotate the initial bootstrap `SUPER_ADMIN` password immediately after first login.
4. Keep HTTPS TLS termination enabled via NGINX reverse proxy in front of Uvicorn.
