"""CASE-02: four-eyes (maker/checker) review on terminal transitions.

Working-state moves stay single-actor; closing or dismissing a case
parks as PENDING and executes only when a distinct, role-capable
checker approves. Enforcement lives in app/cases.py; routes are thin
adapters. Socket-free throughout (direct handler calls).
"""
import json

import pytest
from starlette.requests import Request

import app.main as main
from app import cases as cases_mod
from app import governance as gov_mod
from app.tenancy import TenantContext

_BETA = "org_beta"
_FP = "/api/v1/cases/case_84721/decisions"


def _req(path="/"):
    return Request({"type": "http", "method": "POST", "headers": [],
                    "path": path})


def _review_url(rid, action):
    return "/api/v1/cases/case_84721/reviews/%s/%s" % (rid, action)


def _walk(store, actor="walker"):
    """Drive case_84721 NEW -> ACTIONED via single-actor moves."""
    for target in ("TRIAGED", "INVESTIGATING", "AWAITING_REVIEW",
                   "DECISIONED", "ACTIONED"):
        cases_mod.record_decision(store, "case_84721", "Escalate",
                                  target, "walking.", actor)
    assert store.get_case("case_84721")["status"] == "ACTIONED"


def _audits(store, action):
    return [a for a in store.state["audits"] if a["action"] == action]


# --- A. Request ------------------------------------------------------

def test_request_parks_without_state_change(tmp_store):
    viewed = ["ev1"]
    review, audit = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "Unconnected transfer.", "maker-alice",
        viewed, "reco", "trace_r1")
    assert review["review_id"] == "review_0001"
    assert review["status"] == "PENDING"
    assert review["maker_id"] == "maker-alice"
    assert review["maker_role"] == "INVESTIGATOR"
    assert review["tenant_id"] == "org_primary"
    assert review["resolved_by"] == ""
    viewed.append("ev-after")
    assert review["evidence_viewed"] == ["ev1"]
    assert tmp_store.get_case("case_84721")["status"] == "NEW"
    assert tmp_store.state["decisions"] == []
    assert audit["action"] == "review.requested"
    assert len(_audits(tmp_store, "review.requested")) == 1


def test_request_rejects_non_terminal(tmp_store):
    with pytest.raises(ValueError, match="REVIEW_NOT_REQUIRED"):
        cases_mod.request_review(tmp_store, "case_84721", "Monitor",
                                 "TRIAGED", "Nope.", "alice")
    assert tmp_store.state.get("decision_reviews", []) == []


def test_request_keeps_existing_contracts(tmp_store):
    with pytest.raises(ValueError, match="INVALID_TRANSITION"):
        cases_mod.request_review(tmp_store, "case_84721", "Close Case",
                                 "CLOSED", "Skip ahead.", "alice")
    with pytest.raises(ValueError, match="INVALID_DECISION"):
        cases_mod.request_review(tmp_store, "case_84721", "Nuke",
                                 "FALSE_POSITIVE", "Nope.", "alice")
    with pytest.raises(ValueError, match="REASON_REQUIRED"):
        cases_mod.request_review(tmp_store, "case_84721",
                                 "Mark False Positive",
                                 "FALSE_POSITIVE", "  ", "alice")
    with pytest.raises(ValueError, match="CASE_NOT_FOUND"):
        cases_mod.request_review(tmp_store, "case_nope",
                                 "Mark False Positive",
                                 "FALSE_POSITIVE", "x.", "alice")
    assert tmp_store.state.get("decision_reviews", []) == []


def test_request_requires_maker_and_role(tmp_store):
    for bad in ("", "   ", None):
        with pytest.raises(ValueError, match="ACTOR_REQUIRED"):
            cases_mod.request_review(
                tmp_store, "case_84721", "Mark False Positive",
                "FALSE_POSITIVE", "x.", bad)
    for role in ("AUDITOR", "DEMO_VIEWER", "HACKER"):
        with pytest.raises(ValueError, match="AUTHORIZATION_REQUIRED"):
            cases_mod.request_review(
                tmp_store, "case_84721", "Mark False Positive",
                "FALSE_POSITIVE", "x.", "alice", actor_role=role)
    assert tmp_store.state.get("decision_reviews", []) == []


