"""Case state machine, human decisions, and audit helpers."""
from __future__ import annotations

from datetime import datetime, timezone

from app import config as config_mod
from app import tenancy as tenancy_mod

TRANSITIONS: dict[str, list[str]] = {
    "NEW": ["TRIAGED", "FALSE_POSITIVE"],
    "TRIAGED": ["INVESTIGATING", "FALSE_POSITIVE"],
    "INVESTIGATING": ["AWAITING_REVIEW", "FALSE_POSITIVE", "ESCALATED"],
    "AWAITING_REVIEW": ["DECISIONED", "ESCALATED", "FALSE_POSITIVE"],
    "DECISIONED": ["ACTIONED", "NO_ACTION"],
    "ACTIONED": ["CLOSED"],
    "ESCALATED": ["INVESTIGATING", "CLOSED"],
    "FALSE_POSITIVE": [],
    "NO_ACTION": [],
    "CLOSED": [],
}

DECISION_LABELS = {"Escalate", "Request Verification", "Monitor",
                   "Mark False Positive", "Close Case"}

# GAP-017: server-side role vocabulary for decision attribution (matches
# app.auth.ROLES, uppercased). Never taken from client input.
ACTOR_ROLES = {"INVESTIGATOR", "ADMIN", "AUDITOR", "DEMO_VIEWER"}
DEFAULT_ACTOR_ROLE = "INVESTIGATOR"

# Four-eyes (dual control): working-state moves stay single-actor, but
# terminal transitions (closing or dismissing a case) need a second,
# distinct approver. Enforcement lives in this module so no caller —
# route, engine test, or future importer — can bypass it.
TERMINAL_STATUSES = frozenset({"CLOSED", "FALSE_POSITIVE", "NO_ACTION"})

# Maker/checker must hold a mutating role (least privilege: only
# investigator/admin mutate; auditor and demo_viewer are read-only
# and can neither request nor resolve reviews).
REVIEW_CAPABLE_ROLES = frozenset({"INVESTIGATOR", "ADMIN"})

REVIEW_OPEN = "PENDING"

# Phase 10 (SEC-001): bound free-text decision inputs. A 2 MB reason was
# accepted and persisted (4 MB file: reason + audit echo). 10 000 chars
# is generous for a rationale; actor ids stay short by construction.
MAX_REASON_CHARS = 10000
MAX_ACTOR_ID_CHARS = 256
MAX_RECOMMENDATION_CHARS = 10000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def allowed_transitions(status: str) -> list[str]:
    return list(TRANSITIONS.get(status, []))


def record_decision(store, case_id: str, decision: str, target_status: str,
                    reason: str, actor_id: str,
                    evidence_viewed: list[str] | None = None,
                    recommendation: str = "",
                    trace_id: str = "",
                    actor_role: str = DEFAULT_ACTOR_ROLE,
                    tenant=None
                    ) -> tuple[dict, dict]:
    """Validate and persist a human decision + case transition + audit event.

    ``tenant`` (TenantContext, default tenant) enforces isolation:
    foreign-tenant cases read as NOT FOUND (reads and writes alike —
    no existence oracle); new decision records are stamped
    server-side. Terminal targets raise REVIEW_REQUIRED instead of
    executing: closing or dismissing a case needs request_review
    plus a distinct checker's resolve_review (four-eyes).
    """
    case, ctx = _validated_case(store, case_id, decision,
                                target_status, reason, actor_id,
                                recommendation, actor_role, tenant)
    if target_status in TERMINAL_STATUSES:
        raise ValueError(
            f"REVIEW_REQUIRED: {case['status']} -> {target_status} "
            "needs a second approver")
    decision_id = f"decision_{len(store.state['decisions']) + 1:04d}"
    record = {
        "decision_id": decision_id, "case_id": case_id, "actor_id": actor_id,
        "actor_role": actor_role, "decision": decision,
        "reason": reason.strip(),
        "evidence_viewed": evidence_viewed or [],
        "recommendation_at_decision": recommendation,
        "created_at": _now(), "authorization_scope": "synthetic",
        "trace_id": trace_id or store.state["trace_id"],
    }
    previous = case["status"]
    case["status"] = target_status
    case["updated_at"] = record["created_at"]
    tenancy_mod.stamp(record, ctx)
    store.state["decisions"].append(record)
    audit = store.append_audit(
        "human", actor_id, "case.decision", "case", case_id, previous,
        target_status, f"{decision}: {reason.strip()}", record["trace_id"],
        record["trace_id"])
    return record, audit


