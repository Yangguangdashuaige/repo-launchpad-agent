"""Orca's reviewed CLI driver. All state stays in an unnetworked disposable container."""
import json
import re
import shutil
from pathlib import Path

from . import replay


def prepare_git_image(sandbox, worker, image_tag, identity):
    """Only the reviewed Docker recipe may provision Git. No upstream source is sent to the build."""
    context = worker / "orca-probe-build"
    context.mkdir(exist_ok=True)
    dockerfile = context / "Dockerfile"
    shutil.copyfile(Path(__file__).with_name("orca-probe.Dockerfile"), dockerfile)
    target = f"repo-launchpad/orca-git:{identity}"
    sandbox.docker("build", "--progress", "plain", "--platform", "linux/amd64", "--network", "none", "--label", "io.repo-launchpad=managed",
                   "--build-arg", f"ORCA_BASE={image_tag}", "--file", str(dockerfile), "--tag", target, str(context), timeout=180)
    return sandbox.docker("image", "inspect", "--format", "{{.Id}}", target)


PROBE = r'''
import json, os, re, shutil, subprocess, sys, time
from pathlib import Path

operation, agent = sys.argv[1:]
root = Path("/tmp/launchpad")
server_home = root / "server"
client_home = root / "client"
project = root / "sample"
sample_marker = "ORCA_SAMPLE_561A71"
for directory in (server_home, client_home, project):
    directory.mkdir(parents=True, exist_ok=True)
(project / "README.md").write_text("# Disposable project\nVerification code: " + sample_marker + "\n")
cli = "/opt/orca/bin/orca-ide"

def environment(home):
    values = os.environ.copy()
    values["HOME"] = str(home)
    for kind in ("CONFIG", "DATA", "STATE", "CACHE", "RUNTIME"):
        path = home / kind.lower(); path.mkdir(mode=0o700, exist_ok=True)
        values["XDG_" + kind + "_HOME" if kind != "RUNTIME" else "XDG_RUNTIME_DIR"] = str(path)
    return values

env = environment(server_home)
client = environment(client_home)
last_error = None

def output(status, detail, condition=None):
    result = {"status": status, "detail": detail}
    if condition:
        result["condition"] = condition
    print(json.dumps(result, ensure_ascii=True), flush=True)

def invoke(args, values=env, seconds=8):
    global last_error
    proc = subprocess.run([cli,*args], env=values, timeout=seconds, capture_output=True)
    try:
        result = json.loads(proc.stdout)
    except (ValueError, UnicodeError):
        result = {}
    error = result.get("error") or {}
    code = error.get("code") if isinstance(error, dict) else None
    last_error = code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,60}", code) else None
    return result.get("result") if proc.returncode == 0 and result.get("ok") is True else None

def git(*args):
    return subprocess.run(["git","-C",str(project),*args],capture_output=True,timeout=6).returncode == 0

def read_reply(value):
    if isinstance(value, dict):
        if value.get("role") == "assistant" and sample_marker in json.dumps(value, ensure_ascii=True):
            return True
        return any(read_reply(child) for child in value.values())
    return isinstance(value, list) and any(read_reply(child) for child in value)

log = root / "serve.log"
with log.open("wb") as stream:
    server = subprocess.Popen([cli,"serve","--bind","127.0.0.1","--port","6768",
                               "--pairing-address","127.0.0.1","--refuse-public"],
                              env=env,stdout=stream,stderr=stream)
try:
    offer = None
    for _ in range(45):
        offer = re.search(rb"orca://pair\?[^\s]+",log.read_bytes()[:128_000])
        if offer or server.poll() is not None:
            break
        time.sleep(.20)
    if not offer:
        output("failed", "官方 Orca 运行时没有生成临时配对链接。"); sys.exit(0)
    paired = invoke(["environment","add","--name","launchpad-demo","--pairing-code",
                     offer[0].decode(),"--json"], client)
    remote_args = ["--environment","launchpad-demo","--json"]
    if paired is None or invoke(["repo","list",*remote_args], client) is None:
        output("failed", "独立 Orca CLI 客户端没有完成认证并读取项目列表。"); sys.exit(0)
    if operation == "pair_client":
        output("passed", "官方 Orca CLI 在独立客户端配置下配对成功，并读取到服务端项目列表。未声明浏览器配对。"); sys.exit(0)
    if operation == "agent_reply":
        available = (invoke(["agent","installed","--json"]) or {}).get("agents", [])
        installed = {v.get("id") for v in available if isinstance(v,dict)} if isinstance(available,list) else set()
        choices = installed & {"codex", "claude", "opencode"}
        if not agent and len(choices) == 1:
            agent = next(iter(choices))
        if not agent or agent not in choices:
            output("blocked", "Orca 没有可自动使用的编程 Agent，未发起模型请求。", "orca_agent"); sys.exit(0)
    if operation in {"git_worktree","agent_reply"} and not shutil.which("git"):
        output("blocked", "验收容器没有 Git，未创建 Git 工作区。", "orca_git"); sys.exit(0)
    kind = "git" if shutil.which("git") else "folder"
    if kind == "git" and not all((git("init","-b","main"),git("add","README.md"),
                                 git("-c","user.name=Launchpad","-c","user.email=local@example.invalid","commit","-m","fixture"))):
        output("failed", "无法在一次性工作区准备最小 Git 样例。"); sys.exit(0)
    added = invoke(["repo","add","--path",str(project),"--kind",kind,"--json"])
    remote = invoke(["repo","list",*remote_args],client)
    repo = (added or {}).get("repo", {})
    if not repo.get("id") or not remote or str(project) not in json.dumps(remote):
        output("failed", "导入未在配对客户端的项目列表中留下预期项目证据。"); sys.exit(0)
    if operation == "import_project":
        if kind == "folder":
            output("blocked", "普通文件夹导入已实测通过，但环境没有 Git，不能替代 Git 仓库导入。", "orca_git")
        else:
            output("passed", "导入了真实的临时 Git 仓库，配对客户端的项目列表包含该仓库。")
        sys.exit(0)
    created = invoke(["worktree","create","--repo","id:"+repo["id"],"--base-branch","main","--name","launchpad-check","--json"])
    if not created:
        output("failed", "Orca 未能创建隔离工作区" + ("（" + last_error + "）。" if last_error else "。")); sys.exit(0)
    worktree = created.get("worktree", {})
    location = worktree.get("path")
    if (not isinstance(location,str) or Path(location) == project or not Path(location).resolve().is_relative_to(root)
            or not (Path(location)/"README.md").is_file()
            or sample_marker not in (Path(location)/"README.md").read_text()):
        output("failed", "未观测到独立工作区中的样例文件。"); sys.exit(0)
    registered = subprocess.run(["git","-C",str(project),"worktree","list","--porcelain"],
                                capture_output=True, text=True, timeout=6)
    if registered.returncode or "worktree " + location not in registered.stdout.splitlines():
        output("failed", "Git 自身没有报告已注册的目标 worktree。"); sys.exit(0)
    if operation == "git_worktree":
        output("passed", "实际 Git worktree 中读取到了唯一的样例文件内容。"); sys.exit(0)
    started = invoke(["agent","launch","--agent",agent,"--worktree","path:"+location,"--prompt",
                      "Read README.md and reply with its verification code only. Do not change files.","--json"], seconds=12)
    if not started:
        output("blocked", "Orca 未能打开真实 Agent 会话。", "orca_provider"); sys.exit(0)
    limit = time.monotonic() + 30
    while time.monotonic() < limit:
        listed = invoke(["agent","list","--json"],seconds=4) or {}
        ids = set(re.findall(r"orca_session_id:[a-zA-Z0-9-]{8,100}",json.dumps({"start":started,"list":listed})))
        for identity in sorted(ids)[:3]:
            read = invoke(["agent","read",identity,"--limit","8","--json"],seconds=4)
            if read_reply(read):
                output("passed", "真实会话的 assistant 回复返回了仅存在于样例 README 中的验证码。")
                sys.exit(0)
        time.sleep(.5)
    output("blocked", "在限时内没有读取到可验证的 assistant 回复。", "orca_provider")
except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
    output("failed", "Orca CLI 验收执行出错，未输出会话原文或临时凭证。")
finally:
    if server.poll() is None:
        server.terminate()
        try: server.wait(timeout=3)
        except subprocess.TimeoutExpired: server.kill(); server.wait()
'''


