"""Local application entry point and optional queue worker."""
import argparse
import json
import os
import sys
import time
from pathlib import Path

from .engine import Engine
from .public_preview import entry_for
from .replay import RuntimeFailure
from .settings import load_env
from .spec import LaunchError, catalog, repo_url, require
from .store import Store
from .telemetry import TraceDB, trace_label
from .trace_report import export_report, summarize


def status(job):
    check = job["checkpoint"]
    compact = {"id": job["id"], "stage": job["stage"], "repo": job["payload"]["entry"]["url"],
               "mode": job["payload"]["mode"], "expires_unix": job["expires"]}
    for key in ("image_id", "preview", "showcase", "preview_kind", "bundle", "attempt", "report", "missing", "core_status"):
        if key in check:
            compact[key] = check[key]
    return compact


def output(value):
    print(json.dumps(value, indent=2), flush=True)


def trace(identity, stage, detail):
    print(f"[{identity}] {stage} {json.dumps(detail, ensure_ascii=True)}", file=sys.stderr, flush=True)


def parser():
    cli = argparse.ArgumentParser(prog="launchpad", description="Deliver an evidence-backed preview of a public GitHub repository")
    cli.add_argument("--state-dir", type=Path, default=Path(os.environ.get("LAUNCHPAD_STATE", ".launchpad")))
    cli.add_argument("--catalog", type=Path, help="Use a trusted local catalog of pinned public repositories")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("catalog", help="Show supported repositories and their baseline checks")
    launch = commands.add_parser("launch", help="Start or queue a new trial")
    launch.add_argument("repository")
    launch.add_argument("--mode", choices=("policy", "model"), default="policy")
    launch.add_argument("--require", default="", help="Extra natural-language HTTP acceptance requirements in model mode")
    launch.add_argument("--ttl", type=int, default=900, help="Preview retention in seconds (automatic while worker runs)")
    launch.add_argument("--trace-label", default="", help="Optional experiment label")
    choice = launch.add_mutually_exclusive_group()
    choice.add_argument("--enqueue", action="store_true", help="Queue work for the worker process")
    choice.add_argument("--pause-after-build", action="store_true", help="Stop at a durable build checkpoint")
    for name in ("status", "events", "resume", "cancel", "stop"):
        sub = commands.add_parser(name)
        sub.add_argument("id")
    commands.add_parser("gc", help="Reclaim expired previews and temporary files")
    worker = commands.add_parser("worker", help="Run queued jobs and periodically reclaim expired previews")
    worker.add_argument("--once", action="store_true")
    trace = commands.add_parser("trace", help="Summarize local traces or export an evaluation ZIP")
    trace.add_argument("--job")
    trace.add_argument("--mode", choices=("policy", "model"))
    trace.add_argument("--repo")
    trace.add_argument("--label")
    trace.add_argument("--export", type=Path)
    return cli


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "catalog":
            output(list(catalog(args.catalog).values()))
            return 0
        store = Store(args.state_dir)
        settings = ({**os.environ, **load_env(Path(".env"))} if Path(".env").is_file()
                    and args.command in {"launch", "resume", "worker"} else None)
        engine = Engine(store, trace, settings=settings)
        if args.command == "trace":
            snapshot = TraceDB(store.root).snapshot(job_id=args.job, mode=args.mode,
                                                    repo=repo_url(args.repo) if args.repo else None, label=args.label)
            output(export_report(args.export, snapshot) if args.export else summarize(snapshot))
            return 0
        if args.command == "launch":
            url = repo_url(args.repository)
            entries = catalog(args.catalog)
            require(10 <= args.ttl <= 86400, "TTL must be between 10 and 86400 seconds")
            require(len(args.require) <= 1500 and (not args.require or args.mode == "model"),
                    "Free-text acceptance requires --mode model and at most 1500 characters")
            require(not args.trace_label or trace_label(args.trace_label) == args.trace_label, "Invalid experiment label")
            identity = store.create({"entry": entry_for(entries, url), "requirement": args.require, "mode": args.mode,
                                     "ttl": args.ttl, "trace_label": args.trace_label, "core_acceptance": args.mode == "model"})
            trace(identity, "queued", {})
            job = store.read(identity) if args.enqueue else engine.run(identity, pause_after_build=args.pause_after_build)
            output(status(job))
            return 0 if job["stage"] in {"queued", "delivered", "demo_ready", "showcase_ready", "paused", "waiting_input"} else 1
        if args.command == "resume":
            job = engine.run(args.id, resume=True)
            output(status(job))
            return 0 if job["stage"] in {"delivered", "demo_ready", "showcase_ready", "expired", "waiting_input"} else 1
        if args.command == "status":
            output(status(store.read(args.id)))
        if args.command == "events":
            output(store.events(args.id))
        if args.command == "cancel":
            require(store.read(args.id)["stage"] not in {"delivered", "demo_ready", "expired", "showcase_ready"}, "Job already completed")
            if not engine.abandon_pending(args.id):
                store.cancellation(args.id, True)
            output({"id": args.id, "cancel_requested": True})
        if args.command == "stop":
            output({"id": args.id, "preview_reclaimed": engine.expire(args.id, force=True)})
        if args.command in {"worker", "gc"}:
            while True:
                expired = []
                errors = []
                for identity in store.select(expired=True):
                    try:
                        if engine.expire(identity):
                            expired.append(identity)
                    except (LaunchError, RuntimeFailure) as error:
                        errors.append({"id": identity, "error": str(error)})
                if args.command == "gc":
                    output({"expired": expired, "errors": errors})
                    return 1 if errors else 0
                for error in errors:
                    trace(error["id"], "gc_error", error)
                for identity in store.select():
                    try:
                        engine.run(identity)
                    except LaunchError as error:
                        trace(identity, "worker_skip", {"error": str(error)})
                if args.once:
                    break
                time.sleep(2)
        return 0
    except (LaunchError, RuntimeFailure, OSError, ValueError, KeyError) as error:
        print(f"Launchpad: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