def _validated_case(store, case_id: str, decision: str,
                    target_status: str, reason: str, actor_id: str,
                    recommendation: str, actor_role: str,
                    tenant) -> tuple[dict, dict]:
    """Shared validation prelude for decisions and review requests.

    Pure reads — no writes — so request_review reuses the exact
    contract record_decision enforces. Returns (case, ctx).
    """
    if decision not in DECISION_LABELS:
        raise ValueError(f"INVALID_DECISION: {decision}")
    if actor_role not in ACTOR_ROLES:
        raise ValueError(f"ACTOR_ROLE_UNKNOWN: {actor_role}")
    if not reason or not reason.strip():
        raise ValueError("REASON_REQUIRED: a reason is required")
    if len(reason.strip()) > MAX_REASON_CHARS:
        raise ValueError(
            f"REASON_TOO_LONG: {len(reason.strip())} > {MAX_REASON_CHARS}")
    if len((actor_id or "").strip()) > MAX_ACTOR_ID_CHARS:
        raise ValueError("ACTOR_ID_TOO_LONG: actor_id exceeds 256 chars")
    if len(recommendation or "") > MAX_RECOMMENDATION_CHARS:
        raise ValueError("RECOMMENDATION_TOO_LONG: recommendation too long")
    ctx = tenant or tenancy_mod.TenantContext()
    case = tenancy_mod.enforce_read(store.get_case(case_id), ctx)
    if case is None:
        raise ValueError(f"CASE_NOT_FOUND: {case_id}")
    if target_status not in TRANSITIONS.get(case["status"], []):
        raise ValueError(f"INVALID_TRANSITION: {case['status']} -> {target_status}")
    return case, ctx


def _reviews(store) -> list:
    return store.state.setdefault("decision_reviews", [])


def get_review(store, review_id: str, tenant=None) -> dict | None:
    """Tenant-scoped review read: foreign reviews look NOT FOUND."""
    ctx = tenant or tenancy_mod.TenantContext()
    for review in _reviews(store):
        if review.get("review_id") != review_id:
            continue
        return tenancy_mod.enforce_read(review, ctx)
    return None


def pending_review_for(store, case_id: str,
                       tenant=None) -> dict | None:
    """The open review for a case, or None (tenant-scoped)."""
    ctx = tenant or tenancy_mod.TenantContext()
    for review in _reviews(store):
        if review.get("case_id") != case_id:
            continue
        if review.get("status") != REVIEW_OPEN:
            continue
        if tenancy_mod.enforce_read(review, ctx) is None:
            continue
        return review
    return None


def request_review(store, case_id: str, decision: str,
                   target_status: str, reason: str, actor_id: str,
                   evidence_viewed: list[str] | None = None,
                   recommendation: str = "",
                   trace_id: str = "",
                   actor_role: str = DEFAULT_ACTOR_ROLE,
                   tenant=None) -> tuple[dict, dict]:
    """Open a four-eyes review for a terminal transition.

    Validates exactly like record_decision, then parks the
    transition as PENDING without touching case status: the
    transition executes only when a distinct checker approves.
    One open review per case. Returns (review, audit).
    """
    maker = (actor_id or "").strip()
    if not maker:
        raise ValueError("ACTOR_REQUIRED: maker id is required")
    if actor_role not in REVIEW_CAPABLE_ROLES:
        raise ValueError(
            "AUTHORIZATION_REQUIRED: role cannot request review")
    if target_status not in TERMINAL_STATUSES:
        raise ValueError(
            f"REVIEW_NOT_REQUIRED: {target_status} needs no review")
    case, ctx = _validated_case(store, case_id, decision,
                                target_status, reason, maker,
                                recommendation, actor_role, tenant)
    if pending_review_for(store, case_id, ctx) is not None:
        raise ValueError(
            f"REVIEW_PENDING_EXISTS: {case_id} already awaiting review")
    reviews = _reviews(store)
    review_id = "review_%04d" % (len(reviews) + 1)
    review = {
        "review_id": review_id, "case_id": case_id,
        "decision": decision, "target_status": target_status,
        "reason": reason.strip(),
        "evidence_viewed": list(evidence_viewed or []),
        "recommendation_at_decision": recommendation or "",
        "maker_id": maker, "maker_role": actor_role,
        "status": REVIEW_OPEN, "created_at": _now(),
        "resolved_at": "", "resolved_by": "", "resolution": "",
        "trace_id": trace_id or store.state["trace_id"],
    }
    tenancy_mod.stamp(review, ctx)
    reviews.append(review)
    audit = store.append_audit(
        "human", maker, "review.requested", "case", case_id,
        case["status"], REVIEW_OPEN,
        f"{decision} -> {target_status} awaits a second approver",
        review["trace_id"], review["trace_id"])
    return review, audit


