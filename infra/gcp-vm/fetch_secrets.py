#!/usr/bin/env python3
"""Runs on the VM at boot (pa-ai-poc-secrets.service): reads the app's secrets from
Secret Manager with the VM's service account and writes them to a root-owned file
in /run (memory only, gone on reboot). The app service loads that file.

Standard library only, so it works before the app's virtualenv exists.
"""

import base64
import json
import os
import sys
import urllib.error
import urllib.request

OUT = "/run/pa-ai-poc/secrets.env"
# Environment variable -> Secret Manager secret name. Missing optional secrets are skipped.
SECRETS = {
    "JWT_SECRET": ("pa-jwt-secret", True),
    "GROQ_API_KEY": ("groq-api-key", False),
    "OPENAI_API_KEY": ("openai-api-key", False),
    "LANGFUSE_PUBLIC_KEY": ("langfuse-public-key", False),
    "LANGFUSE_SECRET_KEY": ("langfuse-secret-key", False),
}
META = "http://metadata.google.internal/computeMetadata/v1"


def _get(url: str, headers: dict[str, str]) -> bytes:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 (fixed Google endpoints)
        return resp.read()


def main() -> int:
    meta = {"Metadata-Flavor": "Google"}
    project = _get(f"{META}/project/project-id", meta).decode()
    token = json.loads(_get(f"{META}/instance/service-accounts/default/token", meta))["access_token"]
    auth = {"Authorization": f"Bearer {token}"}
    lines = []
    for env, (name, required) in SECRETS.items():
        url = f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets/{name}/versions/latest:access"
        try:
            payload = json.loads(_get(url, auth))["payload"]["data"]
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and not required:
                continue
            print(f"secret {name}: HTTP {exc.code}", file=sys.stderr)
            return 1
        value = base64.b64decode(payload).decode().strip()
        if "\n" in value:
            print(f"secret {name}: must be a single line", file=sys.stderr)
            return 1
        lines.append(f"{env}={value}")
    os.makedirs(os.path.dirname(OUT), mode=0o750, exist_ok=True)
    fd = os.open(OUT, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o640)
    with os.fdopen(fd, "w") as fh:
        fh.write("\n".join(lines) + "\n")
    print(f"wrote {len(lines)} secrets to {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
