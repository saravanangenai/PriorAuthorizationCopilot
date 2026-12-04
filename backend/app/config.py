"""Settings from environment variables (App Service app settings in Azure).

The POC uses managed identity for every Azure service, so no keys or
connection strings appear here; only endpoints and names.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent  # backend/


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    environment: Literal["local", "azure"] = "local"
    log_level: str = "INFO"

    # --- Auth --------------------------------------------------------------
    # easyauth: App Service built-in auth signs users in (Entra ID) and injects
    #           X-MS-CLIENT-PRINCIPAL; the browser only holds a session cookie (BFF).
    # dev:      local runs; the user and roles come from DEV_USER / DEV_ROLES.
    # demo:     hosted demo with NO sign-in (e.g. Cloud Run). Everyone is a demo
    #           user; the UI's role switcher picks roles. Synthetic data only.
    # jwt:      username/password login (users file + argon2), session in an HttpOnly
    #           cookie. For the public e2-micro VM behind Caddy HTTPS.
    auth_mode: Literal["easyauth", "dev", "demo", "jwt"] = "dev"
    jwt_secret: SecretStr | None = None  # required for jwt; generated on the VM, never committed
    jwt_ttl_minutes: int = 480  # one shift
    users_file: Path | None = None  # default: <LOCAL_DATA_DIR>/users.json
    cookie_secure: bool = True  # False only for plain-http local testing
    dev_user: str = "dev.nurse@example.com"
    dev_roles: str = "PA.Intake,PA.Nurse,PA.Admin"
    # Roles given to a signed-in user whose token has no app roles (single-user POC).
    poc_default_roles: str = ""

    # --- Azure resources (managed identity) ---------------------------------
    storage_account_url: str | None = None  # https://<acct>.blob.core.windows.net
    table_account_url: str | None = None  # https://<acct>.table.core.windows.net
    servicebus_namespace: str | None = None  # <ns>.servicebus.windows.net
    servicebus_queue: str = "cases-to-process"
    queue_max_delivery: int = 5  # must match the queue's maxDeliveryCount

    # --- AI ----------------------------------------------------------------
    llm_provider: Literal["azure_openai", "openai", "groq", "mock"] = "mock"
    azure_openai_endpoint: str | None = None
    openai_api_key: SecretStr | None = None  # LLM_PROVIDER=openai; Secret Manager on Cloud Run
    openai_base_url: str | None = None  # optional; default https://api.openai.com/v1
    # LLM_PROVIDER=groq: chat on Groq (OpenAI-compatible API). Groq has no embeddings,
    # so embeddings use OpenAI when OPENAI_API_KEY is set, else local hashed vectors
    # (keyword BM25 still does most of the policy matching).
    groq_api_key: SecretStr | None = None
    groq_base_url: str = "https://api.groq.com/openai/v1"
    chat_deployment: str = "gpt-5.4-mini"
    reasoning_effort: str | None = "low"  # gpt-5 family; set empty for non-reasoning models
    llm_temperature: float | None = None  # only for non-reasoning models (e.g. 0)
    embedding_deployment: str = "text-embedding-3-small"
    docintel_provider: Literal["azure", "local"] = "local"
    docintel_endpoint: str | None = None
    # Local reader (DOCINTEL_PROVIDER=local): pdfplumber text + tables as markdown,
    # Tesseract OCR for pages without a text layer. Pages are processed one at a
    # time so a 30-page scan stays well inside a 1 GB container.
    ocr_enabled: bool = True
    ocr_dpi: int = 200
    ocr_lang: str = "eng"
    ocr_psm: int = 6
    # PHI redaction: pattern rules always; plus Presidio name detection when "presidio"
    # (needs presidio-analyzer and the spaCy en_core_web_sm model; ~180 MB RAM).
    redaction_ner: Literal["none", "presidio"] = "none"  # Tesseract page layout: 6 = one block; keeps form table columns on one line

    # --- Optional LangSmith tracing (off by default) --------------------------
    # Traces carry prompts and model output. The pipeline only sends redacted
    # text to the LLM, but LangSmith is outside the Microsoft BAA: use synthetic
    # data, or a self-hosted LangSmith, before turning this on with real members.
    langsmith_tracing: bool = False
    langsmith_api_key: SecretStr | None = None  # local .env, or a Key Vault reference in Azure
    langsmith_project: str = "pa-ai-poc"
    langsmith_endpoint: str = "https://api.smith.langchain.com"  # US; EU: https://eu.api.smith.langchain.com
    # Optional Langfuse tracing (off by default); same rules as LangSmith above.
    langfuse_tracing: bool = False
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_host: str = "https://us.cloud.langfuse.com"

    # --- Local mode (no Azure) ---------------------------------------------------
    local_data_dir: Path = BASE_DIR / ".localdata"
    run_worker_in_process: bool = True  # local only: BFF also runs the pipeline

    # --- Pipeline ------------------------------------------------------------------
    max_upload_mb: int = 10
    max_pages: int = 30
    rag_top_k: int = 4
    guidelines_dir: Path = BASE_DIR / "guidelines"
    policies_dir: Path = BASE_DIR / "policies"
    prompts_dir: Path = BASE_DIR / "prompts"
    members_file: Path = BASE_DIR / "data" / "members.json"
    static_dir: Path = BASE_DIR / "app" / "static"

    @property
    def resolved_users_file(self) -> Path:
        return self.users_file or (self.local_data_dir / "users.json")

    @property
    def is_azure(self) -> bool:
        return self.environment == "azure"


@lru_cache
def get_settings() -> Settings:
    return Settings()
