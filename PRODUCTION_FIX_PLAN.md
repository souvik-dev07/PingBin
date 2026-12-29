# PingBin Production Fix Plan

This document outlines the production issues identified across the **PingBin** repository (frontend, backend, AWS SAM infrastructure, security, and deployment packaging) organized into **5 execution phases**.

---

## Phase 1: Frontend Environment & Map Configuration

**Goal:** Fix environment variable exposure, API routing, and Carto map tile configuration so the production build connects to AWS and renders maps reliably.

### Issues Found
1. **Unprefixed Vite env var (`frontend/.env`):**
   - `frontend/.env` currently defines `CARTO_API_FOR_MAPS`, which Vite **does not expose** to client-side code (`import.meta.env`). Only variables prefixed with `VITE_` are bundled into the browser build.
2. **Missing `VITE_API_URL` (`frontend/.env`):**
   - `frontend/.env` is missing `VITE_API_URL` (documented in `frontend/.env.example`). Without it, `frontend/src/lib/api.ts` falls back to `http://localhost:8000` in production.
3. **Carto API key unused in `ClusterMap.tsx`:**
   - `frontend/src/components/ClusterMap.tsx` hardcodes `https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png` without reading the Carto API key from `import.meta.env.VITE_CARTO_API_FOR_MAPS`.
4. **Secret hygiene:**
   - Ensure `frontend/.env` is in `.gitignore` and never committed to git. Update `frontend/.env.example` to document both `VITE_API_URL` and `VITE_CARTO_API_FOR_MAPS`.

### Deliverables
- Rename `CARTO_API_FOR_MAPS` → `VITE_CARTO_API_FOR_MAPS` in `frontend/.env` and `frontend/.env.example`.
- Add `VITE_API_URL` pointing to the deployed API Gateway URL in `frontend/.env` (and Vercel project environment variables).
- Update `ClusterMap.tsx` to read `import.meta.env.VITE_CARTO_API_FOR_MAPS` when constructing the tile URL (with a clean fallback if unset).
- Verify `frontend/src/lib/api.ts` does not silently fall back to `localhost:8000` when `import.meta.env.PROD` is true.

---

## Phase 2: Backend Lambda Packaging & `modules/` Bundling

**Goal:** Ensure all 5 standalone modules under `modules/` are reliably available inside AWS Lambda in production.

### Issues Found
1. **`modules/` excluded from SAM deployment package:**
   - `template.yaml` sets `CodeUri: backend/src/` for both `WebhookReceiverFunction` and `ProcessorFunction`.
   - `backend/src/processor.py` dynamically inserts `../../modules/*` into `sys.path` and catches `ImportError` by setting `verify_work`, `categorize_for_recycling`, and `evaluate_safety_gate` to `None`.
   - In AWS Lambda, those relative paths do not exist—so production silently degrades without the standalone modules.
2. **Region consistency across configs:**
   - `backend/.env.example` defaults to `AWS_REGION=us-east-1` and `S3_BUCKET_IMAGES=pingbin-images`, whereas `backend/src/config.py` and `template.yaml` default to `ap-south-1` and `cleanloop-images-ap-south-1`.
3. **Hardcoded local developer path:**
   - `backend/src/server.py` contains a hardcoded fallback path `/home/swyra/projects/garbage-collector/images`.

### Deliverables
- Package `modules/` into a shared AWS Lambda Layer (or copy/bundle them into the SAM build artifact via `Makefile` / `BuildMethod`) and remove silent `ImportError` fallbacks for critical engines.
- Standardize `backend/.env.example` to match `ap-south-1` and `cleanloop-images-ap-south-1` (or parameterize via env consistently).
- Remove the hardcoded `/home/swyra/...` path from `backend/src/server.py`.

---

## Phase 3: Security, Webhook Validation & CORS Hardening

**Goal:** Lock down public endpoints, prevent webhook spoofing, and apply least-privilege IAM permissions.

