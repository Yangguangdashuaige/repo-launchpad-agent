"""Task-scoped Docker primitives. Only the wheel fetcher can reach a package registry."""
import base64
import hashlib
import http.client
import json
import re
import struct
import time
import zlib
from pathlib import Path

from . import browser_runtime, presentation, replay
from .demo_phases import phase
from .telemetry import observe
from .spec import require


IMAGES = {"python": "python:3.12-slim", "node": "node:26-alpine", "go": "golang:1-alpine",
          "redis": "redis:7.2-alpine"}
OFFICIAL = re.compile(r"[a-z][a-z0-9-]{0,45}:[a-zA-Z0-9][a-zA-Z0-9._-]{0,55}")
def limits(cpus, memory_mb, temporary_mb):
    return ["--cap-drop=ALL", "--security-opt=no-new-privileges", "--read-only", "--user=65534:65534",
            "--pids-limit=128", f"--cpus={cpus}", f"--memory={memory_mb}m", f"--memory-swap={memory_mb}m",
            "--tmpfs", f"/tmp:rw,exec,nosuid,nodev,size={temporary_mb}m,mode=1777",
            "--log-driver=json-file", "--log-opt", "max-size=256k", "--log-opt", "max-file=2",
            "--label", "io.repo-launchpad=managed"]


LIMITS = limits(1, 512, 160)
GO_LIMITS = limits(2, 896, 448)
PACKAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}(?:(?:==|>=|~=|<=)[a-zA-Z0-9.]{1,32})?")
TOOL_FILE = "/opt/launchpad-tool.py"
TOOL_MOUNT = ["--mount", f"type=bind,source={Path(__file__).with_name('demo_tools.py').resolve()},target={TOOL_FILE},readonly"]
BROWSER_MOUNTS = [arg for filename in ("web_trial.py", "demo_tools.py") for arg in
                  ("--mount", f"type=bind,source={Path(__file__).with_name(filename).resolve()},target=/check/{filename},readonly")]


