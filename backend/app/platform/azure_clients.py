"""One place that builds Azure clients, always with Entra ID (managed identity
on App Service, `az login` on a developer machine). No keys anywhere."""

from __future__ import annotations

from functools import lru_cache

from azure.identity.aio import DefaultAzureCredential


@lru_cache
def credential() -> DefaultAzureCredential:
    return DefaultAzureCredential()
