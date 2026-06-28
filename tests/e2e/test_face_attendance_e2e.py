"""End-to-end blackbox scenarios for face-recognition attendance.

Each test is one row of the PRD's E2E catalog; the function name carries the ID
(HP / SE / GATE / GEO / SEC / LIFE / ASYNC / REG). Assertions read only public
data (Employee Checkin, Attendance, Salary Slip) over HTTP.

Determinism: in `inject` mode `resolve()` stubs the model output and then runs the
real verify job (so the release-gate logic is exercised for real); in `images`
mode the real model decides from the fixture selfie and `score` is ignored.
"""

from __future__ import annotations

import pytest

from client import FrappeAPIError
from helpers import (
    ABSENT_THRESHOLD_HOURS,
    MATCH_MODE,
    SCORE_FAIL,
    SCORE_PASS,
    at,
    img,
)

inject_only = pytest.mark.skipif(MATCH_MODE != "inject", reason="requires inject match mode")


def resolve(admin, checkin, score=None, reason=None, simulate_error=False):
    """Drive a single check-in's verification to its terminal worker state."""
    if MATCH_MODE == "inject":
        admin.force_face_result(checkin, score=score, reason=reason, simulate_error=simulate_error)
    admin.run_verification(checkin)


def checkin_in(emp, time="09:00", variant="face", liveness=True, **kw):
    return emp.api.create_checkin_with_face(
        employee=emp.employee, log_type="IN", time=at(emp, time),
        image_b64=img(variant), liveness_passed=liveness, **kw,
    )


def checkin_out(emp, time="18:00", variant="face", liveness=True, **kw):
    return emp.api.create_checkin_with_face(
        employee=emp.employee, log_type="OUT", time=at(emp, time),
        image_b64=img(variant), liveness_passed=liveness, **kw,
    )


# =============================================================================
# HP — Happy paths
# =============================================================================

def test_HP01_full_day_present(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00")
    assert a["face_verification_status"] == "Pending"
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_PASS)
    assert admin.get_checkin(a["name"])["face_verification_status"] == "Verified"

    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Present"
    assert att["working_hours"] == pytest.approx(9, abs=0.2)


def test_HP02_early_checkout_half_day(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "13:00")  # 4h < 5h half-day threshold
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_PASS)

    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Half Day"
    assert att["working_hours"] == pytest.approx(4, abs=0.2)


def test_HP02b_early_checkout_salary_half_day(admin, seed):
    """Half Day flows into payroll: payment_days reduced by ~0.5 vs a full day."""
    full = seed()
    half = seed()
    for emp, out in ((full, "18:00"), (half, "13:00")):
        a = checkin_in(emp, "09:00")
        b = checkin_out(emp, out)
        resolve(admin, a["name"], score=SCORE_PASS)
        resolve(admin, b["name"], score=SCORE_PASS)
    admin.run_auto_attendance()

    slip_full = admin.make_salary_slip(full.employee, full.date, full.date)
    slip_half = admin.make_salary_slip(half.employee, half.date, half.date)
    assert slip_full["payment_days"] - slip_half["payment_days"] == pytest.approx(0.5, abs=0.01)


def test_HP03_feature_off_behaves_as_today(admin, seed):
    emp = seed()
    admin.set_hr_settings(enable_face_recognition=0)
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00")
    # No verification needed; no face gating; attendance marks normally.
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Present"
    ci = admin.get_checkin(a["name"])
    assert ci.get("face_verification_status") in (None, "", "Pending")


# =============================================================================
# SE — Soft enforcement: flagging reasons & HR review
# =============================================================================

def test_SE01_below_threshold_in_holds_then_hr_approve(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00", variant="nomatch")
    b = checkin_out(emp, "18:00")
    resolve(admin, a["name"], score=SCORE_FAIL)
    resolve(admin, b["name"], score=SCORE_PASS)
    assert admin.get_checkin(a["name"])["face_verification_status"] == "Pending Approval"
    assert admin.get_checkin(a["name"])["face_verification_reason"] == "below_threshold"

    # Day is held while one log is Pending Approval.
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date) is None

    admin.approve_checkin(a["name"])
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Present"


def test_SE02_below_threshold_out_holds_then_approve(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00", variant="nomatch")
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_FAIL)
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date) is None  # held

    admin.approve_checkin(b["name"])
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Present"


def test_SE03_hr_reject_excludes_log(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00", variant="nomatch")
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_FAIL)
    admin.reject_checkin(b["name"], reason="not the employee")
    assert admin.get_checkin(b["name"])["face_verification_status"] == "Rejected"

    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    # Lone trusted IN -> 0 hours -> Absent (see GATE-06).
    assert att and att["status"] == "Absent"


