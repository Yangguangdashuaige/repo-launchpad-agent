"""Local settings. Do not export .env values to the sandbox or job database."""
import re
from pathlib import Path

from .spec import LaunchError


DEFAULT_TEMPLATE = """# Use the complete Chat Completions URL.
LAUNCHPAD_MODEL_URL=
LAUNCHPAD_MODEL=
LAUNCHPAD_MODEL_KEY=

# Set to 1 if Docker Hub is unavailable.
LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR=0
"""

MODEL_FIELDS = ("LAUNCHPAD_MODEL_URL", "LAUNCHPAD_MODEL", "LAUNCHPAD_MODEL_KEY")
MIRROR_FIELD = "LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR"
ACCEPTANCE_FIELDS = ("LAUNCHPAD_ORCA_TEST_IMAGE", "LAUNCHPAD_ORCA_TEST_AGENT")


def ensure_env(directory):
    directory = Path(directory)
    path = directory / ".env"
    template = directory / ".env.example"
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(template.read_text(encoding="utf-8-sig") if template.is_file() else DEFAULT_TEMPLATE)
    except FileExistsError:
        pass
    return path


def load_env(path):
    values = {}
    for idx, line in enumerate(Path(path).read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)", line)
        if not match:
            raise LaunchError(f".env 第 {idx} 行格式错误，请使用 变量名=值。")
        key, value = match.groups()
        if key not in (*MODEL_FIELDS, MIRROR_FIELD, *ACCEPTANCE_FIELDS):
            continue
        if key in values:
            raise LaunchError(f".env 第 {idx} 行重复定义了 {key}。")
        if value.startswith(('"', "'")):
            quote = value[0]
            end = value.find(quote, 1)
            if end < 1 or (value[end + 1:].strip() and not value[end + 1:].strip().startswith("#")):
                raise LaunchError(f".env 第 {idx} 行引号未正确闭合。")
            value = value[1:end]
        else:
            value = "" if value.startswith("#") else re.split(r"\s+#", value, maxsplit=1)[0].strip()
        values[key] = value
    if values.get(MIRROR_FIELD, "0") not in {"", "0", "1"}:
        raise LaunchError(f".env 中的 {MIRROR_FIELD} 只能填 0 或 1。")
    return values
