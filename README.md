# PA AI POC: prior-authorization review on Azure (minimal services)

A proof of concept of the *Prior Authorization AI – Production MVP Design*, cut down to the fewest Azure services that still show the full flow: upload, AI-assisted evidence review against policy, nurse decision, and audit.

> **Synthetic data only.** Policies, members and requests are fictional. The AI organizes evidence; a licensed clinician makes every decision. There is no deny route.

## What gets deployed

| Azure resource | Purpose |
|---|---|
| App Service plan (Linux, B1) | Hosts both apps |
| App Service app: **BFF** | Backend for frontend: serves the React reviewer UI and `/api`. App Service built-in auth (Entra ID) keeps tokens server-side; the browser only has a session cookie |
| App Service app: **worker** | Same code; consumes the Service Bus queue and runs the AI pipeline. Exposes only `/health` |
| Service Bus (Basic) | Queue `cases-to-process` (case IDs only; dead-letter after 5 tries) |
| Storage account | Blob: originals, step checkpoints, results. Table: cases, per-case hash-chained audit, PHI token vault |
| Azure OpenAI | `gpt-5.4-mini` (evidence agent, intake fallback) and `text-embedding-3-small` (policy search), via the GA v1 API |
| Document Intelligence | `prebuilt-layout` OCR with markdown output |
| Entra ID app registration | Sign-in, plus app roles `PA.Intake`, `PA.Nurse`, `PA.Admin` |

Managed identity everywhere; key-based auth is disabled on Storage, Service Bus and both AI resources.

## Deploy (about 15 minutes)

`deploy.sh` is a bash script. On Windows, run it from **Git Bash** or **WSL**, or upload the folder to **Azure Cloud Shell (bash)**. You need Azure CLI 2.60+, Python 3 and `az login`:

```bash
cd PriorAuthorization
PREFIX=paaipoc LOCATION=eastus2 ./infra/deploy.sh
```

The script creates everything, registers the Entra app, assigns **you** all three roles, turns on built-in auth, deploys the code to both apps and smoke-tests them. Open the printed URL and sign in.

