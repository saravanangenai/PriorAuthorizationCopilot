"""Persistence for the POC, using only one Storage account:

- Blob:  originals (documents/{case}/original), pipeline results and step
         checkpoints (cases/{case}/...).
- Table: case summaries (cases), the per-case audit chain (audit) and the
         PHI token vault (phivault).

Azure Table Storage replaces Azure SQL to keep the POC to a minimum of
services. The production MVP moves to Azure SQL (ledger tables, Always
Encrypted). A local filesystem implementation makes the app runnable and
testable without Azure.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path

from app.config import Settings
from app.models import CaseSummary

GENESIS = "0" * 64


def _digest(prev: str, body: dict) -> str:
    return hashlib.sha256((prev + json.dumps(body, sort_keys=True, default=str)).encode()).hexdigest()


class Store(ABC):
    # --- blobs -----------------------------------------------------------------
    @abstractmethod
    async def put_blob(self, path: str, data: bytes, content_type: str = "application/octet-stream") -> None: ...

    @abstractmethod
    async def get_blob(self, path: str) -> bytes | None: ...

    # --- cases -----------------------------------------------------------------
    @abstractmethod
    async def upsert_case(self, case: CaseSummary) -> None: ...

    @abstractmethod
    async def get_case(self, case_id: str) -> CaseSummary | None: ...

    @abstractmethod
    async def list_cases(self) -> list[CaseSummary]: ...

    # --- audit (append-only, hash-chained per case) ------------------------------
    @abstractmethod
    async def _audit_rows(self, case_id: str) -> list[dict]: ...

    @abstractmethod
    async def _audit_insert(self, case_id: str, row: dict) -> bool:
        """Insert; return False if the sequence number already exists."""

    async def audit(self, case_id: str, actor: str, action: str, details: dict | None = None) -> dict:
        for _ in range(5):  # optimistic: a concurrent append makes the insert fail, so re-read and retry
            rows = await self._audit_rows(case_id)
            prev = rows[-1]["hash"] if rows else GENESIS
            body = {"seq": len(rows) + 1, "ts": datetime.now(UTC).isoformat(), "actor": actor, "action": action, "details": details or {}}
            row = {**body, "prev_hash": prev, "hash": _digest(prev, body)}
            if await self._audit_insert(case_id, row):
                return row
            await asyncio.sleep(0.05)
        raise RuntimeError("Could not append audit event")

    async def audit_log(self, case_id: str) -> list[dict]:
        return await self._audit_rows(case_id)

    async def verify_audit(self, case_id: str) -> dict:
        prev = GENESIS
        rows = await self._audit_rows(case_id)
        for row in rows:
            body = {k: row[k] for k in ("seq", "ts", "actor", "action", "details")}
            if row["prev_hash"] != prev or row["hash"] != _digest(prev, body):
                return {"valid": False, "broken_at_seq": row["seq"]}
            prev = row["hash"]
        return {"valid": True, "events": len(rows)}

    # --- PHI vault ----------------------------------------------------------------
    @abstractmethod
    async def save_phi(self, case_id: str, mapping: dict[str, str]) -> None: ...

    @abstractmethod
    async def load_phi(self, case_id: str) -> dict[str, str]: ...

    async def close(self) -> None:
        return None


# =============================================================================== #
# Local filesystem implementation (development and tests)                          #
# =============================================================================== #
class LocalStore(Store):
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def _p(self, *parts: str) -> Path:
        p = self.root.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    async def put_blob(self, path: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._p("blobs", path).write_bytes(data)

    async def get_blob(self, path: str) -> bytes | None:
        p = self.root / "blobs" / path
        return p.read_bytes() if p.exists() else None

    async def upsert_case(self, case: CaseSummary) -> None:
        self._p("cases", f"{case.id}.json").write_text(case.model_dump_json())

    async def get_case(self, case_id: str) -> CaseSummary | None:
        p = self.root / "cases" / f"{case_id}.json"
        return CaseSummary.model_validate_json(p.read_text()) if p.exists() else None

    async def list_cases(self) -> list[CaseSummary]:
        d = self.root / "cases"
        return [CaseSummary.model_validate_json(p.read_text()) for p in d.glob("*.json")] if d.exists() else []

    async def _audit_rows(self, case_id: str) -> list[dict]:
        p = self.root / "audit" / f"{case_id}.jsonl"
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    async def _audit_insert(self, case_id: str, row: dict) -> bool:
        async with self._lock:
            if len(await self._audit_rows(case_id)) + 1 != row["seq"]:
                return False
            with self._p("audit", f"{case_id}.jsonl").open("a") as fh:
                fh.write(json.dumps(row) + "\n")
            return True

    async def save_phi(self, case_id: str, mapping: dict[str, str]) -> None:
        self._p("phivault", f"{case_id}.json").write_text(json.dumps(mapping))

    async def load_phi(self, case_id: str) -> dict[str, str]:
        p = self.root / "phivault" / f"{case_id}.json"
        return json.loads(p.read_text()) if p.exists() else {}


# =============================================================================== #
# Azure implementation: Blob + Table Storage, managed identity                      #
# =============================================================================== #
class AzureStore(Store):
    CONTAINER = "pa"
    T_CASES, T_AUDIT, T_PHI = "cases", "audit", "phivault"

    def __init__(self, blob_url: str, table_url: str) -> None:
        from azure.data.tables.aio import TableServiceClient
        from azure.storage.blob.aio import BlobServiceClient

        from app.platform.azure_clients import credential

        self._blobs = BlobServiceClient(blob_url, credential=credential())
        self._tables = TableServiceClient(endpoint=table_url, credential=credential())
        self._ready = False

    async def _init(self) -> None:
        if self._ready:
            return
        from azure.core.exceptions import ResourceExistsError

        try:
            await self._blobs.create_container(self.CONTAINER)
        except ResourceExistsError:
            pass
        for t in (self.T_CASES, self.T_AUDIT, self.T_PHI):
            await self._tables.create_table_if_not_exists(t)
        self._ready = True

    def _table(self, name: str):
        return self._tables.get_table_client(name)

    async def put_blob(self, path: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        from azure.storage.blob import ContentSettings

        await self._init()
        await self._blobs.get_blob_client(self.CONTAINER, path).upload_blob(data, overwrite=True, content_settings=ContentSettings(content_type=content_type))

    async def get_blob(self, path: str) -> bytes | None:
        from azure.core.exceptions import ResourceNotFoundError

        await self._init()
        try:
            stream = await self._blobs.get_blob_client(self.CONTAINER, path).download_blob()
            return await stream.readall()
        except ResourceNotFoundError:
            return None

    async def upsert_case(self, case: CaseSummary) -> None:
        await self._init()
        entity = {"PartitionKey": "case", "RowKey": case.id, "data": case.model_dump_json(), "status": case.status.value}
        await self._table(self.T_CASES).upsert_entity(entity)

    async def get_case(self, case_id: str) -> CaseSummary | None:
        from azure.core.exceptions import ResourceNotFoundError

        await self._init()
        try:
            e = await self._table(self.T_CASES).get_entity("case", case_id)
        except ResourceNotFoundError:
            return None
        return CaseSummary.model_validate_json(e["data"])

    async def list_cases(self) -> list[CaseSummary]:
        await self._init()
        out = []
        async for e in self._table(self.T_CASES).query_entities("PartitionKey eq 'case'"):
            out.append(CaseSummary.model_validate_json(e["data"]))
        return out

    async def _audit_rows(self, case_id: str) -> list[dict]:
        await self._init()
        rows = []
        async for e in self._table(self.T_AUDIT).query_entities("PartitionKey eq @pk", parameters={"pk": case_id}):
            rows.append(json.loads(e["data"]))
        return sorted(rows, key=lambda r: r["seq"])

    async def _audit_insert(self, case_id: str, row: dict) -> bool:
        from azure.core.exceptions import ResourceExistsError

        try:  # create (not upsert): an existing seq means a concurrent append won
            await self._table(self.T_AUDIT).create_entity({"PartitionKey": case_id, "RowKey": f"{row['seq']:06d}", "data": json.dumps(row)})
            return True
        except ResourceExistsError:
            return False

    async def save_phi(self, case_id: str, mapping: dict[str, str]) -> None:
        await self._init()
        table = self._table(self.T_PHI)
        for token, value in mapping.items():
            await table.upsert_entity({"PartitionKey": case_id, "RowKey": token.strip("<>"), "value": value})

    async def load_phi(self, case_id: str) -> dict[str, str]:
        await self._init()
        out = {}
        async for e in self._table(self.T_PHI).query_entities("PartitionKey eq @pk", parameters={"pk": case_id}):
            out[f"<{e['RowKey']}>"] = e["value"]
        return out

    async def close(self) -> None:
        await self._blobs.close()
        await self._tables.close()


def build_store(settings: Settings) -> Store:
    if settings.storage_account_url and settings.table_account_url:
        return AzureStore(settings.storage_account_url, settings.table_account_url)
    return LocalStore(settings.local_data_dir)
