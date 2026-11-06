#!/usr/bin/env python3
"""Own only the processes in a new isolated Luma validation session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from control_client import ControlClient
from application_model import SessionApplications, install_fixture_entry
from application_service import ApplicationService
from display_lease import DisplayLease, wait_xserver
from qt_runtime import prepare as prepare_qt

ROOT = Path(__file__).resolve().parents[1]


def wait_until(check, children, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        for child in children:
            if child.poll() is not None:
                raise RuntimeError(f"Process {child.args[0]} exited: {child.returncode}")
        if check():
            return
        time.sleep(0.05)
    raise TimeoutError("Session readiness timed out; see the session logs")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--profile", choices=("debug", "release"), default="debug")
    parser.add_argument("--with-demo", action="store_true")
    parser.add_argument("--with-gtk", action="store_true")
    parser.add_argument("--with-chromium", action="store_true")
    parser.add_argument("--with-x11", action="store_true")
    parser.add_argument("--with-ime", action="store_true")
    parser.add_argument("--with-remote", action="store_true")
    parser.add_argument("--qt-wayland", choices=("luma", "upstream"), default="luma",
                        help="use upstream only to reproduce the Qt input-order regression")
    args = parser.parse_args()
    compositor_binary = ROOT / 'target' / args.profile / 'luma-compositor'
    if not compositor_binary.is_file():
        parser.error('Build the selected compositor first with scripts/build.sh'
                     + (' --release' if args.profile == 'release' else ''))
    qt_base_environment, qt_build = prepare_qt(os.environ, args.qt_wayland)
    if args.with_remote:
        for required in ('usr/bin/x11vnc', 'usr/share/novnc/core/rfb.js',
                         'usr/lib/python3/dist-packages/websockify/__init__.py'):
            if not (ROOT / '.local/remote' / required).is_file():
                raise RuntimeError('Run scripts/bootstrap-remote.sh before --with-remote')
    ime_versions = {}
    if args.with_ime:
        expected = dict(line.split('\t') for line in (ROOT / 'dependencies/ime-host-packages.tsv').read_text().splitlines())
        installed = subprocess.check_output(['dpkg-query', '-W', '-f=${Package}\t${Version}\n', *expected], text=True)
        ime_versions = dict(line.split('\t') for line in installed.splitlines())
        if ime_versions != expected:
            raise RuntimeError('Host Fcitx/Pinyin packages differ from dependencies/ime-host-packages.tsv')
    run = args.output_dir or ROOT / ".local" / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    run = run.resolve()
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    # AF_UNIX paths are limited to 108 bytes on Linux; deep workspaces cannot
    # safely contain the Wayland socket. mkdtemp creates a private 0700 directory.
    runtime = Path(tempfile.mkdtemp(prefix=f"luma-{os.getuid()}-"))
    env = os.environ.copy()
    env.update(XDG_RUNTIME_DIR=str(runtime), XDG_CONFIG_HOME=str(run / "config"),
               XDG_CACHE_HOME=str(run / "cache"), XDG_DATA_HOME=str(run / "data"), XDG_STATE_HOME=str(run / "state"),
               LIBGL_ALWAYS_SOFTWARE="1", WINIT_UNIX_BACKEND="x11",
               QT_QUICK_BACKEND="software", QT_QPA_PLATFORM="wayland",
               QT_WAYLAND_DISABLE_WINDOWDECORATION="1", RUST_LOG="info")
    env.update(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="Luma")
    for name in ("GTK_IM_MODULE", "QT_IM_MODULE", "XMODIFIERS", "IBUS_ADDRESS"):
        env.pop(name, None)
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("SESSION_MANAGER", None)
    # Native sessions must not consume F24 as a private remote control marker.
    env.pop("LUMA_REMOTE_CANCEL_KEY", None)
    # Never inherit the user's desktop bus. A separate bus is added by the wrapper.
    children = []
    xwayland_paths = {}
    xwayland_pid = xwayland_pidfd = None

    display_leases = []
    application_model_stop = threading.Event()
    application_model_worker = None

    def launch(argv, name, process_env=None, pass_fds=()):
        log = (run / f"{name}.log").open("wb")
        try:
            process = subprocess.Popen(argv, env=process_env or env, cwd=ROOT,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                       pass_fds=pass_fds)
        finally:
            log.close()
        children.append(process)
        return process

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    restart_requested = False
    ime_restart_requested = False
    remote_restart_requested = False

    def request_shell_restart(_signum, _frame):
        nonlocal restart_requested
        restart_requested = True

    def request_ime_restart(_signum, _frame):
        nonlocal ime_restart_requested
        ime_restart_requested = True

    def request_remote_restart(_signum, _frame):
        nonlocal remote_restart_requested
        remote_restart_requested = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGUSR1, request_shell_restart)
    signal.signal(signal.SIGUSR2, request_ime_restart)
    signal.signal(signal.SIGRTMIN, request_remote_restart)
    try:
        token = secrets.token_urlsafe(32)
        token_path = runtime / "control.token"
        token_path.write_text(token)
        token_path.chmod(0o600)
        env["LUMA_CONTROL_TOKEN"] = token
        display_lease = DisplayLease(100, 200)
        display_leases.append(display_lease)
        display = display_lease.number
        env["DISPLAY"] = f":{display}"
        env["XAUTHORITY"] = str(run / "Xauthority")
        subprocess.run(["xauth", "-f", env["XAUTHORITY"], "add", env["DISPLAY"],
                        ".", secrets.token_hex(16)], check=True, capture_output=True)
        # The remote exporter selects only the compositor window. Reserve a
        # larger private backing screen so that its native pixels can grow.
        maximum_output = '3200x2400' if args.with_remote else '1280x800'
        env['LUMA_MAX_OUTPUT_SIZE'] = maximum_output
        xvfb = launch(["Xvfb", env["DISPLAY"], "-screen", "0", maximum_output + 'x24',
                       "-nolisten", "tcp", "-auth", env["XAUTHORITY"], "-noreset"], "xvfb",
                      pass_fds=(display_lease.fd,))
        wait_xserver(xvfb, display)
        if args.with_remote:
            subprocess.run(['/usr/bin/python3', 'remote/input_state.py', '--configure-cancel-key'],
                           env=env, check=True, capture_output=True, timeout=3)
            env['LUMA_REMOTE_CANCEL_KEY'] = '202'
        xdisplay = None
        compositor_fds = ()
        if args.with_x11:
            xdisplay_lease = DisplayLease(200, 300)
            display_leases.append(xdisplay_lease)
            xdisplay = xdisplay_lease.number
            compositor_fds = (xdisplay_lease.fd,)
            env["LUMA_XWAYLAND_AUTH"] = str(run / "Xwayland-authority")
            env["LUMA_XWAYLAND_DISPLAY"] = str(xdisplay)
            env["PATH"] = str(ROOT / "scripts/compat-bin") + ":" + env["PATH"]
            env["LD_LIBRARY_PATH"] = str(ROOT / ".local/compat/usr/lib/x86_64-linux-gnu") + ":" + env.get("LD_LIBRARY_PATH", "")
            subprocess.run(["xauth", "-f", env["LUMA_XWAYLAND_AUTH"], "add", f":{xdisplay}",
                            ".", secrets.token_hex(16)], check=True, capture_output=True)
            Path(env["LUMA_XWAYLAND_AUTH"]).chmod(0o600)
        compositor = launch([str(compositor_binary)], "compositor", pass_fds=compositor_fds)
        wait_until(lambda: "LUMA_READY" in (run / "compositor.log").read_text(), children)
        with Path(f'/proc/{compositor.pid}/exe').open('rb') as executable:
            compositor_build = {'profile': args.profile,
                                'sha256': hashlib.file_digest(executable, 'sha256').hexdigest()}
        ready = next(line for line in (run / "compositor.log").read_text().splitlines()
                     if line.startswith("LUMA_READY "))
        env["WAYLAND_DISPLAY"] = ready.split()[1]
        host_window = subprocess.check_output(['xdotool', 'search', '--pid', str(compositor.pid),
                                               '--name', '^Luma Desktop$'], env=env, text=True).strip()
        if not host_window.isdecimal():
            raise RuntimeError('Cannot identify the private compositor output window')
        if args.with_x11:
            wait_until(lambda: "LUMA_XWAYLAND_READY" in (run / "compositor.log").read_text(), children)
            for path in [Path(f"/tmp/.X11-unix/X{xdisplay}"), Path(f"/tmp/.X{xdisplay}-lock")]:
                stat = path.stat()
                xwayland_paths[path] = (stat.st_dev, stat.st_ino, stat.st_uid)
            child_ids = Path(f"/proc/{compositor.pid}/task/{compositor.pid}/children").read_text().split()
            for child_id in child_ids:
                command = Path(f"/proc/{child_id}/cmdline").read_bytes().split(b'\0')
                if command[0] == os.fsencode(ROOT / '.local/xwayland/bin/Xwayland'):
                    xwayland_pid = int(child_id)
                    xwayland_pidfd = os.pidfd_open(xwayland_pid)
                    break
            if xwayland_pidfd is None:
                raise RuntimeError('Cannot supervise the private XWayland process')
        subprocess.run(["dbus-update-activation-environment", "DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY",
                        "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                        "XDG_SESSION_TYPE", "XDG_CURRENT_DESKTOP"], env=env, check=True, capture_output=True)
        ime = None
        if args.with_ime:
            config = run / 'config/fcitx5'
            config.mkdir(parents=True, exist_ok=True)
            (config / 'profile').write_text('[Groups/0]\nName=Default\nDefault Layout=us\nDefaultIM=pinyin\n'
                                           '[Groups/0/Items/0]\nName=keyboard-us\nLayout=\n'
                                           '[Groups/0/Items/1]\nName=pinyin\nLayout=\n[GroupOrder]\n0=Default\n')
            ime_env = dict(env, WAYLAND_DEBUG=os.environ.get('LUMA_IME_WAYLAND_DEBUG', '0'))
            ime_env.pop('DISPLAY', None)
            ime = launch(['/usr/bin/python3', 'scripts/launch-ime.py', '--ui=classicui'], 'ime', ime_env)
            def ime_ready():
                with ControlClient(runtime) as control:
                    state = control.state()['state']
                    return state['input_method_pid'] == ime.pid and state['input_method_connected']
            wait_until(ime_ready, children)
            env['GTK_IM_MODULE'] = 'wayland'
        qt_env = dict(env)
        qt_env['LD_LIBRARY_PATH'] = qt_base_environment['LD_LIBRARY_PATH']
        shell_env = dict(qt_env, LUMA_SHELL_STATE_LOG=str(run / "shell-state.json"))
        shell = launch([str(ROOT / ".local/venv/bin/python"), "shell/main.py"], "shell", shell_env)
        application_model = SessionApplications(data_home=env["XDG_DATA_HOME"], environment=env)
        install_fixture_entry(env["XDG_DATA_HOME"], "org.luma.Notes.desktop", "Luma Notes",
            [str(ROOT / ".local/venv/bin/python"), str(ROOT / "shell/main.py"), "--demo"],
            visible=True, app_ids=["org.luma.Probe"])
        demo = None
        if args.with_demo:
            demo_env = dict(qt_env, LUMA_TEST_INPUT_LOG=str(run / "input.txt"),
                            LUMA_IME_STATE_LOG=str(run / 'qt-ime.json'))
            demo_env.pop("LUMA_CONTROL_TOKEN", None)
            demo = launch([str(ROOT / ".local/venv/bin/python"), "shell/main.py", "--demo"], "demo", demo_env)
            application_model.track(demo, 'org.luma.Notes.desktop', 'default', 'Luma Notes', ['org.luma.Probe'])
        app_env = dict(env)
        app_env.pop("LUMA_CONTROL_TOKEN", None)
        app_env.pop("DISPLAY", None)
        gtk = chromium = x11 = None
        if args.with_gtk or args.with_x11:
            compat = ROOT / ".local/compat/usr"
            gtk_env = dict(app_env, GDK_BACKEND="wayland", GTK_CSD="1",
                           WAYLAND_DEBUG=os.environ.get("LUMA_CLIENT_WAYLAND_DEBUG", "0"),
                           PYTHONPATH=str(compat / "lib/python3/dist-packages"),
                           GI_TYPELIB_PATH=str(compat / "lib/x86_64-linux-gnu/girepository-1.0"),
                           LD_LIBRARY_PATH=str(compat / "lib/x86_64-linux-gnu") + ":" + app_env.get("LD_LIBRARY_PATH", ""),
                           LUMA_GTK_STATE_LOG=str(run / "gtk-state.json"),
                           LUMA_GTK_GEOMETRY_LOG=str(run / "gtk-geometry.json"))
            install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.GtkProbe.desktop', 'GTK Probe',
                                  ['/usr/bin/python3', str(ROOT / 'tests/clients/gtk_probe.py')])
            if args.with_gtk:
                gtk = launch(["/usr/bin/python3", "tests/clients/gtk_probe.py"], "gtk", gtk_env)
                application_model.track(gtk, 'org.luma.GtkProbe.desktop', 'validation', 'GTK Probe', ['gtk_probe.py'])
            if args.with_x11:
                x11_env = dict(gtk_env, DISPLAY=f":{xdisplay}", XAUTHORITY=env["LUMA_XWAYLAND_AUTH"],
                               GDK_BACKEND="x11", LUMA_GTK_TITLE="Luma X11 Probe",
                               LUMA_GTK_STATE_LOG=str(run / "x11-state.json"),
                               LUMA_GTK_GEOMETRY_LOG=str(run / "x11-geometry.json"))
                x11_env.pop("WAYLAND_DISPLAY", None)
                # Native text-input-v3 does not provide XIM to X11 clients.
                x11_env['GTK_IM_MODULE'] = 'gtk-im-context-simple'
                x11 = launch(["/usr/bin/python3", "tests/clients/gtk_probe.py"], "x11", x11_env)
                application_model.track(x11, 'org.luma.GtkProbe.desktop', 'validation', 'GTK Probe', ['Gtk_probe.py'])
        if args.with_chromium:
            ime_flags = ['--enable-wayland-ime', '--wayland-text-input-version=3'] if args.with_ime else []
            chromium = launch(["chromium", "--ozone-platform=wayland", "--disable-gpu",
                               *ime_flags,
                               "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                               "--disable-component-update", "--password-store=basic",
                               "--user-data-dir=" + str(run / "chromium-profile"),
                               "--window-size=640,480", "--app=" + (ROOT / "tests/clients/chromium.html").as_uri()],
                              "chromium", app_env)
        application_model.save(run / 'application-launches.json')
        application_service = ApplicationService(application_model, runtime, run, qt_env)
        application_model_worker = threading.Thread(target=application_service.serve,
            args=(application_model_stop,), daemon=True, name='luma-applications')
        application_model_worker.start()
        remote_processes = []
        remote_generation = 0

        def stop_remote():
            for old in remote_processes:
                if old.poll() is None:
                    old.terminate()
            for old in remote_processes:
                try:
                    old.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    old.kill()
                    old.wait()
                children.remove(old)
            remote_processes.clear()
            (run / 'remote-url').unlink(missing_ok=True)
            try:
                subprocess.run(['/usr/bin/python3', 'remote/input_state.py'], env=env,
                               check=False, capture_output=True, timeout=3)
            except subprocess.TimeoutExpired:
                print('Private remote input reset timed out', file=sys.stderr)

        def start_remote():
            nonlocal remote_generation
            remote_generation += 1
            stop_remote()
            rfb_socket = runtime / 'rfb.sock'
            rfb_socket.unlink(missing_ok=True)
            (run / 'remote.json').unlink(missing_ok=True)
            (run / 'remote-url').unlink(missing_ok=True)
            remote_env = dict(env)
            remote_env.pop('LUMA_CONTROL_TOKEN', None)
            remote_env.pop('WAYLAND_DISPLAY', None)
            remote_env['XDG_SESSION_TYPE'] = 'x11'
            remote_env['LD_LIBRARY_PATH'] = str(ROOT / '.local/remote/usr/lib/x86_64-linux-gnu') + ':' + env.get('LD_LIBRARY_PATH', '')
            exporter = launch([str(ROOT / '.local/remote/usr/bin/x11vnc'), '-display', env['DISPLAY'],
                               '-auth', env['XAUTHORITY'], '-unixsock', str(rfb_socket),
                               '-id', host_window, '-xrandr', 'resize',
                               '-rfbport', '0', '-rfbportv6', '0', '-forever', '-shared', '-nopw',
                               # Avoid x11vnc's blocking auto-rate probe on the private Unix socket.
                               # Scheduling hints only; these are not measured end-to-end rates.
                               '-speeds', '0,100000,1',
                               '-nosel', '-noxrecord', '-nowireframe', '-noscrollcopyrect', '-noxdamage', '-clear_all'],
                              f'remote-exporter-{remote_generation}', remote_env)
            remote_processes.append(exporter)
            wait_until(rfb_socket.exists, [exporter])
            gateway = launch(['/usr/bin/python3', 'remote/gateway.py', '--run', str(run),
                              '--socket', str(rfb_socket), *(['--ime'] if args.with_ime else [])],
                             f'remote-gateway-{remote_generation}', remote_env)
            remote_processes.append(gateway)
            wait_until(lambda: (run / 'remote.json').exists(), remote_processes)
            subprocess.run(['xdotool', 'search', '--name', '^Luma Desktop$', 'windowfocus', '--sync'],
                           env=env, check=True, capture_output=True)
            return json.loads((run / 'remote.json').read_text())

        remote_metadata = start_remote() if args.with_remote else None
        manifest = {"session_pid": os.getpid(), "display": env["DISPLAY"],
                    "host_window": int(host_window), "max_output_size": maximum_output,
                    "session_start_ticks": Path('/proc/self/stat').read_text().split(') ', 1)[1].split()[19],
                    "xauthority": env["XAUTHORITY"], "runtime": str(runtime),
                    "wayland_display": env["WAYLAND_DISPLAY"], "compositor_pid": compositor.pid,
                    "compositor_build": compositor_build,
                    "shell_pid": shell.pid, "demo_pid": demo.pid if demo else None,
                    "qt_wayland": args.qt_wayland,
                    "qt_build": qt_build,
                    "gtk_pid": gtk.pid if gtk else None, "chromium_pid": chromium.pid if chromium else None,
                    "x11_pid": x11.pid if x11 else None, "xwayland_display": f":{xdisplay}" if xdisplay is not None else None,
                    "xwayland_authority": env.get("LUMA_XWAYLAND_AUTH"),
                    "xwayland_pid": xwayland_pid,
                    "ime_pid": ime.pid if ime else None, "ime_versions": ime_versions,
                    "remote": remote_metadata, "remote_restarts": 0,
                    "remote_status": "running" if remote_metadata else "disabled",
                    "remote_pids": [p.pid for p in remote_processes],
                    "dbus_address": env.get('DBUS_SESSION_BUS_ADDRESS'),
                    "backend": "Xvfb + Mesa software / Smithay winit", "gpu_validation": False}
        def save_manifest():
            temporary = run / "session.json.tmp"
            temporary.write_text(json.dumps(manifest, indent=2) + "\n")
            temporary.replace(run / "session.json")

        manifest["shell_restarts"] = 0
        manifest["ime_restarts"] = 0
        manifest["ime_status"] = "running" if ime else "disabled"
        save_manifest()
        print(str(run), flush=True)
        restarts = []
        circuit_open = False
        ime_restarts = []
        ime_circuit_open = False
        remote_restarts = []
        remote_circuit_open = False
        while True:
            for process in (xvfb, compositor):
                if process.poll() is not None:
                    raise RuntimeError(f"Core process {process.args[0]} exited: {process.returncode}")
            if restart_requested:
                restart_requested = False
                restarts.clear()
                circuit_open = False
                if shell.poll() is None:
                    shell.terminate()
            if shell.poll() is not None and not circuit_open:
                now = time.monotonic()
                restarts = [stamp for stamp in restarts if now - stamp < 10]
                if len(restarts) < 5:
                    restarts.append(now)
                    children.remove(shell)
                    shell = launch([str(ROOT / ".local/venv/bin/python"), "shell/main.py"],
                                   f"shell-{manifest['shell_restarts'] + 1}", shell_env)
                    manifest["shell_pid"] = shell.pid
                    manifest["shell_restarts"] += 1
                    manifest["shell_status"] = "restarting"
                    save_manifest()
                elif manifest.get("shell_status") != "restart_limited":
                    circuit_open = True
                    manifest["shell_status"] = "restart_limited"
                    save_manifest()
            elif shell.poll() is None and manifest.get("shell_status") != "running":
                manifest["shell_status"] = "running"
                save_manifest()
            if ime_restart_requested:
                ime_restart_requested = False
                ime_restarts.clear()
                ime_circuit_open = False
                if ime and ime.poll() is None:
                    ime.terminate()
            if ime and ime.poll() is not None and not ime_circuit_open:
                now = time.monotonic()
                ime_restarts = [stamp for stamp in ime_restarts if now - stamp < 10]
                if len(ime_restarts) < 5:
                    ime_restarts.append(now)
                    children.remove(ime)
                    ime = launch(['/usr/bin/python3', 'scripts/launch-ime.py', '--ui=classicui'],
                                 f"ime-{manifest['ime_restarts'] + 1}", ime_env)
                    manifest['ime_pid'] = ime.pid
                    manifest['ime_restarts'] += 1
                    manifest['ime_status'] = 'restarting'
                    save_manifest()
                else:
                    ime_circuit_open = True
                    manifest['ime_status'] = 'restart_limited'
                    save_manifest()
            elif ime and ime.poll() is None and manifest['ime_status'] != 'running':
                manifest['ime_status'] = 'running'
                save_manifest()
            if args.with_remote and remote_restart_requested:
                remote_restart_requested = False
                remote_restarts.clear()
                remote_circuit_open = False
                if remote_processes and remote_processes[-1].poll() is None:
                    remote_processes[-1].terminate()
                    try:
                        remote_processes[-1].wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        remote_processes[-1].kill()
                        remote_processes[-1].wait()
            if args.with_remote and not remote_circuit_open and (not remote_processes or any(p.poll() is not None for p in remote_processes)):
                now = time.monotonic()
                remote_restarts = [stamp for stamp in remote_restarts if now - stamp < 10]
                if len(remote_restarts) < 5:
                    remote_restarts.append(now)
                    try:
                        manifest['remote'] = start_remote()
                        manifest['remote_status'] = 'running'
                    except (RuntimeError, TimeoutError, OSError) as error:
                        # Remote transport failure must not end applications.
                        manifest['remote_status'] = 'restart_limited'
                        manifest['remote_error'] = type(error).__name__
                        remote_circuit_open = True
                        stop_remote()
                    manifest['remote_restarts'] += 1
                    manifest['remote_pids'] = [p.pid for p in remote_processes]
                else:
                    remote_circuit_open = True
                    manifest['remote_status'] = 'restart_limited'
                    stop_remote()
                    manifest['remote_pids'] = []
                save_manifest()
            time.sleep(0.1)
    except KeyboardInterrupt:
        return 0
    finally:
        application_model_stop.set()
        if application_model_worker is not None:
            application_model_worker.join(timeout=7)
        for process in reversed(children):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        # The server can outlive a crashed compositor; pidfd prevents PID reuse.
        if xwayland_pidfd is not None:
            try:
                signal.pidfd_send_signal(xwayland_pidfd, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for process in reversed(children):
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if xwayland_pidfd is not None:
            if not select.select([xwayland_pidfd], [], [], 2)[0]:
                signal.pidfd_send_signal(xwayland_pidfd, signal.SIGKILL)
                select.select([xwayland_pidfd], [], [], 2)
            os.close(xwayland_pidfd)
        # SIGKILL cannot run the compositor's destructors. Remove only files
        # recorded for this server, if their owner and inode still match.
        for path, identity in xwayland_paths.items():
            try:
                stat = path.stat()
                if identity == (stat.st_dev, stat.st_ino, stat.st_uid) and stat.st_uid == os.getuid():
                    path.unlink()
            except FileNotFoundError:
                pass
        (run / 'remote-url').unlink(missing_ok=True)
        shutil.rmtree(runtime)
        for lease in display_leases:
            lease.close()


if __name__ == "__main__":
    sys.exit(main())
