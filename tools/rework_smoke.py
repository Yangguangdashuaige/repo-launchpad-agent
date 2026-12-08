"""Exercise a real sandbox with a scripted local model protocol, not personal credentials."""
import argparse
import json
import os
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from launchpad.engine import Engine
from launchpad.spec import catalog
from launchpad.store import Store
from launchpad.telemetry import TraceDB
from launchpad.trace_report import export_report, summarize


class LocalModel(BaseHTTPRequestHandler):
    calls = []

    def log_message(self, *_):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system, user = (message["content"] for message in payload["messages"])
        context = json.loads(user)["observations"]
        wrong = {"method": "GET", "path": "/?status=418", "status": 418}
        if "repository research agent" in system:
            event = "research"
            source = next(key for key, fragment in context.items() if "x-set-response-status-code" in fragment)
            response = {"findings": [{"source": source, "fact": "This parameter sets the HTTP response status."}]}
        elif "deployment agent" in system:
            event, response = "deploy", {"port": 8080, "env": {}}
        elif "repairing a flawed" in system:
            event, response = "repair", {"checks": [{**wrong, "path": "/?x-set-response-status-code=418"}]}
        elif "independent acceptance" in system:
            event, response = "acceptance", {"checks": [wrong]}
        else:
            event = "diagnosis"
            found = context["observations"]["findings"][0]["source"]
            response = {"route": "acceptance", "reason": "Pinned source documents a different query parameter.",
                        "evidence": [found], "check_indices": [2]}
        type(self).calls.append(event)
        data = json.dumps({"choices": [{"message": {"content": json.dumps(response)}}],
                           "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def run(directory):
    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store = Store(directory)
    engine = Engine(store, settings={"LAUNCHPAD_MODEL_URL": f"http://127.0.0.1:{server.server_port}/chat/completions",
                                     "LAUNCHPAD_MODEL": "local-scripted-contract",
                                     "LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR": os.environ.get("LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR", "0")})
    entry = catalog()["https://github.com/mendhak/docker-http-https-echo"]
    try:
        for objective in ("", "Verify the documented status override returns HTTP 418"):
            LocalModel.calls.clear()
            identity = store.create({"entry": entry, "mode": "model", "requirement": objective, "ttl": 120,
                                     "trace_label": "scripted-rework-demo"})
            try:
                job = engine.run(identity)
                events = store.events(identity)
                assert job["stage"] == "delivered", events[-3:]
                report = job["checkpoint"]["report"]
                snapshot = TraceDB(store.root).snapshot(job_id=identity)
                spans = {record["id"]: record for record in snapshot["spans"]}
                calls = [record for record in spans.values() if record["name"] == "model.chat"]
                assert len(calls) == len(LocalModel.calls) and all(record["attrs"]["input_tokens"] == 11 for record in calls)
                def under_graph(record):
                    while record["parent"]:
                        record = spans[record["parent"]]
                        if record["name"].startswith("graph."):
                            return True
                    return False
                assert all(under_graph(record) for record in calls)
                assert any(record["name"] == "http.check" for record in spans.values())
                assert summarize(snapshot)["overall"]["delivered"] == 1
                if not objective:
                    assert LocalModel.calls == ["research", "deploy"], LocalModel.calls
                    assert len(report["trial"]) == len(entry["checks"]), report
                else:
                    assert LocalModel.calls == ["research", "deploy", "acceptance", "diagnosis", "repair"], LocalModel.calls
                    rejected = next(e["detail"] for e in events if e["stage"] == "rejected")
                    assert rejected["evidence"]["checks"][-1]["status"] == 200, rejected
                    assert [e["detail"]["reused_preview"] for e in events if e["stage"] == "trial"] == [False, True]
                    assert report["trial"][-1]["status"] == report["clean_room"][-1]["status"] == 418, report
                    assert report["rework"] == {"deployment": 0, "checks": 1}, report
                print(json.dumps({"job": identity, "model_calls": LocalModel.calls, "rework": report["rework"],
                                  "checked_statuses": [c["status"] for c in report["clean_room"]]}), flush=True)
            finally:
                if store.read(identity)["stage"] == "delivered":
                    engine.expire(identity, force=True)
        report_path = store.root / "trace-report.zip"
        export_report(report_path, TraceDB(store.root).snapshot(label="scripted-rework-demo"))
        print(f"Exported scripted-model + real-Docker trace report: {report_path}", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    if args.state_dir:
        run(args.state_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="launchpad-rework-") as folder:
            run(folder)
