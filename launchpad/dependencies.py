"""Support the source checkout launched by double click and normal pip installs."""
import importlib
import sys
from pathlib import Path


PROJECT = Path(__file__).resolve().parent.parent


def activate_local(project=PROJECT):
    vendor = Path(project) / ".launchpad" / f"deps-{sys.implementation.cache_tag}"
    if vendor.is_dir() and str(vendor) not in sys.path:
        sys.path.insert(0, str(vendor))
        importlib.invalidate_caches()
    return vendor


def graph_available(project=PROJECT):
    activate_local(project)
    try:
        importlib.import_module("langgraph.graph")
        importlib.import_module("langgraph.checkpoint.sqlite")
    except ImportError:
        return False
    return True
