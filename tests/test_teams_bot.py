"""teams_bot: the channel's card and token, Bot Framework token checks, clicks at /teams/messages."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from aiops_copilot.config import NotificationConfig
from aiops_copilot.notify import NotificationHub
from aiops_copilot.notify.teamsbot import ISSUER, BotAuthError, BotTokenVerifier, click
from tests.test_notifications import incident

APP, TENANT, SVC = "11111111-aaaa", "tenant-1", "https://smba.trafficmanager.net/emea/"


def bot_cfg(**kw) -> NotificationConfig:
    return NotificationConfig(**{"name": "teams-bot", "kind": "teams_bot", "token_env": "TEAMS_BOT_SECRET",
                                 "channel": "19:abc@thread.tacv2", "bot": {"app_id": APP, "tenant_id": TENANT},
                                 **kw})


def test_config_needs_the_registration():
    with pytest.raises(ValueError):
        NotificationConfig(name="b", kind="teams_bot", bot={"app_id": APP})
    assert bot_cfg().bot.service_url.startswith("https://smba")


@respx.mock
def test_bot_posts_card_with_buttons(monkeypatch):
    monkeypatch.setenv("TEAMS_BOT_SECRET", "s")
    tok = respx.post(f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token").mock(
        return_value=httpx.Response(200, json={"access_token": "bf-token", "expires_in": 3600}))
    post = respx.post("https://smba.trafficmanager.net/teams/v3/conversations").mock(
        return_value=httpx.Response(201, json={"id": "c1"}))
    hub = NotificationHub([bot_cfg()], ui_url="https://aiops.example.com")
    assert [r.status for r in asyncio.run(hub.publish("incident.opened", incident()))] == ["sent"]
    asyncio.run(hub.publish("incident.resolved", incident()))
    assert tok.call_count == 1  # the token is reused
    form = dict(x.split("=") for x in tok.calls[0].request.content.decode().split("&"))
    assert form["client_id"] == APP and form["grant_type"] == "client_credentials"
    body = json.loads(post.calls[0].request.content)
    assert body["channelData"] == {"channel": {"id": "19:abc@thread.tacv2"}, "tenant": {"id": TENANT}}
    assert post.calls[0].request.headers["authorization"] == "Bearer bf-token"
    actions = body["activity"]["attachments"][0]["content"]["actions"]
    data = [a.get("data") for a in actions if a["type"] == "Action.Submit"]
    assert {"aiops": "applied", "incident": "20261208-100000-abc123"} in data
    assert {"aiops": "rate", "vote": "wrong", "incident": "20261208-100000-abc123"} in data
    assert not any("?do=" in a.get("url", "") for a in actions)


def _signed(key, **claims) -> str:
    base = {"iss": ISSUER, "aud": APP, "exp": int(time.time()) + 600, "serviceUrl": SVC}
    return "Bearer " + jwt.encode(base | claims, key, algorithm="RS256", headers={"kid": "k1"})


def test_token_checks():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    v = BotTokenVerifier()
    v._client = lambda: SimpleNamespace(get_signing_key_from_jwt=lambda t: SimpleNamespace(key=key.public_key()))
    assert v.verify(_signed(key), [APP], SVC)["aud"] == APP
    for bad in (_signed(other), _signed(key, aud="someone-else"), _signed(key, iss="https://evil"),
                _signed(key, exp=int(time.time()) - 3600), _signed(key, serviceUrl="https://evil/")):
        with pytest.raises(BotAuthError):
            v.verify(bad, [APP], SVC)
    with pytest.raises(BotAuthError):
        v.verify("", [APP], SVC)


def test_click_parsing():
    assert click({"type": "message", "value": {"aiops": "rate", "vote": "correct", "incident": "i1"}}) == \
        ("rate", "correct", "i1")
    assert click({"type": "message", "value": {"aiops": "rate", "vote": "approve", "incident": "i1"}}) is None
    assert click({"type": "message", "text": "hello"}) is None


class FakeVerifier:
    def __init__(self):
        self.ok = True

    async def averify(self, authorization, app_ids, service_url):
        if not self.ok:
            raise BotAuthError("bad token")
        return {"aud": app_ids[0], "serviceUrl": service_url}


@respx.mock
def test_clicks_rate_and_start_verification(settings, runbooks, monkeypatch):
    from aiops_copilot.pipeline import Pipeline
    from aiops_copilot.server import create_app
    from aiops_copilot.store import Store
    from aiops_copilot.verify import Verifier

    monkeypatch.setenv("TEAMS_BOT_SECRET", "s")
    respx.post(f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token").mock(
        return_value=httpx.Response(200, json={"access_token": "bf", "expires_in": 3600}))
    reply = respx.post(url__startswith=f"{SVC}v3/conversations/").mock(return_value=httpx.Response(200))
    s = settings.model_copy(update={"notifications": [bot_cfg()]})
    pipe = Pipeline(s, [], runbooks, notifier=NotificationHub([bot_cfg()]))
    store = Store(":memory:")
    store.save_incident(incident())
    fv = FakeVerifier()
    client = TestClient(create_app(pipe, store=store, verifier=Verifier(s.verification, store), bot_verifier=fv))
    iid = "20261208-100000-abc123"

    def act(value, tenant=TENANT):
        return {"type": "message", "id": "a1", "serviceUrl": SVC, "from": {"name": "Ayse Y", "aadObjectId": "o1"},
                "conversation": {"id": "19:abc@thread.tacv2;messageid=1"}, "channelData": {"tenant": {"id": tenant}},
                "value": value}

    with client:
        fv.ok = False
        assert client.post("/teams/messages", json=act({"aiops": "rate", "vote": "wrong", "incident": iid})
                           ).status_code == 401
        fv.ok = True
        assert client.post("/teams/messages", json=act({"aiops": "rate", "vote": "wrong", "incident": iid},
                                                       tenant="other")).status_code == 403
        assert client.post("/teams/messages", json={"type": "conversationUpdate", "serviceUrl": SVC,
                                                    "channelData": {"tenant": {"id": TENANT}}}).json() == {}
        r = client.post("/teams/messages", json=act({"aiops": "rate", "vote": "wrong", "incident": iid}))
        assert "rated wrong" in r.json()["done"]
        r = client.post("/teams/messages", json=act({"aiops": "applied", "incident": iid}))
        assert "Watching" in r.json()["done"]
        for _ in range(50):
            if reply.call_count >= 2:
                break
            time.sleep(0.02)
    assert store.feedback(iid)[0]["author"] == "teams:Ayse Y"
    v = store.get_incident(iid).verification
    assert v["source"] == "teams" and v["applied_by"] == "teams:Ayse Y"
    assert json.loads(reply.calls[0].request.content)["type"] == "message"


def test_no_bot_configured_is_404(settings, runbooks):
    from aiops_copilot.pipeline import Pipeline
    from aiops_copilot.server import create_app

    with TestClient(create_app(Pipeline(settings, [], runbooks))) as client:
        assert client.post("/teams/messages", json={}).status_code == 404