def test_request_second_pending_refused(tmp_store):
    first, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "First.", "alice")
    assert first["review_id"] == "review_0001"
    with pytest.raises(ValueError, match="REVIEW_PENDING_EXISTS"):
        cases_mod.request_review(
            tmp_store, "case_84721", "Mark False Positive",
            "FALSE_POSITIVE", "Second.", "bob")
    assert len(tmp_store.state["decision_reviews"]) == 1


# --- B. Resolve ------------------------------------------------------

def test_approve_executes_with_dual_attribution(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "Unconnected.", "alice", ["ev1"], "reco")
    resolved, record = cases_mod.resolve_review(
        tmp_store, review["review_id"], True, "bob", "ADMIN")
    assert resolved["status"] == "APPROVED"
    assert resolved["resolved_by"] == "bob"
    assert record["decision_id"] == "decision_0001"
    assert record["maker_id"] == "alice"
    assert record["maker_role"] == "INVESTIGATOR"
    assert record["checker_id"] == "bob"
    assert record["checker_role"] == "ADMIN"
    assert record["review_id"] == review["review_id"]
    assert record["tenant_id"] == "org_primary"
    assert tmp_store.get_case("case_84721")["status"] == "FALSE_POSITIVE"
    decided = _audits(tmp_store, "case.decision")
    assert len(decided) == 1
    assert "alice" in decided[0]["reason"]
    assert "bob" in decided[0]["reason"]
    approved = _audits(tmp_store, "review.approved")
    assert len(approved) == 1
    assert approved[0]["actor_id"] == "bob"


def test_self_resolution_denied(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "Mine.", "alice")
    for approved in (True, False):
        with pytest.raises(ValueError, match="SELF_APPROVAL_DENIED"):
            cases_mod.resolve_review(tmp_store, review["review_id"],
                                     approved, "alice")
    assert review["status"] == "PENDING"
    assert tmp_store.get_case("case_84721")["status"] == "NEW"
    assert tmp_store.state["decisions"] == []


def test_resolve_unknown_and_double_resolve(tmp_store):
    with pytest.raises(ValueError, match="REVIEW_NOT_FOUND"):
        cases_mod.resolve_review(tmp_store, "review_9999", True, "bob")
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "x.", "alice")
    cases_mod.resolve_review(tmp_store, review["review_id"], True, "bob")
    for approved in (True, False):
        with pytest.raises(ValueError, match="REVIEW_ALREADY_RESOLVED"):
            cases_mod.resolve_review(tmp_store, review["review_id"],
                                     approved, "carol")


def test_reject_discards_and_allows_retry(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "Weak.", "alice")
    resolved, record = cases_mod.resolve_review(
        tmp_store, review["review_id"], False, "bob")
    assert resolved["status"] == "REJECTED"
    assert resolved["resolved_by"] == "bob"
    assert record is None
    assert tmp_store.get_case("case_84721")["status"] == "NEW"
    assert tmp_store.state["decisions"] == []
    assert len(_audits(tmp_store, "review.rejected")) == 1
    retry, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "Stronger.", "alice")
    assert retry["review_id"] == "review_0002"


def test_resolve_checker_gates(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "x.", "alice")
    with pytest.raises(ValueError, match="ACTOR_REQUIRED"):
        cases_mod.resolve_review(tmp_store, review["review_id"], True, " ")
    for role in ("AUDITOR", "DEMO_VIEWER", "HACKER"):
        with pytest.raises(ValueError, match="AUTHORIZATION_REQUIRED"):
            cases_mod.resolve_review(tmp_store, review["review_id"], True,
                                     "bob", role)
    assert review["status"] == "PENDING"


def test_stale_approval_refused_with_withdraw_escape(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "x.", "alice")
    for target in ("TRIAGED", "INVESTIGATING", "AWAITING_REVIEW",
                   "DECISIONED"):
        cases_mod.record_decision(tmp_store, "case_84721", "Monitor",
                                  target, "Meanwhile.", "mallory")
    with pytest.raises(ValueError, match="REVIEW_STALE"):
        cases_mod.resolve_review(tmp_store, review["review_id"], True,
                                 "bob")
    assert review["status"] == "PENDING"
    assert tmp_store.get_case("case_84721")["status"] == "DECISIONED"
    out, _ = cases_mod.withdraw_review(tmp_store, review["review_id"],
                                       "alice")
    assert out["status"] == "WITHDRAWN"


