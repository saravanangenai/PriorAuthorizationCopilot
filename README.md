# PA AI POC: prior-authorization review on Azure, Google Cloud Run or a free e2-micro VM

A proof of concept of the *Prior Authorization AI – Production MVP Design*, cut down to the fewest Azure services that still show the full flow: upload, AI-assisted evidence review against policy, nurse decision, and audit.

> Three ways to run it from the same code:
> - **Azure**: App Service + Service Bus + Azure OpenAI + Document Intelligence, Entra ID sign-in.
> - **Google Cloud Run**: one 1 GiB service, OpenAI API, local PDF/OCR reader, demo mode. See [Deploy to Google Cloud Run](#deploy-to-google-cloud-run-1-gib).
> - **Google e2-micro VM** (free tier, 1 GB): Groq, Presidio, Langfuse, HTTPS with login. See [Deploy to an e2-micro VM](#deploy-to-an-e2-micro-vm-free-tier-1-gb).

> **Synthetic data only.** Policies, members and requests are fictional. The AI organizes evidence; a licensed clinician makes every decision. There is no deny route.

## What gets deployed (Azure)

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

## Deploy to Azure (about 15 minutes)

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
pytest -q                              # 56 tests (Presidio tests need requirements-presidio.txt)
ruff check .
```

macOS/Linux: `python3.12 -m venv .venv && source .venv/bin/activate`, then the same commands.

Locally, the BFF runs the pipeline in-process, uses the filesystem instead of Blob/Table, a mock LLM and the local document reader (text, PDF text with tables as markdown, and Tesseract OCR for scanned pages if Tesseract is installed; on Windows: `winget install UB-Mannheim.TesseractOCR`, then add it to PATH). To use real models with an OpenAI API key instead of Azure: `LLM_PROVIDER=openai` and `OPENAI_API_KEY=...` in `.env`. To use your Azure AI resources from your machine, `az login` and set `LLM_PROVIDER=azure_openai`, `AZURE_OPENAI_ENDPOINT`, `DOCINTEL_PROVIDER=azure`, `DOCINTEL_ENDPOINT` (your account needs the *Cognitive Services OpenAI User* and *Cognitive Services User* roles).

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

## Deploy to Google Cloud Run (1 GiB)

One Cloud Run service runs everything: the BFF, the React UI and the pipeline worker (in-process queue). No Azure resources are used.

| Piece | On Cloud Run |
|---|---|
| Compute | 1 service, **1 GiB**, 1 vCPU, `--no-cpu-throttling` (the worker keeps running after the upload request returns), min 0 / max 1 instance |
| AI | **OpenAI API**: `gpt-5.4-mini` (reasoning effort low) and `text-embedding-3-small`; key in **Secret Manager** |
| Documents | Local reader: pdfplumber (text + tables as markdown), **Tesseract OCR** for scanned pages, one page at a time |
| Data | Files on a **Cloud Storage bucket mounted at `/data`** (cases, audit chain, PHI vault, originals), so nothing is lost on restart |
| Restart safety | On startup, unfinished cases are re-queued; checkpointed steps resume instead of repeating |
| Sign-in | **Demo mode**: no sign-in, role switcher in the header (All / Intake / Nurse / Admin) |
| Access | **Private by default** (Cloud Run IAM); open it with `gcloud run services proxy`. `PUBLIC=true` makes it public |

Measured memory (gunicorn, 1 worker, two 30-page scans OCR'd back to back): **86 MB idle, 236 MB peak**.

### Deploy

From Git Bash, WSL or Cloud Shell, with the gcloud CLI logged in (`gcloud auth login`). Cloud Build builds `backend/Dockerfile`; no local Docker needed.

```bash
cd PriorAuthorization
OPENAI_API_KEY=sk-... PROJECT=<gcp-project-id> ./infra/gcp/deploy.sh   # prompts for the key if not set
gcloud run services proxy pa-ai-poc --region us-west2 --port 8080      # then open http://localhost:8080
```

Options: `REGION` (default `us-west2`), `SERVICE`, `BUCKET`, `CHAT_MODEL`, `EMBED_MODEL`, `PUBLIC=true`, and `LANGSMITH_API_KEY` for tracing. Rerun the script to redeploy. To rotate the key: `printf '%s' "$NEW_KEY" | gcloud secrets versions add openai-api-key --data-file=-`, then redeploy.

Tear down: `gcloud run services delete pa-ai-poc --region us-west2`, `gcloud storage rm -r gs://<project>-pa-ai-poc-data`, `gcloud secrets delete openai-api-key`.

### Cloud Run limits to know
- **Demo mode is not access control.** Keep the service private, or use synthetic data only and set a spending limit on your OpenAI project before `PUBLIC=true`.
- **OpenAI API is outside Microsoft's and Google's BAAs.** Synthetic data only, unless your organization has a BAA with OpenAI (with zero data retention).
- **One instance** (`max-instances 1`): the in-memory queue and file store need a single process. To scale out: Pub/Sub for the queue and Firestore or Cloud SQL for cases.
- **Scanned forms:** OCR reads text but not checkboxes or table columns reliably. Scanned ARFs usually go to the model fallback or intake staff for codes and urgency. Digital PDFs parse fully.

## Deploy to an e2-micro VM (free tier, 1 GB)

One always-on VM runs everything behind HTTPS with a real login.

| Piece | On the VM |
|---|---|
| Machine | **e2-micro** (2 shared vCPU, 1 GB RAM), Ubuntu 24.04 minimal, 30 GB standard disk, **us-west1** (free-tier regions: us-west1, us-central1, us-east1); 2 GB swap file |
| Run | Python 3.12 venv + **systemd** (restarts on failure and reboot, capped at 800 MB, sandboxed); one gunicorn worker on `127.0.0.1:8000` |
| HTTPS | **Caddy** with a free Let's Encrypt certificate. No domain needed: `<ip>.sslip.io` points to the VM's static IP. Or set `DOMAIN` to your own |
| Sign-in | `AUTH_MODE=jwt`: username/password (argon2id hashes), session in an HttpOnly, Secure, SameSite=Strict cookie, 8-hour expiry, 5 failed tries per 5 min, roles re-read on every request |
| AI | **Groq** `openai/gpt-oss-120b` for chat; **OpenAI** `text-embedding-3-small` if you give a key, otherwise local hashed vectors (BM25 still does most of the policy matching) |
| PHI redaction | Pattern rules (CIN, MRN, SSN, phone, DOB, address, labeled names) + **Presidio** names in free text |
| Tracing | **Langfuse** (optional, `LANGFUSE=true`): one trace per case with the model calls nested |
| Secrets | **Secret Manager**: Groq, OpenAI, Langfuse keys and the session-signing key. Loaded at boot into `/run` (memory only) |
| Access | Ports 80/443 open; SSH only through **IAP** (no public port 22) |
| Data | `/var/lib/pa-ai-poc` on the VM's disk |

Measured memory for the app with Presidio on (gunicorn, two 30-page scans OCR'd back to back): **251 MB idle, 396 MB peak**. With Ubuntu minimal and Caddy, expect about 650–700 MB in use. OCR is slower on e2-micro's shared CPU than on a laptop.

### Deploy

From Git Bash, WSL or Cloud Shell, logged in with `gcloud auth login`:

```bash
cd PriorAuthorization
PROJECT=<gcp-project-id> ./infra/gcp-vm/deploy.sh           # asks for the Groq key (and optional OpenAI key) once
# create the first user (asks for a password, min 12 characters)
gcloud compute ssh pa-ai-poc --zone us-west1-b --tunnel-through-iap -- -t sudo pa-users add admin --roles PA.Admin,PA.Nurse,PA.Intake
```

Open the printed `https://...sslip.io` address and sign in. More users: `sudo pa-users add nurse1 --roles PA.Nurse`; also `pa-users roles`, `remove`, `list`.

Options: `ZONE` (default `us-west1-b`), `DOMAIN`, `CHAT_MODEL`, `EMBED_MODEL`, `REDACTION_NER=none` (saves ~180 MB), `LANGFUSE=true`, `LANGFUSE_HOST`. Rerun the script to deploy new code (it keeps the last 3 releases).

Operate:
- Logs: `gcloud compute ssh pa-ai-poc --zone us-west1-b --tunnel-through-iap -- sudo journalctl -u pa-ai-poc -n 100`
- Memory: `... -- free -m` and `systemctl status pa-ai-poc`
- Rotate a key: `printf '%s' "$NEW" | gcloud secrets versions add groq-api-key --data-file=-`, then `sudo systemctl restart pa-ai-poc-secrets pa-ai-poc` on the VM
- Backup: `gcloud compute disks snapshot pa-ai-poc --zone us-west1-b`

Costs: the e2-micro VM and 30 GB standard disk are in the free tier. The **static external IP**, outbound traffic above 1 GB/month, snapshots, Groq/OpenAI usage and Langfuse beyond its free plan can cost money. Set a budget alert.

Tear down: `gcloud compute instances delete pa-ai-poc --zone us-west1-b`, `gcloud compute addresses delete pa-ai-poc-ip --region us-west1`, `gcloud compute firewall-rules delete pa-ai-poc-allow-web pa-ai-poc-allow-iap-ssh`, and the secrets.

**Still synthetic data only:** Groq, OpenAI and Langfuse cloud are not covered by a HIPAA BAA here, and a single VM has no high availability.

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
backend/app/platform/   adapters: Storage (Blob/Table or local), queue (Service Bus or local), AI (Azure OpenAI, OpenAI, Groq or mock; Document Intelligence or local PDF/OCR), tracing (LangSmith, Langfuse)
backend/app/login.py    username/password login and the user admin CLI (AUTH_MODE=jwt)
backend/Dockerfile      Cloud Run image (Python 3.12 + Tesseract)
backend/guidelines/     YAML decision trees (versioned)
backend/policies/       synthetic coverage policies
backend/prompts/        versioned prompts
frontend/               React + TypeScript + Vite
infra/                  Azure: main.bicep, app-roles.json, deploy.sh · Cloud Run: gcp/deploy.sh · VM: gcp-vm/ (deploy.sh, setup.sh, fetch_secrets.py)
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
