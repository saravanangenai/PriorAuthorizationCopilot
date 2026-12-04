#!/usr/bin/env bash
# Deploy the PA AI POC to a free-tier e2-micro VM (1 GB RAM):
#   Ubuntu 24.04 minimal + Python 3.12 venv + systemd, Caddy HTTPS (Let's Encrypt),
#   username/password login (AUTH_MODE=jwt), Groq for chat, OpenAI (optional) for
#   embeddings, Presidio redaction, optional Langfuse. Secrets live in Secret Manager.
#
#   PROJECT=my-gcp-project ./infra/gcp-vm/deploy.sh               # first deploy and updates
#   PROJECT=... DOMAIN=pa.example.com ./infra/gcp-vm/deploy.sh    # your own domain (A record -> VM IP)
#
# Run from Git Bash, WSL or Cloud Shell with the gcloud CLI logged in. SSH goes through
# IAP (no public port 22). Synthetic data only: Groq and OpenAI are outside any BAA.
set -euo pipefail

PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
ZONE="${ZONE:-us-west1-b}"                       # free tier: us-west1, us-central1, us-east1
REGION="${ZONE%-*}"
VM="${VM:-pa-ai-poc}"
SA_NAME="${SA_NAME:-pa-ai-poc-vm}"
CHAT_MODEL="${CHAT_MODEL:-openai/gpt-oss-120b}"   # Groq model id
EMBED_MODEL="${EMBED_MODEL:-text-embedding-3-small}"
REDACTION_NER="${REDACTION_NER:-presidio}"        # presidio | none
LANGFUSE="${LANGFUSE:-false}"                     # true to send traces to Langfuse
LANGFUSE_HOST="${LANGFUSE_HOST:-https://us.cloud.langfuse.com}"
[[ -n "$PROJECT" ]] || { echo "Set PROJECT (or: gcloud config set project <id>)"; exit 1; }
SA="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SSH=(gcloud compute ssh "$VM" --zone "$ZONE" --tunnel-through-iap --quiet)

gcloud config set project "$PROJECT" >/dev/null
echo "==> Project $PROJECT, zone $ZONE, VM $VM"

echo "==> APIs"
gcloud services enable compute.googleapis.com secretmanager.googleapis.com iap.googleapis.com

# --- secrets ----------------------------------------------------------------------------------
secret_exists() { gcloud secrets describe "$1" >/dev/null 2>&1; }
put_secret() {  # name value
  printf '%s' "$2" | gcloud secrets create "$1" --replication-policy automatic --data-file=- >/dev/null
  echo "    created secret $1"
}
ask_secret() {  # name prompt required(yes/no)
  secret_exists "$1" && return 0
  local v; read -r -s -p "$2: " v; echo
  if [[ -z "$v" ]]; then
    [[ "$3" == "yes" ]] && { echo "$1 is required"; exit 1; }
    echo "    skipped $1"; return 0
  fi
  put_secret "$1" "$v"
}
echo "==> Secrets (only asked once; stored in Secret Manager)"
secret_exists pa-jwt-secret || put_secret pa-jwt-secret "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))' 2>/dev/null || openssl rand -base64 48 | tr -d '\n')"
ask_secret groq-api-key "Groq API key (gsk_...)" yes
ask_secret openai-api-key "OpenAI API key for embeddings (Enter to skip: local vectors are used)" no
if [[ "$LANGFUSE" == "true" ]]; then
  ask_secret langfuse-public-key "Langfuse public key (pk-lf-...)" yes
  ask_secret langfuse-secret-key "Langfuse secret key (sk-lf-...)" yes
fi

echo "==> Service account $SA (reads secrets only)"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name "PA AI POC VM"
for s in pa-jwt-secret groq-api-key openai-api-key langfuse-public-key langfuse-secret-key; do
  secret_exists "$s" && gcloud secrets add-iam-policy-binding "$s" --member "serviceAccount:$SA" \
    --role roles/secretmanager.secretAccessor >/dev/null
done
gcloud projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$SA" \
  --role roles/logging.logWriter --condition=None >/dev/null

