# Face-Recognition Attendance - Product Requirements Document (PRD)

> Scope: a custom feature built **inside a fork of `frappe/hrms`** that adds face-recognition verification to the existing employee check-in flow, deployed on **Frappe Cloud**. Two milestones: **M1 = build the feature**, **M2 = deploy on Frappe Cloud**.

---

## Requirements Description

### Background
- **Business Problem**: The company wants attendance check-ins to be tied to the actual employee, not just a logged-in session on a phone that could be handed off ("buddy punching"). Geolocation/geofencing already exists in Frappe HR; the missing control is **identity verification at check-in via face recognition**.
- **Target Users**: ~120 internal employees (the people checking in via the PWA) and the HR/admin team (who review and approve flagged check-ins).
- **Value Proposition**: Higher-trust attendance with a soft, non-blocking enforcement model — employees are never locked out, but low-confidence check-ins are routed to HR for approval before they count as attendance. Biometric data stays on the company's own Frappe deployment (favorable under India's DPDP Act).

### Feature Overview
- **Core Features (in scope for M1 prototype)**:
  1. PWA captures a fresh selfie at check-in and runs an **on-device active-liveness challenge** (blink / turn head) before capture.
  2. The selfie + check-in is sent to the server; the **server computes a face embedding and matches it** against the employee's reference face.
  3. The **reference face is the existing `Employee.image`** (HR already uploads employee photos) — **no enrollment UI is built** in M1.
  4. Match runs **asynchronously in a background worker**; the check-in is created immediately as `Pending`.
  5. **Soft enforcement**: on a confident match the check-in becomes `Verified` and flows to attendance normally; on low confidence it becomes `Pending Approval` and is routed to HR, counting as attendance only after **manual HR approval**.
  6. Captured selfies are kept on a **short, tiered window**: **Verified** check-in selfies are kept **7 days** (enough to investigate a dispute); `Pending Approval`/`Rejected` selfies are kept **30 days** (HR may still need them); both are then auto-purged. (Cost- and privacy-minimizing — see Cost Posture.)
- **Feature Boundaries — explicitly NOT in M1**:
  - No self-enrollment flow (reuse `Employee.image`).
  - No hard blocking of check-ins (always soft / pending-approval).
  - No third-party liveness/face APIs (server-side open-source ONNX model only).
  - No changes to the existing geofencing behavior (it stays a hard gate, as today).
  - No new CI workflow for the test suite (tests are written and run **locally** in M1; CI wiring is deferred).
- **User Scenarios**:
  - *Happy path*: Employee opens PWA → taps Check In → camera opens → app prompts "blink" → captures frame → submits → "Check-in recorded, verifying…" → seconds later the status flips to Verified (live via the existing socket subscription) → attendance is marked on the next scheduler run.
  - *Low-confidence path*: Match score below threshold (bad lighting, appearance change, or no `Employee.image`) → check-in stays `Pending Approval` → HR sees it with the photo in a review list → HR approves → it counts; or HR rejects → it never counts.

### Detailed Requirements
- **Input/Output**:
  - *Client → server (new endpoint)*: `employee`, `log_type` (IN/OUT), `time`, `latitude`, `longitude`, `image_b64` (captured JPEG), `liveness_passed` (bool), `liveness_meta` (which challenge, timestamps).
  - *Server → client*: the created `Employee Checkin` name + initial status `Pending`. Final status (`Verified` / `Pending Approval`) is delivered asynchronously and surfaced in the PWA via the existing `Employee Checkin` socket `list_update` subscription (`CheckInPanel.vue:194-206`).
- **User Interaction (client flow)**: open modal → start camera (`getUserMedia`) → run active-liveness challenge (MediaPipe FaceLandmarker: blink via eye-aspect-ratio, head turn via yaw) → on success capture a single frame to `<canvas>` → confirm → POST to the new endpoint → toast + live status update.
- **Data Requirements & validation**:
  - Match decision: cosine similarity of L2-normalized embeddings `≥ threshold` (default **0.5**, configurable) **AND** `liveness_passed = true` → `Verified`; else → `Pending Approval`.
  - If the employee has no `Employee.image` → cannot compute a reference embedding → `Pending Approval` with reason `no_reference_image`.
  - Geofence (existing) still runs synchronously at check-in creation and still hard-throws `CheckinRadiusExceededError` when enabled and out of radius.
