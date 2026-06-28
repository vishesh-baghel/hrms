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
  1. PWA captures a fresh selfie at check-in and runs an **on-device active-liveness challenge** (blink / turn head) before capture. (Note: in M1 this is a **UX deterrent against casual buddy-punching, not a security control** — see Security / Trust boundary.)
  2. The selfie + check-in is sent to the server; the **server computes a face embedding and matches it** against the employee's reference face. The server is the matching authority.
  3. The **reference face is the existing `Employee.image`** (HR already uploads employee photos) — **no enrollment UI is built** in M1.
  4. Match runs **asynchronously in a background worker**; the check-in is created immediately as `Pending`.
  5. **Soft enforcement**: on a confident match the check-in becomes `Verified` and flows to attendance normally; on low confidence it becomes `Pending Approval` and is routed to HR, counting as attendance only after **manual HR approval**. Attendance is released at **shift-day granularity** (see Technical Approach → "Attendance release gate") — a day is never marked until all of its check-ins are resolved.
  6. Captured selfies are kept on a **short, tiered window**: **Verified** check-in selfies are kept **7 days** (enough to investigate a dispute); `Pending Approval`/`Rejected` selfies are kept **30 days** (HR may still need them); both are then auto-purged. Embeddings of a departed employee are erased on exit. (Cost- and privacy-minimizing — see Cost Posture & Privacy.)
- **Feature Boundaries — explicitly NOT in M1**:
  - No self-enrollment flow (reuse `Employee.image`).
  - No hard blocking of check-ins (always soft / pending-approval).
  - No third-party liveness/face APIs (server-side open-source ONNX model only).
  - No server-side liveness (client liveness is advisory; server-side / third-party liveness is a hardening milestone).
  - No changes to the existing geofencing behavior (it stays a hard gate, as today).
  - No changes to working-hours / half-day / late-entry / early-exit thresholds or to payroll/salary calculation — the feature only gates *which* check-ins are trusted; the existing scheduler derives status (incl. Half Day on early checkout) and payroll derives salary.
  - No new CI workflow for the test suite (tests are written and run **locally** in M1; CI wiring is deferred).
- **User Scenarios**:
  - *Happy path*: Employee opens PWA → taps Check In → camera opens → app prompts "blink" → captures frame → submits → "Check-in recorded, verifying…" → seconds later the status flips to Verified (live via the existing socket subscription) → once the shift-day's logs are all resolved, attendance is marked on the next scheduler run.
  - *Low-confidence path*: Match score below threshold (bad lighting, appearance change, or no `Employee.image`) → check-in stays `Pending Approval` → HR sees it with the photo in a batch review surface → HR approves → it counts (released with the rest of the day); or HR rejects → it never counts.

### Detailed Requirements
- **Input/Output**:
  - *Client → server (new endpoint)*: `employee`, `log_type` (IN/OUT), `time`, `latitude`, `longitude`, `image_b64` (captured JPEG), `liveness_passed` (bool), `liveness_meta` (which challenge, timestamps).
  - *Server → client*: the created `Employee Checkin` name + initial status `Pending`. Final status (`Verified` / `Pending Approval`) is delivered asynchronously and surfaced in the PWA via the existing `Employee Checkin` socket `list_update` subscription (`CheckInPanel.vue:195-200` sets it up, `:203-206` tears it down). Confirmed: that handler calls `checkins.reload()` on **any** `list_update` for the doctype, and Frappe fires `list_update` on updates (not just inserts), so the async status flip reaches the PWA with no new realtime plumbing.
- **User Interaction (client flow)**: open modal → start camera (`getUserMedia`) → run active-liveness challenge (MediaPipe FaceLandmarker: blink via eye-blink blendshapes, head turn via yaw from the facial transform matrix) → on success capture a single frame to `<canvas>` → confirm → POST to the new endpoint → toast + live status update.
- **Data Requirements & validation**:
  - Match decision: cosine similarity of L2-normalized embeddings `≥ threshold` (**placeholder 0.5, to be replaced by a Phase-1 ROC sweep** — see Constraints → Threshold) **AND** `liveness_passed = true` → `Verified`; else → `Pending Approval`.
  - If the employee has no usable `Employee.image` → cannot compute a reference embedding → `Pending Approval` with reason `no_reference_image` / `reference_no_face` / `reference_multiple_faces`.
  - Geofence (existing) still runs synchronously at check-in creation and still hard-throws `CheckinRadiusExceededError` when enabled and out of radius.