def resolve_review(store, review_id: str, approved: bool,
                   checker_id: str,
                   checker_role: str = DEFAULT_ACTOR_ROLE,
                   trace_id: str = "",
                   tenant=None) -> tuple[dict, dict | None]:
    """Checker resolves a pending review (dual control).

    The checker must differ from the maker and hold a mutating
    role. Approval re-validates the stored transition against
    the case's CURRENT status (fail closed on drift) and then
    executes it exactly like record_decision, with maker +
    checker attribution. Rejection discards without touching
    the case. Returns (review, decision-or-None).
    """
    checker = (checker_id or "").strip()
    if not checker:
        raise ValueError("ACTOR_REQUIRED: checker id is required")
    if checker_role not in REVIEW_CAPABLE_ROLES:
        raise ValueError(
            "AUTHORIZATION_REQUIRED: role cannot resolve review")
    ctx = tenant or tenancy_mod.TenantContext()
    review = get_review(store, review_id, ctx)
    if review is None:
        raise ValueError(f"REVIEW_NOT_FOUND: {review_id}")
    if review["status"] != REVIEW_OPEN:
        raise ValueError(
            f"REVIEW_ALREADY_RESOLVED: {review_id} is "
            f"{review['status']}")
    if checker == review["maker_id"]:
        raise ValueError(
            "SELF_APPROVAL_DENIED: maker cannot resolve own review")
    now = _now()
    if not approved:
        review["status"] = "REJECTED"
        review["resolved_at"] = now
        review["resolved_by"] = checker
        review["resolution"] = "rejected"
        store.append_audit(
            "human", checker, "review.rejected", "case",
            review["case_id"], REVIEW_OPEN,
            review["target_status"] + " (not executed)",
            f"{review_id} rejected by {checker}",
            trace_id or store.state["trace_id"],
            trace_id or store.state["trace_id"])
        return review, None
    case = tenancy_mod.enforce_read(
        store.get_case(review["case_id"]), ctx)
    if case is None:
        raise ValueError(f"CASE_NOT_FOUND: {review['case_id']}")
    if review["target_status"] not in TRANSITIONS.get(
            case["status"], []):
        raise ValueError(
            f"REVIEW_STALE: {case['status']} -> "
            f"{review['target_status']} no longer valid")
    previous = case["status"]
    decision_id = f"decision_{len(store.state['decisions']) + 1:04d}"
    sla = sla_status(case, now)
    sla_met = (None if sla["state"] == "UNKNOWN"
               else sla["state"] == "WITHIN_SLA")
    record = {
        "decision_id": decision_id, "case_id": review["case_id"],
        "actor_id": review["maker_id"],
        "actor_role": review["maker_role"],
        "decision": review["decision"],
        "reason": review["reason"],
        "evidence_viewed": review["evidence_viewed"],
        "recommendation_at_decision":
            review["recommendation_at_decision"],
        "created_at": now, "authorization_scope": "synthetic",
        "trace_id": trace_id or store.state["trace_id"],
        "maker_id": review["maker_id"],
        "maker_role": review["maker_role"],
        "checker_id": checker, "checker_role": checker_role,
        "review_id": review_id,
        "sla_met": sla_met,
        "sla_elapsed_hours": sla["elapsed_hours"],
        "sla_budget_hours": sla["budget_hours"],
    }
    case["status"] = review["target_status"]
    case["updated_at"] = record["created_at"]
    tenancy_mod.stamp(record, ctx)
    store.state["decisions"].append(record)
    review["status"] = "APPROVED"
    review["resolved_at"] = now
    review["resolved_by"] = checker
    review["resolution"] = "approved"
    store.append_audit(
        "human", review["maker_id"], "case.decision", "case",
        review["case_id"], previous, review["target_status"],
        f"{review['decision']}: {review['reason']} "
        f"[4-eye maker {review['maker_id']}, checker {checker}]",
        record["trace_id"], record["trace_id"])
    store.append_audit(
        "human", checker, "review.approved", "case",
        review["case_id"], REVIEW_OPEN, review["target_status"],
        f"{review_id} approved by {checker}",
        record["trace_id"], record["trace_id"])
    return review, record


