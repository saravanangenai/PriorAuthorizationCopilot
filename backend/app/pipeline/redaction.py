"""PHI minimization before any text leaves the trust boundary to an LLM.

Two passes:
1. Pattern rules (always on): deterministic and auditable. They cover the
   identifiers with a known shape or label: CIN / member ID, MRN, SSN, phone,
   email, date of birth, street address, and labeled patient names (including
   the ARF's "Patient Name (Last, First)").
2. Optional NER (REDACTION_NER=presidio): Presidio with the small spaCy model
   finds person names written in free text ("Ms. Delgado reports..."). Only
   PERSON is used; locations and dates gave false positives on clinical text
   (e.g. the KOOS knee score as a place). Costs ~180 MB of memory.

Redaction is reversible *inside* the app only: tokens map back to the
original values in the PHI vault so reviewers see real data while the LLM never does.

In production behind a Microsoft BAA, Azure OpenAI may legally receive PHI;
minimization is still applied as defense in depth (send only what is needed).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# (start, end, kind) spans found by an NER engine in already rule-redacted text.
NerFn = Callable[[str], list[tuple[int, int, str]]]
_ner: NerFn | None = None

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


def configure_ner(engine: str) -> None:
    """Load the NER pass once at startup (REDACTION_NER=presidio), or turn it off."""
    global _ner
    _ner = _presidio_ner() if engine == "presidio" else None


def _presidio_ner() -> NerFn:
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider

    nlp = NlpEngineProvider(nlp_configuration={"nlp_engine_name": "spacy", "models": [{"lang_code": "en", "model_name": "en_core_web_sm"}]}).create_engine()
    engine = AnalyzerEngine(nlp_engine=nlp, supported_languages=["en"])
    log.info("redaction.ner_loaded", extra={"engine": "presidio", "model": "en_core_web_sm"})

    def find(text: str) -> list[tuple[int, int, str]]:
        spans = []
        for r in engine.analyze(text=text, language="en", entities=["PERSON"], score_threshold=0.6):
            value = text[r.start : r.end].split("\n", 1)[0].rstrip(" ,;:")  # a name never spans lines
            if len(value) < 3 or value.isupper() or "<" in value or ">" in value:
                continue  # headings in capitals, or text that is already a token
            spans.append((r.start, r.start + len(value), "PERSON"))
        return spans

    return find


def redact(text: str, ner: NerFn | None = None) -> RedactionResult:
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

    finder = ner or _ner
    if finder is not None:
        # Replace from the end so earlier offsets stay valid; skip overlaps.
        last_start = len(text) + 1
        for start, end, kind in sorted(finder(text), key=lambda x: x[0], reverse=True):
            if end > last_start:
                continue
            text = text[:start] + _token(kind, text[start:end]) + text[end:]
            last_start = start
    return RedactionResult(text=text, mapping=mapping)