echo "==> Network: static IP, HTTPS in, SSH only through IAP"
gcloud compute addresses describe "$VM-ip" --region "$REGION" >/dev/null 2>&1 || \
  gcloud compute addresses create "$VM-ip" --region "$REGION"
IP="$(gcloud compute addresses describe "$VM-ip" --region "$REGION" --format 'value(address)')"
gcloud compute firewall-rules describe "$VM-allow-web" >/dev/null 2>&1 || \
  gcloud compute firewall-rules create "$VM-allow-web" --network default --direction INGRESS \
    --allow tcp:80,tcp:443 --target-tags "$VM" --source-ranges 0.0.0.0/0
gcloud compute firewall-rules describe "$VM-allow-iap-ssh" >/dev/null 2>&1 || \
  gcloud compute firewall-rules create "$VM-allow-iap-ssh" --network default --direction INGRESS \
    --allow tcp:22 --target-tags "$VM" --source-ranges 35.235.240.0/20

DOMAIN="${DOMAIN:-${IP//./-}.sslip.io}"   # sslip.io maps the name to the IP, so HTTPS works without buying a domain

echo "==> VM (e2-micro, Ubuntu 24.04 minimal, 30 GB standard disk)"
if ! gcloud compute instances describe "$VM" --zone "$ZONE" >/dev/null 2>&1; then
  gcloud compute instances create "$VM" --zone "$ZONE" --machine-type e2-micro \
    --image-family ubuntu-minimal-2404-lts-amd64 --image-project ubuntu-os-cloud \
    --boot-disk-size 30GB --boot-disk-type pd-standard \
    --address "$IP" --tags "$VM" \
    --service-account "$SA" --scopes cloud-platform \
    --shielded-secure-boot --shielded-vtpm --shielded-integrity-monitoring
  echo "    waiting for SSH"; sleep 40
fi

echo "==> Packaging code"
TMP="$(mktemp -d)"
tar -czf "$TMP/pa-ai-poc.tgz" -C "$ROOT" \
  --exclude='./frontend/node_modules' --exclude='./.git' --exclude='*/__pycache__' --exclude='./backend/.venv' \
  --exclude='./backend/.localdata' --exclude='./backend/.env' --exclude='./dist' --exclude='./docs' \
  backend infra/gcp-vm
cat > "$TMP/app.env" <<ENV
AUTH_MODE=jwt
COOKIE_SECURE=true
JWT_TTL_MINUTES=480
LLM_PROVIDER=groq
CHAT_DEPLOYMENT=$CHAT_MODEL
REASONING_EFFORT=low
EMBEDDING_DEPLOYMENT=$EMBED_MODEL
DOCINTEL_PROVIDER=local
OCR_ENABLED=true
OCR_DPI=200
REDACTION_NER=$REDACTION_NER
RUN_WORKER_IN_PROCESS=true
LOCAL_DATA_DIR=/var/lib/pa-ai-poc
MAX_UPLOAD_MB=10
MAX_PAGES=30
LANGFUSE_TRACING=$LANGFUSE
LANGFUSE_HOST=$LANGFUSE_HOST
LOG_LEVEL=INFO
ENV

echo "==> Uploading and installing (first run: about 10 minutes)"
gcloud compute scp "$TMP/pa-ai-poc.tgz" "$TMP/app.env" "$ROOT/infra/gcp-vm/setup.sh" "$ROOT/infra/gcp-vm/fetch_secrets.py" \
  "$VM:/tmp/" --zone "$ZONE" --tunnel-through-iap --quiet
"${SSH[@]}" --command "sudo bash /tmp/setup.sh /tmp/pa-ai-poc.tgz /tmp/app.env $DOMAIN && rm -f /tmp/pa-ai-poc.tgz /tmp/app.env"
rm -rf "$TMP"

echo
echo "App: https://$DOMAIN   (the HTTPS certificate can take a minute on first deploy)"
echo "Create the first user (prompts for a password, min 12 characters):"
echo "  gcloud compute ssh $VM --zone $ZONE --tunnel-through-iap -- -t sudo pa-users add admin --roles PA.Admin,PA.Nurse,PA.Intake"
echo "Logs:   gcloud compute ssh $VM --zone $ZONE --tunnel-through-iap -- sudo journalctl -u pa-ai-poc -n 100"
