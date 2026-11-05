#!/usr/bin/env python3
import json
import os
from pathlib import Path
import signal
import subprocess
import time

from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
run = ROOT / ".local/verification" / f"supervision-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
process = subprocess.Popen([str(ROOT / "scripts/run-session.sh"), "--with-demo", "--output-dir", str(run)],
                           cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
result = {"checks": []}
try:
    wait(lambda: (run / "session.json").exists(), "session", 30)
    manifest = lambda: json.loads((run / "session.json").read_text())
    original = manifest()
    with ControlClient(original["runtime"]) as control:
        def shell_ready():
            return any(w["role"] == "shell" and w["height"] == 88 and w["pid"] == manifest()["shell_pid"]
                       for w in control.state()["state"]["windows"])

        wait(shell_ready, "Shell ready")
        for cycle in range(6):
            previous = manifest()["shell_pid"]
            os.kill(previous, signal.SIGKILL)
            if cycle < 5:
                wait(lambda: manifest()["shell_pid"] != previous, "limited automatic restart", 3)
                wait(shell_ready, "new Shell ready", 3)
            else:
                wait(lambda: manifest()["shell_status"] == "restart_limited", "circuit breaker", 3)
        stopped = manifest()
        # The circuit must remain open after the rolling rate window expires.
        time.sleep(10.2)
        assert manifest()["shell_pid"] == stopped["shell_pid"]
        assert manifest()["shell_restarts"] == 5
        windows = control.state()["state"]["windows"]
        assert any(w["pid"] == original["demo_pid"] for w in windows)
        result["checks"].append({"name": "burst_limit_preserves_application_and_stops_retry", "passed": True})
        subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), "restart-shell"], cwd=ROOT, check=True)
        wait(shell_ready, "explicit Shell recovery", 5)
        assert manifest()["shell_restarts"] == 6
        assert manifest()["compositor_pid"] == original["compositor_pid"]
        result["checks"].append({"name": "explicit_restart_preserves_core", "passed": True})
    subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), "stop"], cwd=ROOT, check=True)
    assert process.wait(timeout=12) == 0
    assert not Path(original["runtime"]).exists()
    result["checks"].append({"name": "owned_process_and_socket_cleanup", "passed": True})
    stale = subprocess.run(["/usr/bin/python3", "scripts/sessionctl.py", str(run), "restart-shell"], cwd=ROOT, capture_output=True)
    assert stale.returncode != 0
    result["checks"].append({"name": "stale_session_cannot_signal_reused_pid", "passed": True})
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
