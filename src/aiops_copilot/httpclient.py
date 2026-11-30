"""HTTP clients for the read-only sources, built from an HttpAuth block."""

from __future__ import annotations

import os

import httpx

from .config import HttpAuth


def _secret(env: str, what: str) -> str:
    value = os.environ.get(env)
    if not value:
        raise RuntimeError(f"{what}: environment variable {env} is not set")
    return value


def build_client(auth: HttpAuth | None = None, timeout: float = 15.0) -> httpx.AsyncClient:
    auth = auth or HttpAuth()
    headers = dict(auth.headers)
    if auth.token_env:
        headers["Authorization"] = f"Bearer {_secret(auth.token_env, 'bearer token')}"
    basic = None
    if auth.username:
        basic = httpx.BasicAuth(auth.username, _secret(auth.password_env, "basic auth") if auth.password_env else "")
    verify: str | bool = auth.ca_file or True
    return httpx.AsyncClient(timeout=timeout, headers=headers, auth=basic, verify=verify)
