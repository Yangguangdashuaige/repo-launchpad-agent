"""Input and model-output trust boundary."""
import json
import re
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


class LaunchError(Exception):
    pass


class Cancelled(LaunchError):
    pass


def require(condition, message):
    if not condition:
        raise LaunchError(message)


def repo_url(value):
    m = re.fullmatch(r"https://github\.com/([A-Za-z0-9-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?", value)
    require(m and m[2] not in {".", ".."}, "Use a public https://github.com/OWNER/REPO URL")
    return f"https://github.com/{m[1].lower()}/{m[2].lower()}"


def job_id(value):
    require(re.fullmatch(r"[0-9a-f]{12}", value or ""), "Invalid job ID")
    return value


def subpath(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", value), "Invalid project path")
    require(".." not in PurePosixPath(value).parts, "Project paths may not escape the repository")
    return value


def checks(value):
    require(isinstance(value, list) and 0 < len(value) <= 12, "Expected 1 to 12 HTTP checks")
    for item in value:
        require(isinstance(item, dict), "Check must be an object")
        require(not item.keys() - {"method", "path", "status", "contains", "json_equals", "body"}, "Unexpected check field")
        require(item.get("method") in {"GET", "POST"}, "Only GET and POST checks are supported")
        path = item.get("path")
        require(isinstance(path, str) and len(path) <= 300 and path.startswith("/") and not path.startswith("//")
                and all(ord(c) in range(33, 127) for c in path) and "\\" not in path, "Checks must use relative HTTP paths")
        parts = urlsplit(path)
        require(not (parts.scheme or parts.netloc or parts.fragment), "External URLs are not allowed")
        require(type(item.get("status")) is int and 200 <= item["status"] <= 599,
                "Expected a final HTTP status from 200 to 599")
        require("contains" not in item or isinstance(item["contains"], str) and 0 < len(item["contains"]) <= 500,
                "Invalid expected response text")
        require("body" not in item or item["method"] == "POST", "GET may not contain a body")
        require(len(json.dumps(item)) <= 5_000, "Check is too large")
    return value


def plan(value, entry):
    require(isinstance(value, dict) and not value.keys() - {"port", "env", "reason"}, "Expected a deployment plan")
    port, env = value.get("port"), value.get("env", {})
    require(type(port) is int and port in entry["ports"], "Port is not allowed for this repository")
    require(isinstance(env, dict) and all(isinstance(val, str) and key in entry["env_options"]
                and val in entry["env_options"][key] for key, val in env.items()), "Unapproved environment option")
    require(isinstance(value.get("reason", ""), str), "Invalid deployment rationale")
    return {"port": port, "env": env, "reason": value.get("reason", "")[:500]}


def catalog(path=None):
    path = Path(path) if path else Path(__file__).with_name("catalog.json")
    entries = json.loads(path.read_text(encoding="utf-8"))
    require(isinstance(entries, list) and entries, "Catalog must be a non-empty list")
    result = {}
    for entry in entries:
        url = repo_url(entry["url"])
        require(url not in result, "Duplicate catalog URL")
        require(re.fullmatch(r"[a-f0-9]{40}", entry["commit"]), "Catalog must pin a 40-character Git commit")
        subpath(entry.get("context", "."))
        subpath(entry.get("dockerfile", "Dockerfile"))
        require(entry.get("build_network", "none") in {"none", "default"}, "Unsupported build network")
        require(all(re.fullmatch(r"[a-z0-9-]+:[a-zA-Z0-9_.-]+", item) for item in entry.get("official_bases", [])),
                "Invalid official base image alias")
        require(isinstance(entry["ports"], list) and 0 < len(entry["ports"]) <= 5 and
                all(type(p) is int and 1024 <= p <= 65535 or type(p) is int and p == 80 for p in entry["ports"]),
                "Invalid approved ports")
        options = entry.get("env_options", {})
        require(isinstance(options, dict) and all(re.fullmatch(r"[A-Z_][A-Z0-9_]*", key) and isinstance(vals, list)
                and all(isinstance(v, str) and len(v) <= 160 and "\n" not in v and "\x00" not in v for v in vals)
                for key, vals in options.items()), "Invalid catalog environment options")
        entry = {**entry, "url": url, "env_options": options}
        transitions = entry.get("acceptance_transitions", [])
        require(transitions == [] or url == "https://github.com/traefik/whoami" and transitions == ["/health"],
                "Unexpected mutable HTTP acceptance endpoint")
        if "release" in entry:
            artifact = entry["release"]
            require(isinstance(artifact, dict) and set(artifact) == {"tag", "asset", "sha256", "web"}
                    and url == "https://github.com/stablyai/orca" and artifact["asset"] == "orca-server-linux-x64.tar.gz"
                    and isinstance(artifact["tag"], str) and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", artifact["tag"])
                    and isinstance(artifact["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"])
                    and entry.get("build_network", "none") == "none" and entry["ports"] == [6768] and not options
                    and entry.get("runtime_profile") == "orca_web",
                    "Invalid Orca pinned release profile")
            web = artifact["web"]
            require(isinstance(web, dict) and set(web) == {"asset", "sha256"}
                    and web["asset"] == f"orca-ide_{artifact['tag'][1:]}_amd64.deb"
                    and isinstance(web["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", web["sha256"]),
                    "Invalid Orca pinned web companion asset")
        else:
            require(entry.get("runtime_profile", "standard") == "standard", "Unsupported runtime profile for this repository")
        checks(entry["checks"])
        plan({"port": entry["ports"][0], "env": entry.get("env_defaults", {})}, entry)
        result[url] = entry
    return result
