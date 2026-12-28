#!/usr/bin/env python3
"""Exercise real X11 input -> Luma Wayland -> Qt, with native-pixel evidence."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from capture import capture
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--profile', choices=('debug', 'release'), default='debug')
    args = parser.parse_args()
    run = ROOT / ".local" / "verification" / f"smoke-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    process = subprocess.Popen([str(ROOT / "scripts/run-session.sh"), "--with-demo", "--profile", args.profile,
                                "--output-dir", str(run)],
                               cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               start_new_session=True)
    result = {"scope": "software-rendered nested Wayland + Qt Quick", "gpu_performance": "not_tested", "checks": []}
    session = None
    try:
        def ready():
            if process.poll() is not None:
                raise AssertionError(process.communicate())
            return (run / "session.json").exists()

        wait(ready, "isolated session ready", 30)
        session = json.loads((run / "session.json").read_text())
        result['compositor_build'] = session['compositor_build']
        assert result['compositor_build']['profile'] == args.profile
        env = dict(os.environ, DISPLAY=session["display"], XAUTHORITY=session["xauthority"])

        def mouse(*args):
            subprocess.run(["xdotool", *map(str, args)], env=env, check=True, capture_output=True)

        def screen(name="latest.png"):
            return capture(session["display"], session["xauthority"], run / name)

        def geometry():
            state = run / "shell-state.json"
            if not state.exists():
                return None
            windows = json.loads(state.read_text())["state"]["windows"]
            note = next((w for w in windows if w["app_id"] == "org.luma.Probe"), None)
            if not note:
                return None
            x, y, width, height = (note[k] for k in ("x", "y", "width", "height"))
            # Wait for the actual Notes frame at all four reported edges.
            image = screen().convert("L")
            cx, cy = x + width // 2, y + height // 2
            edges = ((x + 3, cy, x - 2, cy), (x + width - 4, cy, x + width + 1, cy),
                     (cx, y + 3, cx, y - 2), (cx, y + height - 4, cx, y + height + 1))
            for ix, iy, ox, oy in edges:
                inside = image.getpixel((ix, iy))
                if inside < 220 or inside - image.getpixel((ox, oy)) < 20:
                    return None
            return x, y, width, height

        initial = wait(geometry, "visible Qt page")
        screen("01-initial.png")
        result["checks"].append({"name": "real_qt_surface", "geometry": initial, "passed": True})
        mouse("search", "--name", "^Luma Desktop$", "windowfocus", "--sync")
        x, y, width, height = initial
        mouse("mousemove", x + 110, y + 180, "click", 1)
        mouse("type", "--clearmodifiers", "--delay", 50, "Luma input verified")
        wait(lambda: (run / "input.txt").exists() and (run / "input.txt").read_text() == "Luma input verified", "Wayland keyboard input")
        result["checks"].append({"name": "pointer_focus_and_keyboard", "passed": True})
        # Cross Qt Quick's drag threshold before sending the move to the compositor.
        mouse("mousemove", x + width // 2, y + 24, "mousedown", 1, "sleep", 0.15,
              "mousemove", x + width // 2 + 20, y + 34, "sleep", 0.15,
              "mousemove", x + width // 2 + 180, y + 124, "sleep", 0.15, "mouseup", 1)
        moved = wait(lambda: (g if (g := geometry()) and g[:2] == (x + 180, y + 100) else None), "interactive Wayland move")
        result["checks"].append({"name": "interactive_move", "geometry": moved, "passed": True})
        x, y, width, height = moved
        mouse("mousemove", x + width - 4, y + height - 4, "mousedown", 1, "sleep", 0.15,
              "mousemove", x + 120, y + 100, "sleep", 0.15, "mouseup", 1)
        resized = wait(lambda: (g if (g := geometry()) and g[2:] == (176, 152) else None), "resize minimum constraint")
        result["checks"].append({"name": "interactive_resize_minimum", "geometry": resized, "passed": True})
        screen("02-input-move-resize.png")
        result["passed"] = True
    except Exception as error:
        result.update(passed=False, error=str(error))
        raise
    finally:
        if process.poll() is None:
            # dbus-run-session execs a child Python session; terminate that owner,
            # whose finally block cleans up only its own process groups.
            manifest = run / "session.json"
            if manifest.exists():
                os.kill(json.loads(manifest.read_text())["session_pid"], signal.SIGTERM)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        try:
            process.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        if session:
            result['cleanup'] = (not Path(session['runtime']).exists()
                                 and all(not Path(f'/proc/{session[key]}').exists()
                                         for key in ('session_pid', 'compositor_pid', 'shell_pid', 'demo_pid')))
            result['passed'] = result.get('passed', False) and result['cleanup']
        if run.exists():
            (run / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        print(run)
    if not result.get('passed'):
        raise SystemExit(result.get('error', 'Smoke validation or cleanup failed'))


if __name__ == "__main__":
    main()
