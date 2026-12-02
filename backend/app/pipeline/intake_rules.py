"""Rules-based intake extractor for prior-authorization (PA) requests.

A deterministic replacement for the LLM Intake agent on structured fields.
It reads the redacted markdown that Azure AI Document Intelligence returns
(prebuilt-layout, outputContentFormat=markdown) plus, optionally, labeled
fields from a Document Intelligence custom extraction model or key-value pairs.

Design: rules first, LLM fallback.
- Fields with a fixed format and a label (CPT/HCPCS, ICD-10, NPI, explicit
  urgency) are extracted and validated here, with no model call.
- When a required field is missing or ambiguous, `needs_llm_fallback` is True:
  send the document to the LLM Intake agent, or to intake staff.

Every value records how it was found (method), its page and a confidence, so
results can be audited like any other pipeline step.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field

Method = Literal["form_field", "checkbox", "table", "labeled_pattern", "keyword"]
DocType = Literal["pa_request", "clinical_notes", "appeal_letter", "other"]
Urgency = Literal["urgent", "standard"]

PAGE_BREAK = "<!-- PageBreak -->"  # Document Intelligence markdown page separator

CONFIDENCE: dict[Method, float] = {"form_field": 0.95, "checkbox": 0.95, "table": 0.90, "labeled_pattern": 0.90, "keyword": 0.70}

REQUIRED = ("requested_service", "cpt_codes", "icd10_codes", "ordering_npi", "urgency")


# --------------------------------------------------------------------------- #
# Patterns                                                                     #
# --------------------------------------------------------------------------- #
# Labels: only codes on labeled lines are trusted, to avoid picking up numbers
# from addresses, dates or member history.
LABEL_PROCEDURE = re.compile(r"^\s*(?:CPT|HCPCS|Procedure\s+codes?|Service\s+codes?)\b[^:#\n]*[:#]\s*(?P<rest>.+)$", re.IGNORECASE | re.MULTILINE)
LABEL_DIAGNOSIS = re.compile(r"^\s*(?:Diagnos[ie]s|Dx|ICD-?10(?:-CM)?)\b[^:#\n]*[:#]\s*(?P<rest>.+)$", re.IGNORECASE | re.MULTILINE)
LABEL_NPI = re.compile(r"\bNPI\b\s*(?:number|#|no\.?)?\s*[:#]?[\s|]*(?P<npi>\d{10})\b", re.IGNORECASE)
LABEL_SERVICE = re.compile(r"^\s*(?:Requested\s+service|Service\s+requested|Item\s+requested|Procedure\s+requested)\s*[:#]\s*(?P<rest>.+)$", re.IGNORECASE | re.MULTILINE)

CPT_CODE = re.compile(r"\b\d{4}[0-9FT]\b")  # CPT category I (5 digits), II (####F), III (####T)
HCPCS_CODE = re.compile(r"\b[A-V]\d{4}\b")  # HCPCS Level II
ICD10_CODE = re.compile(r"\b[A-TV-Z]\d[0-9A-Z](?:\.[0-9A-Z]{1,4})?\b")  # ICD-10-CM shape

URGENT_WORDS = re.compile(r"\b(?:urgent|expedited|stat)\b|\b72[- ]hours?\b", re.IGNORECASE)
STANDARD_WORDS = re.compile(r"\b(?:standard|routine|non-urgent)\b", re.IGNORECASE)
# CalOptima ARF and similar forms.
# Checkboxes: "[X] ROUTINE" in text; Document Intelligence markdown uses ☒ (selected) and ☐.
CHECKED_URGENT = re.compile(r"(?:\[\s*[xX✓]\s*\]|☒|☑|:selected:)\s*(?:URGENT|EXPEDITED)\b", re.IGNORECASE)
CHECKED_STANDARD = re.compile(r"(?:\[\s*[xX✓]\s*\]|☒|☑|:selected:)\s*(?:ROUTINE|STANDARD)\b", re.IGNORECASE)
# Section headings that say whose NPI follows.
ORDERING_SECTION = re.compile(r"\b(?:referring|ordering|requesting)\s+(?:provider|physician|practitioner)\b", re.IGNORECASE)
RENDERING_SECTION = re.compile(r"\b(?:rendering|servicing|performing)\b|provider\s+rendering", re.IGNORECASE)
# Procedure table columns.
CODE_HEADER = re.compile(r"\b(?:CPT|HCPCS|code)\b", re.IGNORECASE)
QTY_HEADER = re.compile(r"\b(?:qty|quantity|units)\b", re.IGNORECASE)
SERVICE_HEADER = re.compile(r"\b(?:requested\s+procedures?|procedure|service|description)\b", re.IGNORECASE)
RULE_OUT = re.compile(r"\b(?:r/o|rule\s+out|history\s+of|hx\s+of)\b", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Result models                                                                #
# --------------------------------------------------------------------------- #
class Found(BaseModel):
    value: str
    page: int | None = None
    method: Method
    confidence: float
    quantity: int | None = None  # procedure tables (ARF QTY column)


class IntakeResult(BaseModel):
    doc_type: DocType
    requested_service: Found | None = None
    cpt_codes: list[Found] = Field(default_factory=list)
    icd10_codes: list[Found] = Field(default_factory=list)
    ordering_npi: Found | None = None
    urgency: Found | None = None
    flags: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    needs_llm_fallback: bool = False
    extractor: str = "intake_rules@v2"


# --------------------------------------------------------------------------- #
# Helpers                                                                      #
# --------------------------------------------------------------------------- #
def npi_is_valid(npi: str) -> bool:
    """NPI check digit: Luhn over the prefix 80840 + first 9 digits."""
    if not re.fullmatch(r"\d{10}", npi):
        return False
    total = 0
    for i, ch in enumerate(reversed("80840" + npi[:9])):
        d = int(ch)
        if i % 2 == 0:
            d = d * 2 - 9 if d * 2 > 9 else d * 2
        total += d
    return (10 - total % 10) % 10 == int(npi[9])


def split_pages(markdown: str) -> list[str]:
    return markdown.split(PAGE_BREAK)


def _find_labeled(pages: list[str], label: re.Pattern[str]) -> Iterable[tuple[int, str]]:
    for page_no, text in enumerate(pages, start=1):
        for m in label.finditer(text):
            yield page_no, m.group("rest").strip()


def _section_role(text_before: str) -> str | None:
    """Whose NPI is this? Look at the nearest provider heading above it."""
    last_order = max((m.end() for m in ORDERING_SECTION.finditer(text_before)), default=-1)
    last_render = max((m.end() for m in RENDERING_SECTION.finditer(text_before)), default=-1)
    if last_order < 0 and last_render < 0:
        return None
    return "ordering" if last_order > last_render else "rendering"


def _markdown_tables(page: str) -> Iterable[tuple[list[str], list[list[str]]]]:
    """Yield (header, rows) for each pipe table, as Document Intelligence writes them."""
    block: list[list[str]] = []
    for line in [*page.splitlines(), ""]:
        if line.strip().startswith("|"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", c) for c in cells if c):  # skip the --- separator row
                block.append(cells)
        elif block:
            yield block[0], block[1:]
            block = []


def _column(header: list[str], pattern: re.Pattern[str], exclude: re.Pattern[str] | None = None) -> int | None:
    for i, name in enumerate(header):
        if pattern.search(name) and not (exclude and exclude.search(name)):
            return i
    return None


def _cell(row: list[str], i: int | None) -> str | None:
    return row[i] if i is not None and i < len(row) and row[i] else None


def _procedure_rows(pages: list[str]) -> Iterable[tuple[int, str, str | None, str | None]]:
    """Rows of procedure tables: (page, code cell, quantity cell, service cell)."""
    for page_no, page in enumerate(pages, start=1):
        for header, rows in _markdown_tables(page):
            code_col = _column(header, CODE_HEADER, exclude=re.compile(r"ICD|diagnos", re.IGNORECASE))
            if code_col is None:
                continue
            qty_col = _column(header, QTY_HEADER)
            svc_col = _column(header, SERVICE_HEADER, exclude=CODE_HEADER)
            for row in rows:
                code = _cell(row, code_col)
                if code:
                    yield page_no, code, _cell(row, qty_col), _cell(row, svc_col)


def _dedupe(items: list[Found]) -> list[Found]:
    seen: dict[str, Found] = {}
    for f in items:
        seen.setdefault(f.value, f)
    return sorted(seen.values(), key=lambda f: f.value)


# --------------------------------------------------------------------------- #
# Extractor                                                                    #
# --------------------------------------------------------------------------- #
class RulesIntakeExtractor:
    """Deterministic intake extraction with optional code-set validation.

    valid_icd10 / valid_hcpcs: optional sets loaded from the official CMS code
    files. CPT codes are licensed by the AMA, so validate them against your
    licensed code table if you have one; otherwise only the format is checked.
    """

    def __init__(self, valid_icd10: set[str] | None = None, valid_hcpcs: set[str] | None = None, valid_cpt: set[str] | None = None) -> None:
        self._icd10 = {c.replace(".", "").upper() for c in valid_icd10} if valid_icd10 else None
        self._hcpcs = valid_hcpcs
        self._cpt = valid_cpt

    def extract(self, redacted_markdown: str, form_fields: dict[str, str] | None = None) -> IntakeResult:
        pages = split_pages(redacted_markdown)
        flags: list[str] = []
        form_fields = {k.lower(): v for k, v in (form_fields or {}).items() if v}

        result = IntakeResult(doc_type=self._doc_type(redacted_markdown))
        result.requested_service = self._service(pages, form_fields)
        result.cpt_codes = self._procedures(pages, form_fields, flags)
        result.icd10_codes = self._diagnoses(pages, form_fields, flags)
        result.ordering_npi = self._npi(pages, form_fields, flags)
        result.urgency = self._urgency(pages, form_fields, flags)

        result.missing = [name for name in REQUIRED if not getattr(result, name)]
        result.flags = sorted(set(flags))
        ambiguous = any(f.startswith(("multiple_", "conflicting_", "invalid_")) for f in result.flags)
        result.needs_llm_fallback = result.doc_type == "pa_request" and bool(result.missing or ambiguous)
        return result

    # -- fields ------------------------------------------------------------------
    @staticmethod
    def _doc_type(text: str) -> DocType:
        low = text.lower()
        if "appeal" in low and ("reconsideration" in low or "grievance" in low):
            return "appeal_letter"
        if any(k in low for k in ("prior authorization", "authorization request", "requested service", "service requested")):
            return "pa_request"
        if "progress note" in low or "assessment and plan" in low or "history of present illness" in low:
            return "clinical_notes"
        return "other"

    @staticmethod
    def _service(pages: list[str], form: dict[str, str]) -> Found | None:
        if "requested_service" in form:
            return Found(value=form["requested_service"].strip(), method="form_field", confidence=CONFIDENCE["form_field"])
        for page_no, rest in _find_labeled(pages, LABEL_SERVICE):
            return Found(value=rest, page=page_no, method="labeled_pattern", confidence=CONFIDENCE["labeled_pattern"])
        for page_no, _, _, service in _procedure_rows(pages):
            if service:
                return Found(value=service, page=page_no, method="table", confidence=CONFIDENCE["table"])
        return None

    def _procedures(self, pages: list[str], form: dict[str, str], flags: list[str]) -> list[Found]:
        sources: list[tuple[int | None, str, Method]] = []
        if "cpt_codes" in form:
            sources.append((None, form["cpt_codes"], "form_field"))
        sources += [(p, rest, "labeled_pattern") for p, rest in _find_labeled(pages, LABEL_PROCEDURE)]
        quantities: dict[str, int] = {}
        for page_no, code_cell, qty_cell, _ in _procedure_rows(pages):
            sources.append((page_no, code_cell, "table"))
            if qty_cell and qty_cell.isdigit():
                for code in CPT_CODE.findall(code_cell) + HCPCS_CODE.findall(code_cell):
                    quantities[code.upper()] = int(qty_cell)
        found: list[Found] = []
        for page_no, text, method in sources:
            for code in CPT_CODE.findall(text) + HCPCS_CODE.findall(text):
                code = code.upper()
                is_hcpcs = code[0].isalpha()
                table = self._hcpcs if is_hcpcs else self._cpt
                if table is not None and code not in table:
                    flags.append(f"invalid_code:{code}")
                    continue
                found.append(Found(value=code, page=page_no, method=method, confidence=CONFIDENCE[method], quantity=quantities.get(code)))
        return _dedupe(found)

    def _diagnoses(self, pages: list[str], form: dict[str, str], flags: list[str]) -> list[Found]:
        sources: list[tuple[int | None, str, Method]] = []
        if "icd10_codes" in form:
            sources.append((None, form["icd10_codes"], "form_field"))
        sources += [(p, rest, "labeled_pattern") for p, rest in _find_labeled(pages, LABEL_DIAGNOSIS)]
        found: list[Found] = []
        for page_no, text, method in sources:
            confidence = CONFIDENCE[method]
            if RULE_OUT.search(text):  # "rule out" or "history of" codes are not confirmed diagnoses
                flags.append("rule_out_or_history_diagnosis")
                confidence = min(confidence, 0.5)
            for code in ICD10_CODE.findall(text.upper()):
                if self._icd10 is not None and code.replace(".", "") not in self._icd10:
                    flags.append(f"invalid_code:{code}")
                    continue
                found.append(Found(value=code, page=page_no, method=method, confidence=confidence))
        return _dedupe(found)

    @staticmethod
    def _npi(pages: list[str], form: dict[str, str], flags: list[str]) -> Found | None:
        candidates: list[Found] = []
        if "ordering_npi" in form:
            candidates.append(Found(value=form["ordering_npi"].strip(), method="form_field", confidence=CONFIDENCE["form_field"]))
        ordering: set[str] = set()
        for page_no, text in enumerate(pages, start=1):
            for m in LABEL_NPI.finditer(text):
                candidates.append(Found(value=m["npi"], page=page_no, method="labeled_pattern", confidence=CONFIDENCE["labeled_pattern"]))
                if _section_role(text[: m.start()]) == "ordering":
                    ordering.add(m["npi"])
        valid = [c for c in candidates if npi_is_valid(c.value)]
        if candidates and not valid:
            flags.append("invalid_npi")
            return None
        distinct = {c.value for c in valid}
        ordering &= distinct
        if len(distinct) > 1 and len(ordering) == 1:  # ARF: referring + rendering provider; keep the referring one
            npi = ordering.pop()
            return next(c for c in valid if c.value == npi)
        if len(distinct) > 1:
            flags.append("multiple_npis")  # ordering vs. rendering provider: let the LLM or staff decide
            return None
        return valid[0] if valid else None

    @staticmethod
    def _urgency(pages: list[str], form: dict[str, str], flags: list[str]) -> Found | None:
        if form.get("urgency", "").lower() in ("urgent", "expedited", "standard", "routine"):
            value: Urgency = "urgent" if form["urgency"].lower() in ("urgent", "expedited") else "standard"
            return Found(value=value, method="form_field", confidence=CONFIDENCE["form_field"])
        # A ticked box beats keywords: an ARF prints every option, ticked or not.
        for i, p in enumerate(pages, start=1):
            urgent_box, standard_box = CHECKED_URGENT.search(p), CHECKED_STANDARD.search(p)
            if urgent_box and standard_box:
                flags.append("conflicting_urgency")
                return Found(value="urgent", page=i, method="checkbox", confidence=0.5)
            if urgent_box or standard_box:
                return Found(value="urgent" if urgent_box else "standard", page=i, method="checkbox", confidence=CONFIDENCE["checkbox"])
        urgent_pages = [i for i, p in enumerate(pages, start=1) if URGENT_WORDS.search(p)]
        standard_pages = [i for i, p in enumerate(pages, start=1) if STANDARD_WORDS.search(p)]
        if urgent_pages and standard_pages:
            flags.append("conflicting_urgency")
            # Caution wins: treat as urgent so the shorter deadline applies.
            return Found(value="urgent", page=urgent_pages[0], method="keyword", confidence=0.5)
        if urgent_pages:
            return Found(value="urgent", page=urgent_pages[0], method="keyword", confidence=CONFIDENCE["keyword"])
        if standard_pages:
            return Found(value="standard", page=standard_pages[0], method="keyword", confidence=CONFIDENCE["keyword"])
        return None


if __name__ == "__main__":
    import json
    import sys
    from pathlib import Path

    for path in sys.argv[1:]:
        res = RulesIntakeExtractor().extract(Path(path).read_text(encoding="utf-8"))
        print(f"== {Path(path).name}")
        print(json.dumps(res.model_dump(exclude_none=True), indent=2))