# --- C. Withdraw -----------------------------------------------------

def test_withdraw_maker_only(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "x.", "alice")
    with pytest.raises(ValueError, match="AUTHORIZATION_REQUIRED"):
        cases_mod.withdraw_review(tmp_store, review["review_id"], "bob")
    with pytest.raises(ValueError, match="REVIEW_NOT_FOUND"):
        cases_mod.withdraw_review(tmp_store, "review_9999", "alice")
    out, audit = cases_mod.withdraw_review(tmp_store, review["review_id"],
                                           "alice")
    assert out["status"] == "WITHDRAWN"
    assert audit["action"] == "review.withdrawn"
    assert tmp_store.get_case("case_84721")["status"] == "NEW"
    with pytest.raises(ValueError, match="REVIEW_ALREADY_RESOLVED"):
        cases_mod.withdraw_review(tmp_store, review["review_id"], "alice")


# --- D. Tenant isolation ---------------------------------------------

def test_cross_tenant_review_is_not_found(tmp_store):
    tmp_store.state["cases"].append(
        {"case_id": "case_beta", "investigation_id": "inv_84721",
         "status": "NEW", "tenant_id": _BETA})
    beta = TenantContext(tenant_id=_BETA, actor="bob")
    review, _ = cases_mod.request_review(
        tmp_store, "case_beta", "Mark False Positive",
        "FALSE_POSITIVE", "x.", "bob", tenant=beta)
    assert review["tenant_id"] == _BETA
    assert cases_mod.get_review(tmp_store, review["review_id"]) is None
    assert cases_mod.pending_review_for(tmp_store, "case_beta") is None
    assert cases_mod.pending_review_for(
        tmp_store, "case_beta", beta)["review_id"] == review["review_id"]
    with pytest.raises(ValueError, match="REVIEW_NOT_FOUND"):
        cases_mod.resolve_review(tmp_store, review["review_id"], True,
                                 "mallory")
    with pytest.raises(ValueError, match="CASE_NOT_FOUND"):
        cases_mod.request_review(
            tmp_store, "case_beta", "Mark False Positive",
            "FALSE_POSITIVE", "x.", "mallory")


# --- E. Routes -------------------------------------------------------

def test_route_terminal_returns_202_pending(tmp_store):
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "Unconnected.", "actor_id": "alice"}, _req(_FP))
    assert resp.status_code == 202
    body = json.loads(bytes(resp.body).decode("utf-8"))
    assert body["review"]["status"] == "PENDING"
    assert body["review"]["maker_id"] == "alice"
    assert body["audit"]["action"] == "review.requested"
    assert body["case"]["status"] == "NEW"
    assert tmp_store.state["decisions"] == []


def test_route_approve_reject_withdraw_round_trip(tmp_store):
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "First.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    out = main.review_reject(
        "case_84721", rid, {"actor_id": "bob"},
        _req(_review_url(rid, "reject")))
    assert out["review"]["status"] == "REJECTED"
    assert out["case"]["status"] == "NEW"
    resp2 = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "Second.", "actor_id": "alice"}, _req(_FP))
    rid2 = json.loads(bytes(resp2.body).decode("utf-8"))["review"][
        "review_id"]
    assert rid2 != rid
    out2 = main.review_approve(
        "case_84721", rid2, {"actor_id": "bob"},
        _req(_review_url(rid2, "approve")))
    assert out2["review"]["status"] == "APPROVED"
    assert out2["decision"]["checker_id"] == "bob"
    assert out2["case"]["status"] == "FALSE_POSITIVE"
    detail = main.get_case("case_84721", _req())
    assert detail["pending_review"] is None
    assert detail["decisions"][0]["review_id"] == rid2


