"""Command line: serve, analyse a single alert, verify the audit log."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from .audit import AuditLog
from .config import load_settings
from .models import Alert


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="aiops-copilot")
    p.add_argument("-c", "--config", help="path to config.yaml (or AIOPS_CONFIG)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="run the Alertmanager webhook receiver")
    sv.add_argument("--host", help="default: server.host from the config")
    sv.add_argument("--port", type=int, help="default: server.port from the config")
    an = sub.add_parser("analyze", help="analyse one alert JSON file (Alertmanager alert or payload)")
    an.add_argument("alert_file")
    sub.add_parser("audit-verify", help="check the audit log hash chain")
    sub.add_parser("doctor", help="check the environment: sources reachable, cluster access read-only")
    ex = sub.add_parser("export-training-data",
                        help="operator-confirmed incidents -> JSONL chat dataset for LoRA (docs/local-first.md)")
    ex.add_argument("--out", help="output directory (default: <output_dir>/training)")
    ex.add_argument("--include-cloud", action="store_true",
                    help="also use answers a cloud model produced (check the provider's terms first)")
    hp = sub.add_parser("hash-password", help="print a password hash for auth.users (reads the password from stdin)")
    hp.add_argument("--password", help="for scripts only; prefer stdin so the password stays out of shell history")
    sub.add_parser("knowledge", help="list learned resolutions: signature, root cause, verified successes")
    args = p.parse_args(argv)

    if args.cmd == "hash-password":
        import getpass

        from .auth import hash_password

        pw = args.password or (getpass.getpass("password: ") if sys.stdin.isatty()
                               else sys.stdin.readline().rstrip("\n"))
        if len(pw) < 10:
            print("use at least 10 characters", file=sys.stderr)
            return 2
        print(hash_password(pw))
        return 0

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = load_settings(args.config)

    if args.cmd == "doctor":
        from .doctor import main as doctor

        return doctor(settings)

    if args.cmd == "audit-verify":
        ok, msg = AuditLog(settings.audit_path).verify()
        print(msg)
        return 0 if ok else 1

    if args.cmd == "export-training-data":
        from .runbooks import RunbookStore
        from .store import Store
        from .training import export_dataset

        out = Path(args.out or Path(settings.output_dir) / "training")
        report = export_dataset(Store(settings.store_path),
            RunbookStore.from_dir(settings.runbooks_dir, *settings.extra_runbooks_dirs), out,
                                include_cloud=args.include_cloud, budget_chars=settings.context.budget_chars,
                                language=settings.llm.language)
        print(report.summary())
        print(f"dataset: {out / 'train.jsonl'}  review: {out / 'manifest.jsonl'}")
        return 0

    from .factory import build_pipeline
    from .store import Store

    store = Store(settings.store_path)
    pipeline = build_pipeline(settings, store=store)
    if args.cmd == "knowledge":
        for e in (pipeline.knowledge.entries() if pipeline.knowledge else []):
            print(f"{e['signature']}  {e.get('category'):<15} ok={e['successes']} fail={e['failures']} "
                  f"trusted={e['trusted']}  {e.get('alert')} {e.get('target')}: {str(e.get('root_cause'))[:80]}")
        return 0
    if args.cmd == "serve":
        import uvicorn

        from .correlate import Correlator
        from .inputs import InputHub
        from .server import create_app
        from .verify import Verifier

        inputs = InputHub.from_settings(settings)
        host = args.host or settings.server.host
        port = args.port or settings.server.port
        correlator = Correlator(settings.correlation, store)
        verifier = Verifier(settings.verification, store, correlator, pipeline.knowledge, pipeline.audit,
                            github_token_env=settings.gitops.token_env)
        app = create_app(pipeline, store=store, correlator=correlator, verifier=verifier, inputs=inputs)
        if not settings.auth.enabled and host not in ("127.0.0.1", "localhost"):
            logging.getLogger("aiops").warning("auth.enabled is false: anyone who reaches %s:%s can use the UI",
                                               host, port)
        env = settings.environment
        print(f"environment: {env.name} ({env.kind}), inputs: "
              + ", ".join(f"{i['name']} ({i['kind']}, {i['mode']})" for i in inputs.summary()))
        print(f"UI: http://localhost:{port}/ui/")
        uvicorn.run(app, host=host, port=port)
        return 0

    raw = json.loads(Path(args.alert_file).read_text(encoding="utf-8"))
    alert = Alert.model_validate(raw["alerts"][0] if "alerts" in raw else raw)
    incident = asyncio.run(pipeline.run(alert))
    json.dump(incident.model_dump(mode="json", exclude={"context": {"log_lines"}}), sys.stdout,
              indent=2, ensure_ascii=False)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