def validate_recipe(data):
    require(isinstance(data, dict) and isinstance(data.get("runtime"), str) and (
        data["runtime"] in IMAGES or data["runtime"] == "chromium" or OFFICIAL.fullmatch(data["runtime"])), "请选择支持的运行环境或官方镜像标签。")
    script = data.get("script")
    runtime = next((k for k, v in IMAGES.items() if v == data["runtime"]), data["runtime"])
    require(isinstance(script, str) and 0 < len(script) <= 6000 and "\x00" not in script, "启动脚本缺失或过长。")
    if "build_script" in data:
        build = data["build_script"]
        require(isinstance(build, str) and build.strip() and "\x00" not in build
                and len(build) + len(script) <= 5500, "构建和运行脚本总长度最多 5500 字符。")
        script = ("echo build > /tmp/launchpad-stage\n(\nset -e\n" + build +
                  "\n) >&2\nlaunchpad_build_status=$?\n[ \"$launchpad_build_status\" -eq 0 ] || exit \"$launchpad_build_status\"\n"
                  "echo run > /tmp/launchpad-stage\n" + script)
    packages = data.get("packages", [])
    require(isinstance(packages, list) and len(packages) <= 12 and all(
        isinstance(p, str) and PACKAGE.fullmatch(p) for p in packages)
        and (not packages or runtime in {"python", "chromium"}), "依赖仅接受 Python 3.12 的 PyPI wheel 包名和单个版本约束。")
    if runtime == "chromium":
        bundled = {p.partition("==")[0]: p for p in browser_runtime.PACKAGES}
        extra = []
        for spec in packages:
            name = re.split("[=~<>]", spec)[0].lower().replace("-", "_")
            if name in bundled:
                require(spec.lower().replace("-", "_") in {name, bundled[name]}, "浏览器环境已固定 " + bundled[name])
            else:
                extra.append(spec)
        packages = extra
    services = data.get("services", [])
    require(isinstance(services, list) and len(services) <= 3, "每个场景最多启动三个辅助服务。")
    aliases, validated = set(), []
    for svc in services:
        if svc == "redis":
            alias = "redis"
            validated.append(svc)
        else:
            require(isinstance(svc, dict) and isinstance(svc.get("image"), str) and OFFICIAL.fullmatch(svc["image"]),
                    "辅助服务仅接受官方镜像和具体标签。")
            alias = svc.get("alias")
            args, env = svc.get("args", []), svc.get("env", {})
            require(isinstance(alias, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,30}", alias)
                    and alias != "localhost", "服务别名无效。")
            require(isinstance(args, list) and len(args) <= 24 and all(
                isinstance(v, str) and len(v) <= 500 and "\x00" not in v for v in args), "服务参数无效。")
            require(isinstance(env, dict) and len(env) <= 12 and all(
                re.fullmatch(r"[A-Z][A-Z0-9_]{0,49}", k) and isinstance(v, str) and len(v) <= 300
                and "\x00" not in v for k, v in env.items()), "服务环境变量须是演示用的字面值。")
            service = {"alias": alias, "image": svc["image"], "args": args, "env": env}
            if svc.get("packages"):
                deps = svc["packages"]
                require(svc["image"] == IMAGES["python"] and isinstance(deps, list) and 1 <= len(deps) <= 10
                        and args and all(isinstance(v, str) and PACKAGE.fullmatch(v) for v in deps),
                        "辅助服务可使用 python:3.12-slim 和预取的 wheel 包。")
                service["packages"] = deps
            validated.append(service)
        require(alias not in aliases, "服务别名重复。")
        aliases.add(alias)
    recipe = {"runtime": runtime, "script": script, "packages": packages, "services": validated}
    if "imports" in data:
        modules = data["imports"]
        require(runtime in {"python", "chromium"} and isinstance(modules, list) and len(modules) <= 12 and all(
            isinstance(m, str) and len(m) <= 100 and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", m, re.ASCII)
            for m in modules), "imports 仅接受 Python 依赖的模块名。")
        recipe["imports"] = modules
    if data.get("npm_dir") is not None:
        path = data["npm_dir"]
        if isinstance(path, str):
            path = path.removeprefix("/repo/").removeprefix("./").rstrip("/")
            path = "." if path in {"", "/repo"} else path
        require((runtime == "node" or runtime.startswith("node:")) and isinstance(path, str) and (path == "." or
                re.fullmatch(r"[A-Za-z0-9_@-]+(?:/[A-Za-z0-9_@-]+){0,8}", path)),
                '设置 npm_dir 时请设置 runtime="node"，仓库根目录用 npm_dir="."。')
        recipe["npm_dir"] = path
        if data.get("npm_build") is True:
            recipe["npm_build"] = True
        if data.get("npm_dev") is True:
            recipe["npm_dev"] = True
    if data.get("go_dir") is not None:
        path = data["go_dir"]
        require((runtime == "go" or runtime.startswith("golang:")) and isinstance(path, str) and (path == "." or
                re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){0,10}", path) and ".." not in path.split("/")),
                "go_dir 须为包含 go.mod 的相对目录。")
        recipe["go_dir"] = path
    return recipe


def png_observation(data):
    require(data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) <= 72 * 1024, "文件不是可预览的 PNG。")
    cursor, width, height, pixels = 8, 0, 0, False
    while cursor + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, cursor)
        end = cursor + 8 + size
        require(end + 4 <= len(data) and zlib.crc32(data[cursor + 4:end]) == int.from_bytes(data[end:end + 4], "big"),
                "PNG 数据校验失败。")
        if cursor == 8:
            require(kind == b"IHDR" and size == 13, "PNG 缺少有效的图像头。")
            width, height = struct.unpack_from(">II", data, cursor + 8)
            require(0 < width <= 2048 and 0 < height <= 2048, "图片尺寸超过预览上限。")
        require(kind != b"acTL", "当前只支持静态 PNG。")
        pixels |= kind == b"IDAT" and size > 0
        cursor = end + 4
        if kind == b"IEND":
            require(size == 0 and cursor == len(data) and pixels, "PNG 缺少完整像素数据。")
            return {"output": f"{width} × {height} PNG · {len(data)} bytes", "dimensions": [width, height],
                    "sha256": hashlib.sha256(data).hexdigest(), "png": base64.b64encode(data).decode("ascii")}
    raise replay.RuntimeFailure("PNG 文件未完整写入。")


