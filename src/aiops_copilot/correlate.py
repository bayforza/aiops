"""Alert grouping: many alerts about one problem become one incident, analysed and notified once.

An alert storm is the normal shape of an outage: a node fails and every pod on it fires, a database stops and
each client service alerts, a datastore fills and its VMs follow. Analysing each alert would flood the
operators and keep the model busy for an hour. The correlator runs before any analysis and decides, in
microseconds, whether an alert opens a new group or joins an open one:

1. Same group key within the window (the first ``group_by`` label set fully present, e.g. namespace +
   workload, then vm, host, service, instance).
2. Same topology label as an open group (``node``, ``host``, ``esxi_host``, ``datastore``): every alert
   from the failing node lands in that node's group.
3. Storm: more than ``storm_threshold`` new groups inside the window. They join one storm group so the
   operators get one notification, and the first alert's analysis stands for the storm.

Only a new group is analysed. Joined alerts are recorded on the group and shown with the incident. When
every alert of a group has resolved, the group and its incident resolve.
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from .collectors.base import workload_from_pod
from .config import CorrelationConfig
from .models import Alert, utcnow

MAX_ALERTS_PER_GROUP = 200


def alert_labels(alert: Alert) -> dict[str, str]:
    """The alert's labels plus the derived ``workload`` and a ``host`` without the port."""
    lb = dict(alert.labels)
    if "workload" not in lb:
        workload = (lb.get("deployment") or lb.get("statefulset") or lb.get("daemonset")
                    or workload_from_pod(lb.get("pod")))
        if workload:
            lb["workload"] = workload
    if "host" not in lb:
        host = lb.get("hostname") or lb.get("esxi_host") or lb.get("node")
        if not host and lb.get("instance") and not lb.get("pod"):
            host = lb["instance"].rsplit(":", 1)[0]
        if host:
            lb["host"] = host
    return lb


@dataclass
class Group:
    id: str
    key: str
    first_seen: datetime
    last_seen: datetime
    topology: dict[str, str] = field(default_factory=dict)
    incident_id: str | None = None
    count: int = 1
    status: str = "open"  # open | resolved
    storm: bool = False
    firing: list[str] = field(default_factory=list)  # fingerprints still firing
    alerts: list[dict[str, Any]] = field(default_factory=list)  # joined alerts, newest last

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["first_seen"] = self.first_seen.isoformat()
        d["last_seen"] = self.last_seen.isoformat()
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Group:
        d = dict(d)
        d["first_seen"] = datetime.fromisoformat(d["first_seen"])
        d["last_seen"] = datetime.fromisoformat(d["last_seen"])
        return cls(**d)


@dataclass
class Decision:
    group: Group
    new: bool  # True: analyse; False: joined an open group
    reason: str


def _fp(alert: Alert) -> str:
    return alert.fingerprint or hashlib.sha1(str(sorted(alert.labels.items())).encode()).hexdigest()[:16]


class Correlator:
    def __init__(self, cfg: CorrelationConfig, store: Any = None):
        self.cfg = cfg
        self.store = store
        self.groups: dict[str, Group] = {}
        if store is not None:
            since = utcnow() - timedelta(minutes=cfg.window_minutes)
            for g in store.groups(active_since=since):
                self.groups[g.id] = g

    @property
    def window(self) -> timedelta:
        return timedelta(minutes=self.cfg.window_minutes)

    def key_for(self, alert: Alert) -> str:
        lb = alert_labels(alert)
        for labels in self.cfg.group_by:
            if labels and all(lb.get(k) for k in labels):
                return "|".join(f"{k}={lb[k]}" for k in labels)
        return f"alertname={alert.name}|fp={_fp(alert)}"

    def _active(self, now: datetime) -> list[Group]:
        return [g for g in self.groups.values() if g.status == "open" and now - g.last_seen <= self.window]

    def _save(self, g: Group) -> None:
        if self.store is not None:
            self.store.save_group(g)

    def _join(self, g: Group, alert: Alert, now: datetime, reason: str) -> Decision:
        g.last_seen = now
        g.count += 1
        fp = _fp(alert)
        if fp not in g.firing:
            g.firing.append(fp)
        g.alerts.append({"at": now.isoformat(), "alertname": alert.name, "fingerprint": fp, "reason": reason,
                         "labels": alert.labels, "summary": alert.annotations.get("summary", "")[:300]})
        del g.alerts[:-MAX_ALERTS_PER_GROUP]
        self._save(g)
        return Decision(g, False, reason)

    def assign(self, alert: Alert, now: datetime | None = None) -> Decision:
        now = now or utcnow()
        if not self.cfg.enabled:
            return self._new(alert, now, self.key_for(alert), "grouping disabled")
        key = self.key_for(alert)
        active = self._active(now)
        for g in active:
            if g.key == key:
                names = "+".join(part.split("=", 1)[0] for part in key.split("|"))
                return self._join(g, alert, now, f"same {names}")
        lb = alert_labels(alert)
        for label in self.cfg.topology_labels:
            value = lb.get(label)
            if not value:
                continue
            for g in active:
                if g.topology.get(label) == value:
                    return self._join(g, alert, now, f"same {label} {value}")
        recent_new = [g for g in active if now - g.first_seen <= self.window and not g.storm]
        if len(recent_new) >= self.cfg.storm_threshold:
            storm = next((g for g in active if g.storm), None)
            if storm is not None:
                return self._join(storm, alert, now, "alert storm")
            decision = self._new(alert, now, "storm", f"alert storm: {len(recent_new)} groups in "
                                                      f"{self.cfg.window_minutes} minutes")
            decision.group.storm = True
            self._save(decision.group)
            return decision
        return self._new(alert, now, key, "new problem")

    def _new(self, alert: Alert, now: datetime, key: str, reason: str) -> Decision:
        lb = alert_labels(alert)
        gid = f"g-{now:%Y%m%d%H%M%S}-{hashlib.sha1((key + now.isoformat()).encode()).hexdigest()[:6]}"
        g = Group(id=gid, key=key, first_seen=now, last_seen=now,
                  topology={k: lb[k] for k in self.cfg.topology_labels if lb.get(k)}, firing=[_fp(alert)],
                  alerts=[{"at": now.isoformat(), "alertname": alert.name, "fingerprint": _fp(alert),
                           "reason": reason, "labels": alert.labels,
                           "summary": alert.annotations.get("summary", "")[:300]}])
        self.groups[gid] = g
        self._save(g)
        return Decision(g, True, reason)

    def link_incident(self, group_id: str, incident_id: str) -> None:
        g = self.groups.get(group_id)
        if g is not None:
            g.incident_id = incident_id
            self._save(g)

    def resolve(self, alert: Alert) -> Group | None:
        """An alert cleared. Returns the group when its last firing alert cleared (the group resolves)."""
        fp = _fp(alert)
        for g in self.groups.values():
            if g.status == "open" and fp in g.firing:
                g.firing.remove(fp)
                if not g.firing:
                    g.status = "resolved"
                self._save(g)
                return g if g.status == "resolved" else None
        return None

    def recurred(self, key: str, after: datetime) -> list[Group]:
        """Groups with this key that started after ``after``: the problem came back."""
        groups = list(self.groups.values())
        if self.store is not None:
            groups = list({g.id: g for g in [*self.store.groups(active_since=after), *groups]}.values())
        return [g for g in groups if g.key == key and g.first_seen > after]
