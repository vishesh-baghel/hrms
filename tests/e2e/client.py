"""Blackbox HTTP client for the running HRMS site.

`FrappeClient` is a thin wrapper over Frappe's REST surface:
  - /api/method/<dotted.path>   -> whitelisted methods
  - /api/resource/<DocType>     -> document CRUD

`HrmsE2E` is a domain facade: feature endpoints (the app under test), the
guarded test-control surface, and readback helpers used for assertions. The
test-control methods map 1:1 to `hrms.api.test_support.*` (dev/test-only).
"""

from __future__ import annotations

import json
from typing import Any

import requests


class FrappeAPIError(RuntimeError):
    """Raised on any 4xx/5xx. `.status_code` distinguishes PermissionError (403)
    from a validation throw (417) etc.; `.message` carries the server message."""

    def __init__(self, status_code: int, payload: Any):
        self.status_code = status_code
        self.payload = payload
        self.message = ""
        if isinstance(payload, dict):
            self.message = str(
                payload.get("exception")
                or payload.get("_server_messages")
                or payload.get("message")
                or payload
            )
        super().__init__(f"HTTP {status_code}: {self.message or payload}")


class FrappeClient:
    def __init__(self, base_url: str, api_key: str, api_secret: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"token {api_key}:{api_secret}",
                "Accept": "application/json",
            }
        )

    def _unwrap(self, resp: requests.Response) -> Any:
        try:
            data = resp.json()
        except ValueError:
            data = {"_raw": resp.text}
        if resp.status_code >= 400:
            raise FrappeAPIError(resp.status_code, data)
        if isinstance(data, dict):
            return data.get("message", data.get("data", data))
        return data

    def call(self, method: str, **params) -> Any:
        resp = self.session.post(
            f"{self.base_url}/api/method/{method}", json=params, timeout=self.timeout
        )
        return self._unwrap(resp)

    def get_doc(self, doctype: str, name: str) -> dict:
        resp = self.session.get(
            f"{self.base_url}/api/resource/{doctype}/{name}", timeout=self.timeout
        )
        return self._unwrap(resp)

    def get_list(self, doctype: str, filters=None, fields=None, limit: int = 20) -> list[dict]:
        params: dict[str, Any] = {"limit_page_length": limit}
        if filters:
            params["filters"] = json.dumps(filters)
        if fields:
            params["fields"] = json.dumps(fields)
        resp = self.session.get(
            f"{self.base_url}/api/resource/{doctype}", params=params, timeout=self.timeout
        )
        return self._unwrap(resp)

    def set_value(self, doctype: str, name: str, values: dict) -> dict:
        resp = self.session.put(
            f"{self.base_url}/api/resource/{doctype}/{name}", json=values, timeout=self.timeout
        )
        return self._unwrap(resp)


class HrmsE2E:
    """Domain facade. Construct once for the System Manager; use `as_user` to get a
    facade authenticated as a seeded employee for permission-sensitive calls."""

    TS = "hrms.api.test_support."

    def __init__(self, client: FrappeClient):
        self.client = client

    def as_user(self, api_key: str, api_secret: str) -> "HrmsE2E":
        return HrmsE2E(FrappeClient(self.client.base_url, api_key, api_secret))

    # --- feature API (the app under test) -------------------------------------
    def create_checkin_with_face(
        self,
        employee: str,
        log_type: str,
        time: str,
        image_b64: str = "",
        liveness_passed: bool = True,
        liveness_meta: dict | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> dict:
        return self.client.call(
            "hrms.api.face.create_checkin_with_face",
            employee=employee,
            log_type=log_type,
            time=time,
            latitude=latitude,
            longitude=longitude,
            image_b64=image_b64,
            liveness_passed=1 if liveness_passed else 0,
            liveness_meta=liveness_meta or {},
        )

    def approve_checkin(self, name: str) -> dict:
        return self.client.call("hrms.api.face.approve_checkin", name=name)

    def reject_checkin(self, name: str, reason: str | None = None) -> dict:
        return self.client.call("hrms.api.face.reject_checkin", name=name, reason=reason)

    # --- test-control surface (hrms.api.test_support.*, dev/test only) --------
    def ping_test_support(self):
        return self.client.call(self.TS + "ping")

    def seed_employee(self, **opts) -> dict:
        return self.client.call(self.TS + "seed_employee", **opts)

    def set_hr_settings(self, **flags):
        return self.client.call(self.TS + "set_hr_settings", **flags)

    def set_payroll_settings(self, **flags):
        return self.client.call(self.TS + "set_payroll_settings", **flags)

    def set_employee_image(self, employee: str, variant: str):
        return self.client.call(self.TS + "set_employee_image", employee=employee, variant=variant)

    def bump_model_version(self):
        return self.client.call(self.TS + "bump_model_version")

    def force_face_result(self, checkin, score=None, reason=None, simulate_error=False):
        """Stage what the model *would* return for the next verification run."""
        return self.client.call(
            self.TS + "force_face_result",
            checkin=checkin,
            score=score,
            reason=reason,
            simulate_error=1 if simulate_error else 0,
        )

    def run_verification(self, checkin):
        """Run the enqueued verify_checkin_face job synchronously (incl. release gate)."""
        return self.client.call(self.TS + "run_face_verification_now", checkin=checkin)

    def run_auto_attendance(self):
        """Advance last_sync past the test check-ins and run the auto-attendance job."""
        return self.client.call(self.TS + "run_auto_attendance_now")

    def run_retention_purge(self, as_of=None):
        return self.client.call(self.TS + "run_retention_purge", as_of=as_of)

    def run_erasure_for(self, employee):
        return self.client.call(self.TS + "run_erasure_for", employee=employee)

    def run_stuck_pending_sweeper(self, threshold_minutes=0):
        return self.client.call(
            self.TS + "run_stuck_pending_sweeper", threshold_minutes=threshold_minutes
        )

    def backdate_checkin(self, checkin, days: int):
        return self.client.call(self.TS + "backdate_checkin", checkin=checkin, days=days)

    def make_salary_slip(self, employee, start_date, end_date) -> dict:
        return self.client.call(
            self.TS + "make_salary_slip", employee=employee, start_date=start_date, end_date=end_date
        )

    def reset(self, prefix: str):
        return self.client.call(self.TS + "reset_face_test_data", prefix=prefix)

    # --- readback (blackbox assertions only on public data) -------------------
    def get_checkin(self, name: str) -> dict:
        return self.client.get_doc("Employee Checkin", name)

    def get_employee(self, name: str) -> dict:
        return self.client.get_doc("Employee", name)

    def get_attendance(self, employee: str, date: str) -> dict | None:
        rows = self.client.get_list(
            "Attendance",
            filters={"employee": employee, "attendance_date": date, "docstatus": ["<", 2]},
            fields=[
                "name",
                "status",
                "working_hours",
                "half_day",
                "late_entry",
                "early_exit",
                "in_time",
                "out_time",
                "docstatus",
            ],
            limit=5,
        )
        return rows[0] if rows else None

    def get_selfie_files(self, checkin: str) -> list[dict]:
        return self.client.get_list(
            "File",
            filters={"attached_to_doctype": "Employee Checkin", "attached_to_name": checkin},
            fields=["name", "is_private", "file_url"],
            limit=10,
        )
