#!/usr/bin/env python3
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from PIL import ImageChops
from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
run = ROOT / ".local/verification" / f"scaling-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
process = subprocess.Popen([str(ROOT / "scripts/run-session.sh"), "--with-demo", "--output-dir", str(run)],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
result = {"scope": "Qt Quick / SHM / one software output", "checks": []}
try:
    wait(lambda: (run / "session.json").exists(), "session", 30)
    session = json.loads((run / "session.json").read_text())
    env = dict(os.environ, DISPLAY=session["display"], XAUTHORITY=session["xauthority"])

    def input_event(*args):
        subprocess.run(["xdotool", *map(str, args)], env=env, check=True, capture_output=True)

    with ControlClient(session["runtime"]) as control:
        def app_state():
            return next((w for w in control.state()["state"]["windows"] if w["app_id"] == "org.luma.Probe" and w["width"] > 0), None)

        app = wait(app_state, "Qt fixture")
        input_event("search", "--name", "^Luma Desktop$", "windowfocus", "--sync")
        x, y = app["x"], app["y"]
        input_event("mousemove", x + app["width"] - 4, y + app["height"] - 4, "mousedown", 1,
                    "sleep", 0.15, "mousemove", x + 200, y + 100, "sleep", 0.15, "mouseup", 1)
        app = wait(lambda: (w if (w := app_state()) and (w["width"], w["height"]) == (360, 240) else None), "resize fixture")
        input_event("mousemove", app["x"] + 180, app["y"] + 24, "mousedown", 1, "sleep", 0.15,
                    "mousemove", 210, 54, "sleep", 0.15, "mouseup", 1)
        wait(lambda: (w := app_state()) and (w["x"], w["y"]) == (30, 30), "place fixture clear of Dock")
        original_id = app["id"]
        original_pid = app["pid"]

        for scale in [1.0, 1.25, 1.5, 2.0, 1.0]:
            assert control.request("set_scale", scale=scale)["status"] == "accepted"

            def scaled():
                state = control.state()["state"]
                app = next(w for w in state["windows"] if w["id"] == original_id)
                shell = next((w for w in state["windows"] if w["role"] == "shell"), None)
                if not shell or not app["buffer"] or not shell["buffer"]:
                    return None
                if (app["buffer"]["width"], app["buffer"]["height"]) != (round(360 * scale), round(240 * scale)):
                    return None
                if shell["buffer"]["width"] != round(shell["width"] * scale):
                    return None
                image = capture(session["display"], session["xauthority"], run / "latest.png")
                channels = [channel.point(lambda value, color=color: 255 if value == color else 0)
                            for channel, color in zip(image.split(), (248, 246, 242))]
                box = ImageChops.multiply(ImageChops.multiply(channels[0], channels[1]), channels[2]).getbbox()
                expected = (round(30 * scale), round(78 * scale), round(390 * scale), round(270 * scale))
                if box is None or any(abs(actual - target) > 1 for actual, target in zip(box, expected)):
                    return None
                assert app["pid"] == original_pid and app["width"] == 360 and app["height"] == 240
                output = state["outputs"][0]
                assert shell["x"] == (output["width"] - shell["width"]) // 2
                assert shell["y"] == output["height"] - shell["height"] - 16
                return app, shell, box, image

            app, shell, box, image = wait(scaled, f"native buffer and screenshot at scale {scale}")
            text = f"scale-{scale}"
            input_event("mousemove", round(100 * scale), round(210 * scale), "click", 1,
                        "key", "--clearmodifiers", "ctrl+a")
            input_event("type", "--clearmodifiers", "--delay", 30, text)
            wait(lambda: (run / "input.txt").exists() and (run / "input.txt").read_text() == text, "scaled pointer and text input")
            capture(session["display"], session["xauthority"], run / f"scale-{scale}.png")
            result["checks"].append({"scale": scale, "app_buffer": app["buffer"], "logical_size": [app["width"], app["height"]],
                                     "screenshot_page_bounds": box, "shell_position": [shell["x"], shell["y"]], "passed": True})
        assert control.request("set_scale", scale=0)["reason"] == "unsupported_scale"
        result["passed"] = True
except Exception as error:
    result.update(passed=False, error=str(error))
    raise
finally:
    if run.exists():
        (run / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.communicate(timeout=12)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
    print(run)
