"""Alert -> context -> signals -> local LLM -> cloud second opinion -> deep investigation -> guarded proposal."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from datetime import timedelta
from pathlib import Path

from .actions import ActionRunner, GitOpsActor
from .anonymize import Anonymizer
from .audit import AuditLog
from .collectors import Collector, Window
from .collectors.base import workload_from_pod
from .confidence import assess
from .config import Settings
from .knowledge import KnowledgeBase, Lookup, few_shot_text, signature
from .llm import LLMClient, answer_schema, build_messages
from .models import (
    Alert,
    Category,
    Incident,
    IncidentContext,
    ModelCall,
    RCAResult,
    Remediation,
    Signal,
    Target,
    utcnow,
)
from .notify import NotificationHub, step_record
from .preprocess import deterministic_rca, render_context, scan_injection, summarize_logs
from .providers import InvestigationRequest, Investigator, RuleSignalProvider, SignalProvider, merge_signals
from .routing import CLOUD, decide, local_only_reason
from .runbooks import Runbook, RunbookStore

log = logging.getLogger("aiops.pipeline")

# A rule-based finding at or above this confidence is treated as a fact the LLM must agree with.
STRONG_RULE = 0.8


def target_from_alert(alert: Alert) -> Target:
    lb = alert.labels
    pod = lb.get("pod")
    workload = lb.get("deployment") or lb.get("workload") or workload_from_pod(pod)
    instance = lb.get("instance", "")
    host = (lb.get("host") or lb.get("hostname") or lb.get("node") or lb.get("esxi_host")
            or (instance.rsplit(":", 1)[0] if instance and not pod else None))
    return Target(namespace=lb.get("namespace"), pod=pod, container=lb.get("container"), workload=workload,
                  host=host or None, vm=lb.get("vm") or lb.get("vm_name") or None,
                  service=lb.get("service") or lb.get("service_name") or lb.get("job") or workload,
                  database=lb.get("database") or lb.get("datname") or lb.get("db") or None)


def incident_id(alert: Alert) -> str:
    key = alert.fingerprint or json.dumps(alert.labels, sort_keys=True)
    return f"{utcnow():%Y%m%d-%H%M%S}-{hashlib.sha1(key.encode()).hexdigest()[:6]}"


def strong_rule(det: RCAResult) -> bool:
    return det.category != Category.UNKNOWN and det.confidence >= STRONG_RULE


def merge_results(det: RCAResult, llm: dict | None, candidates: list[Runbook], engine: str = "llm") -> RCAResult:
    """Combine an engine's answer with the rule-based one. Rules win on hard facts."""
    if llm is None:
        return det
    try:
        category = Category(str(llm.get("category", "unknown")).strip().lower())
    except ValueError:
        category = Category.UNKNOWN
    try:
        confidence = max(0.0, min(1.0, float(llm.get("confidence", 0.0))))
    except (TypeError, ValueError):
        confidence = 0.0
    runbook_id = llm.get("runbook_id")
    if runbook_id not in {rb.id for rb in candidates}:
        runbook_id = None
    evidence = [str(e)[:300] for e in (llm.get("evidence") or []) if e][:4]
    root_cause = str(llm.get("root_cause") or "").strip()[:800]

    if strong_rule(det) and category != det.category:
        label = "LLM" if engine == "llm" else engine
        return det.model_copy(update={
            "confidence": min(det.confidence, 0.5),
            "notes": det.notes + [f"{label} said '{category.value}', rule-based analysis found '{det.category.value}'; "
                                  "confidence lowered, no automatic PR."],
        })
    if category == det.category and category != Category.UNKNOWN:
        return RCAResult(category=category, root_cause=root_cause or det.root_cause,
                         confidence=round(min(0.95, max(confidence, det.confidence)), 2),
                         evidence=evidence or det.evidence, runbook_id=runbook_id, source=f"{engine}+deterministic")
    # No strong rule: trust the model, but cap confidence without hard evidence.
    return RCAResult(category=category, root_cause=root_cause or det.root_cause,
                     confidence=round(min(confidence, 0.7), 2), evidence=evidence or det.evidence,
                     runbook_id=runbook_id, source=engine)


def _category(value) -> Category | None:
    try:
        return Category(str(value).strip().lower())
    except ValueError:
        return None


