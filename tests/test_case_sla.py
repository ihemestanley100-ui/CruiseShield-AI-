"""CASE-03: case SLA clocks (budgets, accounting, closing stamps).

Budgets are owner-tunable config with flagged defaults; accounting is
pure and read-only; closing decisions stamp met/elapsed/budget.
Socket-free throughout (direct handler calls + pure functions).
"""
import json
from datetime import datetime, timedelta, timezone

import pytest
from starlette.requests import Request

import app.main as main
from app import cases as cases_mod
from app import config as config_mod

_T0 = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)


def _ts(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _at(hours=0, seconds=0):
    return _ts(_T0 + timedelta(hours=hours, seconds=seconds))


_T0S = _at(0)


def _case(status="NEW", priority="CRITICAL", created=_T0S,
          updated=_T0S):
    return {"case_id": "case_x", "status": status,
            "priority": priority,
            "created_at": created, "updated_at": updated}


def _req(path="/"):
    return Request({"type": "http", "method": "POST", "headers": [],
                    "path": path})


# --- A. Budgets --------------------------------------------------------

def test_budget_defaults_pinned():
    assert cases_mod.SLA_BUDGET_DEFAULTS == {"CRITICAL": 24, "HIGH": 72,
                                            "MEDIUM": 168, "LOW": 336}
    assert cases_mod.sla_budget_hours("CRITICAL") == 24
    assert cases_mod.sla_budget_hours("HIGH") == 72
    assert cases_mod.sla_budget_hours("MEDIUM") == 168
    assert cases_mod.sla_budget_hours("LOW") == 336


def test_budget_normalizes_and_fails_safe():
    assert cases_mod.sla_budget_hours(" critical ") == 24
    assert cases_mod.sla_budget_hours("high") == 72
    for missing in ("", "   ", None, "URGENT", 123, True):
        assert cases_mod.sla_budget_hours(missing) == 168


def test_budget_garbage_config_falls_back(monkeypatch):
    for bad in (0, -5, "72", None, True, 7.5):
        monkeypatch.setattr(config_mod, "CASE_SLA_HOURS_CRITICAL", bad)
        assert cases_mod.sla_budget_hours("CRITICAL") == 24
    monkeypatch.setattr(config_mod, "CASE_SLA_HOURS_LOW", 1000)
    assert cases_mod.sla_budget_hours("LOW") == 1000


# --- B. Computation (pure) ---------------------------------------------

def test_within_and_remaining():
    out = cases_mod.sla_status(_case(), _at(12))
    assert out == {"priority": "CRITICAL", "budget_hours": 24,
                   "elapsed_hours": 12.0, "remaining_hours": 12.0,
                   "state": "WITHIN_SLA", "terminal": False}


def test_boundary_inclusive_then_breach():
    assert cases_mod.sla_status(_case(), _at(24))["state"] == \
        "WITHIN_SLA"
    assert cases_mod.sla_status(_case(), _at(24))[
        "remaining_hours"] == 0.0
    assert cases_mod.sla_status(_case(), _at(24, 1))["state"] == \
        "BREACHED"
    late = cases_mod.sla_status(_case(), _at(25))
    assert late["elapsed_hours"] == 25.0
    assert late["remaining_hours"] == -1.0


def test_terminal_measured_to_close_not_now():
    closed = _case(status="CLOSED", updated=_at(10))
    out = cases_mod.sla_status(closed, _at(1000))
    assert out["elapsed_hours"] == 10.0
    assert out["state"] == "WITHIN_SLA"
    assert out["terminal"] is True
    late = _case(status="FALSE_POSITIVE", updated=_at(30))
    out2 = cases_mod.sla_status(late, _at(1000))
    assert out2["state"] == "BREACHED"
    assert out2["elapsed_hours"] == 30.0


def test_unknown_timestamps_degrade():
    for bad in (None, "", "   ", "not-a-time", 12345,
                "2026-01-01T00:00:00"):
        out = cases_mod.sla_status(_case(created=bad), _at(1))
        assert out["state"] == "UNKNOWN"
        assert out["elapsed_hours"] is None
        assert out["remaining_hours"] is None
        assert out["budget_hours"] == 24
    closed_bad = _case(status="CLOSED", updated="garbage")
    assert cases_mod.sla_status(closed_bad, _at(1))["state"] == \
        "UNKNOWN"


def test_hostile_case_never_raises():
    assert cases_mod.sla_status({})["state"] == "UNKNOWN"
    assert cases_mod.sla_status(None)["state"] == "UNKNOWN"
    assert cases_mod.sla_status(
        {"status": None, "priority": 123,
         "created_at": None})["priority"] == "MEDIUM"
    skewed = _case(created=_at(10))
    out = cases_mod.sla_status(skewed, _at(0))
    assert out["elapsed_hours"] == 0.0
    assert out["state"] == "WITHIN_SLA"


def test_now_injection_deterministic():
    first = cases_mod.sla_status(_case(), _at(5))
    second = cases_mod.sla_status(_case(), _at(5))
    assert first == second
    assert first["elapsed_hours"] == 5.0


# --- C. Closing stamps -------------------------------------------------

def _request_fp(store, maker="alice"):
    review, _ = cases_mod.request_review(
        store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "x.", maker)
    return review["review_id"]


def test_approve_on_time_stamps_met(tmp_store):
    rid = _request_fp(tmp_store)
    _, record = cases_mod.resolve_review(tmp_store, rid, True, "bob")
    assert record["sla_met"] is True
    assert record["sla_budget_hours"] == 168
    assert record["sla_elapsed_hours"] == pytest.approx(0.0, abs=1.0)


def test_approve_late_stamps_breach(tmp_store):
    case = tmp_store.get_case("case_84721")
    case["priority"] = "CRITICAL"
    case["created_at"] = _at(-200)
    rid = _request_fp(tmp_store)
    _, record = cases_mod.resolve_review(tmp_store, rid, True, "bob")
    assert record["sla_met"] is False
    assert record["sla_budget_hours"] == 24
    assert record["sla_elapsed_hours"] >= 200.0


def test_approve_unknown_stamps_none(tmp_store):
    tmp_store.get_case("case_84721")["created_at"] = "garbage"
    rid = _request_fp(tmp_store)
    _, record = cases_mod.resolve_review(tmp_store, rid, True, "bob")
    assert record["sla_met"] is None
    assert record["sla_elapsed_hours"] is None
    assert record["sla_budget_hours"] == 168


def test_non_terminal_records_carry_no_sla(tmp_store):
    record, _ = cases_mod.record_decision(
        tmp_store, "case_84721", "Monitor", "TRIAGED", "x.", "alice")
    assert "sla_met" not in record
    assert "sla_elapsed_hours" not in record


# --- D. Detail + routes ------------------------------------------------

def test_detail_includes_sla_and_reads_pure(tmp_store):
    before = len(tmp_store.state["audits"])
    first = main.get_case("case_84721", _req())
    assert first["sla"]["state"] == "WITHIN_SLA"
    assert first["sla"]["budget_hours"] == 168
    assert first["sla"]["terminal"] is False
    second = main.get_case("case_84721", _req())
    assert second["sla"]["state"] == "WITHIN_SLA"
    assert len(tmp_store.state["audits"]) == before
    assert tmp_store.state["decisions"] == []


def test_detail_breached_backdated(tmp_store):
    case = tmp_store.get_case("case_84721")
    case["priority"] = "HIGH"
    case["created_at"] = _at(-100)
    out = main.get_case("case_84721", _req())["sla"]
    assert out["state"] == "BREACHED"
    assert out["priority"] == "HIGH"
    assert out["budget_hours"] == 72
    assert out["remaining_hours"] < 0


def test_close_walk_end_to_end_sla(tmp_store):
    case = tmp_store.get_case("case_84721")
    case["priority"] = "HIGH"
    case["created_at"] = _at(-100)
    for target in ("TRIAGED", "INVESTIGATING", "AWAITING_REVIEW",
                   "DECISIONED", "ACTIONED"):
        cases_mod.record_decision(tmp_store, "case_84721", "Escalate",
                                  target, "walking.", "alice")
    resp = main.post_decision("case_84721", {
        "decision": "Close Case", "target_status": "CLOSED",
        "reason": "Done.", "actor_id": "alice"}, _req())
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    out = main.review_approve(
        "case_84721", rid, {"actor_id": "bob"}, _req())
    assert out["case"]["status"] == "CLOSED"
    assert out["decision"]["sla_met"] is False
    assert out["decision"]["sla_budget_hours"] == 72
    detail = main.get_case("case_84721", _req())
    assert detail["sla"]["state"] == "BREACHED"
    assert detail["sla"]["terminal"] is True
