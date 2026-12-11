"""Portable verifier and isolated preview runner. Copied into every trial bundle."""
import argparse
from contextlib import contextmanager, ExitStack
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from html.parser import HTMLParser
from pathlib import Path

if __package__:
    from .telemetry import observe
else:
    # The generated replay.py also works by itself, with no Launchpad install.
    from contextlib import contextmanager

    class _StandaloneSpan:
        def add(self, **attrs):
            pass

        def result(self, status, **attrs):
            pass

    @contextmanager
    def observe(*args, **kwargs):
        yield _StandaloneSpan()


MAX_IMAGE = 512 * 1024 * 1024
MAX_UNPACKED_IMAGE = {"standard": MAX_IMAGE, "orca_web": 640 * 1024 * 1024}
RELAY_IMAGE = "python:3.12-slim"
RUNTIME_MEMORY_MB = {"standard": 256, "orca_web": 768}
RELAY = '''
import selectors, socket, socketserver, sys, threading
host, port = sys.argv[1], int(sys.argv[2])
slots = threading.BoundedSemaphore(32)
class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        if not slots.acquire(blocking=False):
            return
        try:
            with socket.create_connection((host, port), timeout=5) as upstream, selectors.DefaultSelector() as io:
                self.request.settimeout(12)
                upstream.settimeout(12)
                io.register(self.request, selectors.EVENT_READ, upstream)
                io.register(upstream, selectors.EVENT_READ, self.request)
                while io.get_map():
                    events = io.select(25)
                    if not events:
                        break
                    for key, _ in events:
                        data = key.fileobj.recv(65536)
                        if data:
                            key.data.sendall(data)
                        else:
                            io.unregister(key.fileobj)
                            key.data.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            slots.release()
class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
with Server(('0.0.0.0', 8080), Handler) as server:
    server.serve_forever()
'''


class RuntimeFailure(Exception):
    pass


def command(args, *, timeout=90, cancel=lambda: None, cwd=None, complete_stdout=False):
    tool = Path(args[0]).stem.lower()
    if tool == "docker":
        action = args[1] + ("." + args[2] if args[1] in {"image", "network", "container"} and len(args) > 2 else "")
    elif tool == "git":
        action = next((arg for arg in args[1:] if arg in {"init", "fetch", "archive", "rev-parse"}), "other")
    else:
        tool, action = "other", "command"
    with observe("tool." + tool, operation=action, timeout_ms=round(timeout * 1000)) as call:
        return _run_command(args, timeout, cancel, cwd, call, complete_stdout)