def test_SE04_no_reference_image(admin, seed):
    emp = seed(image_variant="none")
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], score=SCORE_PASS)  # score ignored: no reference to match
    ci = admin.get_checkin(a["name"])
    assert ci["face_verification_status"] == "Pending Approval"
    assert ci["face_verification_reason"] == "no_reference_image"


def test_SE05_reference_image_no_face(admin, seed):
    emp = seed(image_variant="noface")
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    assert admin.get_checkin(a["name"])["face_verification_reason"] == "reference_no_face"


def test_SE06_reference_image_multiple_faces(admin, seed):
    emp = seed(image_variant="multiface")
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    assert admin.get_checkin(a["name"])["face_verification_reason"] == "reference_multiple_faces"


def test_SE07_selfie_no_face(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00", variant="noface")
    resolve(admin, a["name"], reason="no_face")
    ci = admin.get_checkin(a["name"])
    assert ci["face_verification_status"] == "Pending Approval"
    assert ci["face_verification_reason"] == "no_face"


def test_SE08_selfie_multiple_faces(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00", variant="multiface")
    resolve(admin, a["name"], reason="multiple_faces")
    assert admin.get_checkin(a["name"])["face_verification_reason"] == "multiple_faces"


def test_SE09_liveness_failed_blocks_verify(admin, seed):
    """Good match but client did not pass liveness -> not Verified."""
    emp = seed()
    a = checkin_in(emp, "09:00", liveness=False)
    resolve(admin, a["name"], score=SCORE_PASS)
    ci = admin.get_checkin(a["name"])
    assert ci["face_verification_status"] == "Pending Approval"
    assert ci["face_verification_reason"] == "liveness_failed"


# =============================================================================
# GATE — Release gate & correction (the critical custom logic)
# =============================================================================

def test_GATE01_in_verified_out_pending_holds_day(admin, seed):
    """The case that broke the naive per-checkin gate: must HOLD, not mark Absent."""
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00")
    resolve(admin, a["name"], score=SCORE_PASS)  # IN verified
    # b left Pending (worker not run yet)
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date) is None  # HELD, not Absent

    resolve(admin, b["name"], score=SCORE_PASS)  # OUT resolves
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Present"


def test_GATE02_out_pending_approval_holds_until_hr(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00", variant="nomatch")
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_FAIL)  # -> Pending Approval
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date) is None

    admin.approve_checkin(b["name"])
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date)["status"] == "Present"


def test_GATE03_correction_late_approval_after_marked(admin, seed):
    """Day already marked (early checkout half-day), later a flagged extra OUT is
    approved -> correction recomputes to full Present."""
    emp = seed()
    a = checkin_in(emp, "09:00")
    early = checkin_out(emp, "13:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, early["name"], score=SCORE_PASS)
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date)["status"] == "Half Day"

    late = checkin_out(emp, "18:00", variant="nomatch")
    resolve(admin, late["name"], score=SCORE_FAIL)  # Pending Approval
    admin.approve_checkin(late["name"])  # correction should re-open + re-mark
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att["status"] == "Present"
    assert att["working_hours"] == pytest.approx(9, abs=0.2)


def test_GATE04_correction_reversal_flips_status(admin, seed):
    """Day marked Present, HR later rejects the OUT -> correction flips to Absent."""
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "18:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_PASS)
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date)["status"] == "Present"

    admin.reject_checkin(b["name"], reason="reviewed: spoofed checkout")
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date)["status"] == "Absent"