### Issues Found
1. **Wildcard CORS (`'*'`):**
   - `template.yaml` (`PingBinHttpApi.Properties.CorsConfiguration.AllowOrigins`) and `backend/src/server.py` both include `'*'`.
   - `server.py` also combines `allow_credentials=True` with `'*'`, which is invalid per the CORS spec.
2. **Missing Twilio signature verification:**
   - `backend/src/webhook_receiver.py` accepts any POST to `/webhook` without validating the `X-Twilio-Signature` header using `TWILIO_AUTH_TOKEN`.
3. **Unauthenticated admin endpoints:**
   - Endpoints like `POST /reports/{id}/approve`, `POST /reports/{id}/reject`, `POST /reports/prune-test-data`, `POST /workers`, `POST /warehouses`, and `GET /seed` have no authentication or authorization guard.
4. **Overly broad IAM policy:**
   - `ProcessorFunction` in `template.yaml` grants `bedrock:InvokeModel` on `Resource: '*'`.

### Deliverables
- Remove `'*'` from CORS `AllowOrigins` in `template.yaml` and `backend/src/server.py`; restrict to the deployed Vercel domain and local dev origins.
- Add `X-Twilio-Signature` validation in `webhook_receiver.py` (configurable via env flag for local dev/simulator only).
- Add an API key / bearer token check (or Cognito authorizer) for admin mutating routes and disable `/reports/prune-test-data`, `/dev/*`, and `/seed` in production.
- Scope the `bedrock:InvokeModel` IAM resource in `template.yaml` to the specific Nova Lite foundation model ARN.

---

## Phase 4: Code Quality, Reliability & Doc/Code Alignment

**Goal:** Reduce maintenance risk in `processor.py` and align runtime behavior with documented specs.

### Issues Found
1. **Monolithic `processor.py` (~1,071 lines):**
   - Intake correlation, Bedrock vision triage, Safety Gate, worker dispatch, two-gate verification, coupon generation, warehouse routing, and HTTP API routing all live in one file.
2. **Intake timeout mismatch:**
   - `architecture.md` states a 5-minute (300s) intake timeout, while `backend/src/processor.py` calls `find_active_intake_by_phone(..., timeout_seconds=150)`.
3. **Mixed branding:**
   - Codebase alternates between **PingBin** and **CleanLoop** (`CL` logo, `cleanloop-images-ap-south-1`, `CL-` coupon prefix).

### Deliverables
- Refactor `backend/src/processor.py` into focused handler modules (e.g., `handlers/intake.py`, `handlers/dispatch.py`, `handlers/verification.py`, `handlers/warehouse.py`, `handlers/api.py`) while keeping `processor.lambda_handler` as the thin entry point.
- Align `timeout_seconds` between `processor.py` and `architecture.md` (document the chosen value explicitly in `config.py`).
- Standardize user-facing brand strings and update documentation where `CleanLoop` references are legacy.

---

## Phase 5: Production Verification, Build & Deployment Readiness

**Goal:** Verify everything end-to-end before shipping to production.

### Deliverables
1. **Frontend build check:** Run `npm run build` and `npm run lint` in `frontend/` and confirm `VITE_API_URL` and `VITE_CARTO_API_FOR_MAPS` are correctly bundled and no localhost URLs remain in `dist/`.
2. **Backend & module tests:** Run standalone module smoke tests for all 5 modules under `modules/` and backend tests in `backend/tests/`.
3. **SAM validation & deploy check:** Run `sam validate` and `sam build` to verify `template.yaml` and confirm `modules/` are present in the built Lambda artifacts.
4. **E2E verification:** Run Playwright E2E specs in `frontend/tests/e2e/` against the staging/production API URL to confirm:
   - Health gate passes
   - Map renders with Carto tiles
   - Report intake → Safety Gate → Dispatch → Two-Gate Verification → Coupon → Warehouse routing all succeed.
5. **Post-deploy monitoring:** Confirm CloudWatch logs show zero `ImportError` warnings for `modules/` and webhook response latency stays `< 500ms`.