- **Edge Cases**:
  - No face detected / multiple faces in the frame → `Pending Approval` with the specific reason.
  - Camera permission denied or `getUserMedia` unavailable → block submission client-side with a clear message (cannot check in without a frame).
  - Background job fails or model errors → check-in remains `Pending` with `skip_auto_attendance=1` (fail-safe: never auto-marks attendance for an unverified check-in).
  - Check-in rush concurrency (many simultaneous matches) → handled by the async worker queue, not the web request.
  - `Employee.image` changed since last embed → reference embedding is recomputed (detected via a stored source hash).

---

## Design Decisions

### Technical Approach

**Where everything lives (decided):** the whole feature is built **in the hrms fork**. The backend alone could be a sibling app, but the face-capture UI must live in `frontend/src/components/CheckInPanel.vue`, and the PWA is a single compiled Vite bundle baked into `hrms/public` + `hrms/www` with no plugin/slot system — a sibling app cannot inject UI into it. Since the team works only in the fork, all code (backend + PWA) goes in the fork.

**Asynchronous, worker-based matching (decided):** the heavy ONNX inference runs in an **RQ background worker**, not the web request. This (a) keeps web workers light enough for Frappe Cloud shared plans, (b) removes 1–3s of latency from the check-in tap, and (c) maps cleanly onto the soft-enforcement model (create immediately, verify later). The existing socket subscription delivers the resolved status to the PWA with no new realtime plumbing.

**End-to-end flow:**
1. PWA captures selfie + runs liveness, calls new endpoint `hrms.api.face.create_checkin_with_face(...)`.
2. Endpoint creates the `Employee Checkin` (runs existing `validate()` → `fetch_shift` → `set_geolocation` → geofence at `employee_checkin.py:54-60`), sets `face_verification_status="Pending"` and `skip_auto_attendance=1`, stores the selfie as a **private** `File` (reusing the `upload_base64_file` pattern at `hrms/api/__init__.py:736-777`), then **enqueues** `verify_checkin_face(checkin_name)` and returns.
3. Worker `verify_checkin_face`: loads the model (cached per worker process), computes the selfie embedding, loads/computes the employee's reference embedding from `Employee.image`, cosine-compares.
   - Pass (`score ≥ threshold` and `liveness_passed`): set `face_verification_status="Verified"`, `face_match_score`, and **`skip_auto_attendance=0`** → the existing `hourly_long` job (`process_auto_attendance_for_all_shifts`, `hooks.py:231-232`) marks attendance.
   - Fail: keep `face_verification_status="Pending Approval"`, `skip_auto_attendance=1`, notify HR.
4. **HR review**: HR opens a filtered list of `Pending Approval` check-ins (with the photo), and Approves (→ `Approved`, `skip_auto_attendance=0`) or Rejects (→ `Rejected`, stays skipped). Approval lets the next scheduler run mark attendance.

This reuses the **existing `skip_auto_attendance` field as the gate** — no scheduler changes required.

### Key Components
- **PWA**: extend `CheckInPanel.vue` — camera capture between the geolocation block (closes line 70) and the confirm button (line 72); start/stop the stream alongside `fetchLocation()` (`handleEmployeeCheckin`, lines 147-153) and on unmount (lines 203-206); replace the direct `createListResource(...).insert.submit(...)` (lines 158-165) with a `createResource` call to the new endpoint. Liveness via **`@mediapipe/tasks-vision`** FaceLandmarker (net-new dependency).
- **API**: new module `hrms/api/face.py` (or functions in `hrms/api/__init__.py`) with whitelisted, **type-annotated** (required by `require_type_annotated_api_methods`, `hooks.py:379`) endpoints: `create_checkin_with_face(...)`, `approve_checkin(name)`, `reject_checkin(name)`.
- **Inference**: `hrms/hr/doctype/employee_checkin/face_verification.py` — model load/cache, embedding, cosine match, and the enqueued `verify_checkin_face` job. Library: **`onnxruntime`** (CPU) with a **lightweight model** — InsightFace `buffalo_s` or a single **MobileFaceNet/ArcFace ONNX** (~5–15 MB, ~100–200 MB resident) rather than r100 (~250 MB) for shared-plan friendliness. Image decode via `opencv-python-headless` or PIL.
- **Hook**: register the verification trigger. Preferred: enqueue from the new endpoint (explicit). Alternative: a `doc_events: {"Employee Checkin": {"after_insert": ...}}` in `hooks.py` (no existing handler on this doctype — zero conflict).
- **Feature gate**: new `HR Settings` check `enable_face_recognition`, mirroring `allow_geolocation_tracking` (checked first in all new logic; surfaced in `get_hr_settings`, `hrms/api/__init__.py:90-96`).

