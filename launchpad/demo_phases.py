"""Execution phases shared by the sandbox, LangGraph checkpoints and trace."""
from contextlib import contextmanager

from . import replay
from .spec import Cancelled, LaunchError
from .telemetry import observe


PHASES = {
    "preflight": "脚本语法预检",
    "environment": "沙箱环境准备",
    "dependency_download": "依赖下载",
    "dependency_install": "依赖安装",
    "execution": "项目脚本执行",
    "capture": "产物采集",
    "review": "产物验收",
}


def budget(phase):
    if phase in {"environment", "dependency_download", "dependency_install"}:
        return "environment"
    return "preflight" if phase == "preflight" else "execution"


def attempts_used(history, group):
    # Checkpoints from earlier releases counted each entry as a functional trial.
    return sum(budget(item.get("phase")) == group for item in history)


class PhaseFailure(LaunchError):
    def __init__(self, phase, detail):
        self.phase = phase
        super().__init__(f"{PHASES[phase]}失败：{detail}")


@contextmanager
def phase(name, detail=""):
    with observe("demo." + name, phase=name) as span:
        try:
            yield
        except (Cancelled, PhaseFailure):
            raise
        except (replay.RuntimeFailure, LaunchError, OSError, ValueError) as exc:
            span.result("error", reason_code="demo_" + name)
            message = str(exc)[-1600:]
            raise PhaseFailure(name, f"{detail}。{message}" if detail else message) from exc
