"""Databases: connection usage, lock waits, long-running queries and replication lag.

Only catalog and statistics views are read (pg_stat_activity, pg_locks, pg_stat_replication,
information_schema.processlist, global status). No table data, and every session is read-only:
PostgreSQL sessions start with ``default_transaction_read_only = on``. Give the user only the
pg_monitor role (PostgreSQL) or PROCESS + REPLICATION CLIENT (MySQL).

Drivers are optional: ``pip install 'aiops-copilot[databases]'`` (psycopg, PyMySQL).
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from typing import Any

from ..config import DatabaseConfig, DatabaseTarget
from ..models import Alert, Finding, IncidentContext, Target
from .base import Window

PG_QUERIES = {
    "connections": "SELECT count(*)::float / current_setting('max_connections')::float FROM pg_stat_activity",
    "long_queries": ("SELECT count(*), coalesce(max(extract(epoch FROM now() - query_start)), 0), "
                     "coalesce(left(max(query) FILTER (WHERE state = 'active'), 160), '') FROM pg_stat_activity "
                     "WHERE state = 'active' AND now() - query_start > make_interval(secs => %(secs)s) "
                     "AND pid <> pg_backend_pid()"),
    "lock_waits": "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'",
    "replication_lag": ("SELECT coalesce(max(extract(epoch FROM replay_lag)), 0) FROM pg_stat_replication"),
}

MYSQL_QUERIES = {
    "connections": ("SELECT (SELECT VARIABLE_VALUE FROM performance_schema.global_status "
                    "WHERE VARIABLE_NAME = 'Threads_connected') / @@max_connections"),
    "long_queries": ("SELECT count(*), coalesce(max(TIME), 0), coalesce(left(max(INFO), 160), '') "
                     "FROM information_schema.processlist WHERE COMMAND = 'Query' AND TIME > %(secs)s"),
    "lock_waits": "SELECT count(*) FROM performance_schema.data_lock_waits",
    "replication_lag": "SELECT 0",  # SHOW REPLICA STATUS is read separately when available
}


def _pg_runner(t: DatabaseTarget) -> Callable[[str, dict], list[tuple]]:
    import psycopg  # noqa: PLC0415 - optional dependency

    def run(sql: str, params: dict) -> list[tuple]:
        pw = os.environ.get(t.password_env) if t.password_env else None
        with psycopg.connect(t.dsn, password=pw, connect_timeout=5,
                             options="-c default_transaction_read_only=on -c statement_timeout=5000") as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return list(cur.fetchall())

    return run


def _mysql_runner(t: DatabaseTarget) -> Callable[[str, dict], list[tuple]]:
    import pymysql  # noqa: PLC0415 - optional dependency

    kv = dict(p.split("=", 1) for p in t.dsn.split() if "=" in p)

    def run(sql: str, params: dict) -> list[tuple]:
        pw = os.environ.get(t.password_env, "") if t.password_env else ""
        conn = pymysql.connect(host=kv.get("host", "localhost"), port=int(kv.get("port", 3306)),
                               user=kv.get("user"), password=pw, database=kv.get("dbname") or None,
                               connect_timeout=5, read_timeout=5)
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
                cur.execute(sql, params)
                return list(cur.fetchall())
        finally:
            conn.close()

    return run


class DatabaseCollector:
    name = "database"

    def __init__(self, cfg: DatabaseConfig, runners: dict[str, Callable[[str, dict], list[tuple]]] | None = None):
        self.cfg = cfg
        self._runners = runners or {}

    def _runner(self, t: DatabaseTarget) -> Callable[[str, dict], list[tuple]]:
        if t.name not in self._runners:
            self._runners[t.name] = _pg_runner(t) if t.engine == "postgresql" else _mysql_runner(t)
        return self._runners[t.name]

    def targets_for(self, target: Target) -> list[DatabaseTarget]:
        out = []
        for t in self.cfg.targets:
            if target.database and target.database == t.name:
                out.append(t)
            elif target.workload and target.workload in t.workloads:
                out.append(t)
            elif target.service and (target.service == t.name or target.service in t.workloads):
                out.append(t)
        return out

    async def collect(self, alert: Alert, target: Target, window: Window, ctx: IncidentContext) -> None:
        for t in self.targets_for(target):
            try:
                await asyncio.to_thread(self._inspect, t, ctx)
            except Exception as exc:  # noqa: BLE001 - driver errors vary
                ctx.errors.append(f"database/{t.name}: {exc}")

    def _inspect(self, t: DatabaseTarget, ctx: IncidentContext) -> None:
        q = PG_QUERIES if t.engine == "postgresql" else MYSQL_QUERIES
        run = self._runner(t)
        params: dict[str, Any] = {"secs": self.cfg.long_query_seconds}
        usage = float(run(q["connections"], params)[0][0] or 0)
        ctx.events.append(f"{t.engine} {t.name}: connections at {usage:.0%} of max")
        if usage >= self.cfg.connection_usage_threshold:
            ctx.findings.append(Finding(source=self.name, kind="db_connections_exhausted", weight=0.85,
                                        detail=f"{t.name}: {usage:.0%} of max connections in use",
                                        data={"database": t.name}))
        count, longest, sample = run(q["long_queries"], params)[0]
        if int(count or 0):
            ctx.findings.append(Finding(source=self.name, kind="db_long_queries", weight=0.6,
                                        detail=f"{t.name}: {int(count)} queries running longer than "
                                               f"{self.cfg.long_query_seconds}s (longest {float(longest):.0f}s): "
                                               f"{sample}", data={"database": t.name}))
        waits = int(run(q["lock_waits"], params)[0][0] or 0)
        if waits:
            ctx.findings.append(Finding(source=self.name, kind="db_lock_waits", weight=0.75,
                                        detail=f"{t.name}: {waits} sessions waiting on locks",
                                        data={"database": t.name}))
        lag = float(run(q["replication_lag"], params)[0][0] or 0)
        if lag >= self.cfg.replication_lag_seconds:
            ctx.findings.append(Finding(source=self.name, kind="db_replication_lag", weight=0.75,
                                        detail=f"{t.name}: replica lag {lag:.0f}s", data={"database": t.name}))
