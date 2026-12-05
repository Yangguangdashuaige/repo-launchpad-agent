"""Run a real public application, destroy its preview, replay from its ZIP."""
import argparse
import http.client
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent.parent


def run(state, *args):
    result = subprocess.run([sys.executable, "-m", "launchpad", "--state-dir", str(state), *args],
                            cwd=ROOT, check=True, capture_output=True, encoding="utf-8", errors="replace")
    print(result.stderr, end="", file=sys.stderr)
    return json.loads(result.stdout)


def smoke(state, repo):
    job = run(state, "launch", repo, "--pause-after-build")
    assert job["stage"] == "paused", job
    identity = job["id"]
    try:
        job = run(state, "resume", identity)
        assert job["stage"] == "delivered", job
        endpoint = urlsplit(job["preview"])
        assert endpoint.hostname == "127.0.0.1", endpoint
        name = f"launchpad-{identity}-clean"
        app = json.loads(subprocess.check_output(["docker", "inspect", name], encoding="utf-8"))[0]
        internal = json.loads(subprocess.check_output(["docker", "network", "inspect", name + "-net"], encoding="utf-8"))[0]
        assert list(app["NetworkSettings"]["Networks"]) == [name + "-net"], app["NetworkSettings"]
        assert internal["Internal"] and app["HostConfig"]["ReadonlyRootfs"] and not app["HostConfig"]["Binds"]
        conn = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=5)
        try:
            conn.request("GET", "/")
            assert conn.getresponse().status == 200
        finally:
            conn.close()
        stopped = run(state, "stop", identity)
        assert stopped["preview_reclaimed"], stopped
        removed = subprocess.run(["docker", "inspect", name], capture_output=True, timeout=20)
        assert removed.returncode != 0, "Original application container was not removed"
        bundle = Path(job["bundle"])
        with zipfile.ZipFile(bundle) as zf:
            (state / "replay.py").write_bytes(zf.read("replay.py"))
            report = json.loads(zf.read("report.json"))
        assert all(test["passed"] for test in report["clean_room"]), report
        subprocess.run([sys.executable, str(state / "replay.py"), str(bundle)], check=True, cwd=state)
        stages = [e["stage"] for e in run(state, "events", identity)]
        assert stages.count("building") == 1 and "image_reused" in stages and stages[-1] == "expired", stages
        print(json.dumps({"repository": repo, "job": identity, "stage": "smoke_passed", "bundle": str(bundle)}))
    finally:
        if run(state, "status", identity)["stage"] == "delivered":
            run(state, "stop", identity)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default="https://github.com/mendhak/docker-http-https-echo")
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    try:
        if args.state_dir:
            smoke(args.state_dir.resolve(), args.repo)
        else:
            with tempfile.TemporaryDirectory(prefix="launchpad-smoke-") as state:
                smoke(Path(state), args.repo)
    except subprocess.CalledProcessError as error:
        print(error.stderr or "", file=sys.stderr)
        print(error.stdout or "", file=sys.stderr)
        return error.returncode or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
