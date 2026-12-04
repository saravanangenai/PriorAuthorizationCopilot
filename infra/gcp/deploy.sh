#!/usr/bin/env bash
# Deploy the PA AI POC to Google Cloud Run: one 1 GiB service, in-process worker,
# OpenAI API (key in Secret Manager), local PDF/OCR reader, data on a Cloud Storage
# volume, demo mode (no sign-in). Synthetic data only.
#
#   PROJECT=my-gcp-project ./infra/gcp/deploy.sh             # private (default)
#   PROJECT=my-gcp-project PUBLIC=true ./infra/gcp/deploy.sh # anyone with the URL
#
# Needs: gcloud CLI (logged in), Owner or Editor + IAM Admin on the project.
# No local Docker: Cloud Build builds backend/Dockerfile.
set -euo pipefail

PROJECT="${PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
REGION="${REGION:-us-west2}"                 # Los Angeles
SERVICE="${SERVICE:-pa-ai-poc}"
BUCKET="${BUCKET:-${PROJECT}-pa-ai-poc-data}"
SA_NAME="${SA_NAME:-pa-ai-poc-run}"
SECRET="${SECRET:-openai-api-key}"
CHAT_MODEL="${CHAT_MODEL:-gpt-5.4-mini}"
EMBED_MODEL="${EMBED_MODEL:-text-embedding-3-small}"
PUBLIC="${PUBLIC:-false}"
[[ -n "$PROJECT" ]] || { echo "Set PROJECT (or run: gcloud config set project <id>)"; exit 1; }
SA="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"

echo "==> Project $PROJECT, region $REGION, service $SERVICE"
gcloud config set project "$PROJECT" >/dev/null

echo "==> Enabling APIs"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com storage.googleapis.com iam.googleapis.com

echo "==> Service account $SA"
gcloud iam service-accounts describe "$SA" >/dev/null 2>&1 || \
  gcloud iam service-accounts create "$SA_NAME" --display-name "PA AI POC (Cloud Run)"

echo "==> Bucket gs://$BUCKET (cases, audit log, PHI vault, uploaded files)"
gcloud storage buckets describe "gs://$BUCKET" >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$BUCKET" --location "$REGION" \
    --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" \
  --member "serviceAccount:$SA" --role roles/storage.objectUser >/dev/null

echo "==> Secret $SECRET (OpenAI API key)"
if ! gcloud secrets describe "$SECRET" >/dev/null 2>&1; then
  if [[ -z "${OPENAI_API_KEY:-}" ]]; then
    read -r -s -p "OpenAI API key (input hidden): " OPENAI_API_KEY; echo
  fi
  printf '%s' "$OPENAI_API_KEY" | gcloud secrets create "$SECRET" --replication-policy automatic --data-file=-
fi
gcloud secrets add-iam-policy-binding "$SECRET" \
  --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor >/dev/null

SECRETS="OPENAI_API_KEY=${SECRET}:latest"
ENV_VARS="AUTH_MODE=demo,LLM_PROVIDER=openai,CHAT_DEPLOYMENT=${CHAT_MODEL},EMBEDDING_DEPLOYMENT=${EMBED_MODEL}"
ENV_VARS+=",REASONING_EFFORT=low,DOCINTEL_PROVIDER=local,OCR_ENABLED=true,RUN_WORKER_IN_PROCESS=true"
ENV_VARS+=",LOCAL_DATA_DIR=/data,MAX_UPLOAD_MB=10,MAX_PAGES=30,LOG_LEVEL=INFO"
if [[ -n "${LANGSMITH_API_KEY:-}" ]]; then
  gcloud secrets describe langsmith-api-key >/dev/null 2>&1 || \
    printf '%s' "$LANGSMITH_API_KEY" | gcloud secrets create langsmith-api-key --replication-policy automatic --data-file=-
  gcloud secrets add-iam-policy-binding langsmith-api-key --member "serviceAccount:$SA" \
    --role roles/secretmanager.secretAccessor >/dev/null
  SECRETS+=",LANGSMITH_API_KEY=langsmith-api-key:latest"
  ENV_VARS+=",LANGSMITH_TRACING=true,LANGSMITH_PROJECT=${LANGSMITH_PROJECT:-pa-ai-poc}"
fi

AUTH_FLAG="--no-allow-unauthenticated"
[[ "$PUBLIC" == "true" ]] && AUTH_FLAG="--allow-unauthenticated"

echo "==> Building with Cloud Build and deploying (about 5 minutes)"
# --no-cpu-throttling: the worker runs after the upload request returns, so CPU must stay on.
# --max-instances 1:   one process owns the in-memory queue and the file store.
gcloud run deploy "$SERVICE" \
  --source "$ROOT/backend" \
  --region "$REGION" \
  --service-account "$SA" \
  --memory 1Gi --cpu 1 \
  --no-cpu-throttling \
  --min-instances 0 --max-instances 1 \
  --concurrency 20 --timeout 300 \
  --execution-environment gen2 \
  --add-volume "name=data,type=cloud-storage,bucket=${BUCKET}" \
  --add-volume-mount "volume=data,mount-path=/data" \
  --set-env-vars "$ENV_VARS" \
  --set-secrets "$SECRETS" \
  "$AUTH_FLAG" \
  --quiet

URL="$(gcloud run services describe "$SERVICE" --region "$REGION" --format 'value(status.url)')"
echo
echo "Deployed: $URL"
if [[ "$PUBLIC" == "true" ]]; then
  echo "==> Smoke test"
  curl -fsS "$URL/api/health" && echo
  echo "WARNING: public URL, no sign-in. Anyone with it can use your OpenAI key. Synthetic data only."
else
  echo "Private service. Open it through an authenticated local proxy:"
  echo "  gcloud run services proxy $SERVICE --region $REGION --port 8080"
  echo "  then browse http://localhost:8080"
fi
echo "Logs:  gcloud run services logs read $SERVICE --region $REGION --limit 50"
