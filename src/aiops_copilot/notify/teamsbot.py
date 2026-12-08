"""Incoming requests from the Bot Framework for the teams_bot channel (docs/notifications.md#teams-bot).

Every request carries a JWT signed by the Bot Framework. It is accepted only if the signature checks out against
the Bot Framework's published keys, the issuer is https://api.botframework.com, the audience is one of our bots'
app ids, and the token's serviceUrl matches the activity's. Clicks from other tenants are refused.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

OPENID_URL = "https://login.botframework.com/v1/.well-known/openidconfiguration"
ISSUER = "https://api.botframework.com"


class BotAuthError(Exception):
    pass


class BotTokenVerifier:
    """Checks Bot Framework tokens; the signing keys are fetched once and kept for a day."""

    def __init__(self, openid_url: str = OPENID_URL, ttl_s: float = 86400):
        self.openid_url = openid_url
        self.ttl_s = ttl_s
        self._jwks: Any = None
        self._at = 0.0

    def _client(self) -> Any:
        try:
            import jwt  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - the image ships it
            raise BotAuthError("teams_bot needs PyJWT: pip install 'aiops-copilot[teams]'") from exc
        if self._jwks is None or time.time() - self._at > self.ttl_s:
            cfg = httpx.get(self.openid_url, timeout=10).raise_for_status().json()
            self._jwks = jwt.PyJWKClient(cfg["jwks_uri"], cache_keys=True)
            self._at = time.time()
        return self._jwks

    def verify(self, authorization: str, app_ids: list[str], service_url: str) -> dict[str, Any]:
        import jwt  # noqa: PLC0415

        if not authorization.startswith("Bearer "):
            raise BotAuthError("missing bearer token")
        token = authorization.removeprefix("Bearer ").strip()
        try:
            key = self._client().get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=app_ids, issuer=ISSUER,
                                leeway=300, options={"require": ["exp", "iss", "aud"]})
        except jwt.PyJWTError as exc:
            raise BotAuthError(f"bad token: {exc}") from exc
        if claims.get("serviceUrl") and claims["serviceUrl"].rstrip("/") != service_url.rstrip("/"):
            raise BotAuthError("serviceUrl in the token does not match the activity")
        return claims

    async def averify(self, authorization: str, app_ids: list[str], service_url: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.verify, authorization, app_ids, service_url)


def click(activity: dict[str, Any]) -> tuple[str, str | None, str] | None:
    """(what, vote, incident id) from an Action.Submit click on one of our cards, else None."""
    v = activity.get("value")
    if activity.get("type") != "message" or not isinstance(v, dict) or v.get("aiops") not in ("rate", "applied"):
        return None
    vote = v.get("vote") if v.get("aiops") == "rate" else None
    if v.get("aiops") == "rate" and vote not in ("correct", "partial", "wrong"):
        return None
    return v["aiops"], vote, str(v.get("incident") or "")


def tenant(activity: dict[str, Any]) -> str | None:
    return ((activity.get("channelData") or {}).get("tenant") or {}).get("id") or \
        (activity.get("conversation") or {}).get("tenantId")