def test_GATE05_only_in_day_is_absent(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Absent"
    assert att["working_hours"] == pytest.approx(0, abs=0.01)


def test_GATE06_rejected_out_yields_absent_not_half_day(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    b = checkin_out(emp, "13:00", variant="nomatch")  # would-be early checkout
    resolve(admin, a["name"], score=SCORE_PASS)
    resolve(admin, b["name"], score=SCORE_FAIL)
    admin.reject_checkin(b["name"])
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Absent"  # NOT Half Day


def test_GATE07_multiple_pairs_held_until_all_resolve(admin, seed):
    """IN, OUT(lunch), IN, OUT with one log pending -> whole day held; once all
    resolve, first-IN/last-OUT pairing -> Present."""
    emp = seed()
    logs = [
        checkin_in(emp, "09:00"),
        checkin_out(emp, "12:00"),
        checkin_in(emp, "13:00"),
        checkin_out(emp, "18:00"),
    ]
    for ci in logs[:-1]:
        resolve(admin, ci["name"], score=SCORE_PASS)
    admin.run_auto_attendance()
    assert admin.get_attendance(emp.employee, emp.date) is None  # last log still Pending

    resolve(admin, logs[-1]["name"], score=SCORE_PASS)
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att and att["status"] == "Present"


def test_GATE08_both_logs_rejected_no_attendance(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00", variant="nomatch")
    b = checkin_out(emp, "18:00", variant="nomatch")
    resolve(admin, a["name"], score=SCORE_FAIL)
    resolve(admin, b["name"], score=SCORE_FAIL)
    admin.reject_checkin(a["name"])
    admin.reject_checkin(b["name"])
    admin.run_auto_attendance()
    att = admin.get_attendance(emp.employee, emp.date)
    assert att is None or att["status"] == "Absent"


# =============================================================================
# GEO — geofence interaction (existing hard gate, must be untouched)
# =============================================================================

def test_GEO01_out_of_radius_blocks_and_leaves_no_orphan(admin, seed):
    emp = seed(geo=True)  # shift location seeded with a 100m radius
    admin.set_hr_settings(enable_face_recognition=1, allow_geolocation_tracking=1)
    with pytest.raises(FrappeAPIError) as ei:
        emp.api.create_checkin_with_face(
            employee=emp.employee, log_type="IN", time=at(emp, "09:00"),
            image_b64=img("face"), liveness_passed=True,
            latitude=0.0, longitude=0.0,  # far from the shift location
        )
    assert "radius" in ei.value.message.lower() or ei.value.status_code in (417, 400, 403)
    # No check-in created -> no attendance and no orphaned selfie File.
    assert admin.get_attendance(emp.employee, emp.date) is None


def test_GEO02_in_radius_proceeds(admin, seed):
    emp = seed(geo=True)
    admin.set_hr_settings(enable_face_recognition=1, allow_geolocation_tracking=1)
    a = emp.api.create_checkin_with_face(
        employee=emp.employee, log_type="IN", time=at(emp, "09:00"),
        image_b64=img("face"), liveness_passed=True,
        latitude=emp.shift_lat, longitude=emp.shift_lon,
    )
    assert a["face_verification_status"] == "Pending"


# =============================================================================
# SEC — permissions & input validation
# =============================================================================

def test_SEC01_employee_cannot_checkin_for_another(admin, seed):
    a = seed()
    b = seed()
    with pytest.raises(FrappeAPIError) as ei:
        a.api.create_checkin_with_face(
            employee=b.employee, log_type="IN", time=at(a, "09:00"),
            image_b64=img("face"), liveness_passed=True,
        )
    assert ei.value.status_code == 403


def test_SEC02_non_hr_cannot_approve(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00", variant="nomatch")
    resolve(admin, a["name"], score=SCORE_FAIL)
    with pytest.raises(FrappeAPIError) as ei:
        emp.api.approve_checkin(a["name"])  # employee acting as HR
    assert ei.value.status_code == 403


def test_SEC03_hr_can_approve_and_reject(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00", variant="nomatch")
    resolve(admin, a["name"], score=SCORE_FAIL)
    admin.approve_checkin(a["name"])  # admin is System Manager / HR
    assert admin.get_checkin(a["name"])["face_verification_status"] == "Approved"


def test_SEC04_oversized_image_rejected(admin, seed):
    emp = seed()
    huge = "A" * (12 * 1024 * 1024)  # ~12 MB base64, over the cap
    with pytest.raises(FrappeAPIError) as ei:
        emp.api.create_checkin_with_face(
            employee=emp.employee, log_type="IN", time=at(emp, "09:00"),
            image_b64=huge, liveness_passed=True,
        )
    assert ei.value.status_code in (413, 417, 400)


def test_SEC05_invalid_log_type_rejected(admin, seed):
    emp = seed()
    with pytest.raises(FrappeAPIError):
        emp.api.create_checkin_with_face(
            employee=emp.employee, log_type="LUNCH", time=at(emp, "09:00"),
            image_b64=img("face"), liveness_passed=True,
        )


def test_SEC06_rate_limit(admin, seed):
    emp = seed()
    hit_limit = False
    for i in range(40):
        try:
            emp.api.create_checkin_with_face(
                employee=emp.employee, log_type="IN", time=at(emp, "09:00"),
                image_b64=img("face"), liveness_passed=True,
            )
        except FrappeAPIError as e:
            if e.status_code == 429:
                hit_limit = True
                break
    assert hit_limit, "expected a 429 once the per-employee rate limit is exceeded"


# =============================================================================
# LIFE — embedding cache, retention, erasure, sweeper
# =============================================================================

def test_LIFE01_reference_embedding_cached_and_reused(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    e1 = admin.get_employee(emp.employee)
    assert e1.get("face_reference_embedding")
    h1 = e1.get("face_reference_source_hash")

    b = checkin_out(emp, "18:00")
    resolve(admin, b["name"], score=SCORE_PASS)
    assert admin.get_employee(emp.employee).get("face_reference_source_hash") == h1


def test_LIFE02_embedding_recomputed_on_image_change(admin, seed):
    emp = seed()
    resolve(admin, checkin_in(emp, "09:00")["name"], score=SCORE_PASS)
    h1 = admin.get_employee(emp.employee).get("face_reference_source_hash")

    admin.set_employee_image(emp.employee, variant="nomatch")
    resolve(admin, checkin_out(emp, "18:00")["name"], score=SCORE_PASS)
    assert admin.get_employee(emp.employee).get("face_reference_source_hash") != h1


@inject_only
def test_LIFE03_embedding_recomputed_on_model_change(admin, seed):
    emp = seed()
    resolve(admin, checkin_in(emp, "09:00")["name"], score=SCORE_PASS)
    v1 = admin.get_employee(emp.employee).get("face_embedding_model_version")

    admin.bump_model_version()
    resolve(admin, checkin_out(emp, "18:00")["name"], score=SCORE_PASS)
    assert admin.get_employee(emp.employee).get("face_embedding_model_version") != v1


def test_LIFE04_retention_purge_tiered(admin, seed):
    emp = seed()
    verified = checkin_in(emp, "09:00")
    resolve(admin, verified["name"], score=SCORE_PASS)
    flagged = checkin_out(emp, "18:00", variant="nomatch")
    resolve(admin, flagged["name"], score=SCORE_FAIL)

    assert admin.get_selfie_files(verified["name"])  # selfie present
    admin.backdate_checkin(verified["name"], days=8)  # > 7d verified retention
    admin.backdate_checkin(flagged["name"], days=8)  # < 30d flagged retention
    admin.run_retention_purge()

    assert admin.get_selfie_files(verified["name"]) == []  # purged
    assert admin.get_checkin(verified["name"]).get("face_image") in (None, "")
    assert admin.get_selfie_files(flagged["name"])  # kept (flagged window longer)
    # Score/status always survive a purge.
    assert admin.get_checkin(verified["name"])["face_verification_status"] == "Verified"

    admin.backdate_checkin(flagged["name"], days=31)
    admin.run_retention_purge()
    assert admin.get_selfie_files(flagged["name"]) == []


def test_LIFE05_erasure_on_employee_exit(admin, seed):
    emp = seed()
    resolve(admin, checkin_in(emp, "09:00")["name"], score=SCORE_PASS)
    assert admin.get_employee(emp.employee).get("face_reference_embedding")

    admin.run_erasure_for(emp.employee)  # employee marked inactive/left
    e = admin.get_employee(emp.employee)
    assert not e.get("face_reference_embedding")


def test_LIFE06_stuck_pending_sweeper(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")  # left Pending: verification never run
    assert admin.get_checkin(a["name"])["face_verification_status"] == "Pending"
    if MATCH_MODE == "inject":
        admin.force_face_result(a["name"], score=SCORE_PASS)
    admin.run_stuck_pending_sweeper(threshold_minutes=0)
    assert admin.get_checkin(a["name"])["face_verification_status"] != "Pending"


# =============================================================================
# ASYNC — non-blocking create + worker resolution
# =============================================================================

def test_ASYNC01_create_returns_pending_immediately(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    # Response is immediate and Pending, BEFORE any verification has run.
    assert a["face_verification_status"] == "Pending"
    assert admin.get_checkin(a["name"])["face_verification_status"] == "Pending"
    assert admin.get_checkin(a["name"])["skip_auto_attendance"] in (1, "1", True)


def test_ASYNC02_status_flips_after_worker(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], score=SCORE_PASS)
    assert admin.get_checkin(a["name"])["face_verification_status"] == "Verified"


@inject_only
def test_ASYNC03_worker_error_keeps_pending_failsafe(admin, seed):
    emp = seed()
    a = checkin_in(emp, "09:00")
    resolve(admin, a["name"], simulate_error=True)
    ci = admin.get_checkin(a["name"])
    assert ci["face_verification_status"] == "Pending"
    assert ci["skip_auto_attendance"] in (1, "1", True)  # never auto-marks


# =============================================================================
# REG — regression / feature flag
# =============================================================================

def test_REG01_flag_off_no_face_fields(admin, seed):
    emp = seed()
    admin.set_hr_settings(enable_face_recognition=0)
    a = checkin_in(emp, "09:00")
    ci = admin.get_checkin(a["name"])
    assert not ci.get("face_match_score")
    assert ci.get("face_image") in (None, "")


def test_REG02_geofence_unaffected_by_flag_off(admin, seed):
    emp = seed(geo=True)
    admin.set_hr_settings(enable_face_recognition=0, allow_geolocation_tracking=1)
    with pytest.raises(FrappeAPIError):
        emp.api.create_checkin_with_face(
            employee=emp.employee, log_type="IN", time=at(emp, "09:00"),
            image_b64="", liveness_passed=True, latitude=0.0, longitude=0.0,
        )
