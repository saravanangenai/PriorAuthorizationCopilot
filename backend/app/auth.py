"""Who is calling: App Service built-in auth (Easy Auth) for the BFF.

With Easy Auth on, App Service signs the user in with Entra ID, keeps the
tokens server-side and sends the browser only an HttpOnly session cookie.
Each request to the app then carries X-MS-CLIENT-PRINCIPAL (base64 JSON of the
user's claims). App Service strips any client-supplied X-MS-* headers, so the
header can be trusted only when Easy Auth is enabled on the app.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from enum import StrEnum

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings, get_settings

ROLE_CLAIM_TYPES = {"roles", "http://schemas.microsoft.com/ws/2008/06/identity/claims/role"}
NAME_CLAIM_TYPES = ("preferred_username", "name", "email", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn")


class Role(StrEnum):
    INTAKE = "PA.Intake"
    NURSE = "PA.Nurse"
    ADMIN = "PA.Admin"


@dataclass(frozen=True)
class User:
    id: str
    name: str
    roles: frozenset[str]

    def has(self, *roles: Role) -> bool:
        return bool(self.roles.intersection(r.value for r in roles))


def _split(value: str) -> frozenset[str]:
    return frozenset(r.strip() for r in value.split(",") if r.strip())


def parse_client_principal(header: str) -> tuple[str, str, frozenset[str]]:
    data = json.loads(base64.b64decode(header))
    claims = data.get("claims", [])
    roles = frozenset(c["val"] for c in claims if c.get("typ") in ROLE_CLAIM_TYPES)
    name = next((c["val"] for t in NAME_CLAIM_TYPES for c in claims if c.get("typ") == t), "unknown")
    oid = next((c["val"] for c in claims if c.get("typ") in ("oid", "http://schemas.microsoft.com/identity/claims/objectidentifier")), name)
    return oid, name, roles


def current_user(request: Request, settings: Settings = Depends(get_settings)) -> User:
    if settings.auth_mode == "dev":
        return User(id=settings.dev_user, name=settings.dev_user, roles=_split(settings.dev_roles))
    if settings.auth_mode == "demo":
        # No sign-in. The UI's role switcher sends X-Demo-Roles; only known roles count.
        # This is NOT access control: use demo mode only for synthetic data.
        known = frozenset(r.value for r in Role)
        wanted = request.headers.get("x-demo-roles")
        roles = known if wanted is None else _split(wanted) & known
        return User(id="demo.user", name="Demo user", roles=roles)
    header = request.headers.get("x-ms-client-principal")
    if not header:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    try:
        oid, name, roles = parse_client_principal(header)
    except (ValueError, KeyError, json.JSONDecodeError) as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid principal") from exc
    if not roles:
        roles = _split(settings.poc_default_roles)
    return User(id=oid, name=name, roles=roles)


def require(*roles: Role):
    def _dep(user: User = Depends(current_user)) -> User:
        if not user.has(*roles):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Requires role: {' or '.join(r.value for r in roles)}")
        return user

    return _dep
