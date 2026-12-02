"""PHI minimization before any text leaves the trust boundary to an LLM.

Design choice: regex + dictionary redaction instead of Presidio/spaCy. It is
deterministic, auditable and fits the 1 GB container budget (no NLP models in
memory). Redaction is reversible *inside* the app only: tokens map back to the
original values in the PHI vault so reviewers see real data while the LLM never does.

In production behind a Microsoft BAA, Azure OpenAI may legally receive PHI;
minimization is still applied as defense in depth (send only what is needed).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Order matters: more specific patterns first.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("SSN", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("MEMBER_ID", re.compile(r"\b(?:Member\s*ID|CIN|Subscriber\s*ID)[)\]:#\s|*]*([A-Z0-9]{8,12})\b", re.I)),
    ("MRN", re.compile(r"\bMRN[:#\s]*([A-Z0-9-]{5,15})\b", re.I)),
    ("EMAIL", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    # Requires separators so bare 10-digit identifiers such as NPIs are kept.
    ("PHONE", re.compile(r"(?<!\d)(?:\+1[\s.-]?)?(?:\(\d{3}\)\s?|\d{3}[\s.-])\d{3}[\s.-]\d{4}(?!\d)")),
    ("DATE_OF_BIRTH", re.compile(r"\b(?:DOB|D\.O\.B\.?|Date of Birth)[:\s|*]*(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})", re.I)),
    # ARF style: "Patient Name (Last, First): DELGADO, MARIA"
    ("PERSON", re.compile(r"\bPatient\s+Name\s*\(Last,\s*First\)[:\s|*]*([A-Z][A-Za-z'-]+,\s*[A-Z][A-Za-z'-]+)")),
    ("PERSON", re.compile(r"\b(?:Patient|Member|Patient Name|Member Name)[:\s]+([A-Z][a-z]+(?:\s+[A-Z]\.?)?\s+[A-Z][a-zA-Z'-]+)")),
    ("ADDRESS", re.compile(r"\b\d{2,6}\s+[A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)*\s+(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Dr|Drive|Ln|Lane|Way|Ct)\.?\b")),
]

# Provider identifiers (NPI) are not PHI and are needed for validation, so kept.


@dataclass
class RedactionResult:
    text: str
    mapping: dict[str, str] = field(default_factory=dict)  # token -> original

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for token in self.mapping:
            kind = token.strip("<>").rsplit("_", 1)[0]
            out[kind] = out.get(kind, 0) + 1
        return out

    def restore(self, text: str) -> str:
        for token, original in self.mapping.items():
            text = text.replace(token, original)
        return text


def redact(text: str) -> RedactionResult:
    mapping: dict[str, str] = {}
    reverse: dict[tuple[str, str], str] = {}
    counters: dict[str, int] = {}

    def _token(kind: str, value: str) -> str:
        key = (kind, value)
        if key in reverse:
            return reverse[key]
        counters[kind] = counters.get(kind, 0) + 1
        token = f"<{kind}_{counters[kind]}>"
        mapping[token] = value
        reverse[key] = token
        return token

    for kind, pattern in _PATTERNS:

        def _sub(m: re.Match[str], kind: str = kind) -> str:
            if m.groups():
                value = m.group(1)
                start, end = m.span(1)
                whole = m.group(0)
                rel_s, rel_e = start - m.start(), end - m.start()
                return whole[:rel_s] + _token(kind, value) + whole[rel_e:]
            return _token(kind, m.group(0))

        text = pattern.sub(_sub, text)
    return RedactionResult(text=text, mapping=mapping)
