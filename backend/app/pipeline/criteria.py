"""Code decides, AI reads.

1. The Evidence agent (LLM) returns a value and an exact quote for each
   criterion of the matching YAML decision tree.
2. The citation check confirms each quote appears word for word in the
   redacted notes; unverified evidence counts as missing.
3. The YAML rules turn verified values into met / not_met / missing.
4. The router picks a route. The Route enum has no deny.
"""

from __future__ import annotations

import json
import operator
import re

from app.models import Citation, CriterionResult, Route
from app.pipeline.knowledge import Guideline, Prompt
from app.platform.ai import LLM, LLMResult

_OPS = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt, "==": operator.eq}
_RULE = re.compile(r"^\s*(>=|<=|==|>|<)\s*(.+?)\s*$")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def quote_is_verified(quote: str | None, notes: str) -> bool:
    return bool(quote) and len(quote.strip()) >= 8 and _norm(quote) in _norm(notes)


def passes(rule: str, value: object) -> bool:
    m = _RULE.match(rule)
    if not m:
        raise ValueError(f"Bad rule: {rule}")
    op, target = m.groups()
    if target.lower() in ("true", "false"):
        return _OPS[op](bool(value), target.lower() == "true")
    try:
        return _OPS[op](float(value), float(target))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False


async def find_evidence(llm: LLM, prompt: Prompt, guideline: Guideline, notes: str) -> tuple[dict[str, dict], LLMResult]:
    spec = [{"id": c["id"], "question": c["question"], "type": c["type"], "hints": c.get("hints", [])} for c in guideline.criteria]
    user = prompt.user.replace("{criteria_json}", json.dumps(spec, indent=1)).replace("{notes}", notes)
    result = await llm.json(prompt.system, user, task="evidence")
    findings = {f.get("id"): f for f in result.data.get("findings", []) if isinstance(f, dict)}
    return findings, result


def evaluate(guideline: Guideline, findings: dict[str, dict], notes: str, citations: list[Citation]) -> list[CriterionResult]:
    by_section = {c.section: c.label for c in citations}
    results = []
    for c in guideline.criteria:
        f = findings.get(c["id"], {})
        value, quote = f.get("value"), f.get("quote")
        verified = quote_is_verified(quote, notes)
        if c.get("type") == "judgment":
            status = "clinician_judgment"
        elif value is None or not verified:
            status = "missing"  # caution wins: no verified quote means no evidence
        else:
            status = "met" if passes(c["rule"], value) else "not_met"
        results.append(
            CriterionResult(
                id=c["id"],
                question=c["question"],
                status=status,
                value=value if verified else None,
                quote=quote if verified else None,
                quote_verified=verified,
                citation=by_section.get(c.get("policy_section", "")) or (citations[0].label if citations else None),
            )
        )
    return results


def route(eligibility: dict, doc_type: str, guideline: Guideline | None, citations: list[Citation], criteria: list[CriterionResult], intake_missing: list[str]) -> tuple[Route, list[str]]:
    reasons: list[str] = []
    if doc_type != "pa_request":
        reasons.append(f"Document type is {doc_type}, not a prior authorization request")
    if eligibility.get("status") != "active":
        reasons.append(f"Eligibility: {eligibility.get('status')}")
    if guideline is None:
        reasons.append("No decision tree for the requested codes")
    if not citations:
        reasons.append("No policy passage found for the requested codes")
    if "cpt_codes" in intake_missing:
        reasons.append("No procedure code found")
    if reasons:
        return Route.INTAKE_STAFF, reasons
    statuses = [c.status for c in criteria]
    if "not_met" in statuses:
        return Route.CRITERIA_NOT_MET, [f"Not met: {c.question}" for c in criteria if c.status == "not_met"]
    if "missing" in statuses or "clinician_judgment" in statuses:
        return Route.MORE_INFO, [f"Missing evidence: {c.question}" for c in criteria if c.status in ("missing", "clinician_judgment")]
    return Route.CRITERIA_MET, ["All criteria met with verified evidence"]


def draft_letter(route_: Route, service: str | None, cpt: list[str], criteria: list[CriterionResult]) -> str | None:
    """Template letters only (approval or request for information). There is
    no denial template. Tokens such as <PERSON_1> are filled for display only."""
    svc = f"{service or 'the requested service'} (CPT/HCPCS {', '.join(cpt) or 'n/a'})"
    if route_ == Route.CRITERIA_MET:
        return f"Re: <PERSON_1>, Member ID <MEMBER_ID_1>\n\nThe request for {svc} has been reviewed and is authorized.\n\nDraft for nurse review. Not sent."
    if route_ == Route.MORE_INFO:
        items = "\n".join(f"- {c.question.rstrip('?')}" for c in criteria if c.status in ("missing", "clinician_judgment"))
        return f"Re: <PERSON_1>, Member ID <MEMBER_ID_1>\n\nTo complete our review of {svc}, please send documentation of:\n{items}\n\nDraft for nurse review. Not sent."
    return None
