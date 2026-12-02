"""Reference knowledge loaded once per process: versioned prompts, YAML
decision trees, coverage policies (with an in-memory hybrid index) and the
synthetic eligibility table.

POC simplification: policies ship with the code and are indexed in memory
(BM25 + embeddings + reciprocal rank fusion, filtered by CPT). The MVP moves
this to Azure AI Search with ingestion from Blob.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import yaml

from app.config import Settings
from app.models import Citation
from app.platform.ai import LLM


# ------------------------------------------------------------------ prompts ----
@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    system: str
    user: str
    sha: str

    @property
    def ref(self) -> str:
        return f"{self.name}@v{self.version}#{self.sha[:10]}"


def load_prompts(directory: Path) -> dict[str, Prompt]:
    out: dict[str, Prompt] = {}
    for p in sorted(directory.glob("*.v*.yaml")):
        name, ver = p.stem.rsplit(".v", 1)
        raw = p.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
        prompt = Prompt(name, int(ver), data["system"].strip(), data["user"].strip(), hashlib.sha256(raw.encode()).hexdigest())
        if name not in out or prompt.version > out[name].version:
            out[name] = prompt
    return out


# --------------------------------------------------------------- guidelines ----
def _code_matches(code: str, spec: str) -> bool:
    if "-" in spec:  # range like K0813-K0864
        lo, hi = spec.split("-")
        return len(code) == len(lo) and code[0] == lo[0] and lo <= code <= hi
    return code == spec


@dataclass
class Guideline:
    id: str
    version: int
    policy_id: str
    cpt_codes: list[str]
    criteria: list[dict]
    approved_by: str = ""

    def covers(self, codes: list[str]) -> bool:
        return any(_code_matches(c, s) for c in codes for s in self.cpt_codes)


def load_guidelines(directory: Path) -> list[Guideline]:
    out = []
    for p in sorted(directory.glob("*.yaml")):
        d = yaml.safe_load(p.read_text(encoding="utf-8"))
        out.append(Guideline(d["id"], d["version"], d["policy_id"], [str(c) for c in d["cpt_codes"]], d["criteria"], d.get("approved_by", "")))
    return out


# ----------------------------------------------------------------- policies ----
_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = frozenset("a an and are as at be by for from has have in is it of on or that the this to was were will with".split())


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


@dataclass
class Chunk:
    policy_id: str
    version: int
    title: str
    section: str
    text: str
    cpt_codes: list[str] = field(default_factory=list)


def load_policy_chunks(directory: Path) -> list[Chunk]:
    chunks = []
    for p in sorted(directory.glob("*.md")):
        raw = p.read_text(encoding="utf-8")
        _, fm, body = raw.split("---", 2)
        meta = yaml.safe_load(fm)
        title = re.search(r"^# (.+)$", body, re.M).group(1).strip()
        for part in re.split(r"^## ", body, flags=re.M)[1:]:
            section, _, text = part.partition("\n")
            chunks.append(Chunk(meta["policy_id"], meta["version"], title, section.strip(), text.strip(), [str(c) for c in meta.get("cpt_codes", [])]))
    return chunks


class PolicyIndex:
    """Hybrid retrieval: BM25 + vectors, merged with reciprocal rank fusion."""

    def __init__(self, chunks: list[Chunk], llm: LLM) -> None:
        self.chunks, self._llm = chunks, llm
        self._docs = [_tokens(f"{c.title} {c.section} {c.text}") for c in chunks]
        self._avg = sum(map(len, self._docs)) / max(len(self._docs), 1)
        df: Counter[str] = Counter()
        for d in self._docs:
            df.update(set(d))
        n = len(self._docs)
        self._idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self._tf = [Counter(d) for d in self._docs]
        self._vecs: list[list[float]] = []
        self.version = hashlib.sha256("".join(f"{c.policy_id}{c.version}{c.text}" for c in chunks).encode()).hexdigest()[:12]

    async def build(self) -> None:
        self._vecs = await self._llm.embed([f"{c.title}. {c.section}. {c.text}" for c in self.chunks])

    def _bm25(self, q: list[str], i: int) -> float:
        tf, dl, s = self._tf[i], len(self._docs[i]), 0.0
        for t in q:
            if t in tf:
                s += self._idf[t] * tf[t] * 2.5 / (tf[t] + 1.5 * (0.25 + 0.75 * dl / self._avg))
        return s

    async def search(self, query: str, cpt_codes: list[str], k: int) -> list[Citation]:
        allowed = [i for i, c in enumerate(self.chunks) if any(_code_matches(code, spec) for code in cpt_codes for spec in c.cpt_codes)]
        if not allowed:
            return []
        q = _tokens(query)
        qv = (await self._llm.embed([query]))[0]
        bm = {i: self._bm25(q, i) for i in allowed}
        cos = {i: sum(a * b for a, b in zip(qv, self._vecs[i], strict=False)) for i in allowed}
        fused: dict[int, float] = {}
        for scores in (bm, cos):
            for rank, i in enumerate(sorted(scores, key=scores.get, reverse=True)):
                fused[i] = fused.get(i, 0.0) + 1 / (60 + rank)
        top = sorted(fused, key=fused.get, reverse=True)[:k]
        return [
            Citation(label=f"P{n + 1}", policy_id=self.chunks[i].policy_id, title=self.chunks[i].title, section=self.chunks[i].section, text=self.chunks[i].text, score=round(fused[i] * 30, 3)) for n, i in enumerate(top)
        ]


# --------------------------------------------------------------- eligibility ----
class Eligibility:
    """Synthetic stand-in for the enterprise eligibility source."""

    def __init__(self, path: Path) -> None:
        self._members = json.loads(path.read_text()) if path.exists() else {}

    def check(self, member_id: str | None) -> dict:
        if not member_id:
            return {"status": "unknown", "reason": "No member ID in the document"}
        m = self._members.get(member_id.upper())
        if not m:
            return {"status": "not_found"}
        today = datetime.now(UTC).date()
        end = date.fromisoformat(m["term"]) if m.get("term") else date.max
        active = date.fromisoformat(m["effective"]) <= today <= end
        return {"status": "active" if active else "inactive", "line_of_business": m["lob"]}


# ------------------------------------------------------------------- bundle ----
@dataclass
class Knowledge:
    prompts: dict[str, Prompt]
    guidelines: list[Guideline]
    index: PolicyIndex
    eligibility: Eligibility


async def load_knowledge(settings: Settings, llm: LLM) -> Knowledge:
    index = PolicyIndex(load_policy_chunks(settings.policies_dir), llm)
    await index.build()
    return Knowledge(load_prompts(settings.prompts_dir), load_guidelines(settings.guidelines_dir), index, Eligibility(settings.members_file))
