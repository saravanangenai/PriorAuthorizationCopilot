#!/usr/bin/env bash
# Runs ON the e2-micro VM as root (deploy.sh copies it there). Idempotent: rerun to update.
#   sudo bash setup.sh /tmp/pa-ai-poc.tgz /tmp/app.env <domain>
set -euo pipefail

TARBALL="$1"; APP_ENV="$2"; DOMAIN="$3"
APP_USER=paapp
BASE=/opt/pa-ai-poc
DATA=/var/lib/pa-ai-poc
RELEASE="$BASE/releases/$(date +%Y%m%d%H%M%S)"
export DEBIAN_FRONTEND=noninteractive

echo "==> Swap (1 GB RAM: swap absorbs pip installs and rare peaks)"
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi
sysctl -q -w vm.swappiness=10 && echo 'vm.swappiness=10' > /etc/sysctl.d/90-pa-ai-poc.conf

echo "==> Packages: Python 3.12 venv, Tesseract OCR, Caddy (HTTPS)"
apt-get update -q
apt-get install -y -q --no-install-recommends python3-venv python3-pip tesseract-ocr tesseract-ocr-eng caddy ca-certificates curl unattended-upgrades >/dev/null

echo "==> App user and folders"
id "$APP_USER" >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin "$APP_USER"
install -d -m 755 "$BASE" "$BASE/releases" /etc/pa-ai-poc
install -d -m 700 -o "$APP_USER" -g "$APP_USER" "$DATA"
install -m 644 "$APP_ENV" /etc/pa-ai-poc/app.env
install -m 755 "$(dirname "$0")/fetch_secrets.py" /usr/local/sbin/pa-ai-poc-fetch-secrets

echo "==> Code: $RELEASE"
install -d -m 755 "$RELEASE"
tar -xzf "$TARBALL" -C "$RELEASE"
chown -R root:root "$RELEASE"

echo "==> Python packages (first run takes several minutes on e2-micro)"
[[ -x "$BASE/venv/bin/python" ]] || python3 -m venv "$BASE/venv"
"$BASE/venv/bin/pip" install -q --upgrade pip
"$BASE/venv/bin/pip" install -q -r "$RELEASE/backend/requirements.txt"
if grep -q '^REDACTION_NER=presidio' /etc/pa-ai-poc/app.env; then
  "$BASE/venv/bin/pip" install -q -r "$RELEASE/backend/requirements-presidio.txt"
fi
ln -sfn "$RELEASE" "$BASE/current"
# keep the 3 newest releases
ls -1dt "$BASE"/releases/* | tail -n +4 | xargs -r rm -rf

echo "==> systemd services"
cat > /etc/systemd/system/pa-ai-poc-secrets.service <<'UNIT'
[Unit]
Description=PA AI POC - load secrets from Secret Manager
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 /usr/local/sbin/pa-ai-poc-fetch-secrets
ExecStartPost=/bin/chgrp paapp /run/pa-ai-poc /run/pa-ai-poc/secrets.env
UNIT

cat > /etc/systemd/system/pa-ai-poc.service <<'UNIT'
[Unit]
Description=PA AI POC (FastAPI + in-process worker)
Requires=pa-ai-poc-secrets.service
After=pa-ai-poc-secrets.service network-online.target

[Service]
User=paapp
Group=paapp
WorkingDirectory=/opt/pa-ai-poc/current/backend
EnvironmentFile=/etc/pa-ai-poc/app.env
EnvironmentFile=/run/pa-ai-poc/secrets.env
ExecStart=/opt/pa-ai-poc/venv/bin/gunicorn app.bff.main:app \
  --worker-class uvicorn_worker.UvicornWorker --workers 1 \
  --bind 127.0.0.1:8000 --timeout 120 --graceful-timeout 25 \
  --forwarded-allow-ips 127.0.0.1 --access-logfile -
Restart=always
RestartSec=5
# Cap the app so a runaway job is killed, not sshd or Caddy.
MemoryMax=800M
# Hardening
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/pa-ai-poc
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes

[Install]
WantedBy=multi-user.target
UNIT

echo "==> Caddy: HTTPS for $DOMAIN (Let's Encrypt certificate issued automatically)"
cat > /etc/caddy/Caddyfile <<CADDY
$DOMAIN {
	encode gzip
	request_body {
		max_size 12MB
	}
	header {
		Strict-Transport-Security "max-age=31536000"
		X-Content-Type-Options "nosniff"
		X-Frame-Options "DENY"
		Referrer-Policy "no-referrer"
		Content-Security-Policy "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; object-src 'none'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
		-Server
	}
	reverse_proxy 127.0.0.1:8000
}
CADDY

echo "==> User admin helper: pa-users"
cat > /usr/local/bin/pa-users <<'HELPER'
#!/usr/bin/env bash
# Manage login users: pa-users add <name> --roles PA.Nurse | roles | remove | list
set -a; . /etc/pa-ai-poc/app.env; set +a
cd /opt/pa-ai-poc/current/backend
exec sudo -E -u paapp /opt/pa-ai-poc/venv/bin/python -m app.login "$@"
HELPER
chmod 755 /usr/local/bin/pa-users

systemctl daemon-reload
systemctl enable -q pa-ai-poc-secrets.service pa-ai-poc.service caddy
systemctl restart pa-ai-poc-secrets.service
systemctl restart pa-ai-poc.service
systemctl reload caddy 2>/dev/null || systemctl restart caddy

echo "==> Waiting for the app"
for _ in $(seq 1 60); do
  curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS http://127.0.0.1:8000/api/health && echo
free -m
echo "Done. App memory: $(systemctl show pa-ai-poc -p MemoryCurrent --value | awk '{printf "%.0f MB", $1/1048576}')"