class DemoRuntime:
    def __init__(self, worker, stop, settings):
        self.worker = worker
        self.sandbox = replay.Sandbox("launchpad-" + worker.name + "-demo", stop)
        self.docker = self.sandbox.docker
        self.mirror = settings.get("LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR") == "1"
        self.ids = {}
        self.unavailable = {}
        self.on_retry = None
        implementation = hashlib.sha256()
        for name in ("demo_runtime.py", "browser_runtime.py", "browser_image.py", "demo_entry.py", "demo_tools.py",
                     "go_modules.py", "wheel_cache.py", "script_preflight.py", "demo_phases.py", "web_trial.py", "presentation.py", "replay.py"):
            implementation.update(Path(__file__).with_name(name).read_bytes())
        self.revision = implementation.hexdigest()[:16]

    def inventory(self):
        rows = self.docker("image", "ls", "--digests", "--format", "{{.Repository}}:{{.Tag}} {{.Digest}}")
        images = set()
        for line in rows.splitlines():
            ref, _, digest = line.partition(" ")
            ref = ref.removeprefix("public.ecr.aws/docker/library/").removeprefix("mirror.gcr.io/library/")
            if OFFICIAL.fullmatch(ref) and re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                images.add(ref)
        return sorted(images)[:60]

    def inspect_page(self, source, path, browser=None):
        raw = self.docker("run", "--rm", "--network=none", *LIMITS, *BROWSER_MOUNTS,
            "--mount", f"type=bind,source={source},target=/repo,readonly", "--env", "HOME=/tmp", "--entrypoint", "python",
            self.image("chromium"), "-I", "/check/web_trial.py", "check" if browser and "expected" in browser else "inspect",
            path, *([json.dumps(browser)] if browser else []), timeout=35, complete_stdout=True)
        try:
            info = json.loads(raw)
            if not isinstance(info, dict):
                raise ValueError("需要 JSON 对象")
            return info
        except ValueError as exc:
            raise replay.RuntimeFailure(f"浏览器探测器返回无效响应（{len(raw)} 字符）：{exc}") from exc

    def probe_node_package(self, source, package, dev):
        fixture = self.worker / "demo-npm-probe"
        fixture.mkdir(exist_ok=True)
        recipe = validate_recipe({"runtime": "node", "npm_dir": package, "npm_dev": dev, "script": "exec node --version"})
        (fixture / "sample.txt").write_bytes(b"")
        (fixture / "run.sh").write_text(recipe["script"], encoding="ascii")
        with observe("demo.package_probe"):
            rows = self.execute(recipe, {"kind": "cli"}, source, fixture)
        return rows[0]["output"].strip()

    def image(self, runtime):
        if runtime == "chromium":
            if runtime not in self.ids:
                self.ids[runtime] = browser_runtime.prepare(self, LIMITS)
            return self.ids[runtime]
        if runtime in self.unavailable:
            raise replay.RuntimeFailure(self.unavailable[runtime])
        if runtime not in self.ids:
            tag = IMAGES.get(runtime, runtime)
            mirror = "public.ecr.aws/docker/library/" + tag
            tags = ((mirror, tag) if self.mirror else (tag, mirror)) + ("mirror.gcr.io/library/" + tag,)
            for ref in tags:
                try:
                    image = self.docker("image", "inspect", "--format", "{{.Id}}", ref)
                    break
                except replay.RuntimeFailure:
                    pass
            else:
                for ref in tags:
                    try:
                        self.docker("pull", ref, timeout=75)
                        image = self.docker("image", "inspect", "--format", "{{.Id}}", ref)
                        break
                    except replay.RuntimeFailure as exc:
                        if ref == tags[-1]:
                            self.unavailable[runtime] = f"官方镜像 {tag} 在可用镜像站均未获取成功：{exc}"
                            raise replay.RuntimeFailure(self.unavailable[runtime]) from None
            require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "无法固定运行时镜像。")
            self.ids[runtime] = image
        return self.ids[runtime]

    def cleanup(self):
        name = self.sandbox.name
        for args in [("rm", "-fv", name + suffix) for suffix in ("-browser-probe", "-preflight", "-web", "-npm", "-probe", "-app", "-svc0", "-svc1", "-svc2", "-fetch")] + [
                ("network", "rm", self.sandbox.network), ("network", "rm", self.sandbox.edge)]:
            try:
                replay.command(["docker", *args], timeout=15)
            except replay.RuntimeFailure as exc:
                if not any(s in str(exc).lower() for s in ("not found", "no such")):
                    raise

    def volume_limits(self, image):
        volumes = json.loads(self.docker("image", "inspect", "--format", "{{json .Config.Volumes}}", image)) or {}
        require(len(volumes) <= 3 and all(isinstance(p, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", p)
                and ".." not in p.split("/") and p.split("/")[1] not in {"proc", "sys", "dev", "repo", "input", "tmp"}
                for p in volumes), "镜像声明了当前沙箱无法隔离的数据卷。")
        return [arg for path in volumes for arg in ("--tmpfs", path + ":rw,nosuid,nodev,size=48m,mode=1777")]

    def dependency_bytes(self):
        patterns = ("wheels-*/*.whl", "npm-cache/*.tgz", "go-proxy-*/**/@v/*")
        return sum(p.stat().st_size for pattern in patterns for p in self.worker.glob(pattern)
                   if p.suffix in (".whl", ".tgz", ".zip", ".mod", ".info"))

    def wheels(self, packages):
        if not packages:
            return []
        with phase("dependency_download", "Python wheel：" + ", ".join(packages)):
            before = self.dependency_bytes()
            try:
                return self._wheels(packages)
            except replay.RuntimeFailure as exc:
                if (self.dependency_bytes() <= before or
                        not any(t in str(exc).lower() for t in ("exceeded", "timed out", "connection reset", "temporary failure"))):
                    raise
                if self.on_retry:
                    self.on_retry("dependency_download", 1, str(exc))
                try:
                    self.docker("rm", "-fv", self.sandbox.name + "-fetch")
                except replay.RuntimeFailure as cleanup:
                    if "no such" not in str(cleanup).lower():
                        raise
                return self._wheels(packages)

    def _wheels(self, packages):
        from .wheel_cache import complete, digest_of, missing_requirement, restore_seeds, seed, write_receipt
        image = self.image("python")
        key = hashlib.sha256(json.dumps(["resolved-v2", image, sorted(packages)]).encode()).hexdigest()[:20]
        cache = self.worker / ("wheels-" + key)
        resolved = cache / "resolved"
        if not complete(cache):
            cache.mkdir(exist_ok=True)
            restore_seeds(cache)
            arch = self.docker("image", "inspect", "--format", "{{.Architecture}}", image)
            seeds = seed(cache, packages, arch, self.sandbox.cancel)
            name = self.sandbox.name + "-fetch"
            # The resolver sees the wheel cache, never the repository or model credentials.
            cache.chmod(0o777)
            self.docker("run", "-d", "--name", name, *LIMITS, "--mount",
                        f"type=bind,source={cache},target=/wheel-output", image, "sleep", "600")
            pip = ("exec", name, "python", "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "download",
                   "--find-links=/wheel-output", "--only-binary=:all:", "--no-cache-dir", "-d", "/tmp/wheels")
            with observe("demo.wheel_resolution", baseline_count=len(seeds)) as span:
                offline = False
                fetched = set()
                deadline = time.monotonic() + 120
                while True:
                    self.sandbox.cancel()
                    try:
                        self.docker(*pip, "--no-index", *packages, timeout=30)
                    except replay.RuntimeFailure as exc:
                        spec = missing_requirement(str(exc))
                        if not spec or spec in fetched or (spec in packages and spec not in seeds):
                            break
                        if fetched and (len(fetched) >= 48 or time.monotonic() >= deadline):
                            span.add(response_items=len(fetched), outcome="batch_saved")
                            raise replay.RuntimeFailure("wheel prefetch exceeded its batch budget; verified wheels saved") from exc
                        available = 100 * 1024**2 - sum(p.stat().st_size for p in cache.glob("*.whl"))
                        if available <= 0 or not seed(cache, [spec], arch, self.sandbox.cancel, byte_budget=available):
                            break
                        fetched.add(spec)
                    else:
                        offline = True
                        break
                span.add(response_items=len(fetched), outcome="offline" if offline else "online_fallback")
            if not offline:
                self.docker(*pip, "--index-url", "https://pypi.org/simple", *packages, timeout=150)
            self.docker("exec", name, "python", "-I", "-c",
                        "from pathlib import Path; import shutil; files=list(Path('/tmp/wheels').iterdir()); "
                        "assert files and all(f.is_file() and not f.is_symlink() and f.suffix=='.whl' for f in files); "
                        "assert sum(f.stat().st_size for f in files)<=100*1024*1024; "
                        "out=Path('/wheel-output/resolved'); assert not out.is_symlink(); out.mkdir(exist_ok=True); "
                        "[f.unlink() for f in out.iterdir()]; [shutil.copyfile(f, out/f.name) for f in files]")
            self.docker("rm", "-fv", name)
            write_receipt(cache / ".ready", {p.name: digest_of(p) for p in resolved.iterdir()})
        return ["--mount", f"type=bind,source={resolved},target=/wheels,readonly"]

    def execute(self, recipe, goal, source, fixture):
        self.cleanup()
        try:
            return self._execute(recipe, goal, source, fixture)
        finally:
            self.cleanup()

    def node_dependencies(self, app, source, relative, dev=False):
        directory = source / relative
        manifest = "package.json"
        require(directory.resolve().is_relative_to(source.resolve()) and (directory / manifest).is_file(),
                f"所选目录缺少 {manifest}。")
        gate = self.sandbox.name + "-npm"
        cache = self.worker / "npm-cache"
        cache.mkdir(exist_ok=True)
        cache.chmod(0o777)
        self.docker("network", "create", "--label", "io.repo-launchpad=managed", self.sandbox.edge)
        self.docker("run", "-d", "--name", gate, "--network", self.sandbox.edge, *LIMITS,
                        *TOOL_MOUNT, "--mount", f"type=bind,source={cache},target=/npm-cache",
                        self.image("python"), "python", "-I", TOOL_FILE, "npm")
        self.docker("network", "connect", "--alias", "package-registry", self.sandbox.network, gate)
        cwd = "/repo/" + relative
        try:
            self.install_node(app, directory, cwd, dev)
        finally:
            try:
                logs = self.docker("logs", "--tail", "120", gate)
            except replay.RuntimeFailure:
                logs = ""
            for line in logs.splitlines():
                if line.startswith('{"artifact":'):
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    with observe("demo.npm_artifact", artifact=row.get("artifact"), bytes=row.get("bytes"),
                                 transfer_ms=row.get("elapsed_ms"), reused_checkpoint=row.get("reused")):
                        pass
        self.docker("rm", "-fv", gate)
        self.docker("network", "rm", self.sandbox.edge)

    def install_node(self, app, directory, cwd, dev):
        self.docker("exec", app, "sh", "-ec", "cp -R /source/. /repo/")
        install = "ci" if (directory / "package-lock.json").is_file() else "install"
        if not dev and install == "install":
            self.docker("exec", "--workdir", cwd, app, "node", "-e",
                        "const fs=require('node:fs'); const p=JSON.parse(fs.readFileSync('package.json')); "
                        "delete p.devDependencies; fs.writeFileSync('package.json',JSON.stringify(p));")
        scope = ["--include=dev"] if dev else ["--omit=dev"]
        self.docker("exec", "--workdir", cwd, app, "npm", install, *scope, "--ignore-scripts", "--no-audit",
                    "--no-fund", "--fetch-retries=1", "--fetch-timeout=18000",
                    "--registry=http://package-registry:8088", "--replace-registry-host=always", timeout=120)

    def live(self, recipe, goal, source, fixture, ttl, verify):
        self.cleanup()
        try:
            rows = self._execute(recipe, goal, source, fixture, ttl=max(240, ttl + 120))
            require(verify(goal, rows), "新沙箱复验与已保存的断言不符。")
            name, edge = self.sandbox.name, self.sandbox.edge
            self.docker("network", "create", "--label", "io.repo-launchpad=managed", edge)
            self.docker("run", "-d", "--name", name + "-web", "--network", edge, "--publish", "127.0.0.1::8080",
                        *LIMITS, *TOOL_MOUNT, self.image("python"), "python", "-I", TOOL_FILE, "web", name + "-app", str(goal["port"]))
            self.docker("network", "connect", self.sandbox.network, name + "-web")
            published = self.docker("port", name + "-web", "8080/tcp")
            require(re.fullmatch(r"127\.0\.0\.1:[0-9]+", published), "无法获得本地预览端口。")
            index = next(i for i, r in enumerate(goal["requests"]) if r["method"] == "GET")
            path = rows[index].get("path", goal["requests"][index]["path"])
            until = time.monotonic() + 8
            while True:
                self.sandbox.cancel()
                client = http.client.HTTPConnection("127.0.0.1", int(published.split(":")[1]), timeout=3)
                try:
                    client.request("GET", path, headers={"Sec-Fetch-Site": "none"})
                    response = client.getresponse()
                    if 200 <= response.status < 300 and response.read(1):
                        break
                except (OSError, http.client.HTTPException):
                    pass
                finally:
                    client.close()
                require(time.monotonic() < until, "本机入口未能通过真实 HTTP 请求复验。")
                time.sleep(.25)
            self.live_path = path
            return "http://" + published + "/"
        except BaseException:
            self.cleanup()
            raise

    def _execute(self, recipe, goal, source, fixture, ttl=240):
        entry = goal.get("entrypoint")
        invocation = None
        if entry:
            with phase("preflight"):
                require(recipe.get("entrypoint") == entry and (source / entry).resolve().is_relative_to(source.resolve())
                        and (source / entry).is_file(), "方案缺少固定提交中的必需入口。")
                mode = recipe.get("input_mode", "file" if "/tmp/launchpad-input/" in recipe["script"] else "none")
                invocation = {"entrypoint": entry, "argv": list(recipe["argv"]), "input_mode": mode}
                if mode in ("stdin", "file", "argv", "directory"):
                    sample = fixture / "user.txt"
                    raw = (sample if sample.is_file() else fixture / "sample.txt").read_bytes()
                    invocation.update(input_bytes=len(raw), input_sha256=hashlib.sha256(raw).hexdigest())
                    if mode == "argv":
                        require(b"\0" not in raw, "argv 无法传递包含 NUL 的样例，请选择文件或标准输入。")
                        invocation["argv"] = [raw.decode("utf-8") if a == "{value}" else a for a in invocation["argv"]]
        with phase("environment"):
            require(source.is_dir() and (fixture / "run.sh").is_file() and (fixture / "sample.txt").is_file(),
                    "缺少固定源码目录、运行脚本或样例文件。")
            image = self.image(recipe["runtime"])
        with phase("preflight"):
            self.preflight(image, fixture)
        with phase("environment"):
            app = self.prepare(recipe, source, fixture, image, ttl)
        rows = self.run_and_capture(app, goal)
        if invocation:
            for row in rows:
                row["invocation"] = {**invocation, "image": image}
        return rows

    def preflight(self, image, fixture):
        script = fixture / "run.sh"
        checker = Path(__file__).with_name("script_preflight.py").resolve()
        self.docker("run", "--rm", "--name", self.sandbox.name + "-preflight", "--network=none", *LIMITS,
                    *self.volume_limits(image),
                    "--mount", f"type=bind,source={script},target=/check/run.sh,readonly",
                    "--mount", f"type=bind,source={checker},target=/check/check.py,readonly",
                    "--entrypoint", "sh", image, "-ec",
                    "sh -n /check/run.sh; if command -v python3 >/dev/null; then "
                    "exec python3 -I /check/check.py /check/run.sh; fi", timeout=20)

    def prepare(self, recipe, source, fixture, image, ttl):
        name, network = self.sandbox.name, self.sandbox.network
        app = name + "-app"
        mounts = self.wheels(recipe["packages"])
        app_env = (["--env", "PATH=/tmp/deps/bin:/usr/local/bin:/usr/bin:/bin"] if recipe["packages"] else [])
        self.docker("network", "create", "--internal", "--label", "io.repo-launchpad=managed", network)
        for i, svc in enumerate(recipe["services"]):
            if svc == "redis":
                svc = {"alias": "redis", "image": "redis", "env": {},
                       "args": ["redis-server", "--save", "", "--appendonly", "no"]}
            sidecar = self.image(svc["image"])
            env = [arg for k, v in svc["env"].items() for arg in ("--env", f"{k}={v}")]
            service_args = svc["args"]
            if svc.get("packages"):
                env += self.wheels(svc["packages"])
                env += ["--env", "HOME=/tmp", "--env", "PYTHONPATH=/tmp/deps", "--entrypoint", "sh"]
                service_args = ["-ec", 'while [ ! -f /tmp/launchpad-ready ]; do sleep 0.2; done; exec "$@"',
                                "service", *svc["args"]]
            service_name = name + f"-svc{i}"
            self.docker("run", "-d", "--name", service_name, "--network", network, "--network-alias", svc["alias"],
                        *LIMITS, *self.volume_limits(sidecar), *env, sidecar, *service_args)
            if svc.get("packages"):
                self.install_wheels(service_name, svc["packages"])
                self.docker("exec", service_name, "touch", "/tmp/launchpad-ready")
        target = "/source" if "npm_dir" in recipe else "/repo"
        go_runtime = recipe["runtime"] == "go" or recipe["runtime"].startswith("golang:")
        go_directory = None
        if go_runtime:
            from .go_modules import prepare
            go_directory = recipe.get("go_dir")
            if go_directory is None:
                dirs = [p.parent.relative_to(source).as_posix() for p in source.rglob("go.mod")]
                matches = [d for d in dirs if d != "." and ("/repo/" + d) in recipe["script"]]
                go_directory = max(matches, key=len) if matches else dirs[0] if len(dirs) == 1 else None
            if go_directory and (source / go_directory / "go.sum").is_file():
                with phase("dependency_download", "Go 模块 " + go_directory):
                    cache = prepare(self.worker, source / go_directory, self.sandbox.cancel)
                mounts += ["--mount", f"type=bind,source={cache},target=/go-proxy,readonly"]
                app_env += ["--env", "GOPROXY=file:///go-proxy", "--env", "GOSUMDB=off", "--env", "GOTOOLCHAIN=local"]
            else:
                go_directory = None
        # Native npm build tools (e.g. esbuild) execute from this disposable copy.
        writable = ["--tmpfs", "/repo:rw,exec,nosuid,nodev,size=240m,mode=1777"] if "npm_dir" in recipe else []
        self.docker("run", "-d", "--name", app, "--network", network, *(GO_LIMITS if go_runtime else LIMITS),
                    *self.volume_limits(image), *mounts, *writable, *(TOOL_MOUNT if recipe.get("static_page") else []),
                    "--mount", f"type=bind,source={source},target={target},readonly",
                    "--mount", f"type=bind,source={fixture},target=/input,readonly",
                    *app_env, "--env", "HOME=/tmp", "--env", "PYTHONPATH=/repo:/repo/src:/tmp/deps" +
                    (":/opt/launchpad-browser" if recipe["runtime"] == "chromium" else ""),
                    "--env", "GOCACHE=/tmp/gocache", "--env", "GOPATH=/tmp/go", "--workdir", "/repo",
                    "--entrypoint", "sh", image, "-c", f"exec sleep {int(ttl)}")
        if "npm_dir" in recipe:
            with phase("dependency_install", "npm " + recipe["npm_dir"]):
                self.node_dependencies(app, source, recipe["npm_dir"], recipe.get("npm_dev", False))
                if recipe.get("npm_build"):
                    # node_dependencies disconnects and removes the registry before repository code runs.
                    self.docker("exec", "--workdir", "/repo/" + recipe["npm_dir"], app, "npm",
                                "--ignore-scripts", "run", "build", timeout=120)
        if go_directory:
            with phase("dependency_install", "Go 模块 " + go_directory):
                self.docker("exec", "--workdir", "/repo/" + go_directory, app, "go", "mod", "download", timeout=60)
                self.docker("exec", "--workdir", "/repo/" + go_directory, app, "go", "mod", "verify")
        if recipe["packages"]:
            self.install_wheels(app, recipe["packages"])
        if recipe.get("imports"):
            with phase("dependency_install", "检查 Python 导入：" + ", ".join(recipe["imports"])):
                self.docker("exec", app, "python", "-I", "-c",
                            "import importlib, sys\nsys.path[:0] = ['/tmp/deps', '/opt/launchpad-browser']\n"
                            "for name in sys.argv[1:]:\n    importlib.import_module(name)",
                            *recipe["imports"])
        return app

    def install_wheels(self, container, packages):
        with phase("dependency_install", "离线安装 Python wheel：" + ", ".join(packages)):
            self.docker("exec", container, "python", "-I", "-m", "pip", "--isolated", "install", "--no-index",
                        "--no-cache-dir", "--find-links=/wheels", "--target=/tmp/deps", *packages)

    def run_and_capture(self, app, goal):
        # stderr is kept out of the accepted functional output.
        command = ["sh", "-ec", "exec sh /input/run.sh >/tmp/demo.stdout 2>/tmp/demo.err"]
        with phase("execution"):
            try:
                if goal["kind"] == "http":
                    self.docker("exec", "-d", app, *command)
                    if "browser" in goal:
                        url = "http://127.0.0.1:8000" + goal["requests"][0]["path"]
                        raw = self.docker("run", "--rm", "--network", "container:" + app, *LIMITS, *BROWSER_MOUNTS,
                                          "--env", "HOME=/tmp", "--entrypoint", "python", self.image("chromium"), "-I",
                                          "/check/web_trial.py", "measure", url, json.dumps(goal["browser"]), timeout=40, complete_stdout=True)
                        return [json.loads(raw)]
                    raw = self.docker("run", "--name", self.sandbox.name + "-probe", "--network", "container:" + app,
                                      *LIMITS, *TOOL_MOUNT, self.image("python"), "python", "-I", TOOL_FILE, "probe",
                                      str(goal["port"]), json.dumps(goal["requests"]),
                                      timeout=95 + 20 * sum("until" in r for r in goal["requests"]), complete_stdout=True)
                    responses = [json.loads(line) for line in raw.splitlines()]
                    require(len(responses) == len(goal["requests"]), "HTTP 观测数量不符。")
                    return [{"output": r["body"], "status": r["status"], "mime": r["mime"], "excerpt": r["excerpt"],
                             "path": r.get("path", request["path"])}
                            for r, request in zip(responses, goal["requests"])]
                self.docker("exec", app, *command, timeout=75)
            except replay.RuntimeFailure as exc:
                try:
                    detail = self.docker("exec", app, "sh", "-c",
                        'case "$(cat /tmp/launchpad-stage 2>/dev/null)" in build) echo "stage=build";; run) echo "stage=run";; esac; '
                        'if test -s /tmp/demo.err; then tail -c 1200 /tmp/demo.err; '
                        'elif test -s /tmp/demo.stdout; then echo "stdout:"; tail -c 1200 /tmp/demo.stdout; fi')
                except replay.RuntimeFailure:
                    detail = ""
                raise replay.RuntimeFailure(str(exc)[-1100:] + "\n" + detail) from exc
        with phase("capture"):
            if goal["kind"] in {"png", "pptx"}:
                kind = goal["kind"]
                path = "/tmp/result." + kind
                size = int(self.docker("exec", app, "sh", "-ec", f"wc -c < {path}"))
                limit = presentation.MAX_BYTES if kind == "pptx" else 72 * 1024
                require(0 < size <= limit, f"{kind.upper()} 产物超出 {limit} 字节上限。")
                data = bytearray()
                for index in range((size + 6143) // 6144):
                    chunk = self.docker("exec", app, "sh", "-ec",
                                        f"dd if={path} bs=6144 skip={index} count=1 2>/dev/null | base64")
                    data.extend(base64.b64decode("".join(chunk.split()), validate=True))
                require(len(data) == size, "读取的产物大小发生变化。")
                if kind == "png":
                    return [png_observation(bytes(data))]
                row = presentation.inspect(bytes(data))
                folder = self.worker / "results"
                folder.mkdir(exist_ok=True)
                output = folder / (row["pptx_sha256"] + ".pptx")
                partial = output.with_suffix(".partial")
                partial.write_bytes(data)
                partial.replace(output)
                return [row]
            path = "/tmp/result.txt" if goal["kind"] == "file" else "/tmp/demo.stdout"
            encoded = self.docker("exec", app, "sh", "-ec", 'test "$(wc -c < "$1")" -le 8000 && base64 "$1"', "capture", path)
            raw = base64.b64decode("".join(encoded.split()), validate=True).decode("utf-8")
            if not raw and goal["kind"] == "cli":
                result_file = self.docker("exec", app, "sh", "-c",
                                          "if test -s /tmp/result.txt; then echo present; fi")
                detail = "检测到非空 /tmp/result.txt。" if result_file.strip() == "present" else ""
                raise replay.RuntimeFailure("CLI 标准输出为空。" + detail + "请将仓库调用的实际结果写到标准输出。")
            require(raw, f"文本产物 {path} 为空。")
            return [{"output": raw}]
