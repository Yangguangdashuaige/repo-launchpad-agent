"""Run paired frozen public-repo tasks through the normal engine. Results stay under .launchpad."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tools" / "holdout-v013.json"


def measure(store, job, commit):
    memory = job["checkpoint"]
    if job["stage"] not in {"demo_ready", "delivered", "expired", "paused", "failed", "waiting_input", "cancelled"}:
        raise RuntimeError(f"Trial {job['id']} has not finished: {job['stage']}")
    assert memory["public_pin"]["commit"] == commit
    prior = memory.get("prior_demo_plan", {})
    planned = bool(memory.get("demo_goals") or prior.get("goals"))
    observed = False
    for plan in (prior.get("results", {}), memory.get("demo_results", {})):
        for row in plan.values():
            observed |= bool(row.get("unreviewed", {}).get("rows"))
            observed |= any(a.get("observed") for batch in [*row.get("previous_rounds", []), row["attempts"]] for a in batch)
    verified = job["stage"] in {"demo_ready", "delivered", "expired"}
    if verified:
        with zipfile.ZipFile(store.work(job["id"]) / "delivery.zip") as package:
            assert package.testzip() is None
            view = json.loads(package.read("showcase.json"))
            assert view["commit"] == commit and view["kind"] == "verified_demo" and view["demos"]
            assert all(d["status"] == "passed" and d["observed"] for d in view["demos"])
    return dict(stage=job["stage"], source=memory.get("demo_source")==commit, planned=planned,
                observed=observed, delivered=verified)


def run_one(args, case):
    arm, index = args.arm, args.index
    sys.path.insert(0, str(args.baseline if arm == "base" else ROOT))
    from launchpad.dependencies import activate_local
    activate_local(ROOT)
    from launchpad.engine import Engine
    from launchpad.gui import compose_payload
    from launchpad.settings import load_env
    from launchpad.spec import catalog
    from launchpad.store import Store
    store = Store(ROOT / ".launchpad")
    settings = load_env(ROOT / ".env")
    folder = store.root / args.label
    folder.mkdir(exist_ok=True)
    state = folder / f"{arm}-{index:02}.json"
    step = "recovery" if args.recover else "first"
    def save():
        tmp = state.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(state)
    if state.exists():
        record = json.loads(state.read_text(encoding="utf-8"))
        if (record["repo"], record["commit"]) != (case["repo"], case["commit"]):
            raise ValueError("This label and index already refer to another frozen repository")
    else:
        if args.recover:
            raise ValueError("First round missing")
        payload = compose_payload(catalog(), "https://github.com/" + case["repo"], "model", "", "900", settings,
                                  args.label + "-" + arm)
        assert payload["entry"]["intake"] == "public"
        key = store.create(payload)
        pin = {k:v for k,v in case.items() if k not in {"repo", "category"}}
        store.update(key, "queued", {"public_pin":pin}, commit=pin["commit"])
        record = dict(repo=case["repo"], commit=pin["commit"], arm=arm, id=key)
        save()
    if step in record or (args.recover and record["first"]["stage"] != "paused"):
        return
    key = record["id"]
    print(arm, case["repo"], key, step, flush=True)
    job = Engine(store, settings=settings).run(key, resume=args.recover)
    record[step] = measure(store, job, case["commit"])
    save()
    print(arm, case["repo"], key, job["stage"], flush=True)


def summary(label):
    sys.path.insert(0, str(ROOT))
    from launchpad.telemetry import TraceDB
    root = ROOT / ".launchpad"
    if not (root / label).is_dir():
        raise SystemExit("No saved trials for this label")
    trace = TraceDB(root)
    metrics = ("source", "planned", "executed", "observed", "delivered")
    print("arm round completed " + " ".join(metrics))
    for arm in ("base", "new"):
        counts = {"first": Counter(), "final": Counter()}
        for path in sorted((root / label).glob(f"{arm}-*.json")):
            record = json.loads(path.read_text(encoding="utf-8"))
            if "first" not in record:
                continue
            spans = trace.snapshot(job_id=record["id"])["spans"]
            jobs = [s for s in spans if s["name"] == "job.run"]
            parents = {s["id"]: s for s in spans}
            executed = set()
            for span in spans:
                if span["name"] != "demo.execution":
                    continue
                parent = parents.get(span["parent"])
                while parent:
                    if parent["name"] == "graph.demo_execute":
                        executed.add(span["run_id"])
                        break
                    parent = parents.get(parent["parent"])
            for stage, tally in counts.items():
                first = record["first"]
                if stage == "final" and first["stage"] == "paused" and "recovery" not in record:
                    continue
                row = first if stage == "first" else record.get("recovery", first)
                tally.update({k: int(row[k]) for k in metrics if k != "executed"})
                tally["executed"] += bool(executed) if stage == "final" else bool(jobs and jobs[0]["run_id"] in executed)
                tally["completed"] += 1
        for stage, tally in counts.items():
            print(arm, stage, tally["completed"], *(tally[k] for k in metrics))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=MANIFEST, help="JSON file with frozen repository cases")
    parser.add_argument("--baseline", type=Path, help="export of the baseline source revision")
    parser.add_argument("--summary", action="store_true", help="summarize saved trials without running new jobs")
    parser.add_argument("--label", default="holdout013")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--arm", choices=("base","new"))
    parser.add_argument("--index", type=int)
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args()
    if not args.label.isascii() or not args.label.isalnum() or len(args.label)>30:
        parser.error("Use an alphanumeric run label of up to 30 characters")
    if args.summary:
        summary(args.label)
        return
    args.manifest = args.manifest.resolve()
    cases = json.loads(args.manifest.read_text(encoding="utf-8"))["cases"]
    if args.baseline is None:
        parser.error("Pass --baseline with an exported baseline source directory")
    args.baseline = args.baseline.resolve()
    if not (args.baseline/"launchpad"/"engine.py").is_file():
        parser.error("Baseline export missing")
    if args.arm:
        if args.index is None or not 0 <= args.index < len(cases):
            parser.error("Invalid case index")
        run_one(args, cases[args.index])
        return
    def pair(index):
        for arm in (("base","new") if index%2==0 else ("new","base")):
            call = [sys.executable,"-X","utf8",__file__,"--baseline",str(args.baseline),"--label",args.label,
                    "--manifest",str(args.manifest),"--index",str(index),"--arm",arm]
            if recovery:
                call.append("--recover")
            subprocess.run(call,check=True,cwd=ROOT)
    for recovery in (False, True):
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(pair,range(len(cases))))


if __name__=="__main__":
    main()