@contextmanager
def managed_process(args, output, cwd, stderr=subprocess.STDOUT):
    if os.name != "nt":
        with subprocess.Popen(args, stdout=output, stderr=stderr, cwd=cwd, stdin=subprocess.DEVNULL) as proc:
            try:
                yield proc
            finally:
                if proc.poll() is None:
                    proc.kill()
        return

    # The bootstrap waits until it belongs to our Job Object before creating any children.
    # This also works where taskkill /T cannot enumerate processes through WMI.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.SetInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD)
    kernel.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                                wintypes.DWORD, wintypes.LPDWORD)
    class Accounting(ctypes.Structure):
        _fields_ = [("times", ctypes.c_int64 * 4), ("page_faults", wintypes.DWORD), ("total", wintypes.DWORD),
                    ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]
    class BasicLimits(ctypes.Structure):
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
                    ("working_min", ctypes.c_size_t), ("working_max", ctypes.c_size_t), ("active", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]
    class ExtendedLimits(ctypes.Structure):
        _fields_ = [("basic", BasicLimits), ("io_counters", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    bootstrap = ("import subprocess,sys\n"
                 "if sys.stdin.buffer.read(1) != b'1': sys.exit(1)\n"
                 "try: sys.exit(subprocess.call(sys.argv[1:],stdin=subprocess.DEVNULL,"
                 "creationflags=subprocess.CREATE_NO_WINDOW))\n"
                 "except FileNotFoundError: sys.exit(127)\n")
    try:
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, including unexpected worker exits.
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        with subprocess.Popen([sys.executable, "-I", "-c", bootstrap, *args], stdout=output, stderr=stderr,
                              cwd=cwd, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as proc:
            try:
                if not kernel.AssignProcessToJobObject(job, int(proc._handle)):
                    raise ctypes.WinError(ctypes.get_last_error())
                proc.stdin.write(b"1")
                proc.stdin.close()
                yield proc
            finally:
                if not proc.stdin.closed:
                    proc.stdin.close()
                if not kernel.TerminateJobObject(job, 1) and proc.poll() is None:
                    proc.kill()
                if proc.poll() is None:
                    proc.wait()
                # The bootstrap may exit before descendants release their workspace handles.
                state = Accounting()
                deadline = time.monotonic() + 5
                while True:
                    if not kernel.QueryInformationJobObject(job, 1, ctypes.byref(state), ctypes.sizeof(state), None):
                        raise ctypes.WinError(ctypes.get_last_error())
                    if not state.active:
                        break
                    if time.monotonic() >= deadline:
                        raise RuntimeFailure("Windows 子进程未及时退出，工作区仍在释放中。")
                    time.sleep(.02)
    finally:
        kernel.CloseHandle(job)


MAX_RESPONSE_BYTES = 512 * 1024


def _run_command(args, timeout, cancel, cwd, call, complete_stdout):
    try:
        with ExitStack() as files:
            output = files.enter_context(tempfile.TemporaryFile())
            errors = files.enter_context(tempfile.TemporaryFile()) if complete_stdout else None
            with managed_process(args, output, cwd, errors if complete_stdout else subprocess.STDOUT) as proc:
                limit = time.monotonic() + timeout
                while proc.poll() is None:
                    cancel()
                    if time.monotonic() >= limit:
                        call.result("error", reason_code="command_timeout")
                        raise RuntimeFailure(f"{args[0]} {args[1]} exceeded {timeout}s")
                    time.sleep(.12)
                if os.name == "nt" and proc.returncode == 127 and not shutil.which(args[0]):
                    raise FileNotFoundError(args[0])
                size = output.seek(0, os.SEEK_END)
                if complete_stdout and not proc.returncode:
                    if size > MAX_RESPONSE_BYTES:
                        call.result("error", reason_code="response_too_large", bytes=size)
                        raise RuntimeFailure(f"工具返回 {size} 字节，超过完整响应上限 {MAX_RESPONSE_BYTES}。")
                    output.seek(0)
                    call.add(exit_code=0, bytes=size)
                    return output.read().decode("utf-8", "strict").strip()
                diagnostic_stream = errors if errors is not None and errors.seek(0, os.SEEK_END) else output
                diagnostic_stream.seek(max(0, diagnostic_stream.tell() - 64_000))
                tail = diagnostic_stream.read().decode("utf-8", "replace").strip()
                if proc.returncode:
                    missing = re.search(r"no such (?:container|network|image)|\bnot found\b", tail, re.I)
                    action = call.attrs.get("operation") if hasattr(call, "attrs") else None
                    call.result("miss" if missing and action in {"rm", "network.rm", "image.inspect"} else "error",
                                reason_code="not_found" if missing else "command_exit", exit_code=proc.returncode)
                    # Recent BuildKit versions can append long Go stack traces
                    # after the actionable build error. Keep the actual diagnostic.
                    key = [line.strip() for line in tail.splitlines() if re.search(
                        r"\b(error|failed|fatal|denied|timeout|timed out|unreachable)\b|"
                        r"^\s*[\w.]+(?:Error|Exception|Timeout|ResolutionImpossible):", line, re.I)]
                    diagnostic = "\n".join(dict.fromkeys(key[-12:]))[-2_200:] if key else tail[-2_200:]
                    raise RuntimeFailure(f"{args[0]} {args[1]} exited {proc.returncode}\n{diagnostic}")
                call.add(exit_code=0)
                return tail[-12_000:]
    except FileNotFoundError:
        call.result("error", reason_code="tool_missing")
        raise RuntimeFailure(f"Executable not found: {args[0]}") from None


class Sandbox:
    def __init__(self, name, cancel=lambda: None):
        if not re.fullmatch(r"launchpad-[a-z0-9-]{8,48}", name):
            raise RuntimeFailure("Invalid sandbox name")
        self.name, self.cancel = name, cancel
        self.network = f"{name}-net"
        self.edge = f"{name}-edge"
        self.relay = f"{name}-relay"

    def docker(self, *args, timeout=90, complete_stdout=False):
        return command(["docker", *args], timeout=timeout, cancel=self.cancel, complete_stdout=complete_stdout)

    def down(self):
        errors = []
        for args in (("rm", "-f", "-v", self.relay), ("rm", "-f", "-v", self.name),
                     ("network", "rm", self.network), ("network", "rm", self.edge)):
            try:
                command(["docker", *args], timeout=20)
            except RuntimeFailure as error:
                if not any(term in str(error).lower() for term in ("no such container", "not found", "no such network")):
                    errors.append(str(error))
        if errors:
            raise RuntimeFailure("Sandbox cleanup failed: " + " | ".join(errors))

    def up(self, image, config, relay_image, runtime_profile="standard"):
        if runtime_profile not in RUNTIME_MEMORY_MB:
            raise RuntimeFailure("Unknown fixed runtime profile")
        memory = f"{RUNTIME_MEMORY_MB[runtime_profile]}m"
        self.down()
        volumes = json.loads(self.docker("image", "inspect", "--format", "{{json .Config.Volumes}}", image))
        if volumes:
            raise RuntimeFailure("Images that declare writable volumes are outside this runner's profile")
        self.docker("network", "create", "--internal", "--label", "io.repo-launchpad=managed", self.network)
        self.docker("network", "create", "--label", "io.repo-launchpad=managed", self.edge)
        port = config["port"]
        args = ["run", "--detach", "--name", self.name, "--label", "io.repo-launchpad=managed",
                "--pull=never", "--network", self.network,
                "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777", "--pids-limit", "128",
                "--cpus", "1", "--memory", memory, "--memory-swap", memory,
                "--log-opt", "max-size=1m", "--log-opt", "max-file=2"]
        for key, value in sorted(config["env"].items()):
            args.extend(["--env", f"{key}={value}"])
        self.docker(*args, image)
        self.docker("run", "--detach", "--name", self.relay, "--label", "io.repo-launchpad=managed",
                    "--pull=never", "--network", self.edge, "--publish", "127.0.0.1::8080",
                    "--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only", "--user", "65534:65534",
                    "--pids-limit", "48", "--memory", "64m", "--memory-swap", "64m", "--cpus", ".5",
                    "--log-opt", "max-size=1m", "--log-opt", "max-file=2",
                    relay_image, "python", "-I", "-u", "-c", RELAY, self.name, str(port))
        self.docker("network", "connect", self.network, self.relay)
        published = self.docker("port", self.relay, "8080/tcp")
        match = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", published)
        if not match:
            raise RuntimeFailure("Preview must bind to a loopback-only port")
        return int(match[1])

    def logs(self):
        try:
            return self.docker("logs", "--tail", "30", self.name, timeout=10)[-2_000:]
        except RuntimeFailure:
            return ""

    def state_summary(self):
        try:
            state = json.loads(self.docker("inspect", "--format", "{{json .State}}", self.name, timeout=10))
        except (RuntimeFailure, ValueError):
            return {}
        if not isinstance(state, dict):
            return {}
        return {"state": state.get("Status"), "exit_code": state.get("ExitCode"), "oom_killed": state.get("OOMKilled") is True}


def request(port, item, *, collect_assertions=False):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        body = json.dumps(item["body"]) if "body" in item else None
        conn.request(item["method"], item["path"], body=body,
                     headers={"Content-Type": "application/json"} if body is not None else {})
        response = conn.getresponse()
        raw = response.read(128 * 1024 + 1)
        truncated = len(raw) > 128 * 1024
        text = raw[:128 * 1024].decode("utf-8", "replace")
        ok = response.status == item["status"] and ("contains" not in item or item["contains"] in text)
        observed = {"status": response.status}
        if "contains" in item:
            observed["contains"] = item["contains"] in text
        if "header_contains" in item:
            observed["headers"] = {key: expected.lower() in response.getheader(key, "").lower()
                                   for key, expected in item["header_contains"].items()}
            ok = ok and all(observed["headers"].values())
        if "bytes_exact" in item:
            observed["bytes"] = len(raw) if not truncated else None
            ok = ok and observed["bytes"] == item["bytes_exact"]
        if "json_equals" in item:
            try:
                observed["json_equals"] = not truncated and json.loads(text) == item["json_equals"]
            except ValueError:
                observed["json_equals"] = False
            ok = ok and observed["json_equals"]
        # Successful response bodies are not persisted. A short failed excerpt helps revision.
        return {"method": item["method"], "path": item["path"], "expected_status": item["status"],
                "status": response.status, "passed": ok, **({"excerpt": text[:300]} if not ok and not collect_assertions else {}),
                **({"assertions": observed} if collect_assertions else {})}
    except (OSError, http.client.HTTPException) as error:
        return {"method": item["method"], "path": item["path"], "status": None,
                "expected_status": item["status"], "passed": False, "error": type(error).__name__}
    finally:
        conn.close()


def verify(port, check_list, cancel=lambda: None, startup_timeout=16):
    # Wait for transport readiness without duplicating a POST as a retry.
    limit = time.monotonic() + startup_timeout
    with observe("http.readiness") as probe:
        probes = 0
        while True:
            cancel()
            probes += 1
            ready = request(port, {"method": "GET", "path": "/", "status": 200})
            if ready["status"] is not None or time.monotonic() >= limit:
                break
            time.sleep(.4)
        probe.add(startup_probes=probes, http_status=ready["status"])
        if ready["status"] is None:
            probe.result("error", reason_code="unreachable")
    results = []
    for check in check_list:
        cancel()
        with observe("http.check", method=check["method"], expected_status=check["status"]) as item:
            result = request(port, check)
            item.add(http_status=result["status"])
            if not result["passed"]:
                item.result("error", reason_code="unreachable" if result["status"] is None else "assertion_mismatch",
                            error_type=result.get("error"))
            results.append(result)
    return results


def local_asset_path(value):
    return (isinstance(value, str) and value.startswith("/") and not value.startswith("//")
            and len(value) <= 300 and all(33 <= ord(c) <= 126 and c not in "\\#" for c in value))


class EntryAssets(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            value = dict(attrs).get("src") or ""
            if value.startswith("./"):
                value = value[1:]
            if local_asset_path(value) and value.split("?", 1)[0].endswith(".js"):
                self.scripts.append(value)


def verify_entry_asset(port, stop):
    """Probe the reviewed Web client's same-origin module without executing it."""
    def get(path, limit):
        stop()
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
        try:
            client.request("GET", path)
            reply = client.getresponse()
            return reply.status, reply.getheader("Content-Type", "").lower(), reply.read(limit)
        except (OSError, http.client.HTTPException):
            return None, "", b""
        finally:
            client.close()

    status, mime, body = get("/", 96 * 1024)
    parser = EntryAssets()
    if status == 200 and "text/html" in mime:
        try:
            parser.feed(body.decode("utf-8", "replace"))
        except (ValueError, AssertionError):
            pass
    for path in dict.fromkeys(parser.scripts[:5]):
        status, mime, data = get(path, 2048)
        if status == 200 and mime.split(";")[0].strip() in {"application/javascript", "text/javascript"} and data:
            return {"method": "GET", "path": path, "expected_status": 200, "status": 200, "passed": True}
    raise RuntimeFailure("Web 页面没有通过同源 JavaScript 入口复验。")


def manifest_from(archive):
    info = archive.getinfo("manifest.json")
    if info.file_size > 100_000:
        raise RuntimeFailure("Bundle manifest is too large")
    data = json.loads(archive.read(info))
    if not isinstance(data, dict) or data.get("schema") != 1 or not all(
            isinstance(data.get(key), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", data[key])
            for key in ("image_id", "relay_id")):
        raise RuntimeFailure("Invalid trial bundle")
    profile = data.get("runtime_profile", "standard")
    if profile != "standard" and (profile != "orca_web" or data.get("repo") != "https://github.com/stablyai/orca"
                                  or not isinstance(data.get("release"), dict)):
        raise RuntimeFailure("Invalid bundled runtime profile")
    return data


def load_image(path, sandbox):
    with zipfile.ZipFile(path) as archive, tempfile.TemporaryDirectory() as scratch:
        delivery = manifest_from(archive)
        info = archive.getinfo("image.tar")
        if info.file_size <= 0 or info.file_size > MAX_IMAGE:
            raise RuntimeFailure("Bundle image exceeds the replay limit")
        image = Path(scratch) / "image.tar"
        digest = hashlib.sha256()
        with archive.open(info) as source, image.open("wb") as target:
            while chunk := source.read(1024 * 1024):
                sandbox.cancel()
                digest.update(chunk)
                target.write(chunk)
        if digest.hexdigest() != delivery.get("image_sha256"):
            raise RuntimeFailure("Bundle image checksum mismatch")
        sandbox.docker("image", "load", "--input", str(image), timeout=180)
        sandbox.docker("image", "inspect", delivery["image_id"])
        sandbox.docker("image", "inspect", delivery["relay_id"])
        return delivery


def reproduce(path, sandbox):
    delivery = load_image(path, sandbox)
    port = sandbox.up(delivery["image_id"], delivery["deployment"], delivery["relay_id"], delivery.get("runtime_profile", "standard"))
    results = verify(port, delivery["checks"], sandbox.cancel)
    if delivery.get("runtime_profile") == "orca_web" and results and all(item["passed"] for item in results):
        with observe("showcase.web_assets") as proof:
            results.append(verify_entry_asset(port, sandbox.cancel))
            proof.add(http_status=results[-1]["status"])
    return delivery, port, results


def main():
    parser = argparse.ArgumentParser(description="Verify a trusted Repo Launchpad bundle using Docker")
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    sandbox = Sandbox(f"launchpad-replay-{uuid.uuid4().hex[:12]}")
    try:
        manifest, _, results = reproduce(args.bundle, sandbox)
        print(json.dumps({"repository": manifest["repo"], "checks": results}, indent=2))
        return 0 if all(item["passed"] for item in results) else 1
    except (RuntimeFailure, OSError, KeyError, ValueError, zipfile.BadZipFile) as error:
        print(f"Replay failed: {error}")
        return 1
    finally:
        sandbox.down()


if __name__ == "__main__":
    raise SystemExit(main())