def withdraw_review(store, review_id: str, actor_id: str,
                    trace_id: str = "",
                    tenant=None) -> tuple[dict, dict]:
    """Maker withdraws their own pending review (audited)."""
    ctx = tenant or tenancy_mod.TenantContext()
    review = get_review(store, review_id, ctx)
    if review is None:
        raise ValueError(f"REVIEW_NOT_FOUND: {review_id}")
    if review["status"] != REVIEW_OPEN:
        raise ValueError(
            f"REVIEW_ALREADY_RESOLVED: {review_id} is "
            f"{review['status']}")
    if (actor_id or "").strip() != review["maker_id"]:
        raise ValueError(
            "AUTHORIZATION_REQUIRED: only the maker withdraws")
    review["status"] = "WITHDRAWN"
    review["resolved_at"] = _now()
    review["resolved_by"] = review["maker_id"]
    review["resolution"] = "withdrawn"
    audit = store.append_audit(
        "human", review["maker_id"], "review.withdrawn", "case",
        review["case_id"], REVIEW_OPEN, "WITHDRAWN",
        f"{review_id} withdrawn by {review['maker_id']}",
        trace_id or store.state["trace_id"],
        trace_id or store.state["trace_id"])
    return review, audit


# Case SLA clocks (CASE-03): resolution budgets in hours by priority.
# Thresholds live in config (owner-tunable); these are the fail-safe
# fallbacks when config is missing or malformed — conservative
# starting points pending owner review, NOT approved policy.
SLA_BUDGET_DEFAULTS = {"CRITICAL": 24, "HIGH": 72,
                       "MEDIUM": 168, "LOW": 336}
SLA_DEFAULT_PRIORITY = "MEDIUM"


def sla_budget_hours(priority: str) -> int:
    """Resolution budget in hours for a priority (config, fail-safe).

    Unknown, missing, or blank priorities degrade to MEDIUM;
    non-integer or non-positive configured values degrade to the
    matching default. Never raises, never returns <= 0.
    """
    key = str(priority or "").strip().upper()
    if key not in SLA_BUDGET_DEFAULTS:
        key = SLA_DEFAULT_PRIORITY
    configured = {"CRITICAL": config_mod.CASE_SLA_HOURS_CRITICAL,
                  "HIGH": config_mod.CASE_SLA_HOURS_HIGH,
                  "MEDIUM": config_mod.CASE_SLA_HOURS_MEDIUM,
                  "LOW": config_mod.CASE_SLA_HOURS_LOW}[key]
    if (isinstance(configured, bool)
            or not isinstance(configured, int)
            or configured <= 0):
        return SLA_BUDGET_DEFAULTS[key]
    return configured