- **Edge Cases**:
  - No face detected / multiple faces in the captured frame → `Pending Approval` with the specific reason (`no_face` / `multiple_faces`).
  - Reference `Employee.image` undetectable or multi-face → `Pending Approval` with `reference_no_face` / `reference_multiple_faces`.
  - Camera permission denied or `getUserMedia` unavailable → block submission client-side with a clear message (cannot check in without a frame).
  - Background job fails or model errors → check-in remains `Pending` with `skip_auto_attendance=1` (fail-safe: never auto-marks attendance for an unverified check-in). A **stuck-`Pending` sweeper** re-enqueues / flags check-ins still `Pending` beyond N minutes.
  - Check-in rush concurrency (many simultaneous matches) → handled by the async worker queue, not the web request.
  - `Employee.image` changed since last embed → reference embedding is recomputed (detected via a stored source hash). Model upgrade since last embed → recomputed (detected via a stored model-version stamp).
  - **Partial-day verification** (one of a day's check-ins still `Pending`/`Pending Approval` while another is `Verified`) → the day is **held**, not marked, until all logs resolve (see Attendance release gate). This is the primary, by-design flow, not an edge case.

---

## Design Decisions

### Technical Approach

**Where everything lives (decided):** the whole feature is built **in the hrms fork**. The backend alone could be a sibling app, but the face-capture UI must live in `frontend/src/components/CheckInPanel.vue`, and the PWA is a single compiled Vite bundle baked into `hrms/public` + `hrms/www` with no plugin/slot system — a sibling app cannot inject UI into it. Since the team works only in the fork, all code (backend + PWA) goes in the fork.

**Asynchronous, worker-based matching (decided):** the heavy ONNX inference runs in an **RQ background worker**, not the web request. This (a) keeps web workers light enough for Frappe Cloud shared plans, (b) removes 1–3s of latency from the check-in tap, and (c) maps cleanly onto the soft-enforcement model (create immediately, verify later). The existing socket subscription delivers the resolved status to the PWA with no new realtime plumbing.

**Attendance release gate (decided — "hold-day + correct"):** This is the crux of the design and **does require custom logic** (it is *not* a free reuse of the existing field). Frappe's auto-attendance does **not** consume check-ins individually — it pairs **first-IN + last-OUT per shift-day** (`employee_checkin.py:418-429`) from the set of logs where `skip_auto_attendance = 0` AND `attendance is not set` (`shift_type.py:256`). The per-checkin `skip` flag is read as *"this log does not exist,"* not *"this log is pending."* So flipping `skip` per-checkin on individual verification **breaks the IN/OUT pair** whenever one log is still pending: the job marks the day **Absent with `out_time=None`**, links the IN, and a later HR approval of the OUT then hits a duplicate-Attendance constraint that `handle_attendance_exception` (`employee_checkin.py:461-465`) silently swallows by re-setting `skip=1` — leaving the employee wrongly Absent with no recovery. The free-gate approach is therefore rejected.

Instead:
1. A check-in is created with `face_verification_status="Pending"` and `skip_auto_attendance=1`.
2. The worker resolves it to `Verified` or `Pending Approval`; HR moves `Pending Approval` → `Approved`/`Rejected`. These are **per-checkin** states.
3. **Release happens at shift-day granularity.** A small helper `resolve_shift_day(checkin)` runs after each worker verification **and** after each HR approve/reject. It looks at *all* check-ins for that `(employee, shift, shift-day)` grouping (the same grouping the scheduler uses). If **every** log is terminal (`Verified`/`Approved`/`Rejected`), it flips `skip_auto_attendance=0` on the **survivors** (`Verified`/`Approved`) and leaves `Rejected` logs skipped. The scheduler then only ever sees fully-resolved survivor sets and pairs them correctly — the partial-day failure cannot occur on the normal path.
4. **Correction path** (the "+correct" backstop for residual races — e.g. HR reverses a decision, or a late approval arrives after the day was already marked): if Attendance already exists for that employee+date, `resolve_shift_day` **cancels + deletes (or amends) the existing Attendance**, clears the `attendance` link on its check-ins, and re-runs the release so the next scheduler pass re-marks from the corrected survivor set.
5. A day with any log still `Pending`/`Pending Approval` is **held** (never marked) until it resolves — which is exactly the intended soft-enforcement behavior (pending ≠ counted).

This changes *when/how the gate is flipped* and adds a correction routine; it does **not** modify the scheduler/auto-attendance job itself.

**Working-hours status (Present / Half Day / Absent) and salary are unchanged behavior.** Once the gate releases a day's verified IN/OUT pair, the existing scheduler computes `total_working_hours` from first-IN/last-OUT and assigns status by the Shift Type thresholds (`< working_hours_threshold_for_absent` → Absent; else `< working_hours_threshold_for_half_day` → Half Day; else Present — `shift_type.py:291-298`). So an **early checkout** naturally yields fewer hours → **Half Day**, and payroll then reduces payment days by `daily_wages_fraction_for_half_day` (default 0.5 — `salary_slip.py:629-634`) with **no changes in this feature**. The feature only decides *which logs are trusted*; the half-day and salary math is entirely existing behavior. Three consequences: (a) half-day-on-early-checkout requires the Shift Type to have `enable_auto_attendance` + both thresholds configured (existing config — a precondition, not new work); (b) if a checkout is **Rejected** by face verification (deemed not the employee), the day has no trusted OUT → lone IN computes 0 hours → **Absent**, not Half Day (deliberate; HR can manually amend); (c) the correction path re-runs this same computation, so a later approval/reversal flips Half Day ↔ Present ↔ Absent and re-derives salary automatically.

**End-to-end flow:**
1. PWA captures selfie + runs liveness, calls new endpoint `hrms.api.face.create_checkin_with_face(...)`.
2. Endpoint creates the `Employee Checkin` (runs existing `validate()` at `employee_checkin.py:54-60` → `fetch_shift` → `set_geolocation` → `validate_distance_from_shift_location()`, which hard-throws `CheckinRadiusExceededError` at `employee_checkin.py:152-156`), sets `face_verification_status="Pending"` and `skip_auto_attendance=1`, stores the selfie as a **private** `File` (reusing `upload_base64_file`, `hrms/api/__init__.py:737-777`, which sets `is_private: 1`), then **enqueues** `verify_checkin_face(checkin_name)` and returns.
3. Worker `verify_checkin_face`: loads the model (cached per worker process), computes the selfie embedding, loads/computes the employee's reference embedding from `Employee.image`, cosine-compares.
   - Pass (`score ≥ threshold` and `liveness_passed`): set `face_verification_status="Verified"`, `face_match_score`, model-version + threshold stamps → call `resolve_shift_day(...)`.
   - Fail: set `face_verification_status="Pending Approval"` with reason, keep `skip_auto_attendance=1`, notify/surface to HR.
4. **HR review**: HR opens a **batch review surface** of `Pending Approval` check-ins (with the photo) and Approves (→ `Approved`) or Rejects (→ `Rejected`). Each action calls `resolve_shift_day(...)`, which releases the day's attendance once everything is resolved.

### Key Components
- **PWA**: extend `CheckInPanel.vue` — camera capture between the geolocation block (closes line 70) and the confirm button (line 72); start/stop the stream alongside `fetchLocation()` (`handleEmployeeCheckin`, lines 147-153) and on unmount (lines 203-206); replace the direct `createListResource(...).insert.submit(...)` (lines 158-165; resource created at line 98) with a `createResource` call to the new endpoint. Liveness via **`@mediapipe/tasks-vision`** FaceLandmarker (net-new dependency; **self-host** the WASM + landmarker model under `/assets` rather than Google's CDN — privacy + offline + no third-party runtime).
- **API**: new module `hrms/api/face.py` with whitelisted, **type-annotated** (required by `require_type_annotated_api_methods = True`, `hooks.py:379`) endpoints: `create_checkin_with_face(...)`, `approve_checkin(name)`, `reject_checkin(name)`, and a batch variant for HR. Input hardening: cap `image_b64` size, validate `log_type ∈ {IN, OUT}`, and rate-limit per employee (each call spawns a worker job + private File).
- **Inference**: `hrms/hr/doctype/employee_checkin/face_verification.py` — model load/cache, embedding, cosine match, the enqueued `verify_checkin_face` job, and `resolve_shift_day`. Library: **`onnxruntime`** (CPU). **Model (decided):** a **permissively-licensed** model — InsightFace `buffalo_*` is **non-commercial research only** and is excluded from anything shipped (may be used *only* for a throwaway Phase-1 accuracy benchmark). Default for the **shared FC plan**: a **lightweight permissive MobileFaceNet / ArcFace-small ONNX** (~5–15 MB, ~100–200 MB resident) — RAM, not last-fraction accuracy, is the binding constraint, and the HR backstop covers the gap. For the **dedicated-server / microservice path** (RAM guaranteed): **AuraFace** (commercial-OK ArcFace ResNet100). Verify the exact model license (SPDX) at its weights source during Phase 1. Image decode via `opencv-python-headless` or PIL.
- **Hook**: register the verification trigger. Preferred: enqueue from the new endpoint (explicit). Alternative: a `doc_events: {"Employee Checkin": {"after_insert": ...}}` in `hooks.py` (confirmed **no existing `doc_events` for Employee Checkin** — zero conflict).
- **Feature gate**: new `HR Settings` check `enable_face_recognition`, mirroring `allow_geolocation_tracking` (checked first in all new logic; surfaced in `get_hr_settings`, `hrms/api/__init__.py:90-96`).

### Data Storage (Data Model)
- **`Employee`** (custom fields, shipped via `create_custom_field` patch — the established pattern, e.g. `hrms/patches/v16_0/create_custom_field_for_employee_advance_in_employee_master.py`, registered under `[post_model_sync]` in `patches.txt`):
  - `face_reference_embedding` (Long Text / JSON) — cached embedding of `Employee.image`.
  - `face_reference_source_hash` (Data) — hash of the source image, to detect changes and recompute.
  - `face_embedding_model_version` (Data) — model id/version the cached embedding was computed with; mismatch forces recompute. **Without this, any model swap silently produces garbage cosine scores.**
- **`Employee Checkin`** (fields added directly to `employee_checkin.json` since hrms owns it):
  - `face_image` (Attach Image, private) — the captured selfie.
  - `face_match_score` (Float, precision 4).
  - `face_embedding_model_version` (Data) and `face_threshold_at_decision` (Float) — so a historical decision stays interpretable if the model/threshold later changes.
  - `liveness_passed` (Check) — client-asserted (see risks).
  - `face_liveness_meta` (Long Text / JSON) — the challenge + timestamps, for dispute forensics and liveness tuning (the endpoint already receives it).
  - `face_verification_status` (Select: `Pending`, `Verified`, `Pending Approval`, `Approved`, `Rejected`).
  - `face_verification_reason` (Small Text) — e.g. `no_reference_image`, `reference_no_face`, `reference_multiple_faces`, `no_face`, `multiple_faces`, `below_threshold`.
  - `face_reviewed_by` (Link → User), `face_reviewed_on` (Datetime).
- **`HR Settings`** (custom field): `enable_face_recognition` (Check), `face_match_threshold` (Float, **placeholder 0.5 pending Phase-1 sweep**), `face_verified_image_retention_days` (Int, default **7**), and `face_flagged_image_retention_days` (Int, default **30**).
- **Retention & erasure behavior** (cost/privacy minimizing — tiered by outcome): a single `daily` `scheduler_events` purge job deletes `face_image` Files by the check-in's status and age **and clears the now-dangling `face_image` field** on each affected check-in:
  - **Verified** selfies older than `face_verified_image_retention_days` (7) are purged.
  - `Pending Approval` / `Rejected` / reviewed selfies older than `face_flagged_image_retention_days` (30) are purged.
  - **On employee exit/inactive**: erase `face_reference_embedding` + any residual `face_image` Files (right to erasure under DPDP, independent of consent).
  - Scores / status / model-version / threshold stamps always remain.

### Interface Design (API)
- `POST hrms.api.face.create_checkin_with_face(employee: str, log_type: str, time: str, latitude: float | None, longitude: float | None, image_b64: str, liveness_passed: bool, liveness_meta: dict | None = None) -> dict` — returns `{name, face_verification_status}`. Permission: caller must map to `employee` via `get_current_employee()` (`hrms/api/__init__.py:81-85`) or hold write permission. Validates `log_type` and `image_b64` size; rate-limited.
- `POST hrms.api.face.approve_checkin(name: str) -> dict` / `reject_checkin(name: str, reason: str | None) -> dict` / a **batch** approve/reject endpoint — HR-only via `frappe.has_permission("Employee Checkin", "write", throw=True)`. Each calls `resolve_shift_day`.

### Constraints
- **Performance**: target end-to-end check-in tap → "recorded" < ~1s (async; no model in the request path); match resolution (worker) typically < ~2–3s single-user. Under a **rush-hour burst** the queue absorbs load — users see a longer "verifying…" but never wait synchronously. Liveness challenge on-device < ~5s of user interaction.
- **Threshold**: `0.5` is a **placeholder, not a tuned value**. Cosine thresholds for ArcFace-family models are model-specific and (for phone-selfie vs. HR-headshot pairs) usually calibrate **lower** than 0.5; a too-high default floods HR with false rejections. Phase 1 runs an **ROC/threshold sweep on real employee photos** and sets the default to hit the auto-verify target (see Success Metrics).
- **Compatibility**: PWA must be served over **HTTPS** in production (required for `getUserMedia`); Frappe Cloud provides TLS. `getUserMedia` works on `localhost` in dev.
- **Security / Trust boundary**: client liveness is **advisory only** — a tampered client can simply assert `liveness_passed=true`, so in M1 liveness adds **no real security**; the genuine controls are the **server-side face match** (the server recomputes the embedding from the submitted frame) + **HR manual approval**. A held-up photo/video of the target can still defeat the match; that is the documented spoofing risk. Anti-replay/device-binding and server-side liveness are future hardening.
- **Privacy (DPDP)**: **consent is obtained at employee onboarding and treated as granted** for this feature — no separate per-feature consent UI. One compliance check: confirm the onboarding consent text **explicitly covers biometric/face data processing for attendance** (DPDP requires specific, purpose-limited consent for sensitive data). Biometric data stays on the company's Frappe deployment; selfies are private Files purged on the short tiered window; embeddings persist only while the employee is active and are erased on exit. Confirm the **Frappe Cloud hosting region** and that FC acts as data processor under a DPA.
- **Scalability**: 120 employees → ~240 matches/day ≈ 0.07 CPU-hours/day aggregate (fits any FC plan). The binding constraints are RAM headroom and rush-hour concurrency, addressed by the async worker + lightweight model.

### Risk Assessment
- **Technical Risk — attendance release correctness**: the shift-day hold/release + correction logic is the most intricate new code. *Mitigation*: cover it with integration tests for every ordering (IN verifies first, OUT pending; HR approves after the day was marked; HR reverses a decision; rejected log excluded; only-IN day). This is explicitly in Phase 2/4 scope and is reflected in the time estimate.
- **Technical Risk — Frappe Cloud shared compute**: shared plans give **no guaranteed RAM** and limit **CPU-hours/day** (Starter 0.5h → Business 2h). Aggregate CPU is fine; resident model RAM and 9am concurrency are the risks. Also, "model cached per worker process" assumes long-lived RQ workers — FC shared workers are shared/recycled, so cold loads recur and a resident model can be OOM-killed mid-job (→ stuck `Pending`).
  - *Mitigation*: async worker + lightweight permissive model keeps RAM and per-request cost low; stuck-`Pending` sweeper recovers killed jobs. **Phase 5 must measure worker RSS + cold-load time under a check-in burst on the trial site** as a go/no-go. With tiered retention, storage is ~350 MB (not a plan driver). Run the trial on the **FC free trial ($0)**; if it converts, **Professional ($10/mo)** is the practical floor (set by erpnext's ~0.5 GB DB, not selfies). Reserve a dedicated server only if/when it scales to full daily use by all 120.
- **Dependency Risk — model license**: InsightFace `buffalo_*` pretrained weights are **non-commercial research only** (code is MIT; commercial weights require a paid InsightFace license). *Mitigation/decision*: ship a **permissively-licensed** model (lightweight MobileFaceNet/ArcFace-small on shared; AuraFace R100 on dedicated); verify SPDX in Phase 1; never ship buffalo.
- **Dependency Risk — in-app model on FC**: `onnxruntime` (pip) and APT deps (`libgl1`, `libglib2.0-0`) are installable via pyproject `[deploy.dependencies.apt]`, but the model **binary** must be delivered via a download-on-install/build hook (with a stable licensed URL + checksum + offline fallback) rather than committed to git.
  - *Fallback*: if in-app inference proves infeasible on the chosen plan, move inference to a small self-hosted **FastAPI + ONNX microservice** the Frappe worker calls over HTTPS (same async job, different executor) — and adopt AuraFace there.
- **Product Risk — `Employee.image` readiness**: auto-verify quality hinges entirely on the existing photos, many of which may be missing, stale, cropped, or non-face avatars — each routes straight to HR. *Mitigation*: ship an HR **pre-flight report** (which employees lack a face-detectable image) and require it green **before** enabling the flag for a cohort.
- **Product Risk — liveness spoofing**: on-device active-challenge can be bypassed (video replay, client tampering). *Mitigation*: HR approval backstop in M1; document server-side / third-party Face Liveness as a hardening milestone.
- **Schedule Risk — net-new frontend test infra**: no JS test tooling exists today; Vitest + Playwright must be added from scratch, and jsdom implements neither `getUserMedia`, `<canvas>`, WebGL, nor WASM, so MediaPipe must be mocked and headless-Chromium MediaPipe can be flaky. *Mitigation*: run tests locally in M1 (CI deferred, per decision); budget generously and add the CI workflow as a fast-follow.

### Cost Posture (prototype going to a free trial; no guaranteed sale)
Goal: keep operational cost ~**$0 during the trial** and minimal if it converts.
- **Compute model**: in-app open-source ONNX = **no per-match cost** (vs. ~$0.001/image for AWS/Azure). This was already the chosen path and is the cost-minimal one.
- **Model licensing cost**: $0 — permissive model chosen specifically to avoid InsightFace's commercial license fee.
- **Storage**: tiered retention (verified 7 days, flagged 30 days) → ~350 MB of selfies at peak. Storage is effectively free and does not dictate the plan.
- **Hosting during the trial**: use the **Frappe Cloud free trial** (and the $10 signup credit) → **$0** while demoing.
- **If it converts**: **Professional shared ($10/mo)** is the realistic floor (driven by erpnext's ~0.5 GB DB, not this feature). Move to a dedicated server only at real scale.
- **Cheaper-at-scale alternative**: self-host `frappe_docker` on a small VPS (e.g. Hetzner ~€4/mo) — guarantees RAM for the model and avoids per-site FC pricing, at the cost of self-managed ops. Documented as the fallback, not the default.
- **No standing third-party services, no GPU, no extra microservice** unless in-app inference proves infeasible on the chosen plan (then the FastAPI+ONNX fallback can run on the same cheap VPS).

---

## Success Metrics

The feature is only "successful" if it auto-verifies most check-ins without drowning HR. Targets to validate in the trial (calibrated by the Phase-1 threshold sweep):
- **Auto-verify rate ≥ 90%** of check-ins (i.e. ≤ ~10% routed to HR) once `Employee.image` pre-flight is green.
- **HR review queue ≤ ~25/day** (≤ ~10% of ~240) — kept manageable by the batch approve/reject surface.
- **False-reject rate** (genuine employee → `Pending Approval`) measured against the labeled Phase-1 set; threshold chosen to minimize it at an acceptable false-accept rate.
- **Time-to-resolution**: Verified within seconds; HR-pending resolved within the HR SLA (define at rollout).
- **Zero wrongly-marked attendance** from partial-day races (the release-gate correctness guarantee).

---

## Acceptance Criteria

### Functional Acceptance
- [ ] With `enable_face_recognition` on, a check-in from the PWA captures a selfie after a passed liveness challenge and creates an `Employee Checkin` with `face_verification_status="Pending"` and `skip_auto_attendance=1`.
- [ ] A confident match (score ≥ threshold, liveness passed) asynchronously sets status `Verified` and stamps model-version + threshold + score.
- [ ] A low-confidence match (or missing/undetectable `Employee.image`, no face, multiple faces) sets status `Pending Approval` with the correct `face_verification_reason` and does **not** mark attendance.
- [ ] **Release gate**: a shift-day is marked **only after all its check-ins are resolved**; the survivor (Verified/Approved) IN/OUT pair is marked with correct working hours. A day with any `Pending`/`Pending Approval` log is held.
- [ ] **Correction path**: a late HR approval (or a reversed decision) after a day was already processed cancels/re-marks the Attendance correctly — no wrongly-stuck `Absent`, no duplicate-Attendance error.
- [ ] **Early checkout**: a day with a verified IN and a verified early OUT is marked **Half Day** by the existing Shift Type thresholds (not special-cased here), and payroll computes it at `daily_wages_fraction_for_half_day` with no payroll changes. A **Rejected** OUT yields **Absent** (lone IN, 0 hours), amendable by HR.
- [ ] HR can approve a `Pending Approval` check-in (→ `Approved`) or reject it (→ `Rejected`) **individually and in batch**.
- [ ] The existing geofence still hard-blocks out-of-radius check-ins when geolocation tracking is enabled.
- [ ] `Verified` selfies are auto-purged after 7 days and `Pending Approval`/`Rejected` after 30 days (and the `face_image` field cleared); a departed employee's embedding is erased; scores/stamps remain.
- [ ] With `enable_face_recognition` off, check-in behaves exactly as today (no regression).

### Quality Standards
- [ ] Code Quality: passes `ruff` lint+format and `prettier` (frontend/ excluded per repo config); whitelisted methods are type-annotated; no `frappe.db.commit()`/`truncate()` or `tearDown` overrides in tests (semgrep rules).
- [ ] Test Coverage: backend unit + integration for the new endpoints, the matcher (mocked), the **release-gate ordering matrix**, the correction path, the stuck-`Pending` sweeper, and the purge/erasure jobs; Vitest component tests for the capture flow (camera/MediaPipe mocked); Playwright e2e (fake camera + geolocation) for happy + pending-approval paths — all runnable locally.
- [ ] Performance: check-in request returns < ~1s; worker match resolves < ~3s single-user; a **burst test** (e.g. 30 concurrent check-ins) holds without dropped jobs and within worker RAM.
- [ ] Security Review: server is the matching authority; selfies private; feature gated; permissions enforced on approve/reject; endpoint input validated + rate-limited.

### User Acceptance
- [ ] UX: clear liveness prompts, capture feedback, "verifying…" then live status update; graceful camera-denied and failure messaging.
- [ ] Documentation: README/feature doc covering setup (`Employee.image` requirement + pre-flight report, HR Settings flags), the HR batch-approval workflow, the onboarding-consent assumption, and the FC deployment steps.

---

## End-to-End Test Scenarios (blackbox)

The e2e layer drives the **running site from outside the app**, over its HTTP API, treating HRMS as a black box: the harness creates fixtures, submits check-ins / approvals, drives the worker + scheduler, and asserts **only on publicly readable data** (`Employee Checkin`, `Attendance`, `Salary Slip`) — never on internals. Implemented as **pytest** scripts in `tests/e2e/` (run guide + the test-support contract in `tests/e2e/README.md`).

**Harness design:**
- **Transport**: `requests` against `/api/method/...` (whitelisted endpoints) and `/api/resource/...` (doc CRUD); Frappe token auth (`Authorization: token key:secret`) per user (employee vs HR/admin).
- **Control surface (test-only, guarded)**: a new `hrms/api/test_support.py` of whitelisted helpers that **only load when `developer_mode`/`allow_tests` is set** (hard-disabled in production) and only for System Manager. They expose *control*, never assertions: `seed_employee`, `set_hr_settings`/`set_payroll_settings`, `force_face_result`, `run_face_verification_now`, `run_auto_attendance_now`, `run_retention_purge`, `run_erasure_for`, `run_stuck_pending_sweeper`, `backdate_checkin`, `make_salary_slip`, `reset_face_test_data`. This is the standard way to drive Frappe's async queue + scheduler + clock deterministically from outside; it is the only concession to pure blackbox purity, and only at the *control* level.
- **Match determinism — two modes**: `inject` stubs the cosine result via `force_face_result` (the release-gate/correction/permission/retention logic still runs for real) for the full matrix; `images` sends real fixture selfies through the real ONNX model for a faithful golden-path subset.

**Scenario catalog** (each row = one e2e test; IDs match the function names in `tests/e2e/test_face_attendance_e2e.py`):

*Happy paths*
| ID | Scenario | Expected |
| --- | --- | --- |
| HP-01 | Verified IN + verified OUT (full day) | `Present`, ~9h, attendance marked |
| HP-02 | Verified IN + verified **early** OUT (13:00) | `Half Day`, ~4h |
| HP-02b | Half-day vs full-day → Salary Slip | half-day `payment_days` is 0.5 lower |
| HP-03 | Feature flag **off** | normal check-in, no face fields, `Present` (no regression) |

*Soft enforcement — flagging reasons & HR review*
| ID | Scenario | Expected |
| --- | --- | --- |
| SE-01 | Below-threshold IN → held → HR approve | `Pending Approval (below_threshold)`; day held; after approve → `Present` |
| SE-02 | Below-threshold OUT → held → approve | day held until resolved → `Present` |
| SE-03 | HR **reject** a flagged log | `Rejected`, excluded; lone IN → `Absent` |
| SE-04 | No `Employee.image` | `Pending Approval (no_reference_image)` |
| SE-05 / SE-06 | Reference image no-face / multi-face | `reference_no_face` / `reference_multiple_faces` |
| SE-07 / SE-08 | Selfie no-face / multi-face | `no_face` / `multiple_faces` |
| SE-09 | Good match but `liveness_passed=false` | `Pending Approval (liveness_failed)` (Verified needs match **and** liveness) |

*Release gate & correction (the critical custom logic)*
| ID | Scenario | Expected |
| --- | --- | --- |
| GATE-01 | IN verified, OUT still `Pending` at scheduler run | day **HELD** (not Absent); after OUT resolves → `Present` |
| GATE-02 | IN verified, OUT `Pending Approval` at scheduler run | held until HR approves → `Present` |
| GATE-03 | Correction: late approval **after** day marked | half-day re-opens → recomputed `Present` |
| GATE-04 | Correction: HR **reverses** a decision after marking | `Present` → flips to `Absent` |
| GATE-05 | Only-IN day (no OUT) | `Absent` (0h) |
| GATE-06 | **Rejected** early OUT | `Absent`, **not** Half Day |
| GATE-07 | Multiple IN/OUT pairs, one pending | held until all resolve → first-IN/last-OUT → `Present` |
| GATE-08 | Both logs rejected | no attendance / `Absent` |

*Geofence (existing hard gate — must be untouched)*
| ID | Scenario | Expected |
| --- | --- | --- |
| GEO-01 | Out-of-radius with geo on | `CheckinRadiusExceededError`; no check-in, no orphan selfie |
| GEO-02 | In-radius | proceeds → `Pending` |

*Security & input validation*
| ID | Scenario | Expected |
| --- | --- | --- |
| SEC-01 | Employee A checks in **as** Employee B | `403 PermissionError` |
| SEC-02 | Non-HR approve/reject | `403` |
| SEC-03 | HR approve/reject | allowed |
| SEC-04 / SEC-05 | Oversized `image_b64` / invalid `log_type` | rejected (413/417/400) |
| SEC-06 | Per-employee rate limit exceeded | `429` |

*Lifecycle — caching, retention, erasure, sweeper*
| ID | Scenario | Expected |
| --- | --- | --- |
| LIFE-01 | Reference embedding cached then reused | source hash stable across check-ins |
| LIFE-02 / LIFE-03 | `Employee.image` changed / model version bumped | embedding recomputed |
| LIFE-04 | Tiered purge (verified >7d, flagged >30d) | selfie File + field cleared; status/score remain |
| LIFE-05 | Employee exit | embedding + residual images erased |
| LIFE-06 | Stuck-`Pending` sweeper | re-resolves a check-in left `Pending` |

*Async behavior & regression*
| ID | Scenario | Expected |
| --- | --- | --- |
| ASYNC-01 | `create_checkin_with_face` returns before verification | `Pending`, `skip_auto_attendance=1` |
| ASYNC-02 | Worker resolves | status flips to `Verified` |
| ASYNC-03 | Worker/model error | stays `Pending`, `skip=1` (fail-safe) |
| REG-01 | Flag off | no face fields populated |
| REG-02 | Flag off, geo on | geofence still enforced |

---

## Execution Phases

### Milestone 1 — Build the feature

#### Phase 1: Preparation & technical validation
**Goal**: de-risk the model, the threshold, and the data model before wiring UI.
- [ ] Choose + obtain a **permissively-licensed** ONNX model (verify SPDX at source); write a throwaway script to embed photos, confirm cosine separation, and run a **threshold sweep** on real employee photos to set the default and measure expected auto-verify / false-reject rates. (buffalo may be used here for benchmarking comparison only — never shipped.)
- [ ] Build the **`Employee.image` pre-flight report** (who lacks a face-detectable image).
- [ ] Add `onnxruntime` (+ image lib) to the fork's `pyproject.toml`; decide model-file delivery (download-on-install hook + checksum + offline fallback) — resolve once here since it spans M1↔M2.
- [ ] Add custom-field patches (`Employee` incl. model-version, `HR Settings`) and doctype fields (`Employee Checkin` incl. model-version/threshold/liveness-meta); `bench migrate` locally.
- **Deliverables**: working local embedding/match function + tuned threshold + migrated schema + pre-flight report. **Time**: ~3–4 days.

#### Phase 2: Core backend
**Goal**: server-side capture intake, async match, shift-day release gate, soft enforcement.
- [ ] `hrms/api/face.py`: `create_checkin_with_face`, `approve_checkin`, `reject_checkin`, batch variant (type-annotated, permission-checked, input-validated, rate-limited).
- [ ] `face_verification.py`: model cache, reference-embedding compute/cache (+ source-hash & model-version recompute), cosine match, enqueued `verify_checkin_face` worker job, **`resolve_shift_day` release + correction logic**, status transitions, HR surfacing.
- [ ] Retention purge + employee-exit erasure + stuck-`Pending` sweeper `scheduler_events` entries; feature gate in `get_hr_settings`.
- **Deliverables**: full backend flow + release gate exercisable via API. **Time**: ~5–7 days (release/correction logic is the cost driver).

#### Phase 3: PWA capture + liveness + HR review
**Goal**: camera + active-liveness in the check-in modal; HR batch review.
- [ ] Add `@mediapipe/tasks-vision` (self-hosted assets); build the liveness challenge (blink / head-turn) and single-frame capture in `CheckInPanel.vue`.
- [ ] Swap the insert for a `createResource` call to `create_checkin_with_face`; wire live status via the existing socket subscription; handle camera-denied/failure UX.
- [ ] HR **batch review surface** (filtered list + batch approve/reject) — a lightweight desk/SPA view; plain desk list is the fallback only if time-boxed.
- **Deliverables**: end-to-end working prototype on local bench. **Time**: ~5–7 days.

#### Phase 4: Testing (local; no CI yet)
**Goal**: the full test pyramid, run locally.
- [ ] Backend unit (`test_face_verification.py`): mock the matcher; threshold pass/fail → status, missing/undetectable-image paths, endpoint permissions + input validation, purge + erasure + sweeper.
- [ ] Backend integration: the **release-gate ordering matrix** (IN-first/OUT-pending, approve-after-marked, reversed decision, rejected-excluded, only-IN day, **early checkout → Half Day**, **rejected OUT → Absent**, correction flips Half Day↔Absent on reversal) → correct attendance, status, working hours & correction; burst/concurrency test.
- [ ] Frontend: add Vitest + `@vue/test-utils` + jsdom; component tests mocking `getUserMedia`/MediaPipe and asserting payload + endpoint call + error/toast.
- [ ] **Blackbox e2e (Python)**: build `hrms/api/test_support.py` (guarded control surface — `developer_mode`/`allow_tests` only, never production; contract in `tests/e2e/README.md`) and run the `tests/e2e/` pytest suite over HTTP, covering the full scenario catalog above (HP/SE/GATE/GEO/SEC/LIFE/ASYNC/REG).
- [ ] **UI e2e (Playwright)**: Chromium fake-camera (`--use-file-for-fake-video-capture=face.y4m`) + `context.setGeolocation`; happy + pending-approval paths through the actual PWA; committed sample image/`.y4m` + reference embedding fixtures.
- **Deliverables**: green local test suite across all layers. **Time**: ~5–7 days.

### Milestone 2 — Deploy on Frappe Cloud

#### Phase 5: Frappe Cloud deployment
**Goal**: run the fork in production on FC.
- [ ] Push the fork to GitHub; connect via the FC GitHub App; create a bench/release group with `frappe` + `erpnext` + the fork.
- [ ] Ensure `pyproject.toml` advertises the frappe version and declares pip + APT deps; confirm the model file is fetched during deploy; `bench build` produces the PWA (with self-hosted MediaPipe assets).
- [ ] **Plan choice**: run the trial on the **FC free trial ($0)**. **Measure worker RSS + model cold-load time under a check-in burst** as a go/no-go for in-app inference; if it fails, switch to the FastAPI+ONNX microservice (AuraFace) fallback. If it converts, move to **Professional ($10/mo shared)**.
- [ ] Confirm FC hosting region + DPA; verify onboarding consent text covers biometric data.
- [ ] Create a site, `install-app`, run `bench migrate` (applies the custom-field patches), set HR Settings flags, run the `Employee.image` pre-flight.
- [ ] **Attendance & payroll prerequisites** (verify on the site **before** enabling `enable_face_recognition` for a cohort — these are existing Frappe HR config, but the half-day/salary outcome depends entirely on them):
  - *Shift Type* (each one in use): `enable_auto_attendance` on; `process_attendance_after` and `last_sync_of_checkin` set; `working_hours_threshold_for_absent` **and** `working_hours_threshold_for_half_day` set with **half-day > absent** (if unset, Half Day / Absent never auto-mark); `working_hours_calculation_based_on` and `determine_check_in_and_check_out` chosen; optional `enable_early_exit_marking` + `early_exit_grace_period` if early exit should be flagged.
  - *Shift Assignment*: every participating employee has an active assignment so `fetch_shift` resolves at check-in — **no shift → the check-in is never processed into attendance** (so never gated/marked).
  - *Payroll Settings*: `payroll_based_on = "Attendance"` (otherwise a Half Day attendance won't reduce salary) and `daily_wages_fraction_for_half_day` set as intended (default 0.5).
  - *Geolocation* (if used): Shift Location + radius configured (existing geofence).
- [ ] Smoke-test on a phone over HTTPS: a normal check-in (→ Verified → marked), **an early checkout (→ Half Day)**, and a Salary Slip preview reflecting the 0.5-day deduction; plus a forced low-confidence case (→ Pending Approval → HR batch-approve → marked).
- [ ] (Fast-follow) Add the CI workflow (not gated by the `.vue`/`.js` `paths-ignore`) to run the test suite on PRs.
- **Deliverables**: live, verified deployment + go-live checklist. **Time**: ~2–4 days.

---

**Document Version**: 1.2
**Created**: 2026-06-28
**Revised**: 2026-06-28 — review pass. v1.2 changes: (1) **replaced the broken per-checkin `skip_auto_attendance` gate** with a shift-day hold+correction release gate (the per-checkin flag breaks IN/OUT pairing and wrongly marks Absent with no recovery — verified against `shift_type.py`/`employee_checkin.py`); (2) **switched the model** from non-commercial InsightFace buffalo to a permissively-licensed model (lightweight MobileFaceNet/ArcFace-small on shared, AuraFace R100 on dedicated); (3) added **model-version + threshold stamping** (prevents silent garbage on model swap); (4) made threshold 0.5 an explicit placeholder pending a Phase-1 ROC sweep, added a **Success Metrics** section and a **batch HR review** surface (low-flag target); (5) consent is taken at **onboarding** (no separate UI) + added **erasure on exit**; (6) added stuck-`Pending` sweeper, `Employee.image` pre-flight, input hardening, liveness-meta storage, reference-image edge reasons, self-hosted MediaPipe assets, burst test, and corrected all codebase line citations; (7) made explicit that **early checkout → Half Day → salary is existing scheduler+payroll behavior** the release gate preserves (not reimplemented), with rejected-OUT → Absent semantics.
**Clarification Rounds**: 2 (8 questions) + codebase analysis (4 areas) + Frappe Cloud compute research + review pass (4 decisions + codebase verification + model-license research)
**Quality Score**: 88/100 (v1.2 — core enforcement gap closed; remaining risk is empirical: model accuracy + flag rate, both validated in Phase 1)
