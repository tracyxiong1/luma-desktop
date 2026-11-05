#!/usr/bin/env python3
"""Fault injection against a real, isolated Wayland session."""
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import statistics
import subprocess
import time

from capture import capture
from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cycles", type=int, default=3)
    args = parser.parse_args()
    if args.cycles < 1:
        parser.error("cycles must be positive")
    run = ROOT / ".local/verification" / f"recovery-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    session_process = subprocess.Popen([str(ROOT / "scripts/run-session.sh"), "--with-demo", "--output-dir", str(run)],
                                       cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True)
    result = {"scope": "software Wayland / Qt Shell recovery", "checks": [], "cycles": []}
    try:
        wait(lambda: (run / "session.json").exists(), "session", 30)
        manifest = lambda: json.loads((run / "session.json").read_text())
        session = manifest()
        env = dict(os.environ, DISPLAY=session["display"], XAUTHORITY=session["xauthority"])
        with ControlClient(session["runtime"]) as control:
            def ready():
                snapshot = control.state()
                windows = snapshot["state"]["windows"]
                app = next((w for w in windows if w["app_id"] == "org.luma.Probe" and w["width"] > 0), None)
                shell = next((w for w in windows if w["role"] == "shell" and w["height"] == 88), None)
                return (snapshot, app, shell) if app and shell else None

            initial, app, shell = wait(ready, "subscribed and laid out Shell")
            original_epoch = initial["epoch"]
            subprocess.run(["xdotool", "search", "--name", "^Luma Desktop$", "windowfocus", "--sync",
                            "mousemove", str(app["x"] + 110), str(app["y"] + 180), "click", "1"], env=env, check=True)
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "30", "survives-shell-restart"], env=env, check=True)
            wait(lambda: (run / "input.txt").exists() and (run / "input.txt").read_text() == "survives-shell-restart", "fixture input")
            expected = {key: app[key] for key in ("id", "pid", "x", "y", "width", "height")}
            for cycle in range(args.cycles):
                # Avoid conflating ordinary recovery with the intentional burst limit.
                if cycle:
                    time.sleep(2.05)
                previous = manifest()["shell_pid"]
                started = time.monotonic()
                os.kill(previous, signal.SIGKILL)

                def recovered():
                    current = manifest()
                    if current["shell_pid"] == previous or not (run / "shell-state.json").exists():
                        return None
                    snapshot = json.loads((run / "shell-state.json").read_text())
                    shells = [w for w in snapshot["state"]["windows"] if w["role"] == "shell"]
                    new_shell = next((w for w in shells if w["pid"] == current["shell_pid"] and w["height"] == 88), None)
                    if not new_shell:
                        return None
                    if new_shell["id"] not in control.request("metrics")["presented_windows"]:
                        return None
                    image = capture(session["display"], session["xauthority"], run / "latest.png")
                    if image.getpixel((new_shell["x"] + 28, new_shell["y"] + 28)) != (80, 103, 218):
                        return None
                    return snapshot

                snapshot = wait(recovered, "fresh Shell snapshot", 5)
                duration = time.monotonic() - started
                application = next(w for w in snapshot["state"]["windows"] if w["id"] == app["id"])
                assert {key: application[key] for key in expected} == expected, application
                assert snapshot["epoch"] == original_epoch
                assert (run / "input.txt").read_text() == "survives-shell-restart"
                assert duration < 2, duration
                result["cycles"].append({"cycle": cycle + 1, "seconds": round(duration, 4), "window_retained": True})
                if (cycle + 1) % 10 == 0:
                    print(f"Recovered {cycle + 1}/{args.cycles}", flush=True)

            reply = control.request("activate", window=app["id"], epoch="previous-session")
            assert reply.get("reason") == "stale_epoch", reply
            result["checks"].append({"name": "reject_stale_epoch", "passed": True})
            invalid = socket.socket(socket.AF_UNIX)
            invalid.settimeout(3)
            invalid.connect(str(Path(session["runtime"]) / "control.sock"))
            invalid.sendall(b'{"command":"hello","version":1,"token":"invalid"}\n')
            assert invalid.recv(1) == b""
            invalid.close()
            result["checks"].append({"name": "reject_invalid_token", "passed": True})

            # A real Dock click must activate the existing application.
            snapshot, _, shell = ready()
            subprocess.run(["xdotool", "mousemove", str(shell["x"] + 260), str(shell["y"] + 42), "click", "1"], env=env, check=True)
            wait(lambda: any(w["id"] == app["id"] and w["active"] for w in control.state()["state"]["windows"]), "Dock activation")
            subprocess.run(["xdotool", "type", "--clearmodifiers", "--delay", "30", "--", "-still-editable"], env=env, check=True)
            wait(lambda: (run / "input.txt").read_text() == "survives-shell-restart-still-editable", "application still accepts keyboard")
            result["checks"].append({"name": "dock_activation_and_retained_input", "passed": True})

            subprocess.run(["xdotool", "mousemove", "1200", "100", "click", "1"], env=env, check=True)
            time.sleep(0.3)
            frames = control.request("metrics")["rendered_frames"]
            time.sleep(0.8)
            frames_after = control.request("metrics")["rendered_frames"]
            assert frames_after - frames <= 1, (frames, frames_after)
            result["checks"].append({"name": "idle_does_not_redraw_continuously", "frames_in_800ms": frames_after - frames, "passed": True})
            capture(session["display"], session["xauthority"], run / "recovered.png")
            durations = [c["seconds"] for c in result["cycles"]]
            result.update(passed=True, maximum_seconds=max(durations), median_seconds=statistics.median(durations))
    except Exception as error:
        result.update(passed=False, error=str(error))
        raise
    finally:
        if run.exists():
            (run / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        if session_process.poll() is None:
            os.killpg(session_process.pid, signal.SIGTERM)
        try:
            session_process.communicate(timeout=12)
        except subprocess.TimeoutExpired:
            session_process.kill()
            session_process.communicate()
        print(run)


if __name__ == "__main__":
    main()