def _sla_moment(value: object) -> datetime | None:
    """Parse an ISO-8601 instant; None when missing/garbage/naive."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        moment = datetime.fromisoformat(
            value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return moment


def sla_status(case: dict, now: str | None = None) -> dict:
    """SLA accounting for a case (pure, read-only, never raises).

    ``now`` is an ISO instant (default: current UTC) so tests and
    closing stamps pin the clock. Open cases measure created_at
    to now; terminal cases measure created_at to updated_at (the
    close time). Unknown timestamps degrade to UNKNOWN rather
    than guessing. The boundary is inclusive: elapsed exactly
    at budget still counts as WITHIN_SLA.
    """
    case = case or {}
    terminal = (case.get("status") or "") in TERMINAL_STATUSES
    priority = str(case.get("priority") or "").strip().upper()
    if priority not in SLA_BUDGET_DEFAULTS:
        priority = SLA_DEFAULT_PRIORITY
    budget = sla_budget_hours(priority)
    start = _sla_moment(case.get("created_at"))
    if terminal:
        end = _sla_moment(case.get("updated_at"))
    elif now is not None:
        end = _sla_moment(now)
    else:
        end = _sla_moment(_now())
    if start is None or end is None:
        return {"priority": priority, "budget_hours": budget,
                "elapsed_hours": None, "remaining_hours": None,
                "state": "UNKNOWN", "terminal": terminal}
    raw_hours = (end - start).total_seconds() / 3600
    if raw_hours < 0:
        raw_hours = 0.0
    elapsed = round(raw_hours, 3)
    return {"priority": priority, "budget_hours": budget,
            "elapsed_hours": elapsed,
            "remaining_hours": round(budget - raw_hours, 3),
            "state": "WITHIN_SLA" if raw_hours <= budget else "BREACHED",
            "terminal": terminal}


CASE_PRIORITIES = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
MAX_TITLE_CHARS = 200
MAX_NOTES_CHARS = 10000


def _valid_due_date(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


def create_case(store, title: str, description: str = "",
                priority: str = "MEDIUM", assignee: str = "",
                due_date: str = "", notes: str = "",
                investigation_id: str = "", actor_id: str = "anonymous",
                trace_id: str = "", tenant=None) -> tuple[dict, dict]:
    """D-036: open a case (was seed-only). Validates, stamps, audits.

    ``tenant`` (TenantContext) stamps the record; a linked
    investigation must be tenant-visible (else NOT_FOUND, no
    oracle). Persists via the audit write.
    """
    title = (title or "").strip()
    if not title:
        raise ValueError("TITLE_REQUIRED: a title is required")
    if len(title) > MAX_TITLE_CHARS:
        raise ValueError(
            f"TITLE_TOO_LONG: {len(title)} > {MAX_TITLE_CHARS}")
    if priority not in CASE_PRIORITIES:
        raise ValueError(f"PRIORITY_UNKNOWN: {priority}")
    if len(assignee or "") > MAX_ACTOR_ID_CHARS:
        raise ValueError("ASSIGNEE_TOO_LONG: assignee exceeds 256 chars")
    if len(description or "") > MAX_REASON_CHARS:
        raise ValueError("DESCRIPTION_TOO_LONG: description too long")
    if len(notes or "") > MAX_NOTES_CHARS:
        raise ValueError("NOTES_TOO_LONG: notes too long")
    if due_date and not _valid_due_date(due_date):
        raise ValueError("DUE_DATE_INVALID: use YYYY-MM-DD")
    ctx = tenant or tenancy_mod.TenantContext()
    if investigation_id:
        inv = tenancy_mod.enforce_read(
            store.get_investigation(investigation_id), ctx)
        if inv is None:
            raise ValueError(
                f"INVESTIGATION_NOT_FOUND: {investigation_id}")
    store.state["case_seq"] = int(store.state.get("case_seq", 0)) + 1
    case_id = "case_%04d" % store.state["case_seq"]
    now = _now()
    case = {
        "case_id": case_id, "investigation_id": investigation_id or "",
        "title": title, "description": description or "",
        "priority": priority, "assignee": (assignee or "").strip(),
        "due_date": due_date or "", "notes": notes or "",
        "status": "NEW", "created_at": now, "updated_at": now,
        "trace_id": trace_id or store.state["trace_id"],
    }
    tenancy_mod.stamp(case, ctx)
    store.state["cases"].append(case)
    audit = store.append_audit(
        "human", actor_id, "case.opened", "case", case_id, "", "NEW",
        "Case created: %s" % title[:200], case["trace_id"],
        case["trace_id"])
    return case, audit
