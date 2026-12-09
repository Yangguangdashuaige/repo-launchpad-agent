"""Prepare a version-matched Playwright environment using only maintained inputs."""
import hashlib
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from . import browser_image, replay, wheel_cache
from .spec import require
from .telemetry import observe


VERSION = "1.62.0"
BASE = "mcr.microsoft.com/playwright/python@sha256:aa81288e738725378becba5b3e06cb0f3a7f012a610e87e8d767a090ea3f740d"
PACKAGES = ["playwright==" + VERSION, "pyee==13.0.1", "greenlet==3.5.6", "typing_extensions==4.16.0"]
DOCKERFILE = (f"FROM {BASE}\nCOPY *.whl /opt/wheels/\n"
              "RUN python -m pip install --no-index --find-links=/opt/wheels --target=/opt/launchpad-browser "
              + " ".join(PACKAGES) + "\n")
PROBE = """import sys, struct
sys.path.insert(0, '/opt/launchpad-browser')
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page()
    page.set_content('<svg width="12" height="8"><rect width="12" height="8" fill="red"/></svg>')
    png = page.locator('svg').screenshot()
    assert png.startswith(b'\\x89PNG') and struct.unpack('>II', png[16:24]) == (12, 8)
    browser.close()
"""


def prepare(runtime, limits):
    tag = "repo-launchpad/chromium:" + hashlib.sha256(DOCKERFILE.encode()).hexdigest()[:16]
    with observe("demo.browser_prepare"):
        try:
            image = runtime.docker("image", "inspect", "--format", "{{.Id}}", tag)
        except replay.RuntimeFailure:
            try:
                arch = runtime.docker("image", "inspect", "--format", "{{.Architecture}}", BASE)
            except replay.RuntimeFailure:
                try:
                    runtime.docker("pull", BASE, timeout=120)
                except replay.RuntimeFailure:
                    with observe("demo.browser_image_fallback"):
                        browser_image.load(runtime, BASE)
                arch = runtime.docker("image", "inspect", "--format", "{{.Architecture}}", BASE)
            with TemporaryDirectory(dir=runtime.worker, prefix="browser-build-") as temp:
                context = Path(temp)
                wheels = wheel_cache.seed(context, PACKAGES, arch, runtime.sandbox.cancel, max_file_mb=64)
                require(len(wheels) == len(PACKAGES), "浏览器环境缺少经过校验的 wheel：" + ", ".join(p for p in PACKAGES if p not in wheels))
                (context / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
                runtime.docker("build", "--network=none", "-t", tag, str(context), timeout=240)
            image = runtime.docker("image", "inspect", "--format", "{{.Id}}", tag)
        require(re.fullmatch(r"sha256:[a-f0-9]{64}", image), "浏览器镜像 ID 无效。")
    with observe("demo.browser_probe"):
        runtime.docker("run", "--rm", "--name", runtime.sandbox.name + "-browser-probe",
                       "--network=none", *limits, "--env", "HOME=/tmp", "--entrypoint", "python",
                       image, "-I", "-c", PROBE, timeout=40)
    return image
