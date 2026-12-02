"""Domain models shared by the BFF and the worker."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class Status(StrEnum):
    RECEIVED = "received"
    PROCESSING = "processing"
    READY = "ready"  # waiting for a nurse
    DECIDED = "decided"
    FAILED = "failed"  # routed to intake staff


class Route(StrEnum):
    """There is deliberately no deny route (California SB 1120)."""

    CRITERIA_MET = "nurse_review_criteria_met"
    CRITERIA_NOT_MET = "nurse_review_criteria_not_met"
    MORE_INFO = "request_more_info"
    INTAKE_STAFF = "intake_staff_queue"


class ReviewAction(StrEnum):
    APPROVE = "approve"
    REQUEST_INFO = "request_info"
    REFER_PHYSICIAN = "refer_to_physician"


# Decision timeframes. CMS-0057-F allows 72 hours (urgent) and 7 calendar days
# (standard); CalOptima's Medi-Cal rule (GG.1500, provider manual F1) is stricter
# for routine requests, so the POC uses CalOptima's:
#   urgent / expedited: 72 hours
#   routine: 5 working days after the necessary information is received,
#            and never more than 14 calendar days from the request.
URGENT_WINDOW = timedelta(hours=72)
ROUTINE_WORKING_DAYS = 5
ROUTINE_MAX = timedelta(days=14)


def add_working_days(start: datetime, days: int) -> datetime:
    """Skip Saturdays and Sundays. State holidays are not modeled in the POC."""
    current = start
    while days > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days -= 1
    return current


def decision_due(created_at: datetime, urgency: str | None, info_received_at: datetime | None = None, awaiting_info: bool = False) -> datetime:
    if urgency == "urgent":
        return created_at + URGENT_WINDOW
    cap = created_at + ROUTINE_MAX
    if awaiting_info:  # clock for the 5 working days hasn't started; the 14-day cap still applies
        return cap
    return min(add_working_days(info_received_at or created_at, ROUTINE_WORKING_DAYS), cap)


class CaseSummary(BaseModel):
    """The row kept in Azure Table Storage; small and free of PHI."""

    id: str
    created_at: datetime
    created_by: str
    filename: str
    status: Status = Status.RECEIVED
    route: Route | None = None
    urgency: str | None = None
    due_by: datetime | None = None
    service: str | None = None
    service_category: str | None = None
    assigned_to: str | None = None
    decision: ReviewAction | None = None
    error: str | None = None

    def set_urgency(self, urgency: str | None, awaiting_info: bool = False) -> None:
        self.urgency = urgency or "standard"
        self.due_by = decision_due(self.created_at, self.urgency, awaiting_info=awaiting_info)


class Citation(BaseModel):
    label: str
    policy_id: str
    title: str
    section: str
    text: str
    score: float


class CriterionResult(BaseModel):
    id: str
    question: str
    status: str  # met | not_met | missing | clinician_judgment
    value: str | float | bool | None = None
    quote: str | None = None
    quote_verified: bool = False
    citation: str | None = None  # label of the policy passage, e.g. P1


class CaseResult(BaseModel):
    """Full pipeline output, stored as JSON in Blob (redacted text only)."""

    case_id: str
    pages: int = 0
    ocr_confidence: float | None = None
    redacted_text: str = ""
    redaction_counts: dict[str, int] = Field(default_factory=dict)
    extraction: dict = Field(default_factory=dict)
    extraction_method: str = ""
    eligibility: dict = Field(default_factory=dict)
    guideline: dict | None = None
    criteria: list[CriterionResult] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    route: Route | None = None
    route_reasons: list[str] = Field(default_factory=list)
    letter_draft: str | None = None
    flags: list[str] = Field(default_factory=list)
    trace: dict = Field(default_factory=dict)  # prompt, model and versions used


class ReviewRequest(BaseModel):
    action: ReviewAction
    reason: str = Field(min_length=5, max_length=2000)


class CaseMessage(BaseModel):
    """Service Bus message body: IDs only, never PHI."""

    case_id: str