def test_route_withdraw_clears_pending(tmp_store):
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "x.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    assert main.get_case("case_84721", _req())[
        "pending_review"]["review_id"] == rid
    out = main.review_withdraw(
        "case_84721", rid, {"actor_id": "alice"},
        _req(_review_url(rid, "withdraw")))
    assert out["review"]["status"] == "WITHDRAWN"
    assert out["audit"]["action"] == "review.withdrawn"
    assert main.get_case("case_84721", _req())["pending_review"] is None
    assert tmp_store.state["decisions"] == []


def test_route_self_approval_and_duplicates_mapped(tmp_store):
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "x.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    with pytest.raises(main.AppError) as exc:
        main.review_approve(
            "case_84721", rid, {"actor_id": "alice"},
            _req(_review_url(rid, "approve")))
    assert (exc.value.code, exc.value.status) == (
        "SELF_APPROVAL_DENIED", 403)
    with pytest.raises(main.AppError) as exc:
        main.post_decision("case_84721", {
            "decision": "Mark False Positive",
            "target_status": "FALSE_POSITIVE",
            "reason": "Again.", "actor_id": "bob"}, _req(_FP))
    assert (exc.value.code, exc.value.status) == (
        "REVIEW_PENDING_EXISTS", 409)
    assert tmp_store.get_case("case_84721")["status"] == "NEW"


def test_route_review_case_mismatch_and_unknown(tmp_store):
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Mark False Positive",
        "FALSE_POSITIVE", "x.", "alice")
    rid = review["review_id"]
    with pytest.raises(main.AppError) as exc:
        main.review_approve(
            "case_other", rid, {"actor_id": "bob"},
            _req("/api/v1/cases/case_other/reviews/%s/approve" % rid))
    assert (exc.value.code, exc.value.status) == ("REVIEW_NOT_FOUND", 404)
    with pytest.raises(main.AppError) as exc:
        main.review_reject(
            "case_84721", "review_9999", {"actor_id": "bob"},
            _req(_review_url("review_9999", "reject")))
    assert (exc.value.code, exc.value.status) == ("REVIEW_NOT_FOUND", 404)
    for handler in (main.review_approve, main.review_reject,
                    main.review_withdraw):
        with pytest.raises(main.AppError) as exc:
            handler("case_84721", rid, ["not-a-dict"], _req())
        assert (exc.value.code, exc.value.status) == ("INVALID_BODY",
                                                      400)


