# Face-Recognition Attendance — Blackbox E2E Suite

These tests treat the running HRMS site as a **black box**. They talk to it only
over HTTP (`/api/method`, `/api/resource`) and assert only on **publicly
readable data** (`Employee Checkin`, `Attendance`, `Salary Slip`). No imports
from `frappe`/`hrms`; nothing runs in-process.

They are the **e2e layer of Phase 4** in
`docs/prds/face-recognition-attendance-v1.0-prd.md`. The scenario catalog there
maps 1:1 to the test IDs here (HP / SE / GATE / GEO / SEC / LIFE / ASYNC / REG).

## Why a test-control surface is required

Driving Frappe's **async worker**, the **auto-attendance scheduler**, and the
**clock** (for retention) from outside is not possible with the public API alone.
So the suite depends on a small module **`hrms/api/test_support.py`** that is
**hard-disabled in production** (only callable when `frappe.conf.developer_mode`
or a `allow_tests`/`face_test_mode` site flag is set, and only by a System
Manager). It exposes *control*, never assertions:

| Method | Purpose |
| --- | --- |
| `ping()` | Liveness probe; suite skips if absent. |
| `seed_employee(prefix, image_variant="face", geo=False, shift=None)` | Create a User+Employee+Shift Assignment+`Employee.image`, return `{employee, user, api_key, api_secret, shift_type, company, date, shift_lat, shift_lon}`. |
| `set_hr_settings(**flags)` / `set_payroll_settings(**flags)` | Toggle feature flag, threshold, retention days, `payroll_based_on`, half-day fraction. |
| `set_employee_image(employee, variant)` | Swap the reference photo (`face`/`nomatch`/`noface`/`multiface`/`none`). |
| `bump_model_version()` | Simulate a model upgrade (forces embedding recompute). |
| `force_face_result(checkin, score, reason, simulate_error)` | Stage what the model *would* return for the next verification run (inject mode). |
| `run_face_verification_now(checkin)` | Run the enqueued `verify_checkin_face` job synchronously (incl. the release gate). |
| `run_auto_attendance_now()` | Advance `last_sync_of_checkin` past the test logs and run `process_auto_attendance_for_all_shifts`. |
| `run_retention_purge(as_of)` / `run_erasure_for(employee)` / `run_stuck_pending_sweeper(threshold_minutes)` | Run the scheduled maintenance jobs on demand. |
| `backdate_checkin(checkin, days)` | Age a check-in so retention windows can be tested without waiting. |
| `make_salary_slip(employee, start_date, end_date)` | Build + return `{payment_days, absent_days, gross_pay}` (sets up a minimal salary structure). |
| `reset_face_test_data(prefix)` | Delete everything tagged with a run/employee prefix. |

`force_face_result` stubs **only inference** — the status transitions, shift-day
release gate, correction path, permissions, and retention all execute for real.

## Determinism modes (`HRMS_E2E_MATCH_MODE`)

- **`inject`** (default): inference is stubbed via `force_face_result`; fast and
  deterministic. Used for the full matrix.
- **`images`**: real fixture selfies go through the real ONNX model. Put
  `match.jpg` (matches the seeded `Employee.image`), `nomatch.jpg`, `noface.jpg`,
  `multiface.jpg` in `tests/e2e/fixtures/`. Use for the golden-path subset
  (HP/SE). `score` args are ignored in this mode.

## Running

```sh
pip install pytest requests

export HRMS_E2E_URL="http://mysite.localhost:8000"
export HRMS_E2E_API_KEY="<system-manager-api-key>"
export HRMS_E2E_API_SECRET="<system-manager-api-secret>"
export HRMS_E2E_MATCH_MODE="inject"      # or images
# enable the guarded control surface on the target site first:
#   bench --site mysite.localhost set-config developer_mode 1
#   bench --site mysite.localhost set-config allow_tests true

cd tests/e2e
pytest -v
pytest -v -k GATE          # just the release-gate matrix
```

The suite **skips** (does not fail) when credentials or `hrms.api.test_support`
are unavailable, so a bare `pytest` on a dev box without a wired site is safe.

> Run against a disposable test site only — `seed_employee`/`reset_face_test_data`
> create and delete data. Never point this at production (and the control surface
> refuses to load there anyway).