### Data Storage (Data Model)
- **`Employee`** (custom fields, shipped via `create_custom_field` patch — the established pattern, e.g. `hrms/patches/v16_0/create_custom_field_for_employee_advance_in_employee_master.py`):
  - `face_reference_embedding` (Long Text / JSON) — cached embedding of `Employee.image`.
  - `face_reference_source_hash` (Data) — hash of the source image, to detect changes and recompute.
- **`Employee Checkin`** (fields added directly to `employee_checkin.json` since hrms owns it):
  - `face_image` (Attach Image, private) — the captured selfie.
  - `face_match_score` (Float, precision 4).
  - `liveness_passed` (Check) — client-asserted (see risks).
  - `face_verification_status` (Select: `Pending`, `Verified`, `Pending Approval`, `Approved`, `Rejected`).
  - `face_verification_reason` (Small Text) — e.g. `no_reference_image`, `no_face`, `multiple_faces`, `below_threshold`.
  - `face_reviewed_by` (Link → User), `face_reviewed_on` (Datetime).
- **`HR Settings`** (custom field): `enable_face_recognition` (Check), `face_match_threshold` (Float, default 0.5), `face_verified_image_retention_days` (Int, default **7**), and `face_flagged_image_retention_days` (Int, default **30**).
- **Retention behavior** (cost/privacy minimizing — tiered by outcome): a single `daily` `scheduler_events` purge job deletes `face_image` Files by the check-in's status and age:
  - **Verified** selfies older than `face_verified_image_retention_days` (7) are purged.
  - `Pending Approval` / `Rejected` / reviewed selfies older than `face_flagged_image_retention_days` (30) are purged.
  - Scores / status / embeddings always remain.

### Interface Design (API)
- `POST hrms.api.face.create_checkin_with_face(employee: str, log_type: str, time: str, latitude: float | None, longitude: float | None, image_b64: str, liveness_passed: bool, liveness_meta: dict | None = None) -> dict` — returns `{name, face_verification_status}`. Permission: caller must map to `employee` via `get_current_employee()` (`hrms/api/__init__.py:81-85`) or hold write permission.
- `POST hrms.api.face.approve_checkin(name: str) -> dict` / `reject_checkin(name: str, reason: str | None) -> dict` — HR-only via `frappe.has_permission("Employee Checkin", "write", throw=True)`.

### Constraints
- **Performance**: target end-to-end check-in tap → "recorded" < ~1s (async; no model in the request path); match resolution (worker) typically < ~2–3s. Liveness challenge on-device < ~5s of user interaction.
- **Compatibility**: PWA must be served over **HTTPS** in production (required for `getUserMedia`); Frappe Cloud provides TLS. `getUserMedia` works on `localhost` in dev.
- **Security / Trust boundary**: client liveness is **advisory** (a tampered client could assert `liveness_passed`). For the internal prototype this is backstopped by HR manual approval. The **server is the matching authority** (it recomputes the embedding from the submitted frame). Anti-replay/device-binding are future hardening (see risks).
- **Privacy (DPDP)**: biometric data stays on the company's Frappe deployment; selfies are private Files, purged on a short tiered window (verified 7 days, flagged 30 days); only embeddings + scores persist long-term. A consent/notice step is recommended before rollout.
- **Scalability**: 120 employees → ~240 matches/day ≈ 0.07 CPU-hours/day aggregate (fits any FC plan). The binding constraints are RAM headroom and rush-hour concurrency, addressed by the async worker + lightweight model.

### Risk Assessment
- **Technical Risk — Frappe Cloud shared compute**: shared plans give **no guaranteed RAM** and limit **CPU-hours/day** (Starter 0.5h → Business 2h). Aggregate CPU is fine, but resident model RAM and 9am concurrency are risks.
  - *Mitigation*: async worker + lightweight model (`buffalo_s`/MobileFaceNet) keeps RAM and per-request cost low. With tiered retention (verified 7 days, flagged 30 days), **storage is still not a plan driver** (~350 MB, not 3 GB). Run the trial on the **FC free trial ($0)**; if it converts, **Professional ($10/mo)** is the practical floor — set by erpnext's DB footprint (0.5 GB), not by selfies. Reserve a dedicated server only if/when it scales to full daily use by all 120.
