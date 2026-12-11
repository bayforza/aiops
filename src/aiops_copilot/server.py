"""HTTP API: alert webhooks (one per input, docs/inputs.md), incident API for the UI, feedback, statistics."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import os
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, integrations
from .auth import COOKIE, Authenticator, AuthError, User
from .correlate import Correlator
from .gateway import fetch_usage
from .inputs import InputError, InputHub
from .models import ActionRecord, Alert, Incident, utcnow
from .notify import step_record
from .notify.channels import SLACK_ACTIONS
from .notify.teamsbot import BotAuthError, BotTokenVerifier
from .notify.teamsbot import click as teams_click
from .notify.teamsbot import tenant as teams_tenant
from .pipeline import Pipeline
from .stats import compute
from .store import Store

log = logging.getLogger("aiops.server")
UI_DIR = Path(__file__).parent / "ui"

Vote = Literal["correct", "partial", "wrong"]


class FeedbackIn(BaseModel):
    root_cause: Vote | None = None
    fix: Vote | None = None
    comment: str = Field("", max_length=2000)
    author: str | None = Field(None, max_length=100)


class StatusIn(BaseModel):
    status: Literal["open", "acknowledged", "resolved"]


class AppliedIn(BaseModel):
    note: str = Field("", max_length=500)


class DecisionIn(BaseModel):
    steps: list[str] | None = None  # step ids; unset = every step waiting for approval
    note: str = Field("", max_length=500)


class LoginIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=200)
    password: str = Field(..., max_length=500)


# Which role each write endpoint needs; every other /api call needs "viewer" when auth is on.
_WRITE_ROLE = "operator"
_OPEN_PATHS = ("/healthz", "/api/login", "/api/logout", "/ui/login.html", "/ui/app.css", "/ui/login.js", "/ui/i18n.js")


def summary(inc: Incident, vote: dict[str, Any] | None) -> dict[str, Any]:
    a = inc.analysis
    pr = next((x.url for x in inc.actions if x.url), None)
    return {
        "id": inc.id, "created_at": inc.created_at, "status": inc.status, "alert": inc.alert.name,
        "severity": inc.alert.labels.get("severity"), "target": inc.target.model_dump(),
        "category": a.category.value, "root_cause": a.root_cause, "confidence": a.confidence,
        "evidence_score": a.evidence_score, "source": a.source, "route": a.route, "answered_by": a.answered_by,
        "runbook_id": a.runbook_id, "remediation_kind": a.remediation.kind, "pr_url": pr,
        "total_ms": inc.timings_ms.get("total"), "vote": vote,
        "group_id": inc.group_id, "verification": (inc.verification or {}).get("status"),
        "memory": bool(a.memory),
        "waiting": any(st.status == "awaiting_approval" for st in inc.action_plan),
        # Kept for clients of the first API version.
        "actions": [x.model_dump(exclude={"diff"}) for x in inc.actions],
    }


def create_app(pipeline: Pipeline, dedupe_seconds: int = 900, max_concurrent: int = 1,
               store: Store | None = None, poller: Any = None, correlator: Correlator | None = None,
               verifier: Any = None, auth: Authenticator | None = None, inputs: InputHub | None = None,
               bot_verifier: BotTokenVerifier | None = None) -> FastAPI:
    """inputs: the alert sources (webhook adapters and pollers); default: built from the settings.
    poller: an extra poller object with poll_once() (kept for older callers and tests).
    correlator: alert grouping (defaults to one built from the settings). verifier: post-action
    verification (verify.Verifier); its loop runs in the background. auth: login (auth.Authenticator)."""
    poll_state: dict[str, Any] = {"last_ok": None, "last_error": None, "polls": 0}
    store = store or Store(":memory:")
    correlator = correlator or Correlator(pipeline.s.correlation, store)
    if auth is None and pipeline.s.auth.enabled:
        auth = Authenticator(pipeline.s.auth)
    if inputs is None:
        configured = pipeline.s.effective_inputs()
        if poller is not None:  # the caller polls Alertmanager itself
            configured = [c for c in configured if c.mode == "webhook" and c.kind != "email"]
        inputs = InputHub(configured)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        loops = []
        if poller is not None:
            loops.append(asyncio.create_task(poll_loop()))
        for p in inputs.pollers:
            loops.append(asyncio.create_task(input_poll_loop(p)))
        if verifier is not None and pipeline.s.verification.enabled:
            loops.append(asyncio.create_task(verify_loop()))
        yield
        for task in loops:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    app = FastAPI(title="AIOps Copilot", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if auth is None or path.startswith(_OPEN_PATHS):
            return await call_next(request)
        if path.startswith("/webhook/") or path in ("/slack/interactions", "/teams/messages"):
            # Each input checks its own token (or auth.webhook_token_env); Slack and Teams clicks are signed.
            return await call_next(request)
        user = auth.read(request.cookies.get(COOKIE))
        if user is None:
            if path.startswith("/ui") or path == "/":
                return RedirectResponse("/ui/login.html")
            return JSONResponse({"detail": "login required"}, status_code=401)
        if request.method not in ("GET", "HEAD") and not user.can(_WRITE_ROLE):
            return JSONResponse({"detail": f"role {user.role} cannot change anything"}, status_code=403)
        request.state.user = user
        return await call_next(request)

    def current_user(request: Request) -> User | None:
        return getattr(request.state, "user", None)
    recent: dict[str, float] = {}
    bot_verifier = bot_verifier or BotTokenVerifier()
    knowledge = pipeline.knowledge
    # One analysis at a time by default: a CPU-hosted model serves requests sequentially anyway.
    sem = asyncio.Semaphore(max_concurrent)
    tasks: set[asyncio.Task] = set()

    def audit(event: str, incident_id: str, **data: Any) -> None:
        if pipeline.audit:
            pipeline.audit.append(event, incident_id, **data)

    async def _publish(event: str, inc: Incident, note: str | None, action: ActionRecord | None) -> None:
        try:
            for rec in await pipeline.notifier.publish(event, inc, action=action, note=note):
                audit("notify", inc.id, on=event, status=rec.status, detail=rec.detail)
        except Exception:  # noqa: BLE001 - a notification never breaks the server
            log.exception("notification %s for %s failed", event, inc.id)

    def notify(event: str, inc: Incident | None, note: str | None = None, action: ActionRecord | None = None) -> None:
        """Publish an event in the background (docs/notifications.md)."""
        if inc is None or pipeline.notifier is None:
            return
        task = asyncio.create_task(_publish(event, inc.model_copy(deep=True), note, action))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    def after_actions(inc: Incident) -> None:
        """Every step of the plan succeeded: watch whether the fix holds (verify.py)."""
        plan = [st for st in inc.action_plan if st.status != "skipped"]
        if (plan and all(st.status == "succeeded" for st in plan) and pipeline.s.policy.verify_after_actions
                and verifier is not None and pipeline.s.verification.enabled and inc.verification is None):
            by = ", ".join(sorted({st.decided_by or "policy" for st in plan}))
            verifier.start(inc, by=by, source="actions",
                           note="; ".join(f"{st.action}: {st.detail}" for st in plan)[:500])

    action_locks: dict[str, asyncio.Lock] = {}

    def resolve(incident_id: str, by: str) -> Incident | None:
        before = store.get_incident(incident_id)
        inc = store.set_status(incident_id, "resolved")
        if inc and before and before.status != "resolved":
            notify("incident.resolved", inc, note=f"Resolved by {by}.")
        return inc

    async def process(alert: Alert, alert_id: int, received_at, group_id: str | None = None) -> None:
        async with sem:
            try:
                inc = await pipeline.run(alert, received_at=received_at)
                inc.group_id = group_id
                store.save_incident(inc)
                after_actions(inc)
                store.link_alert(alert_id, inc.id)
                if group_id:
                    correlator.link_incident(group_id, inc.id)
                    for row in store.alerts(500):  # alerts that joined the group while it was analysed
                        if row["decision"] == "grouped" and row["incident_id"] is None and \
                                row.get("annotations", {}).get("_group") == group_id:
                            store.link_alert(row["id"], inc.id, "grouped")
            except Exception:  # noqa: BLE001
                log.exception("analysis failed for %s", alert.name)
                store.link_alert(alert_id, None, "failed")

    def get_or_404(incident_id: str) -> Incident:
        inc = store.get_incident(incident_id)
        if inc is None:
            raise HTTPException(404, "incident not found")
        return inc

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    def ingest(alerts: list[Alert]) -> dict[str, Any]:
        """Shared by the webhook and the poller: record, deduplicate, group, queue new problems, close resolved."""
        now = time.time()
        accepted, grouped, skipped = [], [], []
        for alert in alerts:
            key = alert.fingerprint or str(sorted(alert.labels.items()))
            if alert.status != "firing":
                # Alertmanager says the alert cleared. The incident closes when its whole group has cleared.
                store.record_alert(alert, "resolved")
                group = correlator.resolve(alert)
                if group is not None and group.incident_id:
                    inc = resolve(group.incident_id, "the alert source")
                    if inc:
                        audit("status_changed", inc.id, status="resolved", by="alertmanager",
                              group=group.id, alerts=group.count)
                elif group is None and alert.fingerprint and not any(
                        alert.fingerprint in g.firing for g in correlator.groups.values() if g.status == "open"):
                    for row in store.alerts(2000):  # an alert from before grouping existed
                        if row["fingerprint"] == alert.fingerprint and row["incident_id"]:
                            inc = store.get_incident(row["incident_id"])
                            if inc and not inc.group_id:
                                resolve(inc.id, "the alert source")
                                audit("status_changed", inc.id, status="resolved", by="alertmanager")
                            break
                skipped.append(alert.name)
                continue
            if now - recent.get(key, 0) < dedupe_seconds:
                store.record_alert(alert, "deduplicated")
                skipped.append(alert.name)
                continue
            recent[key] = now
            decision = correlator.assign(alert)
            g = decision.group
            if not decision.new:
                # Same problem as an open group: shown with that incident, not analysed or notified again.
                rec = alert.model_copy(update={"annotations": {**alert.annotations, "_group": g.id}})
                store.record_alert(rec, "grouped", g.incident_id)
                if g.incident_id:
                    audit("alert_grouped", g.incident_id, alert=alert.name, reason=decision.reason, group=g.id,
                          alerts=g.count)
                grouped.append(alert.name)
                continue
            alert_id = store.record_alert(alert, "queued")
            task = asyncio.create_task(process(alert, alert_id, utcnow(), g.id))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
            accepted.append(alert.name)
        return {"accepted": accepted, "grouped": grouped, "skipped": skipped}

    async def verify_loop() -> None:
        while True:
            try:
                for inc in await verifier.check_once():
                    result = inc.verification.get("status")
                    log.info("verification of %s: %s", inc.id, result)
                    if result in ("worked", "failed"):
                        notify(f"verification.{result}", inc)
            except Exception as exc:  # noqa: BLE001 - keep checking
                log.warning("verification pass failed: %s", exc)
            await asyncio.sleep(pipeline.s.verification.check_interval_s)

    async def poll_loop() -> None:
        interval = pipeline.s.alert_source.interval_s
        while True:
            try:
                new, gone = await poller.poll_once()
                if new or gone:
                    result = ingest([*new, *gone])
                    log.info("poll: %d new, %d resolved, accepted %s", len(new), len(gone), result["accepted"])
                poll_state.update(last_ok=utcnow().isoformat(), last_error=None, polls=poll_state["polls"] + 1)
            except Exception as exc:  # noqa: BLE001 - keep polling; the UI shows the error
                log.warning("alertmanager poll failed: %s", exc)
                poll_state["last_error"] = str(exc)
            await asyncio.sleep(interval)

    async def input_poll_loop(p: Any) -> None:
        name = p.cfg.name
        while True:
            try:
                new, gone = await p.poll_once()
                alerts = inputs.tag(p.cfg, [*new, *gone])
                if alerts:
                    result = ingest(alerts)
                    log.info("input %s: %d alerts, accepted %s", name, len(alerts), result["accepted"])
                else:
                    inputs.state[name]["last_ok"] = utcnow().isoformat()
            except Exception as exc:  # noqa: BLE001 - keep polling; the UI shows the error
                log.warning("input %s poll failed: %s", name, exc)
                inputs.state[name]["last_error"] = str(exc)
            await asyncio.sleep(p.cfg.interval_s)

    # Login ----------------------------------------------------------------------------------

    @app.post("/api/login")
    async def api_login(body: LoginIn, response: Response) -> dict[str, Any]:
        if auth is None:
            return {"username": "anonymous", "role": "admin", "auth": False}
        try:
            user = await asyncio.to_thread(auth.login, body.username, body.password)
        except AuthError as exc:
            log.info("login failed for %s: %s", body.username, exc)
            raise HTTPException(401, "invalid username or password") from None
        except Exception as exc:  # noqa: BLE001 - e.g. LDAP unreachable
            log.warning("login error for %s: %s", body.username, exc)
            raise HTTPException(503, "login service unavailable") from None
        response.set_cookie(COOKIE, auth.issue(user), httponly=True, samesite="strict",
                            secure=pipeline.s.auth.secure_cookies, max_age=int(pipeline.s.auth.session_hours * 3600))
        audit("login", "-", user=user.username, role=user.role, source=user.source)
        return {"username": user.username, "role": user.role, "auth": True}

    @app.post("/api/logout")
    async def api_logout(response: Response) -> dict[str, str]:
        response.delete_cookie(COOKIE)
        return {"status": "logged out"}

    @app.get("/api/me")
    async def api_me(request: Request) -> dict[str, Any]:
        user = current_user(request)
        if user is None:
            return {"username": "anonymous", "role": "admin", "auth": False}
        return {"username": user.username, "role": user.role, "source": user.source, "auth": True}

    @app.post("/webhook/{source}", status_code=202)
    async def webhook(source: str, request: Request) -> Any:
        raw = await request.body()
        fallback = auth.webhook_ok if auth is not None else None
        try:
            got = await inputs.receive(source, raw, request.headers, request.query_params, fallback)
        except InputError as exc:
            if exc.status >= 500 or exc.status == 401:
                log.warning("webhook %s refused: %s", source, exc)
            return JSONResponse({"detail": str(exc)}, status_code=exc.status)
        if isinstance(got, dict):  # a handshake (SNS subscription confirmation)
            audit("input_handshake", "-", input=source, **{k: str(v) for k, v in got.items()})
            return JSONResponse(got, status_code=200)
        return {"input": source, **ingest(got)}

    @app.get("/api/inputs")
    async def api_inputs() -> list[dict[str, Any]]:
        return integrations.inputs_view(pipeline.s, inputs.summary())

    @app.get("/api/notifications")
    async def api_notifications() -> list[dict[str, Any]]:
        return integrations.channels_view(pipeline.s, pipeline.notifier.summary() if pipeline.notifier else [])

    @app.get("/api/collectors")
    async def api_collectors() -> list[dict[str, Any]]:
        return integrations.collectors_view(pipeline.s, pipeline.collectors, store.incidents(limit=50))

    @app.get("/api/actions")
    async def api_actions() -> dict[str, Any]:
        return integrations.actions_view(pipeline.s, pipeline.runbooks, store.incidents(limit=200))

    @app.post("/api/notifications/{name}/test")
    async def api_notification_test(name: str, request: Request) -> dict[str, Any]:
        rec = await pipeline.notifier.test(name) if pipeline.notifier else None
        if rec is None:
            raise HTTPException(404, "notification channel not found")
        user = current_user(request)
        audit("notification_test", "-", channel=name, status=rec.status, detail=rec.detail,
              by=user.username if user else "operator")
        return {"channel": name, "status": rec.status, "detail": rec.detail}

    # UI API ---------------------------------------------------------------------------------

    @app.get("/api/info")
    async def info() -> dict[str, Any]:
        s = pipeline.s
        cloud = pipeline.cloud_llm
        return {
            "version": __version__,
            "environment": s.environment.model_dump(),
            "alert_source": {"mode": s.alert_source.mode, "namespaces": s.alert_source.namespaces,
                             **({"poll": poll_state} if poller is not None else {})},
            "inputs": inputs.summary(),
            "notifications": pipeline.notifier.summary() if pipeline.notifier else [],
            "local_models": [{"name": c.name, "model": c.model, "provider": getattr(c, "provider", "openai")}
                             for c in pipeline.llms],
            "cloud": {"enabled": cloud is not None, "provider": s.cloud.provider,
                      "model": s.cloud.model if cloud is not None else None,
                      "min_local_confidence": s.cloud.min_local_confidence,
                      "local_only_namespaces": s.cloud.local_only_namespaces},
            "autonomy_level": s.policy.autonomy_level, "min_confidence": s.policy.min_confidence,
            "actions": [{"name": a.name, "kind": a.kind} for a in s.actions if a.enabled],
            "approver_role": s.policy.approver_role,
            "dry_run": s.gitops.dry_run, "queued": len(tasks),
            "correlation": {"enabled": s.correlation.enabled, "window_minutes": s.correlation.window_minutes,
                            "open_groups": sum(1 for g in correlator.groups.values() if g.status == "open")},
            "knowledge": {"enabled": knowledge is not None, "backend": s.knowledge.backend,
                          "embedding": s.knowledge.embedding.provider, "min_verified": s.knowledge.min_verified},
            "verification": {"enabled": verifier is not None and s.verification.enabled,
                             "window_hours": s.verification.window_hours},
            "auth": {"enabled": auth is not None, "ldap": s.auth.ldap.enabled},
            "gateway": {"enabled": s.gateway.enabled, "url": s.gateway.url},
        }

    @app.get("/api/incidents")
    async def api_incidents(status: str | None = None, category: str | None = None, q: str | None = None,
                            limit: int = 200) -> list[dict[str, Any]]:
        votes = store.latest_votes()
        out = []
        for inc in store.incidents(limit=max(1, min(limit, 1000))):
            if status and inc.status != status:
                continue
            if category and inc.analysis.category.value != category:
                continue
            if q:
                hay = " ".join([inc.id, inc.alert.name, inc.analysis.root_cause, *inc.alert.labels.values()]).lower()
                if q.lower() not in hay:
                    continue
            out.append(summary(inc, votes.get(inc.id)))
        return out

    @app.get("/api/incidents/{incident_id}")
    async def api_incident(incident_id: str) -> dict[str, Any]:
        inc = get_or_404(incident_id)
        runbook = pipeline.runbooks.get(inc.analysis.runbook_id)
        return {
            "incident": inc.model_dump(mode="json"),
            "runbook": runbook.model_dump(mode="json") if runbook else None,
            "feedback": store.feedback(incident_id),
            "timeline": pipeline.audit.events(incident_id) if pipeline.audit else [],
            "group": (lambda g: g.to_dict() if g else None)(store.group_for_incident(incident_id)),
        }

    async def record_feedback(inc: Incident, root_cause: str | None, fix: str | None, comment: str | None,
                              author: str | None, via: str = "ui") -> dict[str, Any]:
        fb = store.add_feedback(inc.id, root_cause, fix, comment, author)
        audit("feedback", inc.id, root_cause=root_cause, fix=fix, author=author, via=via,
              answered_by=inc.analysis.answered_by.get("name"))
        if knowledge is not None and root_cause in ("correct", "wrong"):
            await knowledge.learn(inc, "confirmed" if root_cause == "correct" else "rejected")
        return fb

    def slack_secrets() -> list[str]:
        return [v for c in pipeline.s.effective_notifications()
                if c.enabled and c.kind == "slack" and c.interactive and c.signing_secret_env
                and (v := os.environ.get(c.signing_secret_env))]

    def slack_signed(raw: bytes, ts: str, sig: str) -> bool:
        """Slack request signing (v0): HMAC-SHA256 of "v0:<timestamp>:<body>"; at most 5 minutes old."""
        try:
            if abs(time.time() - int(ts)) > 300:
                return False
        except ValueError:
            return False
        base = b"v0:" + ts.encode() + b":" + raw
        return any(hmac.compare_digest("v0=" + hmac.new(k.encode(), base, hashlib.sha256).hexdigest(), sig)
                   for k in slack_secrets())

    @app.post("/slack/interactions")
    async def slack_interactions(request: Request) -> dict[str, Any]:
        """Button clicks from Slack messages (docs/notifications.md#buttons): rate the root cause, mark the fix
        applied. Approving actions stays in the UI, behind login and the approver role."""
        raw = await request.body()
        if not slack_signed(raw, request.headers.get("x-slack-request-timestamp", ""),
                            request.headers.get("x-slack-signature", "")):
            raise HTTPException(401, "bad or missing Slack signature")
        try:
            payload = json.loads(parse_qs(raw.decode("utf-8"))["payload"][0])
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, "no Slack payload") from exc
        u = payload.get("user") or {}
        who = f"slack:{u.get('username') or u.get('name') or u.get('id') or 'unknown'}"
        replies = []
        for act in payload.get("actions") or []:
            what = SLACK_ACTIONS.get(act.get("action_id", ""))
            if what is not None and (r := await chat_action(what[0], what[1], str(act.get("value") or ""),
                                                            who, "slack")):
                replies.append(r)
        url = payload.get("response_url")
        if replies and isinstance(url, str) and url.startswith("https://hooks.slack.com/"):
            task = asyncio.create_task(_slack_reply(url, " ".join(replies)))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return {"ok": True, "done": replies}

    async def chat_action(kind: str, vote: str | None, incident_id: str, who: str, via: str) -> str | None:
        """A button click from a chat tool: rate the root cause, or mark the fix applied. Returns the reply."""
        inc = store.get_incident(incident_id)
        if inc is None:
            return None
        if kind == "rate":
            await record_feedback(inc, vote, None, None, who, via=via)
            return f"Thanks, root cause of {inc.id} rated {vote}."
        if verifier is None or not pipeline.s.verification.enabled:
            return "Verification is disabled; nothing to start."
        if inc.verification is not None:
            return f"{inc.id}: the fix was already marked applied ({inc.verification.get('status')})."
        verifier.start(inc, by=who, source=via, note=f"marked applied in {via.title()}")
        return f"Watching {inc.id} for {pipeline.s.verification.window_hours} h to see if the fix holds."

    def teams_bots() -> dict[str, Any]:
        """app id -> TeamsBotChannel."""
        chans = pipeline.notifier.channels if pipeline.notifier is not None else []
        return {ch.cfg.bot.app_id: ch for ch in chans if ch.cfg.kind == "teams_bot" and ch.cfg.bot.app_id}

    @app.post("/teams/messages")
    async def teams_messages(request: Request) -> dict[str, Any]:
        """Bot Framework activities for the teams_bot channel (docs/notifications.md#teams-bot): Action.Submit
        clicks on our cards. Approving actions stays in the UI."""
        bots = teams_bots()
        if not bots:
            raise HTTPException(404, "no teams_bot channel is configured")
        try:
            activity = await request.json()
        except ValueError as exc:
            raise HTTPException(400, "no activity") from exc
        service_url = str(activity.get("serviceUrl") or "")
        try:
            claims = await bot_verifier.averify(request.headers.get("authorization", ""), list(bots), service_url)
        except BotAuthError as exc:
            raise HTTPException(401, str(exc)) from exc
        bot = bots[claims["aud"]]
        if teams_tenant(activity) != bot.cfg.bot.tenant_id:
            raise HTTPException(403, "activity from another tenant")
        what = teams_click(activity)
        if what is None:
            return {}  # installs, mentions, plain messages: nothing to do
        frm = activity.get("from") or {}
        who = f"teams:{frm.get('name') or frm.get('aadObjectId') or frm.get('id') or 'unknown'}"
        reply = await chat_action(what[0], what[1], what[2], who, "teams")
        if reply and service_url.startswith("https://"):
            conv = (activity.get("conversation") or {}).get("id", "")
            url = f"{service_url.rstrip('/')}/v3/conversations/{conv}/activities/{activity.get('id', '')}"
            task = asyncio.create_task(_teams_reply(bot, url, reply))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return {"done": reply}

    async def _teams_reply(bot: Any, url: str, text: str) -> None:
        try:
            await bot.client.post(url, json={"type": "message", "text": text},
                                  headers={"Authorization": f"Bearer {await bot.token()}"})
        except Exception:  # noqa: BLE001 - the click was recorded; the reply is a courtesy
            log.warning("teams reply failed", exc_info=True)

    async def _slack_reply(url: str, text: str) -> None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(url, json={"response_type": "ephemeral", "replace_original": False, "text": text})
        except Exception:  # noqa: BLE001 - the click was recorded; the reply is a courtesy
            log.warning("slack reply failed", exc_info=True)

    @app.post("/api/incidents/{incident_id}/feedback", status_code=201)
    async def api_feedback(incident_id: str, body: FeedbackIn, request: Request) -> dict[str, Any]:
        inc = get_or_404(incident_id)
        if body.root_cause is None and body.fix is None and not body.comment:
            raise HTTPException(422, "give a root cause vote, a fix vote or a comment")
        user = current_user(request)
        author = user.username if user else body.author
        return await record_feedback(inc, body.root_cause, body.fix, body.comment, author)

    @app.post("/api/incidents/{incident_id}/applied")
    async def api_applied(incident_id: str, body: AppliedIn, request: Request) -> dict[str, Any]:
        """The operator applied the fix: start the verification window (verify.py)."""
        inc = get_or_404(incident_id)
        if verifier is None:
            raise HTTPException(409, "verification is disabled")
        user = current_user(request)
        inc = verifier.start(inc, by=user.username if user else "operator", source="operator", note=body.note)
        return {"id": inc.id, "verification": inc.verification}

    @app.get("/api/groups")
    async def api_groups(limit: int = 200) -> list[dict[str, Any]]:
        return [g.to_dict() for g in store.groups(limit=max(1, min(limit, 2000)))]

    @app.get("/api/knowledge")
    async def api_knowledge() -> list[dict[str, Any]]:
        return knowledge.entries() if knowledge is not None else []

    @app.post("/api/incidents/{incident_id}/status")
    async def api_status(incident_id: str, body: StatusIn, request: Request) -> dict[str, Any]:
        before = get_or_404(incident_id)
        inc = store.set_status(incident_id, body.status)
        user = current_user(request)
        if body.status == "resolved" and before.status != "resolved":
            notify("incident.resolved", inc, note=f"Resolved by {user.username if user else 'an operator'}.")
        audit("status_changed", incident_id, status=body.status, by=user.username if user else "operator")
        return {"id": incident_id, "status": inc.status}

    def approver(request: Request) -> str:
        user = current_user(request)
        if user is not None and not user.can(pipeline.s.policy.approver_role):
            raise HTTPException(403, f"approving actions needs the {pipeline.s.policy.approver_role} role")
        return user.username if user else "operator"

    @app.post("/api/incidents/{incident_id}/actions/approve")
    async def api_actions_approve(incident_id: str, body: DecisionIn, request: Request) -> dict[str, Any]:
        """Approve waiting steps and run the plan in order (docs/actions.md)."""
        who = approver(request)
        if pipeline.runner is None or pipeline.s.policy.autonomy_level < 2:
            raise HTTPException(409, "actions are off (autonomy_level < 2 or no actions configured)")
        lock = action_locks.setdefault(incident_id, asyncio.Lock())
        async with lock:
            inc = get_or_404(incident_id)
            waiting = [st for st in inc.action_plan if st.status == "awaiting_approval"
                       and (body.steps is None or st.id in body.steps)]
            if not waiting:
                raise HTTPException(409, "no step is waiting for approval")
            for st in waiting:
                st.status, st.decided_by, st.decided_at = "approved", who, utcnow()
            audit("action_approved", inc.id, steps=[st.id for st in waiting], by=who, note=body.note)
            store.save_incident(inc)
            ran = await pipeline.runner.run_plan(inc)
            for st in ran:
                audit("action_run", inc.id, step=st.id, action=st.action, kind=st.kind, status=st.status,
                      detail=st.detail, url=st.url, approved_by=st.decided_by)
                notify(f"action.{'succeeded' if st.status == 'succeeded' else 'failed'}", inc,
                       note=f"Approved by {st.decided_by}.", action=step_record(st))
            store.save_incident(inc)
            after_actions(inc)
            nxt = next((st for st in inc.action_plan if st.status == "awaiting_approval"), None)
            if nxt is not None and all(st.status == "succeeded" for st in ran):
                notify("action.awaiting_approval", inc, action=step_record(nxt))
            return {"id": inc.id, "action_plan": [st.model_dump(mode="json") for st in inc.action_plan],
                    "verification": inc.verification}

    @app.post("/api/incidents/{incident_id}/actions/reject")
    async def api_actions_reject(incident_id: str, body: DecisionIn, request: Request) -> dict[str, Any]:
        who = approver(request)
        lock = action_locks.setdefault(incident_id, asyncio.Lock())
        async with lock:
            inc = get_or_404(incident_id)
            waiting = [st for st in inc.action_plan if st.status in ("awaiting_approval", "approved")
                       and (body.steps is None or st.id in body.steps)]
            if not waiting:
                raise HTTPException(409, "no step is waiting for approval")
            for st in waiting:
                st.status, st.decided_by, st.decided_at = "rejected", who, utcnow()
                st.detail = body.note or "rejected"
            audit("action_rejected", inc.id, steps=[st.id for st in waiting], by=who, note=body.note)
            store.save_incident(inc)
            return {"id": inc.id, "action_plan": [st.model_dump(mode="json") for st in inc.action_plan]}

    @app.get("/api/alerts")
    async def api_alerts(limit: int = 300) -> list[dict[str, Any]]:
        return store.alerts(max(1, min(limit, 2000)))

    @app.get("/api/stats")
    async def api_stats() -> dict[str, Any]:
        return compute(store.incidents(limit=5000), store.latest_votes(), store.alerts(limit=20000))

    @app.get("/api/gateway")
    async def api_gateway() -> dict[str, Any]:
        # Per-model usage from the LLM gateway's metrics (ADR 0008); all traffic, not only the copilot's.
        return await fetch_usage(pipeline.s.gateway)

    # First API version, kept for scripts.
    @app.get("/incidents")
    async def list_incidents() -> list[dict[str, Any]]:
        return [summary(i, None) for i in store.incidents()]

    @app.get("/incidents/{incident_id}")
    async def get_incident(incident_id: str) -> Incident:
        return get_or_404(incident_id)

    if UI_DIR.exists():
        app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")

        @app.get("/", include_in_schema=False)
        async def root() -> RedirectResponse:
            return RedirectResponse("/ui/")

    return app