def build_remediation(result: RCAResult, runbook: Runbook | None, signals: list[Signal]) -> Remediation:
    if runbook is None:
        return Remediation(kind="none", description="No matching runbook; manual investigation recommended.")
    description = runbook.title + (": " + " ".join(runbook.steps) if runbook.steps else "")
    rem = runbook.remediation
    if rem.kind != "gitops_patch":
        return Remediation(kind="manual", description=description)
    params = dict(rem.params)
    by_kind = {s.kind: s for s in signals}
    for s in signals:
        if "container" in s.data and "container" not in params:
            params["container"] = s.data["container"]
    if rem.action == "rollback_image":
        prev = by_kind.get("recent_rollout")
        if not prev or not prev.data.get("previous_image"):
            return Remediation(kind="manual", description=description + " (Previous image unknown.)")
        params["image"] = prev.data["previous_image"]
    return Remediation(kind="gitops_patch", action=rem.action, params=params, description=description)


class Pipeline:
    def __init__(self, settings: Settings, collectors: list[Collector], runbooks: RunbookStore,
                 llm: LLMClient | None = None, actor: GitOpsActor | None = None,
                 notifier: NotificationHub | None = None, audit: AuditLog | None = None,
                 cloud_llm: LLMClient | None = None, llms: list | None = None, *,
                 signal_providers: list[SignalProvider] | None = None,
                 escalation: Investigator | list[Investigator] | None = None,
                 knowledge: KnowledgeBase | None = None, runner: ActionRunner | None = None):
        self.s = settings
        self.collectors = collectors
        self.runbooks = runbooks
        self.signal_providers = signal_providers or [RuleSignalProvider(settings.context.window_minutes)]
        # Deep investigation engines (e.g. HolmesGPT with a local model, then with Claude), tried in order and
        # only while the incident stays uncertain.
        if escalation is None:
            self.escalations: list[Investigator] = []
        elif isinstance(escalation, list):
            self.escalations = escalation
        else:
            self.escalations = [escalation]
        self.escalation = self.escalations[0] if self.escalations else None
        # Learned resolutions and similar-incident search (knowledge.py).
        self.knowledge = knowledge
        # Local models in the order they are tried; the next one is used only if the previous one fails.
        self.llms = list(llms) if llms is not None else ([llm] if llm is not None else [])
        self.llm = self.llms[0] if self.llms else None
        self.actor = actor
        # Runs the runbook's actions at autonomy level 2+ (actions/runner.py, docs/actions.md).
        self.runner = runner
        self.notifier = notifier
        self.audit = audit
        self.cloud_llm = cloud_llm

    def _audit(self, event: str, incident: Incident, **data) -> None:
        if self.audit:
            self.audit.append(event, incident.id, **data)

    async def _collect(self, alert: Alert, target: Target, window: Window,
                       timings: dict[str, int] | None = None) -> IncidentContext:
        ctx = IncidentContext()

        async def run(c: Collector) -> None:
            t = time.perf_counter()
            try:
                await asyncio.wait_for(c.collect(alert, target, window, ctx), timeout=30)
            except Exception as exc:  # noqa: BLE001
                ctx.errors.append(f"{c.name}: {exc}")
            if timings is not None:
                timings[f"collect.{c.name}"] = int((time.perf_counter() - t) * 1000)

        # Kubernetes first: it resolves the workload the other collectors filter on.
        first = [c for c in self.collectors if c.name in ("kubernetes", "fixture")]
        rest = [c for c in self.collectors if c not in first]
        for c in first:
            await run(c)
        await asyncio.gather(*(run(c) for c in rest))
        return ctx

    async def run(self, alert: Alert, received_at=None) -> Incident:
        t0 = time.perf_counter()
        target = target_from_alert(alert)
        incident = Incident(id=incident_id(alert), alert=alert, target=target, received_at=received_at or utcnow())
        if received_at is not None:
            # Time spent waiting for the previous analysis to finish (one at a time on a CPU host).
            incident.timings_ms["queue"] = max(0, int((utcnow() - received_at).total_seconds() * 1000))
        self._audit("alert_received", incident, alert=alert.name, labels=alert.labels)

        now = utcnow()
        # Some tools send a start time ahead of our clock (a test payload, clock skew); a window that ends
        # before it starts makes Prometheus and Loki answer 400, so never look past now.
        reference = min(alert.startsAt or now, now)
        window = Window(start=reference - timedelta(minutes=self.s.context.window_minutes), end=now)
        incident.context = await self._collect(alert, target, window, incident.timings_ms)
        incident.timings_ms["collect"] = int((time.perf_counter() - t0) * 1000)
        tp = time.perf_counter()
        incident.context.log_templates = summarize_logs(incident.context.log_lines)
        incident.signals = await self._signals(alert, target, incident.context, reference)
        incident.timings_ms["preprocess"] = int((time.perf_counter() - tp) * 1000)

        det = deterministic_rca(incident.signals)
        candidates = self.runbooks.match(incident.signals, alert)
        context_text = render_context(alert, target, incident.context, incident.signals,
                                      self.s.context.budget_chars)
        incident.signature = signature(incident)
        lookup = await self._lookup(incident)
        hit = lookup.hit
        if hit is not None and strong_rule(det) and det.category.value != hit.get("category"):
            self._audit("memory_ignored", incident, signature=hit.get("signature"),
                        reason=f"strong rule says {det.category.value}")
            hit = None
        if hit is not None:
            result = self._from_memory(incident, det, hit, lookup.similarity)
        else:
            result = await self._analyse(incident, det, candidates, context_text, lookup)
        runbook = self.runbooks.get(result.runbook_id)
        if runbook is None or runbook.category != result.category:
            # The best signal match in the category (db-locks for lock waits), then the category default.
            runbook = next((rb for rb in candidates if rb.category == result.category),
                           self.runbooks.for_category(result.category))
        result.runbook_id = runbook.id if runbook else None
        result.remediation = build_remediation(result, runbook, incident.signals)
        incident.analysis = result
        self._guard(incident, det)
        self._audit("analysis_done", incident, category=result.category.value, confidence=result.confidence,
                    source=result.source, runbook=result.runbook_id)

        ta = time.perf_counter()
        await self._act(incident)
        incident.timings_ms["act"] = int((time.perf_counter() - ta) * 1000)
        incident.timings_ms["total"] = int((time.perf_counter() - t0) * 1000)
        self._save(incident)
        return incident

    def _guard(self, incident: Incident, det: RCAResult) -> None:
        """Collected text that reads like instructions to a model: say so, and act on nothing it could have steered."""
        hits = scan_injection(incident.alert, incident.context)
        if not hits:
            return
        a = incident.analysis
        incident.injection = hits[:5]
        a.notes.append(f"Possible prompt injection in the collected data; automatic steps are off. {hits[0]}")
        # Only a strong rule agreeing with the answer proves it was not the text that decided.
        if not (strong_rule(det) and det.category == a.category):
            a.confidence = min(a.confidence, 0.3)
        self._audit("injection_suspected", incident, texts=hits[:5], category=a.category.value)

    async def _lookup(self, incident: Incident) -> Lookup:
        if self.knowledge is None:
            return Lookup()
        t = time.perf_counter()
        try:
            found = await self.knowledge.lookup(incident)
        except Exception as exc:  # noqa: BLE001 - memory is an optimisation, never a reason to fail
            incident.context.errors.append(f"knowledge: {exc}")
            found = Lookup()
        incident.timings_ms["memory"] = int((time.perf_counter() - t) * 1000)
        return found

    def _from_memory(self, incident: Incident, det: RCAResult, hit: dict, similarity: float) -> RCAResult:
        """A verified resolution answers the incident: no local model, no cloud, no deep investigation."""
        result = self.knowledge.result_from(hit, similarity)
        ev = assess(result.category, incident.signals, det, None)
        result.evidence_score, result.confidence_reasons = ev.score, ev.reasons
        result.confidence_reasons.append(f"verified {result.memory['worked']}x before "
                                         f"({result.memory['success_rate']:.0%} success)")
        result.route, result.route_reason = "local", "answered from verified memory"
        self._audit("memory_hit", incident, signature=hit.get("signature"), similarity=round(similarity, 3),
                    category=result.category.value, worked=result.memory["worked"])
        return result

    async def _analyse(self, incident: Incident, det: RCAResult, candidates: list[Runbook], context_text: str,
                       lookup: Lookup) -> RCAResult:
        """Rules, then the local models (with similar verified incidents as examples), the optional cloud
        second opinion and the deep investigation engines."""
        alert, target = incident.alert, incident.target
        reference = alert.startsAt or utcnow()
        examples = few_shot_text(lookup.similar)
        prompt_context = f"{context_text}\n\n{examples}" if examples else context_text
        llm_answer, answered = None, None
        messages = build_messages(prompt_context, candidates, self.s.llm.language) if self.llms else []
        schema = answer_schema(candidates)
        t_llm = time.perf_counter()
        for client in self.llms:
            call, answer = await self._call(client, messages, schema=schema)
            incident.model_calls.append(call)
            if call.ok:
                llm_answer, answered = answer, client
                self._audit("llm_called", incident, name=call.name, model=call.model, ms=call.ms,
                            usage={"prompt_tokens": call.prompt_tokens, "completion_tokens": call.completion_tokens})
                break
            self._audit("llm_failed", incident, name=call.name, model=call.model, error=call.error)
        if self.llms:
            incident.timings_ms["llm"] = int((time.perf_counter() - t_llm) * 1000)
            if answered is None:
                errors = "; ".join(f"{c.name}: {c.error}" for c in incident.model_calls)
                det.notes.append(f"LLM unavailable, using the rule-based result: {errors}")

        result = merge_results(det, llm_answer, candidates)
        if answered is not None and "llm" in result.source:
            result.answered_by = {"name": answered.name, "model": answered.model, "kind": "local"}
        result.similar = lookup.similar
        result = await self._verify_and_route(incident, det, llm_answer, result, candidates, context_text)
        for engine in self.escalations:
            req = InvestigationRequest(alert=alert, target=target, context=incident.context,
                                       signals=incident.signals, candidates=candidates,
                                       context_text=prompt_context, reference=reference)
            result = await self._escalate(incident, det, llm_answer, result, candidates, req, engine)
        return result

    async def _verify_and_route(self, incident: Incident, det: RCAResult, llm_answer: dict | None,
                                result: RCAResult, candidates: list[Runbook], context_text: str) -> RCAResult:
        """Score the evidence, then decide whether a cloud second opinion is allowed and needed."""
        llm_category = _category(llm_answer.get("category")) if llm_answer else None
        # Verified similar incidents with the same root cause are evidence too (RAG, knowledge.py).
        same = [x for x in result.similar if x.get("category") == result.category.value]
        worked = sum(int(x.get("worked", 0)) for x in same)
        failed = sum(int(x.get("failed", 0)) for x in same)
        ev = assess(result.category, incident.signals, det, llm_category,
                    past_success_rate=worked / (worked + failed) if same and worked + failed else None,
                    similar_incidents=len(same))
        result.evidence_score, result.confidence_reasons = ev.score, ev.reasons

        decision = decide(self.s.cloud, result, ev, incident.alert, incident.target)
        result.route, result.route_reason = decision.route, decision.reason
        self._audit("route_decided", incident, route=decision.route, reason=decision.reason,
                    evidence_score=ev.score, confidence=result.confidence)
        if decision.route != CLOUD or self.cloud_llm is None:
            return result

        anon = Anonymizer.for_incident(incident.target, incident.alert)
        masked = anon.mask(context_text)
        messages = build_messages(masked, candidates, self.s.llm.language)
        call, answer = await self._call(self.cloud_llm, messages, kind="cloud", schema=answer_schema(candidates))
        incident.model_calls.append(call)
        incident.timings_ms["cloud"] = call.ms
        if not call.ok:
            result.notes.append(f"Cloud second opinion failed, using the local result: {call.error}")
            self._audit("cloud_failed", incident, name=call.name, error=call.error)
            return result
        answer = anon.unmask_obj(answer)
        usage = {"prompt_tokens": call.prompt_tokens, "completion_tokens": call.completion_tokens}
        self._audit("cloud_called", incident, name=call.name, model=self.cloud_llm.model, usage=usage,
                    ms=call.ms, masked_chars=len(masked),
                    placeholders=anon.replacements, secrets_removed=anon.secrets_removed)

        cloud_result = merge_results(det, answer, candidates)
        cloud_ev = assess(cloud_result.category, incident.signals, det, llm_category)
        agrees = cloud_result.category == result.category
        opinion = {
            "model": self.cloud_llm.model,
            "name": call.name,
            "ms": call.ms,
            "category": cloud_result.category.value,
            "confidence": cloud_result.confidence,
            "evidence_score": cloud_ev.score,
            "root_cause": cloud_result.root_cause,
            "agrees_with_local": agrees,
            # Exactly what left the organisation, for audit and for the operator to inspect.
            "sent_payload": messages[-1]["content"],
            "placeholders": anon.replacements,
            "secrets_removed": anon.secrets_removed,
        }
        if agrees:
            result.confidence = round(min(0.95, max(result.confidence, cloud_result.confidence) + 0.05), 2)
            result.notes.append("Cloud second opinion agrees with the local result; confidence raised.")
        elif min(cloud_result.confidence, cloud_ev.score) > min(result.confidence, ev.score):
            local = {"category": result.category.value, "confidence": result.confidence}
            result = cloud_result.model_copy(update={
                # The cloud's self-reported confidence is not trusted beyond what the evidence supports.
                "confidence": round(min(cloud_result.confidence, cloud_ev.score), 2),
                "source": result.source.replace("llm", "cloud") if "llm" in result.source else "cloud",
                "notes": cloud_result.notes + [f"Cloud result is better supported by the evidence; local result was "
                                               f"{local['category']} ({local['confidence']:.0%})."],
                "evidence_score": cloud_ev.score, "confidence_reasons": cloud_ev.reasons,
                "route": decision.route, "route_reason": decision.reason,
                "answered_by": {"name": call.name, "model": self.cloud_llm.model, "kind": "cloud"},
            })
        else:
            result.notes.append(f"Cloud suggested a different category ({cloud_result.category.value}) "
                                "but the evidence supports the local result; local result kept.")
        result.second_opinion = opinion
        return result

    async def _signals(self, alert: Alert, target: Target, ctx: IncidentContext, reference) -> list[Signal]:
        async def one(p: SignalProvider) -> list[Signal]:
            try:
                return await asyncio.wait_for(p.signals(alert, target, ctx, reference), timeout=30)
            except Exception as exc:  # noqa: BLE001 - one broken provider must not stop the analysis
                ctx.errors.append(f"signals/{p.name}: {exc}")
                return []

        return merge_signals(list(await asyncio.gather(*(one(p) for p in self.signal_providers))))

    async def _escalate(self, incident: Incident, det: RCAResult, llm_answer: dict | None, result: RCAResult,
                        candidates: list[Runbook], req: InvestigationRequest,
                        engine: Investigator | None = None) -> RCAResult:
        """Ask the deep investigation engine when the case is still uncertain; keep its answer only if the
        evidence supports it better. It never overrides a strong rule and never sees local-only data
        when it runs outside the organisation."""
        engine = engine or self.escalation
        threshold = self.s.investigation.escalate_below
        current = min(result.confidence, result.evidence_score if result.evidence_score is not None else 1.0)
        if strong_rule(det) or current >= threshold:
            return result
        if engine.kind == "cloud":
            reason = local_only_reason(self.s.cloud, incident.alert, incident.target)
            if not reason and not self.s.cloud.enabled:
                reason = "cloud.enabled is false"
            if reason:
                result.notes.append(f"Deep investigation with {engine.name} skipped: {reason}.")
                self._audit("escalation_skipped", incident, engine=engine.name, reason=reason)
                return result

        t = time.perf_counter()
        try:
            answer, usage = await engine.investigate(req)
        except Exception as exc:  # noqa: BLE001 - keep what we have
            ms = int((time.perf_counter() - t) * 1000)
            error = (str(exc) or type(exc).__name__)[:300]
            incident.model_calls.append(ModelCall(name=engine.name, model=engine.model, kind=engine.kind,
                                                  ok=False, ms=ms, error=error))
            result.notes.append(f"Deep investigation with {engine.name} failed, keeping the previous result: {error}")
            self._audit("escalation_failed", incident, engine=engine.name, error=error)
            return result
        ms = int((time.perf_counter() - t) * 1000)
        usage = usage or {}
        incident.model_calls.append(ModelCall(name=engine.name, model=engine.model, kind=engine.kind, ok=True, ms=ms,
                                              prompt_tokens=usage.get("prompt_tokens"),
                                              completion_tokens=usage.get("completion_tokens")))
        incident.timings_ms["escalation"] = ms
        self._audit("escalation_called", incident, engine=engine.name, model=engine.model, ms=ms, usage=usage)

        llm_category = _category(llm_answer.get("category")) if llm_answer else None
        deep = merge_results(det, answer, candidates, engine=engine.name)
        ev = assess(deep.category, incident.signals, det, llm_category)
        deep_score, current_score = min(deep.confidence, ev.score), current
        opinion = {"name": engine.name, "model": engine.model, "kind": engine.kind, "ms": ms,
                   "category": deep.category.value, "confidence": deep.confidence, "evidence_score": ev.score,
                   "root_cause": deep.root_cause, "used": deep_score > current_score}
        if deep_score > current_score:
            previous = f"{result.category.value} ({min(result.confidence, current):.0%})"
            result = deep.model_copy(update={
                "confidence": round(deep_score, 2),
                "notes": result.notes + [f"Still uncertain after the models; deep investigation with {engine.name} "
                                         f"is better supported by the evidence (previous result {previous})."],
                "evidence_score": ev.score, "confidence_reasons": ev.reasons,
                "route": result.route, "route_reason": result.route_reason,
                "second_opinion": result.second_opinion,
                "answered_by": {"name": engine.name, "model": engine.model, "kind": engine.kind},
            })
        else:
            result.notes.append(f"Deep investigation with {engine.name} was not better supported by the evidence "
                                f"({deep.category.value}, {deep_score:.0%}); previous result kept.")
        result.deep_investigation = opinion
        return result

    async def _call(self, client, messages: list[dict[str, str]], kind: str | None = None,
                    schema: dict | None = None) -> tuple[ModelCall, dict | None]:
        t = time.perf_counter()
        name = getattr(client, "name", client.model)
        kind = kind or getattr(client, "kind", "local")
        try:
            answer, usage = await client.complete_json(messages, schema=schema)
        except Exception as exc:  # noqa: BLE001 - the caller decides what to fall back to
            ms = int((time.perf_counter() - t) * 1000)
            return ModelCall(name=name, model=client.model, kind=kind, ok=False, ms=ms,
                             error=(str(exc) or type(exc).__name__)[:300]), None
        ms = int((time.perf_counter() - t) * 1000)
        return ModelCall(name=name, model=client.model, kind=kind, ok=True, ms=ms,
                         prompt_tokens=(usage or {}).get("prompt_tokens"),
                         completion_tokens=(usage or {}).get("completion_tokens")), answer

    async def _act(self, incident: Incident) -> None:
        a = incident.analysis
        policy = self.s.policy
        if self.actor and a.remediation.kind == "gitops_patch":
            allowed = (policy.autonomy_level >= 1 and a.confidence >= policy.min_confidence
                       and not incident.injection)
            if not allowed and not incident.injection:
                a.notes.append(f"No PR opened (level {policy.autonomy_level}, confidence {a.confidence:.0%} < "
                               f"{policy.min_confidence:.0%} or level 0); diff preview only.")
            record = await self.actor.propose(incident, preview_only=not allowed)
            incident.actions.append(record)
            self._audit("action", incident, kind=record.kind, status=record.status, url=record.url,
                        detail=record.detail)
        await self._plan_actions(incident)
        if self.notifier:
            # Actions taken during the analysis (the PR above, allow-listed actions) are part of this message;
            # action.* events are for actions that wait for a person or run later.
            for record in await self.notifier.publish("incident.opened", incident):
                incident.actions.append(record)
                self._audit("notify", incident, on="incident.opened", status=record.status,
                            detail=record.detail)
            waiting = next((st for st in incident.action_plan if st.status == "awaiting_approval"), None)
            if waiting is not None:
                for record in await self.notifier.publish("action.awaiting_approval", incident,
                                                          action=step_record(waiting)):
                    self._audit("notify", incident, on="action.awaiting_approval", status=record.status,
                                detail=record.detail)

    async def _plan_actions(self, incident: Incident) -> None:
        """Level 2+: the runbook's actions become a plan; level 3 runs the allow-listed steps now."""
        a = incident.analysis
        policy = self.s.policy
        runbook = self.runbooks.get(a.runbook_id)
        if self.runner is None or policy.autonomy_level < 2 or runbook is None or not runbook.remediation.actions:
            return
        if a.confidence < policy.min_confidence:
            a.notes.append(f"No action plan: confidence {a.confidence:.0%} < {policy.min_confidence:.0%}.")
            return
        incident.action_plan = self.runner.plan(incident, runbook, policy.auto_approve,
                                                auto=policy.autonomy_level >= 3 and not incident.injection)
        self._audit("actions_planned", incident, runbook=runbook.id,
                    steps=[{"id": st.id, "action": st.action, "kind": st.kind, "status": st.status}
                           for st in incident.action_plan])
        for st in await self.runner.run_plan(incident):
            self._audit("action_run", incident, step=st.id, action=st.action, kind=st.kind, status=st.status,
                        detail=st.detail, url=st.url, approved_by=st.decided_by)

    def _save(self, incident: Incident) -> None:
        out = Path(self.s.output_dir) / "incidents"
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{incident.id}.json").write_text(incident.model_dump_json(indent=2), encoding="utf-8")
