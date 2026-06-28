"""Shared config + helpers for the face-attendance blackbox e2e suite.

Everything here is environment-driven so the same scripts run against a local
bench site or a CI test site without code changes. No imports from `hrms` or
`frappe` — the app under test is a black box reached only over HTTP.
"""

from __future__ import annotations

import base64
import os

# --- target site + credentials -------------------------------------------------
URL = os.environ.get("HRMS_E2E_URL", "http://localhost:8000")
# System Manager API key/secret used for setup + control + readback assertions.
API_KEY = os.environ.get("HRMS_E2E_API_KEY")
API_SECRET = os.environ.get("HRMS_E2E_API_SECRET")

# inject  -> stub the ONNX inference via test_support.force_face_result (fast,
#            deterministic; the release-gate/permission/retention logic still runs).
# images  -> send real fixture selfies through the real model (faithful golden path).
MATCH_MODE = os.environ.get("HRMS_E2E_MATCH_MODE", "inject")

FIXTURES = os.environ.get(
    "HRMS_E2E_FIXTURES", os.path.join(os.path.dirname(__file__), "fixtures")
)

# --- seeded shift contract (see hrms.api.test_support.seed_employee defaults) ---
# A 09:00-18:00 shift with auto-attendance on and these thresholds:
SHIFT_IN = "09:00"
SHIFT_OUT = "18:00"
HALF_DAY_THRESHOLD_HOURS = 5  # < 5h worked  -> Half Day
ABSENT_THRESHOLD_HOURS = 2  # < 2h worked  -> Absent
# 09:00-18:00 = 9h -> Present ; 09:00-13:00 = 4h -> Half Day ; lone IN = 0h -> Absent

# inject-mode cosine scores either side of the 0.5 default threshold:
SCORE_PASS = 0.92
SCORE_FAIL = 0.20

_IMAGE_FILES = {
    "face": "match.jpg",  # matches the seeded Employee.image
    "nomatch": "nomatch.jpg",  # a real face that is NOT the employee
    "noface": "noface.jpg",  # no detectable face
    "multiface": "multiface.jpg",  # more than one face
}


def img(variant: str = "face") -> str:
    """Base64 selfie payload for a scenario, per match mode.

    In `inject` mode the bytes are irrelevant (inference is stubbed), so we send a
    tiny deterministic placeholder. In `images` mode we send the real fixture.
    """
    if MATCH_MODE == "images":
        with open(os.path.join(FIXTURES, _IMAGE_FILES.get(variant, "match.jpg")), "rb") as f:
            return base64.b64encode(f.read()).decode()
    return base64.b64encode(f"e2e-{variant}".encode()).decode()


def at(emp, hhmm: str) -> str:
    """Build a check-in timestamp on the seeded working date, e.g. at(emp, '09:00')."""
    return f"{emp.date} {hhmm}:00"