- **Dependency Risk — in-app model on FC**: `onnxruntime` (pip) and APT deps (`libgl1`, `libglib2.0-0`) are installable on FC via pyproject `[deploy.dependencies.apt]`, but the model **binary** must be handled (download in an install/build hook rather than committing a large file to git).
  - *Fallback*: if in-app inference proves infeasible on the chosen plan, move inference to a small self-hosted **FastAPI + ONNX microservice** the Frappe worker calls over HTTPS (the same async job, different executor).
- **Product Risk — liveness spoofing**: on-device active-challenge can be bypassed by a determined attacker (video replay, client tampering).
  - *Mitigation*: HR approval backstop in M1; document server-side liveness / third-party Face Liveness as a hardening milestone.
- **Schedule Risk — net-new frontend test infra**: no JS test tooling exists today; Vitest + Playwright must be added from scratch.
  - *Mitigation*: run tests locally in M1 (CI wiring deferred, per decision); add the CI workflow as a fast-follow.

### Cost Posture (prototype going to a free trial; no guaranteed sale)
Goal: keep operational cost ~**$0 during the trial** and minimal if it converts.
- **Compute model**: in-app open-source ONNX = **no per-match cost** (vs. ~$0.001/image for AWS/Azure). This was already the chosen path and is the cost-minimal one.
- **Storage**: tiered retention (verified 7 days, flagged 30 days) → ~350 MB of selfies at peak. Storage is effectively free and does not dictate the plan.
- **Hosting during the trial**: use the **Frappe Cloud free trial** (and the $10 signup credit) → **$0** while demoing.
- **If it converts**: **Professional shared ($10/mo)** is the realistic floor (driven by erpnext's ~0.5 GB DB, not by this feature). Move to a dedicated server only at real scale.
- **Cheaper-at-scale alternative**: self-host `frappe_docker` on a small VPS (e.g. Hetzner ~€4/mo) — guarantees RAM for the model and avoids per-site FC pricing, at the cost of self-managed ops. Documented as the fallback, not the default.
- **No standing third-party services, no GPU, no extra microservice** unless in-app inference proves infeasible on the chosen plan (then the FastAPI+ONNX fallback can run on the same cheap VPS).

---

## Acceptance Criteria

### Functional Acceptance
- [ ] With `enable_face_recognition` on, a check-in from the PWA captures a selfie after a passed liveness challenge and creates an `Employee Checkin` with `face_verification_status="Pending"` and `skip_auto_attendance=1`.
- [ ] A confident match (score ≥ threshold, liveness passed) asynchronously sets status `Verified` and `skip_auto_attendance=0`, and the next auto-attendance run marks `Attendance`.
- [ ] A low-confidence match (or missing `Employee.image`, no face, multiple faces) sets status `Pending Approval` with the correct `face_verification_reason` and does **not** mark attendance.
- [ ] HR can approve a `Pending Approval` check-in (→ `Approved`, attendance then marked) or reject it (→ `Rejected`, never marked).
- [ ] The existing geofence still hard-blocks out-of-radius check-ins when geolocation tracking is enabled.
- [ ] `Verified` selfies are auto-purged after 7 days and `Pending Approval`/`Rejected` selfies after 30 days; embeddings/scores remain.
- [ ] With `enable_face_recognition` off, check-in behaves exactly as today (no regression).

### Quality Standards
- [ ] Code Quality: passes `ruff` lint+format and `prettier` (frontend/ excluded per repo config); whitelisted methods are type-annotated; no `frappe.db.commit()`/`truncate()` or `tearDown` overrides in tests (semgrep rules).
- [ ] Test Coverage: backend unit + integration for the new hook/endpoints/purge job (matcher mocked); Vitest component tests for the capture flow (camera mocked); Playwright e2e (fake camera + geolocation) for happy + pending-approval paths — all runnable locally.
- [ ] Performance: check-in request returns < ~1s; worker match resolves < ~3s under single-user conditions.
- [ ] Security Review: server is the matching authority; selfies stored private; feature gated; permissions enforced on approve/reject.

### User Acceptance
- [ ] UX: clear liveness prompts, capture feedback, "verifying…" then live status update; graceful camera-denied and failure messaging.
- [ ] Documentation: README/feature doc covering setup (`Employee.image` requirement, HR Settings flags), the HR approval workflow, and the FC deployment steps.

---

## Execution Phases

### Milestone 1 — Build the feature

#### Phase 1: Preparation & technical validation
**Goal**: de-risk the model and the data model before wiring UI.
- [ ] Choose + obtain the ONNX model (`buffalo_s` or MobileFaceNet ArcFace); write a throwaway script to embed two photos and confirm cosine separation; set the initial threshold.
- [ ] Add `onnxruntime` (+ image lib) to the fork's `pyproject.toml`; decide model-file delivery (download-on-install hook vs. committed).
- [ ] Add custom-field patches (`Employee`, `HR Settings`) and doctype fields (`Employee Checkin`); `bench migrate` locally.
- **Deliverables**: working local embedding/match function + migrated schema. **Time**: ~2–3 days.

#### Phase 2: Core backend
**Goal**: server-side capture intake, async match, soft enforcement.
- [ ] `hrms/api/face.py`: `create_checkin_with_face`, `approve_checkin`, `reject_checkin` (type-annotated, permission-checked).
- [ ] `face_verification.py`: model cache, reference-embedding compute/cache (+ source-hash recompute), cosine match, enqueued `verify_checkin_face` worker job, status/`skip_auto_attendance` transitions, HR notification.
- [ ] Retention purge job + `scheduler_events` entry; feature gate in `get_hr_settings`.
- **Deliverables**: full backend flow exercisable via API. **Time**: ~3–5 days.

#### Phase 3: PWA capture + liveness
**Goal**: camera + active-liveness in the check-in modal.
- [ ] Add `@mediapipe/tasks-vision`; build the liveness challenge (blink / head-turn) and single-frame capture in `CheckInPanel.vue`.
- [ ] Swap the insert for a `createResource` call to `create_checkin_with_face`; wire live status via the existing socket subscription; handle camera-denied/failure UX.
- [ ] HR review surface (filtered list + approve/reject) — desk list view is sufficient for M1.
- **Deliverables**: end-to-end working prototype on local bench. **Time**: ~4–6 days.

#### Phase 4: Testing (local; no CI yet)
**Goal**: the full test pyramid, run locally.
- [ ] Backend unit (`test_face_verification.py`): mock the matcher (like geofence distance mocking); test threshold pass/fail → status, missing-image path, purge job, endpoint permissions.
- [ ] Backend integration: verified → attendance; pending → not marked until approval; approval flips the gate and the scheduler marks it.
- [ ] Frontend: add Vitest + `@vue/test-utils` + jsdom; component tests mocking `getUserMedia`/MediaPipe and asserting payload + endpoint call + error/toast.
- [ ] E2e: add Playwright with Chromium fake-camera (`--use-file-for-fake-video-capture=face.y4m`) + `context.setGeolocation`; happy path + non-matching-face pending-approval path; committed sample image/`.y4m` + reference embedding fixtures.
- **Deliverables**: green local test suite across all layers. **Time**: ~4–6 days.

### Milestone 2 — Deploy on Frappe Cloud

#### Phase 5: Frappe Cloud deployment
**Goal**: run the fork in production on FC.
- [ ] Push the fork to GitHub; connect via the FC GitHub App; create a bench/release group with `frappe` + `erpnext` + the fork.
- [ ] Ensure `pyproject.toml` advertises the frappe version and declares pip + APT deps; confirm the model file is fetched during deploy; `bench build` produces the PWA.
- [ ] **Plan choice (from research + cost posture)**: run the trial on the **FC free trial ($0)**; validate that the shared trial site can hold the model in RAM under a check-in burst. If it converts, move to **Professional ($10/mo shared)** (floor set by erpnext's DB, not selfies). Keep the dedicated server / cheap-VPS + microservice fallback documented for scale or if the trial site can't run the model.
- [ ] Create a site, `install-app`, run `bench migrate` (applies the custom-field patches), set HR Settings flags, smoke-test a real check-in on a phone over HTTPS.
- [ ] (Fast-follow) Add the CI workflow (not gated by the `.vue`/`.js` `paths-ignore`) to run the test suite on PRs.
- **Deliverables**: live, verified deployment + go-live checklist. **Time**: ~2–4 days.

---

**Document Version**: 1.1
**Created**: 2026-06-28
**Revised**: 2026-06-28 — cost-minimization pass for the free-trial prototype (tiered selfie retention: verified 7 days / flagged 30 days; FC free trial → Professional $10 floor).
**Clarification Rounds**: 2 (8 questions) + codebase analysis (4 areas) + Frappe Cloud compute research
**Quality Score**: 92/100