def test_route_hold_blocks_approve_then_release_allows(tmp_store):
    _walk(tmp_store)
    resp = main.post_decision("case_84721", {
        "decision": "Close Case", "target_status": "CLOSED",
        "reason": "Done.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    hold = gov_mod.place_hold("case", "case_84721", "Litigation L-9",
                              "boss")
    tmp_store.state.setdefault("holds", []).append(hold)
    with pytest.raises(main.AppError) as exc:
        main.review_approve(
            "case_84721", rid, {"actor_id": "bob"},
            _req(_review_url(rid, "approve")))
    assert (exc.value.code, exc.value.status) == ("CASE_ON_HOLD", 409)
    assert tmp_store.get_case("case_84721")["status"] == "ACTIONED"
    gov_mod.release_hold(hold, "Matter settled", "boss")
    out = main.review_approve(
        "case_84721", rid, {"actor_id": "bob"},
        _req(_review_url(rid, "approve")))
    assert out["case"]["status"] == "CLOSED"
    assert out["decision"]["decision_id"] == "decision_0006"


def test_full_close_walk_and_no_action_paths(tmp_store):
    _walk(tmp_store)
    resp = main.post_decision("case_84721", {
        "decision": "Close Case", "target_status": "CLOSED",
        "reason": "Done.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    out = main.review_approve(
        "case_84721", rid, {"actor_id": "boss"},
        _req(_review_url(rid, "approve")))
    assert out["case"]["status"] == "CLOSED"
    assert [d["decision_id"] for d in tmp_store.state["decisions"]] == [
        "decision_%04d" % n for n in range(1, 7)]
    assert tmp_store.state["decisions"][-1]["checker_id"] == "boss"
    with pytest.raises(ValueError, match="INVALID_TRANSITION"):
        cases_mod.request_review(tmp_store, "case_84721", "Monitor",
                                 "NO_ACTION", "x.", "alice")
    with pytest.raises(ValueError, match="INVALID_TRANSITION"):
        cases_mod.record_decision(tmp_store, "case_84721", "Monitor",
                                  "NO_ACTION", "x.", "alice")


def test_no_action_terminal_via_review(tmp_store):
    for target in ("TRIAGED", "INVESTIGATING", "AWAITING_REVIEW",
                   "DECISIONED"):
        cases_mod.record_decision(tmp_store, "case_84721", "Monitor",
                                  target, "walking.", "alice")
    review, _ = cases_mod.request_review(
        tmp_store, "case_84721", "Monitor", "NO_ACTION",
        "Nothing to do.", "alice")
    cases_mod.resolve_review(tmp_store, review["review_id"], True,
                             "bob")
    assert tmp_store.get_case("case_84721")["status"] == "NO_ACTION"


def test_route_non_terminal_still_immediate(tmp_store):
    out = main.post_decision("case_84721", {
        "decision": "Escalate", "target_status": "TRIAGED",
        "reason": "Shared device.", "actor_id": "alice"}, _req(_FP))
    assert out["case"]["status"] == "TRIAGED"
    assert out["decision"]["decision_id"] == "decision_0001"
    assert "review_id" not in out["decision"]
    assert main.get_case("case_84721", _req())["pending_review"] is None


# --- F. Response contract + route-level gates -------------------------


def test_202_contract_exact_keys(tmp_store):
    """202 contract: {review, audit, case} — and explicitly NO `decision`.

    A terminal proposal parks without executing: case status and the
    decisions list are untouched. Route consumers must treat a 202 as
    "pending" (the UI-side H2 follow-up stays separately authorized);
    only approve/reject responses carry executed outcomes.
    """
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "Unconnected.", "actor_id": "alice"}, _req(_FP))
    assert resp.status_code == 202
    body = json.loads(bytes(resp.body).decode("utf-8"))
    assert set(body.keys()) == {"review", "audit", "case"}
    assert "decision" not in body
    review = body["review"]
    assert review["review_id"] == "review_0001"
    assert review["status"] == "PENDING"
    assert review["maker_id"] == "alice"
    assert review["target_status"] == "FALSE_POSITIVE"
    assert review["resolved_by"] == ""
    assert body["audit"]["action"] == "review.requested"
    assert body["case"]["case_id"] == "case_84721"
    assert body["case"]["status"] == "NEW"
    assert tmp_store.state["decisions"] == []


def test_route_checker_role_denied(tmp_store, monkeypatch):
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "x.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    monkeypatch.setattr(
        main, "_decision_actor_role", lambda request: "AUDITOR")
    for handler, action in ((main.review_approve, "approve"),
                            (main.review_reject, "reject")):
        with pytest.raises(main.AppError) as exc:
            handler("case_84721", rid, {"actor_id": "bob"},
                    _req(_review_url(rid, action)))
        assert (exc.value.code, exc.value.status) == (
            "AUTHORIZATION_REQUIRED", 403)
    assert main.get_case("case_84721", _req())[
        "pending_review"]["review_id"] == rid


def test_route_cross_tenant_review_denied(tmp_store, monkeypatch):
    resp = main.post_decision("case_84721", {
        "decision": "Mark False Positive",
        "target_status": "FALSE_POSITIVE",
        "reason": "x.", "actor_id": "alice"}, _req(_FP))
    rid = json.loads(bytes(resp.body).decode("utf-8"))["review"][
        "review_id"]
    beta = TenantContext(tenant_id=_BETA, actor="mallory")
    monkeypatch.setattr(
        main, "_request_ctx", lambda request=None: beta)
    for handler, action in ((main.review_approve, "approve"),
                            (main.review_reject, "reject")):
        with pytest.raises(main.AppError) as exc:
            handler("case_84721", rid, {"actor_id": "mallory"},
                    _req(_review_url(rid, action)))
        assert (exc.value.code, exc.value.status) == (
            "REVIEW_NOT_FOUND", 404)
    with pytest.raises(main.AppError) as exc:
        main.get_case("case_84721", _req())
    assert (exc.value.code, exc.value.status) == ("CASE_NOT_FOUND", 404)
