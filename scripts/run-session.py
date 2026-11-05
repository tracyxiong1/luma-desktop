#!/usr/bin/env python3
"""Own only the processes in a new isolated Luma validation session."""
import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def wait_until(check, children, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return
        for child in children:
            if child.poll() is not None:
                raise RuntimeError(f"Process {child.args[0]} exited: {child.returncode}")
        time.sleep(0.05)
    raise TimeoutError("Session readiness timed out; see the session logs")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--with-demo", action="store_true")
    args = parser.parse_args()
    run = args.output_dir or ROOT / ".local" / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run = run.resolve()
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    # AF_UNIX paths are limited to 108 bytes on Linux; deep workspaces cannot
    # safely contain the Wayland socket. mkdtemp creates a private 0700 directory.
    runtime = Path(tempfile.mkdtemp(prefix=f"luma-{os.getuid()}-"))
    env = os.environ.copy()
    env.update(XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(run / "config"),
               XDG_CACHE_HOME=str(run / "cache"), XDG_DATA_HOME=str(run / "data"),
               LIBGL_ALWAYS_SOFTWARE="1", WINIT_UNIX_BACKEND="x11",
               QT_QUICK_BACKEND="software", QT_QPA_PLATFORM="wayland",
               QT_WAYLAND_DISABLE_WINDOWDECORATION="1", RUST_LOG="info")
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("SESSION_MANAGER", None)
    # Never inherit the user's desktop bus. A separate bus is added by the wrapper.
    children, logs = [], []

    def launch(argv, name, process_env=None):
        log = (run / f"{name}.log").open("wb")
        logs.append(log)
        process = subprocess.Popen(argv, env=process_env or env, cwd=ROOT,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        children.append(process)
        return process

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        display = next(n for n in range(100, 200)
                       if not Path(f"/tmp/.X11-unix/X{n}").exists()
                       and not Path(f"/tmp/.X{n}-lock").exists())
        env["DISPLAY"] = f":{display}"
        env["XAUTHORITY"] = str(run / "Xauthority")
        subprocess.run(["xauth", "-f", env["XAUTHORITY"], "add", env["DISPLAY"],
                        ".", secrets.token_hex(16)], check=True, capture_output=True)
        xvfb = launch(["Xvfb", env["DISPLAY"], "-screen", "0", "1280x800x24",
                       "-nolisten", "tcp", "-auth", env["XAUTHORITY"], "-noreset"], "xvfb")
        wait_until(lambda: Path(f"/tmp/.X11-unix/X{display}").exists(), [xvfb])
        compositor = launch([str(ROOT / "target/debug/luma-compositor")], "compositor")
        wait_until(lambda: "LUMA_READY" in (run / "compositor.log").read_text(), children)
        ready = next(line for line in (run / "compositor.log").read_text().splitlines()
                     if line.startswith("LUMA_READY "))
        env["WAYLAND_DISPLAY"] = ready.split()[1]
        shell = launch([str(ROOT / ".local/venv/bin/python"), "shell/main.py"], "shell")
        demo = None
        if args.with_demo:
            demo_env = dict(env, LUMA_TEST_INPUT_LOG=str(run / "input.txt"))
            demo = launch([str(ROOT / ".local/venv/bin/python"), "shell/main.py", "--demo"], "demo", demo_env)
        manifest = {"session_pid": os.getpid(), "display": env["DISPLAY"],
                    "xauthority": env["XAUTHORITY"], "runtime": str(runtime),
                    "wayland_display": env["WAYLAND_DISPLAY"], "compositor_pid": compositor.pid,
                    "shell_pid": shell.pid, "demo_pid": demo.pid if demo else None,
                    "backend": "Xvfb + Mesa software / Smithay winit", "gpu_validation": False}
        (run / "session.json").write_text(json.dumps(manifest, indent=2) + "\n")
        print(str(run), flush=True)
        while True:
            for process in children:
                if process.poll() is not None:
                    raise RuntimeError(f"Process {process.args[0]} exited: {process.returncode}")
            time.sleep(0.2)
    except KeyboardInterrupt:
        return 0
    finally:
        for process in reversed(children):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        for process in reversed(children):
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        for log in logs:
            log.close()
        shutil.rmtree(runtime)


if __name__ == "__main__":
    sys.exit(main())