def execute(operation, sandbox, default_image, settings):
    configured_image = settings.get("LAUNCHPAD_ORCA_TEST_IMAGE", "")
    agent = settings.get("LAUNCHPAD_ORCA_TEST_AGENT", "")
    if agent not in {"codex", "claude", "opencode"}:
        agent = ""
    image = configured_image or default_image
    if not image or not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        return {"status": "blocked", "condition": "orca_test_image", "detail": "请提供受信、已存在的完整本地镜像 ID。"}
    name = sandbox.name + "-core"
    try:
        volumes = json.loads(sandbox.docker("image", "inspect", "--format", "{{json .Config.Volumes}}", image))
        if volumes:
            return {"status": "blocked", "condition": "orca_test_image", "detail": "验收镜像不能声明 Docker 卷。"}
        raw = sandbox.docker("run", "--rm", "--init", "--name", name, "--pull=never", "--network=none",
                             "--label", "io.repo-launchpad=managed", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                             "--read-only", "--user", "65534:65534", "--cpus", "1", "--pids-limit", "128",
                             "--memory=768m", "--memory-swap=768m", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=96m,mode=1777",
                             "--entrypoint", "/usr/local/bin/python", image, "-I", "-c", PROBE, operation, agent, timeout=85)
        result = json.loads(raw.splitlines()[-1])
        if (isinstance(result, dict) and result.get("status") in {"passed", "blocked", "failed"}
                and isinstance(result.get("detail"), str) and len(result["detail"]) <= 300
                and result.get("condition") in {None, "orca_git", "orca_agent", "orca_provider"}):
            return result
    except (ValueError, TypeError, IndexError):
        pass
    except replay.RuntimeFailure:
        if configured_image:
            return {"status": "blocked", "condition": "orca_test_image", "detail": "未能启动已配置的本地 Orca 验收镜像。"}
    finally:
        try:
            replay.command(["docker", "rm", "-f", "-v", name], timeout=10)
        except replay.RuntimeFailure:
            pass
    return {"status": "failed", "detail": "Orca 受信验收运行器没有返回可用证据。"}
