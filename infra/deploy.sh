#!/usr/bin/env bash
# One-command POC deployment to Azure. Run from Azure Cloud Shell (bash) or any
# shell with Azure CLI 2.60+ signed in (`az login`) and Python 3.
#
#   ./infra/deploy.sh                      # defaults below
#   PREFIX=paai LOCATION=eastus2 ./infra/deploy.sh
#
# Creates: resource group, App Service plan (B1) with two apps (BFF + worker),
# Service Bus (Basic), Storage, Azure OpenAI (+ 2 model deployments),
# Document Intelligence, an Entra ID app registration with three app roles,
# and App Service built-in auth on the BFF. Then deploys the code to both apps.
set -euo pipefail

PREFIX="${PREFIX:-paaipoc}"
RG="${RG:-rg-${PREFIX}}"
LOCATION="${LOCATION:-eastus2}"
AI_LOCATION="${AI_LOCATION:-$LOCATION}"
DEPLOYMENT_SKU="${DEPLOYMENT_SKU:-GlobalStandard}"   # DataZoneStandard where available
APP_SERVICE_SKU="${APP_SERVICE_SKU:-B1}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Subscription: $(az account show --query name -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"

echo "==> Resource group ${RG} (${LOCATION})"
az group create -n "$RG" -l "$LOCATION" -o none

echo "==> Infrastructure (Bicep). Takes a few minutes."
az deployment group create -g "$RG" -n pa-ai-poc -f "$ROOT/infra/main.bicep" -o none \
  -p prefix="$PREFIX" aiLocation="$AI_LOCATION" deploymentSku="$DEPLOYMENT_SKU" appServiceSku="$APP_SERVICE_SKU"

out() { az deployment group show -g "$RG" -n pa-ai-poc --query "properties.outputs.$1.value" -o tsv; }
BFF="$(out bffName)"; WORKER="$(out workerName)"; BFF_URL="$(out bffUrl)"; WORKER_URL="$(out workerUrl)"

echo "==> Entra ID app registration with app roles"
APP_NAME="${PREFIX}-pa-review"
REDIRECT="${BFF_URL}/.auth/login/aad/callback"
APP_ID="$(az ad app list --display-name "$APP_NAME" --query "[0].appId" -o tsv)"
if [[ -z "$APP_ID" ]]; then
  APP_ID="$(az ad app create --display-name "$APP_NAME" --sign-in-audience AzureADMyOrg \
    --web-redirect-uris "$REDIRECT" --enable-id-token-issuance true \
    --app-roles @"$ROOT/infra/app-roles.json" --query appId -o tsv)"
else
  az ad app update --id "$APP_ID" --web-redirect-uris "$REDIRECT" --enable-id-token-issuance true
fi
SP_ID="$(az ad sp show --id "$APP_ID" --query id -o tsv 2>/dev/null || az ad sp create --id "$APP_ID" --query id -o tsv)"

echo "==> Assigning you all three roles (PA.Intake, PA.Nurse, PA.Admin)"
ME="$(az ad signed-in-user show --query id -o tsv)"
for ROLE in PA.Intake PA.Nurse PA.Admin; do
  ROLE_ID="$(az ad app show --id "$APP_ID" --query "appRoles[?value=='${ROLE}'].id | [0]" -o tsv)"
  az rest --method POST --uri "https://graph.microsoft.com/v1.0/servicePrincipals/${SP_ID}/appRoleAssignedTo" \
    --headers "Content-Type=application/json" \
    --body "{\"principalId\":\"${ME}\",\"resourceId\":\"${SP_ID}\",\"appRoleId\":\"${ROLE_ID}\"}" -o none 2>/dev/null \
    || echo "    ${ROLE}: already assigned"
done

echo "==> App Service built-in auth (Easy Auth) on the BFF"
SECRET="$(az ad app credential reset --id "$APP_ID" --display-name easyauth --years 1 --append --query password -o tsv)"
az webapp config appsettings set -g "$RG" -n "$BFF" -o none --settings MICROSOFT_PROVIDER_AUTHENTICATION_SECRET="$SECRET"
az webapp auth microsoft update -g "$RG" -n "$BFF" --yes -o none \
  --client-id "$APP_ID" --client-secret-setting-name MICROSOFT_PROVIDER_AUTHENTICATION_SECRET \
  --issuer "https://login.microsoftonline.com/${TENANT_ID}/v2.0" --allowed-audiences "api://${APP_ID}" "${APP_ID}"
az webapp auth update -g "$RG" -n "$BFF" -o none --enabled true \
  --action RedirectToLoginPage --redirect-provider azureactivedirectory --excluded-paths "[\"/api/health\"]"

if [[ -n "${LANGSMITH_API_KEY:-}" ]]; then
  # Optional tracing on the worker (the only app that calls the LLM). MVP: Key Vault reference instead.
  echo "==> LangSmith tracing on the worker (project ${LANGSMITH_PROJECT:-pa-ai-poc})"
  az webapp config appsettings set -g "$RG" -n "$WORKER" -o none --settings \
    LANGSMITH_TRACING=true LANGSMITH_API_KEY="$LANGSMITH_API_KEY" \
    LANGSMITH_PROJECT="${LANGSMITH_PROJECT:-pa-ai-poc}" LANGSMITH_ENDPOINT="${LANGSMITH_ENDPOINT:-https://api.smith.langchain.com}"
fi

echo "==> Building the package"
if command -v npm >/dev/null 2>&1; then
  (cd "$ROOT/frontend" && npm ci --no-audit --no-fund && npm run build)
else
  echo "    npm not found: using the prebuilt UI in backend/app/static"
fi
mkdir -p "$ROOT/dist"
python3 - "$ROOT/backend" "$ROOT/dist/app.zip" <<'PY'
import pathlib, sys, zipfile
src, dst = pathlib.Path(sys.argv[1]), sys.argv[2]
skip = {".localdata", "tests", "__pycache__", ".pytest_cache", ".ruff_cache", ".venv", ".env", "pyproject.toml", "requirements-dev.txt"}  # Oryx should only see requirements.txt
with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
    for p in src.rglob("*"):
        if p.is_file() and not skip.intersection(p.relative_to(src).parts):
            z.write(p, p.relative_to(src).as_posix())
print(f"    {dst}")
PY

echo "==> Deploying code to both apps (Oryx installs requirements; a few minutes)"
az webapp deploy -g "$RG" -n "$BFF" --src-path "$ROOT/dist/app.zip" --type zip -o none
az webapp deploy -g "$RG" -n "$WORKER" --src-path "$ROOT/dist/app.zip" --type zip -o none

echo "==> Smoke test"
for _ in $(seq 1 30); do curl -fsS "${BFF_URL}/api/health" >/dev/null 2>&1 && break; sleep 10; done
curl -fsS "${BFF_URL}/api/health" && echo
curl -sS "${WORKER_URL}/health" && echo

cat <<MSG

Done.
  Reviewer app: ${BFF_URL}   (sign in with your Entra ID account)
  Worker health: ${WORKER_URL}/health

Role assignments and new permissions can take a few minutes to apply. If the
worker health shows consumer_running=false, wait 5 minutes and restart it:
  az webapp restart -g ${RG} -n ${WORKER}

Logs:      az webapp log tail -g ${RG} -n ${WORKER}
Tear down: az group delete -n ${RG} --yes --no-wait && az ad app delete --id ${APP_ID}
MSG
