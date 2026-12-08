"""Drive the Tk window through a real Docker trial without user input."""
import argparse
import http.client
import os
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from launchpad.gui import LaunchpadWindow
from launchpad.trace_ui import TraceWindow


def settle(root, app):
    deadline = time.monotonic() + 300
    while app.busy and time.monotonic() < deadline:
        root.update()
        time.sleep(.05)
    assert not app.busy, "Desktop operation did not complete"


def smoke(project, state):
    (project / ".env").write_text("LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR=" +
                                  os.environ.get("LAUNCHPAD_OFFICIAL_IMAGES_FROM_ECR", "0") + "\n", encoding="utf-8")
    root = tk.Tk()
    root.withdraw()
    app = LaunchpadWindow(root, project, state)
    try:
        app.pause.set(True)
        app.start_btn.invoke()
        settle(root, app)
        assert app.selected, app.status.get()
        identity = app.selected
        assert app.store.read(identity)["stage"] == "paused", app.log.get("1.0", "end")

        app.resume_btn.invoke()
        settle(root, app)
        result = app.store.read(identity)
        assert result["stage"] == "delivered", app.log.get("1.0", "end")
        checkpoint = result["checkpoint"]
        assert checkpoint["preview_kind"] == "functional_http"
        assert Path(checkpoint["showcase"]).is_file()
        with patch("launchpad.gui.webbrowser.open") as browser:
            app.preview_btn.invoke()
            browser.assert_called_once_with(Path(checkpoint["showcase"]).resolve().as_uri())
        address = urlsplit(checkpoint["preview"])
        conn = http.client.HTTPConnection(address.hostname, address.port, timeout=5)
        try:
            conn.request("GET", "/")
            assert conn.getresponse().status == 200
        finally:
            conn.close()

        exported = project / "exported.zip"
        with patch("launchpad.gui.filedialog.asksaveasfilename", return_value=str(exported)):
            app.save_btn.invoke()
        settle(root, app)
        assert exported.stat().st_size == Path(checkpoint["bundle"]).stat().st_size

        app.stop_btn.invoke()
        settle(root, app)
        assert app.store.read(identity)["stage"] == "expired", app.log.get("1.0", "end")
        assert f'href="{checkpoint["preview"]}"' not in Path(checkpoint["showcase"]).read_text(encoding="utf-8")

        with patch("launchpad.gui.filedialog.askopenfilename", return_value=str(exported)):
            app.replay_btn.invoke()
        settle(root, app)
        assert "重放验收通过" in app.log.get("1.0", "end"), app.log.get("1.0", "end")
        stages = [event["stage"] for event in app.store.events(identity)]
        assert stages.count("building") == 1 and "image_reused" in stages
        view = TraceWindow(root, app.store.root, tuple(app.entries), identity)
        try:
            assert len(view.tree.get_children()) == 4  # Two run segments, reclaim and manual replay.
            target = project / "trace-export.zip"
            with patch("launchpad.trace_ui.filedialog.asksaveasfilename", return_value=str(target)):
                view.export(single=True)
            assert target.is_file()
        finally:
            view.window.destroy()
        print(f"Window smoke passed for {identity}: pause, resume, preview, save, stop, replay.")
    finally:
        if app.selected and app.store.read(app.selected)["stage"] == "delivered" and not app.busy:
            app.stop()
            settle(root, app)
        root.destroy()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="launchpad-window-") as path:
        smoke(Path(path), args.state_dir or Path(path) / "state")