Options (environment variables): `PREFIX`, `RG`, `LOCATION`, `AI_LOCATION` (if the model isn't available in `LOCATION`), `DEPLOYMENT_SKU` (`GlobalStandard` default; `DataZoneStandard` keeps processing in the US data zone), `APP_SERVICE_SKU`.

Before the first run, preview what Bicep will create:

```bash
az bicep build -f infra/main.bicep
az group create -n rg-paaipoc -l eastus2
az deployment group what-if -g rg-paaipoc -f infra/main.bicep -p prefix=paaipoc
```

**Tear down:** `az group delete -n rg-paaipoc --yes --no-wait` and delete the app registration (the script prints the command).

## Try it

1. **Upload**: choose a file from `backend/samples/` (synthetic requests):

   | Sample | Shows |
   |---|---|
   | `01_mri_complete.txt` | All criteria met |
   | `02_mri_incomplete.txt` | Criteria not met / missing |
   | `03_wheelchair_urgent.txt` | Urgent (72 h), request more info |
   | `04_pt_inactive_member.txt` | Inactive member → intake staff |
   | `05_unrelated_letter.txt` | Not a PA request → intake staff |
   | `06_arf_mri.md` | CalOptima ARF layout as Document Intelligence returns it: ☒ checkboxes, Client Index # (CIN), referring vs rendering NPI, CPT/QTY in the procedures table. Works locally |
   | `06_arf_mri.pdf`, `06_arf_mri_scanned.pdf` | The same ARF as a digital PDF and an image-only scan. Use with Document Intelligence (Azure); locally the table can't be read, so they go to intake staff |
2. **Queue**: cases appear sorted by regulatory due date (CalOptima: 72 hours urgent; routine within 5 working days, never more than 14 calendar days) once the worker finishes (usually under a minute).
3. **Case**: criteria checklist decided by the YAML tree, each with a verified quote and the policy passage; draft letter; "Show member details" (logged); open the original; record a decision.
4. **Operations** (admin): route mix and reviewer override rate.

## Run locally (no Azure needed)

Windows (PowerShell), Python 3.12:

```powershell
cd C:\Coding\KrishNaik\End2EndProjects\PriorAuthorization\backend
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements-dev.txt
copy .env.example .env                 # optional; defaults need nothing
uvicorn app.bff.main:app --port 8000   # open http://localhost:8000
pytest -q                              # 26 tests
ruff check .
```

macOS/Linux: `python3.12 -m venv .venv && source .venv/bin/activate`, then the same commands.

Locally, the BFF runs the pipeline in-process, uses the filesystem instead of Blob/Table, a mock LLM and a local text/PDF reader. To use your Azure AI resources from your machine, `az login` and set `LLM_PROVIDER=azure_openai`, `AZURE_OPENAI_ENDPOINT`, `DOCINTEL_PROVIDER=azure`, `DOCINTEL_ENDPOINT` (your account needs the *Cognitive Services OpenAI User* and *Cognitive Services User* roles).

### Optional: LangSmith tracing

Set in `backend/.env` (US region shown):

```dotenv
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=lsv2_pt_...
LANGSMITH_PROJECT=pa-ai-poc-dev
LANGSMITH_ENDPOINT=https://api.smith.langchain.com
```

Each case becomes one `process_case` trace (case ID only as input), with the Azure OpenAI calls nested under it. The mock LLM makes no model calls, so use `LLM_PROVIDER=azure_openai` to see them. Only redacted text reaches the model, but LangSmith is outside the Microsoft BAA: keep tracing to synthetic data. In Azure, `LANGSMITH_API_KEY=... ./infra/deploy.sh` sets it on the worker (MVP: Key Vault reference).

Frontend development: `cd frontend && npm install && npm run dev` (proxies `/api` to port 8000). `npm run build` writes into `backend/app/static`, which the BFF serves; a prebuilt copy is included.

## Pipeline (worker)

Parse (Document Intelligence) → redact PHI (tokens; vault in Table) → intake (rules first, LLM fallback) → eligibility (synthetic) → retrieve policy (hybrid BM25 + vectors, filtered by CPT) → evidence agent (LLM quotes) → word-for-word citation check → YAML criteria tree decides → router (no deny) → template letter → ready. Each step is checkpointed in Blob, so retries never repeat model calls.

## CI

`.github/workflows/ci.yml` runs on every push and pull request: ruff lint and format check, pytest (local mode, mock AI, no Azure), the frontend type-check and build, a Bicep compile and a deploy-script syntax check.

## CalOptima specifics

- **Timeframes** (`app/models.py`): urgent 72 hours; routine 5 working days, never more than 14 calendar days from the request (CalOptima GG.1500 / provider manual F1, stricter than the CMS-0057-F 7 days). While a case waits for more information, the 14-day cap is the deadline. Holidays aren't modeled.
- **ARF parsing** (`app/pipeline/intake_rules.py`): ticked checkboxes decide urgency; procedure tables give CPT/HCPCS and quantity; the referring provider's NPI is chosen over the rendering provider's; "Client Index # (CIN)" is the member ID.

## Repository layout

```
backend/app/bff/        BFF: FastAPI API + serves the React build
backend/app/worker/     Worker: Service Bus consumer + /health
backend/app/pipeline/   redaction, intake rules, knowledge (policies, prompts, trees), criteria, run
backend/app/platform/   adapters: Storage (Blob/Table or local), queue (Service Bus or local), AI (Azure or mock), tracing
backend/guidelines/     YAML decision trees (versioned)
backend/policies/       synthetic coverage policies
backend/prompts/        versioned prompts
frontend/               React + TypeScript + Vite
infra/                  main.bicep, app-roles.json, deploy.sh
.github/workflows/      ci.yml
docs/                   POC design
```

## Known POC limits (see the POC design doc for the path to MVP)

- Table Storage instead of Azure SQL: no ledger tables or Always Encrypted; audit is a per-case hash chain.
- In-memory policy index instead of Azure AI Search; policies ship with the code.
- Regex redaction instead of Presidio; no Prompt Shields scan.
- Public endpoints with Entra ID and RBAC; no Front Door, WAF, private endpoints or VNet.
- Easy Auth uses a client secret stored as an app setting (move to Key Vault or a federated credential for MVP).
- One region, B1 plan, no zone redundancy; logs via App Service log stream (no Application Insights).
- Case claiming isn't concurrency-safe across instances.
