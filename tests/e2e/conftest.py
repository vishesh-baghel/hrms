"""pytest fixtures for the blackbox e2e suite.

The whole suite SKIPS (not fails) when credentials or the test-support module are
absent, so it never breaks a generic `pytest` run on a machine that isn't wired
to a live HRMS test site.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import helpers
from client import FrappeAPIError, FrappeClient, HrmsE2E

RUN_PREFIX = "e2e-" + uuid.uuid4().hex[:8]


@pytest.fixture(scope="session")
def admin() -> HrmsE2E:
    if not (helpers.API_KEY and helpers.API_SECRET):
        pytest.skip("Set HRMS_E2E_API_KEY / HRMS_E2E_API_SECRET to run the e2e suite")
    return HrmsE2E(FrappeClient(helpers.URL, helpers.API_KEY, helpers.API_SECRET))


@pytest.fixture(scope="session", autouse=True)
def _require_test_support(admin):
    try:
        admin.ping_test_support()
    except FrappeAPIError as e:
        pytest.skip(f"hrms.api.test_support unavailable (dev/test mode off or feature not built): {e}")


@pytest.fixture(scope="session", autouse=True)
def _run_cleanup(admin, _require_test_support):
    yield
    # Sweep everything this run created, regardless of per-test cleanup.
    try:
        admin.reset(prefix=RUN_PREFIX)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def default_settings(admin, _require_test_support):
    """Sane defaults before each test; individual tests override as needed."""
    admin.set_hr_settings(
        enable_face_recognition=1,
        face_match_threshold=0.5,
        allow_geolocation_tracking=0,
        face_verified_image_retention_days=7,
        face_flagged_image_retention_days=30,
    )
    admin.set_payroll_settings(payroll_based_on="Attendance", daily_wages_fraction_for_half_day=0.5)


@pytest.fixture
def seed(admin):
    """Factory that seeds a fully-configured employee (+user, +shift, +image) and
    returns a namespace with an employee-authenticated facade at `.api`."""
    created: list[str] = []

    def _seed(**opts) -> SimpleNamespace:
        opts.setdefault("prefix", RUN_PREFIX)
        ctx = admin.seed_employee(**opts)
        created.append(ctx["employee"])
        ctx["api"] = admin.as_user(ctx["api_key"], ctx["api_secret"])
        return SimpleNamespace(**ctx)

    yield _seed

    for emp in created:
        try:
            admin.reset(prefix=emp)
        except Exception:
            pass
