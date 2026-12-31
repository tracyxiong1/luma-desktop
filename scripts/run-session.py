#!/usr/bin/env python3
"""Own only the processes in a new isolated Luma validation session."""
import argparse
import ctypes as C
from contextlib import ExitStack, suppress
from copy import copy
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote
from control_client import ControlClient
from capture_recovery import CaptureRecovery
from core_recovery import CoreRecovery
from application_environment import GTK_THEME_DIR, agent_browser_environment, external_environment, proxy_environment
from application_model import SessionApplications, install_fixture_entry
from application_service import ApplicationService, WORKER_PID, WORKER_CAPABILITY
from application_process import OwnedApplicationProcess
from display_lease import DisplayLease, wait_xserver, snapshot_xserver_paths, cleanup_xserver_paths
from fcitx_gtk4_runtime import load as load_fcitx_gtk_modules, use_gtk3_module
import keyboard_profile
from logind_supervision import LogindMonitor
from mime_preferences import prepare as prepare_mime_preferences
from orca_runtime import ORCA_RUNTIME, OrcaRuntime, ScreenReader, verify_stock_orca
from profile_record import read_private_json, write_private_json
from qt_runtime import prepare as prepare_qt
from font_profile import (CURRENT as FONT_PROFILE, FILES_FONTS_ENV, VERIFIED_FONTS_FD_ENV,
                          prepare_verified_profile, verified_profile_fd)
from remote_audio import MICROPHONE_SOURCE, AudioRuntime, AudioUnavailable
from remote_exporter import ExporterBuild, HeadlessCapture, RemoteSupervisor, SourceFailure, StockCapture
from remote_files import FileTransfer
from remote_idle_options import add_idle_options, idle_flags
from remote_origin import https_origin
from session_bus_services import ServiceFallback
from session_profile import SessionProfile
from settings_sections import desktop_actions as settings_desktop_actions
from stock_ime_runtime import default_runtime as default_ime_runtime
from terminal_session import default_terminal_backend, install_terminal, verify_vte_terminal
from application_recovery import ApplicationRecovery
from appmenu_supervision import AppMenuSupervisor
from document_recovery import DocumentRecovery
from notification_service import NotificationBroker
from portal_supervision import PortalNameOwner, PortalProcess, protect_document_database
from transfer_options import add_transfer_options, transfer_flags
from widget_host import DEFAULT_WIDGETS, WidgetHost, load_widgets
from xwayland_supervision import XwaylandSupervisor

ROOT = Path(__file__).resolve().parents[1]

HOST_KEYBOARD_SOURCE = 'LUMA_PRIVATE_X11_KEYBOARD_SOURCE'
PROBE_INTERVAL_NS = 1_000_000_000
CORE_PROBE_TIMEOUT_NS = 5_000_000_000
CORE_STOP_PROBE_TIMEOUT = 1
SHELL_STARTUP_TIMEOUT_NS = 10_000_000_000
SHELL_PROBE_TIMEOUT_NS = 5_000_000_000
SHELL_HEALTH_RESET_NS = 10_000_000_000
SHELL_RESTART_GRACE_NS = 2_000_000_000
IME_RESTART_GRACE_NS = 2_000_000_000
SHELL_RESTART_LIMIT = 5


def headless_frame_environment(environment, *, compositor=False):
    # HD readback and WebP refinement use large temporary pixel buffers.
    # Keep glibc's adaptive mmap threshold from growing past those buffers
    # and retaining them on the heap after a resize or scroll.
    child = environment.copy()
    if not any(option.startswith('glibc.malloc.mmap_threshold=')
               for option in child.get('GLIBC_TUNABLES', '').split(':')):
        child.setdefault('MALLOC_MMAP_THRESHOLD_', str(1024 * 1024))
    # A large llvmpipe pool adds wakeups to small input and scroll updates.
    # Keep operator choices and the default on smaller machines.
    if (compositor and child.get('LIBGL_ALWAYS_SOFTWARE') == '1'
            and child.get('GALLIUM_DRIVER', 'llvmpipe') == 'llvmpipe'
            and 'LP_NUM_THREADS' not in child and len(os.sched_getaffinity(0)) >= 16):
        child['LP_NUM_THREADS'] = '12'
    return child


def stalled_process_sample(pid):
    proc = Path('/proc') / str(pid)
    sample = {'monotonic_ns': time.monotonic_ns(), 'host_machine': os.uname().machine}
    with suppress(OSError, IndexError, ValueError):
        fields = (proc / 'stat').read_text().rsplit(') ', 1)[1].split()
        sample.update(state=fields[0], start_ticks=int(fields[19]), major_faults=int(fields[9]))
    with suppress(OSError):
        sample['wait_channel'] = (proc / 'wchan').read_text().strip()
    with suppress(OSError, IndexError, ValueError):
        # Keep the syscall number without recording its arguments or addresses.
        entry = (proc / 'syscall').read_text().split(maxsplit=1)[0]
        if entry == 'running':
            sample['syscall_state'] = 'running'
        else:
            number = int(entry)
            sample['syscall_state'] = 'in_syscall' if number >= 0 else 'no_syscall'
            if number >= 0:
                sample['syscall_number'] = number
    with suppress(OSError, ValueError):
        running, runnable_wait, slices = map(int, (proc / 'schedstat').read_text().split())
        sample.update(running_ns=running, runnable_wait_ns=runnable_wait, run_slices=slices)
    pressure = {}
    for resource in ('cpu', 'memory', 'io'):
        with suppress(OSError, ValueError):
            rows = (Path('/proc/pressure') / resource).read_text().splitlines()
            totals = {row.split()[0]: int(row.rsplit('total=', 1)[-1]) for row in rows if 'total=' in row}
            if totals:
                pressure[resource] = totals
    if pressure:
        sample['host_pressure_total_us'] = pressure
    with suppress(OSError, IndexError, ValueError):
        for line in Path('/proc/meminfo').read_text().splitlines():
            field, _, value = line.partition(':')
            if field in ('MemAvailable', 'SwapFree'):
                sample['mem_available_kib' if field == 'MemAvailable' else 'swap_free_kib'] = int(value.split()[0])
    sample['collection_finished_ns'] = time.monotonic_ns()
    return sample


def watchdog_reply(channel, flags=0):
    try:
        return channel.recv(2, flags)
    except (BlockingIOError, ConnectionError):
        return None


def core_answers_stop_probe(channel):
    deadline = time.monotonic() + CORE_STOP_PROBE_TIMEOUT
    try:
        # There can be one outstanding reply from the running-session probe.
        # Two replies guarantee progress after shutdown has begun.
        channel.send(b'P')
        channel.send(b'P')
        replies = 0
        while (remaining := deadline - time.monotonic()) > 0:
            if not select.select([channel], [], [], remaining)[0]:
                break
            if channel.recv(2) == b'A':
                replies += 1
                if replies == 2:
                    return True
    except OSError:
        pass
    return False


def installed_chrome_types(environment, web_types):
    # Only copy capabilities from the package launcher for the isolated browser.
    from configparser import Error as ConfigError
    from desktop_catalog import EntryError, read_entry
    launcher = Path('/opt/google/chrome/google-chrome').resolve()
    for name in ('google-chrome.desktop', 'com.google.Chrome.desktop'):
        try:
            entry = read_entry(name, Path('/usr/share/applications')/name, environment, for_handlers=True)
            if entry and Path(entry.argv(environment)[0]).resolve() == launcher:
                return tuple(mime for mime in entry.mime_types
                             if mime not in web_types and not mime.startswith('x-scheme-handler/'))
        except (OSError, ConfigError, EntryError, UnicodeError):
            continue
    return ()


def configure_gtk_decorations(env, defaults):
    """Provide per-session defaults without writing to GTK or dconf profiles."""
    from appearance_preferences import GTK_BUTTON_LAYOUT

    for version in ('gtk-3.0', 'gtk-4.0'):
        folder = defaults / version
        folder.mkdir(mode=0o700)
        (folder / 'settings.ini').write_text(
            f'[Settings]\ngtk-decoration-layout={GTK_BUTTON_LAYOUT}\ngtk-theme-name=Luma\n')
    # On Wayland, GTK obtains these defaults from GSettings ahead of settings.ini.
    # Keep the distribution's overrides and the user's explicit settings.
    compiler = shutil.which('glib-compile-schemas') or '/usr/lib/x86_64-linux-gnu/glib-2.0/glib-compile-schemas'
    system = Path('/usr/share/glib-2.0/schemas')
    names = ('org.gnome.desktop.enums.xml', 'org.gnome.desktop.interface.gschema.xml',
             'org.gnome.desktop.wm.preferences.gschema.xml')
    if os.access(compiler, os.X_OK) and all((system / name).is_file() for name in names):
        schemas = defaults / 'glib-2.0/schemas'
        schemas.mkdir(parents=True)
        for name in names:
            (schemas / name).symlink_to(system / name)
        for override in system.glob('*.gschema.override'):
            if override.name != 'zz-luma-session.gschema.override':
                (schemas / override.name).symlink_to(override)
        (schemas / 'zz-luma-session.gschema.override').write_text(
            f"[org.gnome.desktop.wm.preferences]\nbutton-layout='{GTK_BUTTON_LAYOUT}'\n"
            "[org.gnome.desktop.interface]\ngtk-theme='Luma'\n")
        try:
            subprocess.run([compiler, str(schemas)], check=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            print(f'GTK desktop defaults unavailable: {error}', file=sys.stderr)
    env['XDG_DATA_DIRS'] = os.pathsep.join((
        str(defaults), str(GTK_THEME_DIR), env.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share'))


def private_x11_keyboard_profile(environment, lease, server):
    """Inspect only this launcher's new Xvfb; never enumerate a shared display.

    The environment selection is a trusted launcher convention, not a security
    credential. This profile supports the one recorded XTest key source. Any
    other raw source or later hierarchy change permanently fences core keyboard
    input until a new private session; it does not aggregate physical keyboards.
    """
    display = environment['DISPLAY']
    if (lease.fd is None or not 100 <= lease.number < 200
            or display != f':{lease.number}' or server.poll() is not None):
        raise RuntimeError('Private host keyboard profile requires the owned live Xvfb')
    socket = Path(f'/tmp/.X11-unix/X{lease.number}')
    info = socket.stat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or int(Path(f'/tmp/.X{lease.number}-lock').read_text().strip()) != server.pid):
        raise RuntimeError('Private Xvfb socket or lock identity changed')

    class ClassInfo(C.Structure):
        _fields_ = [('type', C.c_int), ('sourceid', C.c_int)]

    class DeviceInfo(C.Structure):
        _fields_ = [('deviceid', C.c_int), ('name', C.c_char_p), ('use', C.c_int),
                    ('attachment', C.c_int), ('enabled', C.c_int), ('num_classes', C.c_int),
                    ('classes', C.POINTER(C.POINTER(ClassInfo)))]

    x11 = C.CDLL('libX11.so.6')
    xi = C.CDLL('libXi.so.6')
    x11.XOpenDisplay.argtypes = [C.c_char_p]
    x11.XOpenDisplay.restype = C.c_void_p
    x11.XCloseDisplay.argtypes = [C.c_void_p]
    x11.XCloseDisplay.restype = C.c_int
    xi.XIQueryVersion.argtypes = [C.c_void_p, C.POINTER(C.c_int), C.POINTER(C.c_int)]
    xi.XIQueryVersion.restype = C.c_int
    xi.XIQueryDevice.argtypes = [C.c_void_p, C.c_int, C.POINTER(C.c_int)]
    xi.XIQueryDevice.restype = C.POINTER(DeviceInfo)
    xi.XIFreeDeviceInfo.argtypes = [C.POINTER(DeviceInfo)]
    xi.XIFreeDeviceInfo.restype = None
    previous_authority = os.environ.get('XAUTHORITY')
    os.environ['XAUTHORITY'] = environment['XAUTHORITY']
    try:
        connection = x11.XOpenDisplay(display.encode())
    finally:
        if previous_authority is None:
            os.environ.pop('XAUTHORITY', None)
        else:
            os.environ['XAUTHORITY'] = previous_authority
    if not connection:
        raise RuntimeError('Cannot inspect the owned Xvfb XInput devices')
    devices = []
    try:
        major, minor = C.c_int(2), C.c_int(0)
        if xi.XIQueryVersion(connection, C.byref(major), C.byref(minor)) != 0 or major.value < 2:
            raise RuntimeError('Private host keyboard profile requires XInput 2')
        count = C.c_int()
        device_info = xi.XIQueryDevice(connection, 0, C.byref(count))  # XIAllDevices
        if not device_info:
            raise RuntimeError('Cannot query the private XInput device inventory')
        try:
            if not 1 <= count.value <= 64:
                raise RuntimeError('Unexpected private XInput device inventory size')
            for index in range(count.value):
                item = device_info[index]
                if not 0 <= item.num_classes <= 32:
                    raise RuntimeError('Unexpected private XInput device class count')
                classes = []
                for class_index in range(item.num_classes):
                    cls = item.classes[class_index].contents
                    classes.append({'type': cls.type, 'source_id': cls.sourceid})
                devices.append({'id': item.deviceid, 'name': (item.name or b'').decode('utf-8', 'strict'),
                                'use': item.use, 'attachment': item.attachment,
                                'enabled': bool(item.enabled), 'classes': classes})
        finally:
            xi.XIFreeDeviceInfo(device_info)
    finally:
        x11.XCloseDisplay(connection)

    xtest = [d for d in devices if d['name'] == 'Virtual core XTEST keyboard'
             and d['use'] == 4 and d['enabled']]  # XISlaveKeyboard
    masters = [d for d in devices if d['use'] == 2 and d['enabled']]  # XIMasterKeyboard
    supported = (len(xtest) == 1 and len(masters) == 1
                 and masters[0]['name'] == 'Virtual core keyboard'
                 and xtest[0]['attachment'] == masters[0]['id']
                 and 2 <= xtest[0]['id'] <= 65535
                 and len({d['id'] for d in devices}) == len(devices)
                 and any(c['type'] == 0 for c in xtest[0]['classes']))
    # Xvfb also creates an idle Xvfb keyboard. Keep it explicit in the profile;
    # a raw event from it is unsupported and permanently invalidates recovery.
    keyboard_sources = [d for d in devices if d['enabled'] and d['use'] != 2
                        and any(c['type'] == 0 for c in d['classes'])]
    supported = supported and all(d['use'] == 4 and d['attachment'] == masters[0]['id']
                                 and d['name'] in ('Virtual core XTEST keyboard', 'Xvfb keyboard')
                                 for d in keyboard_sources)
    current = socket.stat()
    if (server.poll() is not None
            or (current.st_dev, current.st_ino, current.st_uid) != (info.st_dev, info.st_ino, info.st_uid)):
        raise RuntimeError('Private Xvfb changed while inspecting input devices')
    return {'schema': 1, 'profile': 'owned-xvfb-single-xtest-v1',
            'status': 'enabled' if supported else 'unsupported_inventory',
            'expected_source': xtest[0]['id'] if supported else None,
            'display': display, 'xvfb_pid': server.pid,
            'xvfb_start_ticks': Path(f'/proc/{server.pid}/stat').read_text().split(') ', 1)[1].split()[19],
            'socket': {'path': str(socket), 'device': info.st_dev, 'inode': info.st_ino, 'uid': info.st_uid},
            'xinput_version': [major.value, minor.value], 'devices': devices,
            'source_kind': 'XTest server input; not physical human provenance',
            'on_invalidation': 'permanent core keyboard fence until new private session'}


def run_input_setup(option, name, run, environment, timeout, *arguments, check_stop):
    log = run / f'{name}.log'
    if timeout <= 0:
        raise TimeoutError(f'{name} could not start before its deadline')
    check_stop()
    deadline = time.monotonic() + timeout
    with log.open('wb') as output, subprocess.Popen(
        ['/usr/bin/python3', 'remote/input_state.py', option, *arguments],
        env=environment, cwd=ROOT, stdout=output, stderr=subprocess.STDOUT,
        start_new_session=True,
    ) as job:
        try:
            while True:
                check_stop()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(job.args, timeout)
                try:
                    status = job.wait(timeout=min(remaining, .2))
                    break
                except subprocess.TimeoutExpired:
                    pass
        except BaseException as error:
            # The helper can be waiting on setxkbmap or xmodmap. Cancel the
            # entire owned process group even when startup is interrupted.
            if job.poll() is None:
                try:
                    os.killpg(job.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if isinstance(error, subprocess.TimeoutExpired):
                raise TimeoutError(f'{name} did not complete before its deadline; see {log}') from error
            raise
    if status:
        raise RuntimeError(f'{name} exited with status {status}; see {log}')


def session_options():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--audio-socket", type=Path, help="use this PulseAudio-compatible Unix socket for this session")
    parser.add_argument("--power-profiles-socket", type=Path,
                        help="send this session's power profile controls to a specified D-Bus Unix socket")
    parser.add_argument("--bluetooth-socket", type=Path,
                        help="use a specified D-Bus Unix socket for this session's Bluetooth controls")
    parser.add_argument("--network-manager-socket", type=Path,
                        help="use a specified D-Bus Unix socket for this session's network controls")
    parser.add_argument("--profile", choices=("debug", "release"), default="debug")
    parser.add_argument("--session-profile", type=Path, help="reuse a private desktop settings, data and state directory")
    parser.add_argument("--keyboard-layout", help="use an XKB layout such as us, de or fr for this session")
    parser.add_argument("--keyboard-variant", help="select a variant of --keyboard-layout, such as dvorak")
    parser.add_argument("--recover-core", action="store_true",
                        help="restart after a compositor, private display or session bus failure with the same profile")
    locking = parser.add_mutually_exclusive_group()
    locking.add_argument("--with-lock-screen", action="store_true",
                         help="enable Super+L using the built-in PAM lock screen")
    locking.add_argument("--session-locker", type=Path,
                         help="enable Super+L using this trusted foreground Wayland lock program")
    parser.add_argument("--remote-lock-on-leave", action="store_true",
                        help="lock after the remote controller leaves (requires --with-lock-screen or --session-locker)")
    parser.add_argument("--with-logind-lock", action="store_true",
                        help="accept system lock requests for this process's logind session")
    parser.add_argument("--with-logind-sleep-lock", action="store_true",
                        help="also acquire a logind sleep delay inhibitor for a protected frame")
    parser.add_argument("--with-logind-locked-hint", action="store_true",
                        help="publish LockedHint for a login session managed by Luma")
    parser.add_argument("--logind-lock-socket", type=Path,
                        help="use a private D-Bus Unix socket for logind lock integration")
    parser.add_argument("--restore-apps", action="store_true", help="reopen supported applications saved in the session profile")
    parser.add_argument("--restore-documents", action="store_true",
                        help="remember and reopen local documents opened through Files in the session profile")
    parser.add_argument("--with-demo", action="store_true")
    parser.add_argument("--desktop-preview", action="store_true", help="use first-run desktop visuals and pins in an isolated run without a saved profile")
    widgets = parser.add_mutually_exclusive_group()
    widgets.add_argument("--with-widgets", action="store_true", help="show built-in clock and uptime widgets")
    widgets.add_argument("--widget-manifest", type=Path, help="show widgets declared in a version 1 JSON manifest")
    widgets.add_argument("--with-widget-manager", action="store_true",
                         help="enable profile-managed widget extensions and their Settings page")
    parser.add_argument("--allow-widget-extensions", action="store_true",
                        help="allow explicitly declared programs in the isolated widget sandbox")
    parser.add_argument("--with-gtk", action="store_true")
    parser.add_argument("--gtk3", choices=("system",), help="use the system GTK3 runtime (the default)")
    gtk4_backend = parser.add_mutually_exclusive_group()
    gtk4_backend.add_argument("--with-gtk4", action="store_true", help="start the GTK 4 application menu sample")
    gtk4_backend.add_argument("--with-gtk4-x11", action="store_true", help="start the GTK 4 menu sample on private XWayland")
    parser.add_argument("--with-chromium", action="store_true")
    parser.add_argument("--chromium-executable", type=Path, metavar="PATH",
                        help="add this Chromium executable to Launcher with a private browser profile")
    parser.add_argument("--collaboration-browser", action="store_true",
                        help="enable AT-SPI tab and focus inspection for the remote session browser")
    parser.add_argument("--agent-browser", type=Path, metavar="PATH",
                        help="opt in to a separate managed browser for authorized collaboration")
    parser.add_argument('--agent-documents', action='store_true',
                        help='enable bounded text and file list reads for the current controller')
    parser.add_argument("--with-xwayland", action="store_true", help="enable X11 applications without starting a probe")
    parser.add_argument("--with-x11", action="store_true", help="enable XWayland and open the GTK X11 test client")
    qt_menus = parser.add_mutually_exclusive_group()
    qt_menus.add_argument("--with-qt-appmenu", action="store_true", default=None,
                          help="enable Qt global menu export on this session bus")
    qt_menus.add_argument("--without-qt-appmenu", dest="with_qt_appmenu", action="store_false",
                          help="keep Qt menus local for this session")
    parser.add_argument("--with-ime", action="store_true", help="enable Fcitx for this session")
    parser.add_argument("--terminal-backend", choices=("foot", "vte"),
                        help="select the client behind Luma Terminal")
    parser.add_argument("--stock-ime", action="store_true", help="use original Debian Fcitx modules with --with-ime")
    parser.add_argument("--ime-backports", action="store_true", help="use the locked Debian Backports Fcitx with --with-ime")
    reader_options = parser.add_mutually_exclusive_group()
    reader_options.add_argument("--with-orca", action="store_true",
                                help="start the prepared Debian screen reader with the session")
    reader_options.add_argument("--with-orca-runtime", type=Path, metavar="DIR",
                                help="start Orca and its speech service from the supplied runtime")
    reader_options.add_argument("--orca-runtime", type=Path, metavar="DIR",
                                help="offer the supplied Orca runtime in System Settings")
    parser.add_argument("--with-x11-ime", action="store_true",
                        help="also enable Fcitx input for applications on the private XWayland display")
    parser.add_argument("--with-screen-keyboard", action="store_true")
    parser.add_argument("--with-portal", action="store_true", help="start the Luma backends with the locked upstream frontend")
    upstream_portal = parser.add_mutually_exclusive_group()
    upstream_portal.add_argument("--with-upstream-portal", action="store_true",
                                 help="use the locked upstream 1.18.4 frontend")
    upstream_portal.add_argument("--upstream-portal-version", choices=("1.22.1",),
                                 help="use the selected newer upstream Portal in this session")
    parser.add_argument("--with-screen-text", action="store_true",
                        help="enable local OCR of a user-approved screen selection; implies --with-portal")
    parser.add_argument("--with-screen-cast", action="store_true",
                        help="enable approved single-display sharing with the standard ScreenCast portal")
    parser.add_argument("--with-context-assistant", action="store_true",
                        help="register the offline Context Assistant in the Launcher")
    parser.add_argument("--with-usage-time", action="store_true",
                        help="enable the opt-in foreground usage page in System Settings")
    parser.add_argument("--with-continuity", action="store_true",
                        help="register Luma Transfer for paired device exchange")
    parser.add_argument("--with-document-portal", action="store_true", help="Include real FUSE document export in a private user/mount namespace; implies --with-portal; use run-session.sh")
    parser.add_argument("--with-flatpak-document-portal", action="store_true",
                        help="enable the document portal at the standard private Flatpak runtime path")
    parser.add_argument("--max-output-size", choices=("1280x800", "3200x2400"),
                        help="reserve a native validation host extent; default: 1280x800")
    remote_mode = parser.add_mutually_exclusive_group()
    remote_mode.add_argument("--with-remote", action="store_true")
    parser.add_argument("--low-bandwidth", action="store_true",
                        help="start --direct-desktop with HD off")
    remote_mode.add_argument("--direct-desktop", action="store_true",
                             help="start the interactive headless browser desktop, optionally with --session-profile")
    parser.add_argument("--remote-port", type=int,
                        help="keep this loopback port across remote gateway restarts")
    add_idle_options(parser)
    parser.add_argument("--remote-password-file", type=Path,
                        help="allow viewer login with a verifier from ./luma password set")
    parser.add_argument("--remote-https-origin", type=https_origin,
                        help="allow this exact HTTPS origin through a reverse proxy")
    remote_size = parser.add_mutually_exclusive_group()
    remote_size.add_argument("--remote-follow-window", action="store_true",
                             help="follow the browser window by default (the single-display default)")
    remote_size.add_argument("--remote-fixed-size", dest="remote_follow_window", action="store_false",
                             help="use a fixed desktop size by default in the remote viewer")
    parser.set_defaults(remote_follow_window=None)
    add_transfer_options(parser, session=True)
    parser.add_argument("--with-remote-audio", action="store_true",
                        help="route desktop sound to the active browser from a private audio server")
    parser.add_argument("--with-remote-microphone", action="store_true",
                        help="expose a private microphone source for opt-in browser capture")
    parser.add_argument("--remote-video-address",
                        help="enable direct video on an explicitly selected local private IPv4 address")
    parser.add_argument("--remote-video-client-address",
                        help="allow direct video to this private IPv4 address on the browser's machine")
    parser.add_argument("--remote-video-turn-config", type=Path,
                        help="use the private TURN configuration file for relayed video")
    parser.add_argument("--headless", action="store_true",
                        help="render the desktop offscreen with surfaceless EGL, without a host display")
    parser.add_argument("--recover-exporter", action="store_true",
                        help="replace an exited Headless capture process up to twice per Core generation")
    remote_mode.add_argument("--host-wayland", type=Path,
                             help="nest the session on this Wayland socket with native touchpad gestures")
    remote_mode.add_argument("--remote-input-source",
                             help="test-only 32-hex source with a parent supervisor, without exporter/gateway")
    parser.add_argument("--remote-exporter-build", type=Path,
                        help="use an explicitly selected historical exporter build")
    parser.add_argument("--remote-stock-capture", action="store_true",
                        help="explicitly select the default Debian capture with Luma input")
    parser.add_argument("--qt-wayland", choices=("luma", "upstream"), default="luma",
                        help="use upstream only to reproduce the Qt input-order regression")
    parser.add_argument("--with-virtual-dual-output", action="store_true",
                        help="split the host window into two side-by-side Wayland outputs")
    parser.add_argument("--virtual-secondary-scale", type=float, choices=(1.0, 1.25, 1.5, 2.0),
                        help="fix the right virtual output scale (default: 1 native, browser scale remote)")
    return parser, parser.parse_args()


def output_directory(args):
    return (args.output_dir or ROOT / ".local" / "runs" /
            f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}").resolve()


def check_profile_location(parser, args, run):
    if args.session_profile:
        profile_path = args.session_profile.expanduser().resolve()
        if run.is_relative_to(profile_path) or profile_path.is_relative_to(run):
            parser.error('--session-profile and --output-dir must be separate directories')


def verifier_exporter_log(verifier_pid):
    """Accept only the paired probe's anonymous log, never a path or a terminal."""
    value = os.environ.pop('LUMA_VERIFIER_EXPORTER_FD', None)
    if value is None:
        return None
    fd = int(value)
    if (fd <= 2 or not verifier_pid or verifier_pid != os.getppid()
            or os.environ.get('LUMA_TRACE_DELIVERY') != '1'
            or os.readlink(f'/proc/self/fd/{fd}') != '/memfd:luma-exporter-trace (deleted)'):
        raise ValueError('Expected the verifier to supply an anonymous exporter trace')
    os.set_inheritable(fd, False)
    return os.fdopen(fd, 'wb')


def main():
    # Direct verification runs use exec through run-session.sh. A verifier
    # killed before its finally block leaves the session reparented.
    parser, args = session_options()
    args.verifier_pid = int(os.environ.pop("LUMA_VERIFIER_PID", "0"))
    args.exporter_log = verifier_exporter_log(args.verifier_pid)
    if args.low_bandwidth and not args.direct_desktop:
        parser.error("--low-bandwidth requires --direct-desktop")
    if args.direct_desktop:
        args.headless = args.with_remote = True
        # Never reseed an existing profile with preview defaults.
        if args.session_profile is None:
            args.desktop_preview = True
    if not args.with_remote and (args.idle_timeout is not None or args.idle_warning is not None):
        parser.error('--remote-idle-timeout and --remote-idle-warning require --with-remote or --direct-desktop')
    args.gateway_idle_flags = idle_flags(parser, args, to_gateway=True)
    if args.remote_lock_on_leave:
        if not args.with_remote:
            parser.error("--remote-lock-on-leave requires --with-remote or --direct-desktop")
        if not args.with_lock_screen and args.session_locker is None:
            parser.error("--remote-lock-on-leave requires --with-lock-screen or --session-locker PATH")
    if args.recover_exporter and not (args.headless and args.with_remote):
        parser.error("--recover-exporter requires a supervised Headless remote desktop")
    if args.desktop_preview and args.session_profile:
        parser.error("--desktop-preview cannot be combined with --session-profile")
    if args.collaboration_browser and (not args.with_remote or args.chromium_executable is None):
        parser.error("--collaboration-browser requires a remote desktop and --chromium-executable")
    if args.agent_documents and not args.with_remote:
        parser.error('--agent-documents requires a remote desktop')
    if args.agent_browser:
        args.agent_browser = args.agent_browser.expanduser().resolve()
        if (not args.with_remote or not args.agent_browser.is_file()
                or not os.access(args.agent_browser, os.X_OK) or not (ROOT/'.local/venv/bin/python').is_file()):
            parser.error("--agent-browser requires a remote desktop, Playwright and an executable Chromium")
    if args.chromium_executable is not None:
        try:
            browser = args.chromium_executable.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            parser.error("--chromium-executable requires an executable file")
        if not browser.is_file() or not os.access(browser, os.X_OK):
            parser.error("--chromium-executable requires an executable file")
        args.chromium_executable = browser
    if args.keyboard_variant is not None and args.keyboard_layout is None:
        parser.error('--keyboard-variant requires --keyboard-layout')
    for option, value in (('--keyboard-layout', args.keyboard_layout), ('--keyboard-variant', args.keyboard_variant)):
        if value is not None and not keyboard_profile.KEYBOARD_NAME.fullmatch(value):
            parser.error(f'{option} expects one XKB name')
    if args.headless and (args.host_wayland is not None or args.remote_stock_capture
                          or args.remote_exporter_build is not None or args.remote_video_address):
        parser.error('--headless cannot use a host Wayland window, X11 capture or X11 video')
    if not args.recover_core:
        return launch_generation(parser, args)
    if args.session_profile is None:
        parser.error('--recover-core requires --session-profile')
    if args.remote_input_source:
        parser.error('--recover-core requires a session-owned remote gateway to rotate the input source')
    run = output_directory(args)
    check_profile_location(parser, args, run)
    recovery = CoreRecovery(run)
    try:
        return recovery.run(lambda attempt: launch_generation(parser, copy(args), attempt))
    finally:
        if recovery.profile is not None:
            recovery.profile.close()


def launch_generation(parser, args, core_recovery=None):
    interactive = args.direct_desktop or (args.desktop_preview and args.headless)
    use_xvfb = args.host_wayland is None and not args.headless
    if args.terminal_backend is None:
        try:
            manifest = ROOT/'bundle.json'
            backend = (json.loads(manifest.read_text()).get('terminal', {}).get('backend')
                       if manifest.is_file() else default_terminal_backend())
            args.terminal_backend = backend or 'foot'
        except (OSError, ValueError) as error:
            parser.error(str(error))
    if args.terminal_backend == 'vte':
        try:
            verify_vte_terminal()
        except (OSError, ValueError) as error:
            parser.error(str(error))
    if args.with_ime and not (args.stock_ime or args.ime_backports):
        try:
            manifest = ROOT / 'bundle.json'
            runtime = (json.loads(manifest.read_text()).get('ime', {}).get('runtime')
                       if manifest.is_file() else default_ime_runtime())
        except (OSError, ValueError) as error:
            parser.error(str(error))
        args.stock_ime = runtime in ('system', 'backports')
        args.ime_backports = runtime == 'backports'
    if args.ime_backports:
        if not args.with_ime:
            parser.error('--ime-backports requires --with-ime')
        args.stock_ime = True
    if args.stock_ime and not args.with_ime:
        parser.error('--stock-ime requires --with-ime')
    if args.with_x11_ime and (not args.with_ime or not (args.with_xwayland or args.with_x11 or args.with_gtk4_x11)):
        parser.error('--with-x11-ime requires --with-ime and XWayland (--with-xwayland, --with-x11 or --with-gtk4-x11)')
    reader_runtime = None
    reader_path = args.with_orca_runtime or args.orca_runtime
    stock_orca = ROOT/ORCA_RUNTIME
    use_stock_orca = args.with_orca or (reader_path is None and use_xvfb
                                      and os.path.lexists(stock_orca))
    if use_stock_orca:
        if not stock_orca.is_dir():
            parser.error('The Debian Orca runtime is not prepared; run scripts/bootstrap-orca.sh')
        reader_path = stock_orca
    if reader_path is not None:
        if not use_xvfb:
            parser.error('Orca requires the private X11 display backend')
        try:
            if use_stock_orca:
                verify_stock_orca(ROOT)
            reader_runtime = OrcaRuntime(reader_path)
        except (OSError, ValueError) as error:
            parser.error(f'Orca runtime: {error}')
    widget_rows = DEFAULT_WIDGETS if args.with_widgets else None
    widget_sandbox = None
    if args.allow_widget_extensions and args.widget_manifest is None:
        parser.error('--allow-widget-extensions requires --widget-manifest')
    if args.widget_manifest is not None:
        try:
            widget_rows = load_widgets(args.widget_manifest.expanduser(), allow_extensions=args.allow_widget_extensions)
        except (OSError, ValueError, RuntimeError) as error:
            parser.error(f'--widget-manifest: {error}')
    if args.with_widget_manager or any(row['type'] == 'extension' for row in widget_rows or []):
        from widget_sandbox import checked_tool
        try:
            widget_sandbox = checked_tool()
        except (OSError, ValueError) as error:
            parser.error(f'Prepare the pinned widget sandbox with scripts/portal_sandbox.py ({error})')
    if args.remote_follow_window is not None and not args.with_remote:
        option = '--remote-follow-window' if args.remote_follow_window else '--remote-fixed-size'
        parser.error(f'{option} requires --with-remote')
    follow_remote_window = (args.remote_follow_window if args.remote_follow_window is not None
                            else not args.with_virtual_dual_output)
    if args.remote_port is not None:
        if not args.with_remote:
            parser.error("--remote-port requires --with-remote")
        if not 1 <= args.remote_port <= 65535:
            parser.error("--remote-port must be between 1 and 65535")
    if args.remote_password_file is not None:
        from remote_password import read_record
        if not args.with_remote:
            parser.error('--remote-password-file requires --with-remote or --direct-desktop')
        args.remote_password_file = args.remote_password_file.expanduser().absolute()
        try:
            read_record(args.remote_password_file)
        except (ValueError, OSError):
            parser.error('Invalid or missing private access password. Run ./luma password set first')
    if args.remote_https_origin and not args.with_remote:
        parser.error("--remote-https-origin requires --with-remote")
    transfers = transfer_flags(args)
    if transfers and not args.with_remote:
        parser.error(f"{transfer_flags(args, session=True)[0]} requires --with-remote or --direct-desktop")
    if (args.with_remote_audio or args.with_remote_microphone) and (not args.with_remote or args.audio_socket):
        parser.error("remote audio and microphone require --with-remote and own their audio server")
    if args.remote_video_address and not args.with_remote:
        parser.error("--remote-video-address requires --with-remote")
    if args.remote_video_client_address is not None and not args.remote_video_address:
        parser.error("--remote-video-client-address requires --remote-video-address")
    if args.remote_video_turn_config is not None:
        if not args.remote_video_address or args.remote_video_client_address is not None:
            parser.error("--remote-video-turn-config requires --remote-video-address and excludes --remote-video-client-address")
        args.remote_video_turn_config = args.remote_video_turn_config.expanduser().absolute()
    if args.host_wayland is not None:
        args.host_wayland = args.host_wayland.expanduser().resolve()
        if not args.host_wayland.is_socket():
            parser.error('--host-wayland requires a Unix socket')
    if args.session_locker is not None:
        args.session_locker = args.session_locker.expanduser().resolve()
        if not args.session_locker.is_file() or not os.access(args.session_locker, os.X_OK):
            parser.error('--session-locker must be an executable file')
    if args.with_lock_screen:
        args.session_locker = ROOT / '.local/session-lock/luma-lock'
        if not os.access(args.session_locker, os.X_OK):
            parser.error('Build the lock screen first with scripts/build.sh')
        checked = subprocess.run([args.session_locker, '--check'], capture_output=True, text=True)
        if checked.returncode:
            parser.error(checked.stderr.strip() or 'The built-in lock screen could not be started')
    if args.with_logind_lock and args.session_locker is None:
        parser.error('--with-logind-lock requires a configured session locker')
    if args.with_logind_sleep_lock and not args.with_logind_lock:
        parser.error('--with-logind-sleep-lock requires --with-logind-lock')
    if args.with_logind_locked_hint and not args.with_logind_lock:
        parser.error('--with-logind-locked-hint requires --with-logind-lock')
    if args.logind_lock_socket is not None:
        if not args.with_logind_lock or not args.logind_lock_socket.is_socket():
            parser.error('--logind-lock-socket requires --with-logind-lock and a Unix socket')
        args.logind_lock_socket = args.logind_lock_socket.resolve()
    with_xwayland = args.with_xwayland or args.with_x11 or args.with_gtk4_x11
    if args.restore_apps and args.session_profile is None:
        parser.error('--restore-apps requires --session-profile')
    if args.restore_documents and args.session_profile is None:
        parser.error('--restore-documents requires --session-profile')
    if args.with_continuity:
        if args.session_profile is None:
            parser.error('--with-continuity requires --session-profile')
        if not all(os.access(f'/usr/bin/{command}', os.X_OK) for command in ('gpg', 'gpgconf')):
            parser.error('--with-continuity requires GnuPG')
    if args.with_screen_text:
        from ocr_runtime import verify as verify_ocr
        try:
            verify_ocr()
        except (OSError, ValueError) as error:
            parser.error(f'Prepare the screen OCR runtime with scripts/bootstrap-ocr.sh ({error})')
        args.with_portal = True
    cast_runtime = None
    if args.with_screen_cast:
        from screencast_runtime import verify as verify_screencast
        try:
            cast_runtime = verify_screencast()
        except (OSError, ValueError, RuntimeError) as error:
            parser.error(f'Prepare ScreenCast with python3 scripts/screencast_runtime.py ({error})')
        args.with_portal = True
    if args.with_flatpak_document_portal:
        args.with_document_portal = True
    if args.with_document_portal:
        from portal_documents import namespace as document_namespace
        document_namespace()
        args.with_portal=True
    if args.with_portal or args.with_upstream_portal or args.upstream_portal_version:
        from portal_frontend import bundled_version, default_version

        staged_portal = bundled_version()
        if staged_portal:
            if args.with_upstream_portal:
                parser.error(f'This bundle contains Portal {staged_portal}; use --with-portal to select it')
            if args.upstream_portal_version not in (None, staged_portal):
                parser.error(f'This bundle contains Portal {staged_portal}')
            args.upstream_portal_version = staged_portal
        elif not args.with_upstream_portal and not args.upstream_portal_version:
            args.upstream_portal_version = default_version()
    modern_portal = None
    if args.upstream_portal_version:
        from portal_upstream_runtime import verify as verify_modern_portal

        try:
            modern_portal = verify_modern_portal()
        except (OSError, ValueError, RuntimeError) as error:
            parser.error(str(error))
        args.with_upstream_portal = True
    if args.with_upstream_portal:
        args.with_portal = True
    if args.remote_input_source is not None and not re.fullmatch(r'[0-9a-fA-F]{32}', args.remote_input_source):
        parser.error('--remote-input-source must be exactly 32 hexadecimal characters')
    if args.remote_exporter_build is not None and not args.with_remote:
        parser.error('--remote-exporter-build requires --with-remote')
    if args.remote_stock_capture and (not args.with_remote or args.remote_exporter_build is not None):
        parser.error('--remote-stock-capture requires --with-remote with the Debian capture runtime')
    args.remote_stock_capture = args.with_remote and not args.headless and args.remote_exporter_build is None
    if args.max_output_size is not None and args.with_remote:
        parser.error('--max-output-size is for native validation; --with-remote reserves 3200x2400')
    if args.with_virtual_dual_output and args.remote_input_source:
        parser.error('--with-virtual-dual-output requires the browser gateway for remote sessions')
    if args.virtual_secondary_scale is not None and not args.with_virtual_dual_output:
        parser.error('--virtual-secondary-scale requires --with-virtual-dual-output')
    compositor_binary = ROOT / 'target' / args.profile / 'luma-compositor'
    if not compositor_binary.is_file():
        parser.error('Build the selected compositor first with scripts/build.sh'
                     + (' --release' if args.profile == 'release' else ''))
    try:
        fcitx_gtk_modules = load_fcitx_gtk_modules() if args.with_x11_ime and not args.stock_ime else None
    except (OSError, ValueError) as error:
        parser.error(f'Prepare the Fcitx GTK modules with scripts/bootstrap-compat.sh ({error})')
    qt_base_environment, qt_build = prepare_qt(os.environ, args.qt_wayland)
    # Upstream remains available for application diagnostics. The product
    # Shell always needs the pinned receipt ABI, even in those sessions.
    shell_qt_environment, shell_qt_build = ((qt_base_environment, qt_build)
        if args.qt_wayland == 'luma' else prepare_qt(os.environ, 'luma'))
    exporter_build = None
    if args.with_remote:
        for required in ('usr/share/novnc/core/rfb.js',
                         'usr/lib/python3/dist-packages/websockify/__init__.py'):
            if not (ROOT / '.local/remote' / required).is_file():
                raise RuntimeError('Run scripts/bootstrap-remote.sh before --with-remote')
        exporter_build = (HeadlessCapture() if args.headless else StockCapture() if args.remote_stock_capture
                          else ExporterBuild(args.remote_exporter_build))
    ime_versions = {}
    stock_gtk4 = None
    ime_backports_root = None
    qt5_plugins = None
    if args.with_ime:
        expected = dict(line.split('\t') for line in (ROOT / 'dependencies/ime-host-packages.tsv').read_text().splitlines())
        installed = subprocess.check_output(['dpkg-query', '-W', '-f=${Package}\t${Version}\n', *expected], text=True)
        ime_versions = dict(line.split('\t') for line in installed.splitlines())
        if ime_versions != expected:
            raise RuntimeError('Host Fcitx/Pinyin packages differ from dependencies/ime-host-packages.tsv')
        if args.stock_ime:
            from stock_ime_runtime import BACKPORTS, gtk4_path, verify_backports, verify_host

            try:
                verify_host(x11=args.with_x11_ime)
                if args.ime_backports:
                    ime_backports_root = ROOT / BACKPORTS
                    if not ime_backports_root.is_dir():
                        raise ValueError('Run scripts/bootstrap-fcitx-backports.sh before --with-ime')
                    verify_backports(ime_backports_root)
                    from fcitx_qt5 import load as load_qt5_plugins
                    qt5_plugins = load_qt5_plugins()
                    if args.with_x11_ime:
                        from fcitx_xim import load
                        load()
                if args.with_x11_ime:
                    stock_gtk4 = gtk4_path()
            except (OSError, ValueError) as error:
                parser.error(f'Prepare the original Debian Fcitx runtime ({error})')
    run = core_recovery.directory if core_recovery else output_directory(args)
    check_profile_location(parser, args, run)
    run.mkdir(parents=True, exist_ok=False, mode=0o700)
    # AF_UNIX paths are limited to 108 bytes on Linux; deep workspaces cannot
    # safely contain the Wayland socket. mkdtemp creates a private 0700 directory.
    temporary = tempfile.gettempdir()
    if len(os.fsencode(temporary)) > 48:
        temporary = '/tmp'
    runtime = Path(tempfile.mkdtemp(prefix=f"luma-{os.getuid()}-", dir=temporary))
    xdg_runtime = runtime
    if args.with_flatpak_document_portal:
        from portal_documents import flatpak_runtime

        try:
            xdg_runtime = flatpak_runtime(runtime)
        except (OSError, RuntimeError) as error:
            runtime.rmdir()
            parser.error(str(error))
    cast_directory = runtime/'screencast'
    if cast_runtime is not None:
        cast_directory.mkdir(mode=0o700)
    env = os.environ.copy()
    # Capture the same proxy defaults before the private D-Bus and the
    # application worker take their separate snapshots of this session.
    env.update(proxy_environment(os.environ))
    env['LUMA_TERMINAL_BACKEND'] = args.terminal_backend
    env.pop('LUMA_SHELL_INPUT_RECEIPTS', None)
    env.pop('LUMA_REMOTE_FILE_ROOT', None)
    env.pop('LUMA_QT_GUI_LIBRARY', None)
    env.pop('LUMA_QT_GUI_LIBRARY_SHA256', None)
    env.pop('LUMA_GUI_NOTIFY_SHA256', None)
    env.pop('LUMA_QT_XDG_SHELL_PLUGIN', None)
    env.pop('LUMA_QT_XDG_SHELL_PLUGIN_SHA256', None)
    env.pop('LUMA_HEADLESS', None)
    env.pop('LUMA_HEADLESS_FRAME_FD', None)
    env.pop('LUMA_HEADLESS_RECOVERY_FD', None)
    env.pop('LUMA_HEADLESS_CURSOR', None)
    env.pop(HOST_KEYBOARD_SOURCE, None)
    env.pop(WORKER_PID, None)
    env.pop(WORKER_CAPABILITY, None)
    env.pop('LUMA_CORE_HEALTH_FD', None)
    env.pop('LUMA_SHELL_HEALTH_FD', None)
    env.pop(VERIFIED_FONTS_FD_ENV, None)
    env.pop(FILES_FONTS_ENV, None)
    env.pop('LUMA_SESSION_LOCKER', None)
    env.pop('LUMA_REMOTE_LOCK_ON_LEAVE', None)
    env.pop('LUMA_BUILTIN_LOCKER_WATCHDOG', None)
    env.pop('LUMA_RECOVERY_START_LOCKED', None)
    env.pop('LUMA_LOCK_ACCESSIBILITY_HELPER', None)
    env.pop('LUMA_LOCK_ACCESSIBILITY_BUS', None)
    env.pop('LUMA_LOGIND_LOCK_FD', None)
    env.pop('LUMA_SCREENSHOT_FD', None)
    env.pop('LUMA_SCREENCAST_FD', None)
    env.pop('LUMA_SCREENCAST_REQUIRE_INDICATOR', None)
    env.pop('LUMA_WORKSPACE_LAYOUT_PATH', None)
    env.pop('LUMA_SCREEN_KEYBOARD', None)
    env.pop('LUMA_REMOTE_CLIPBOARD', None)
    env.pop('LUMA_WINDOW_PLACEMENT_PATH', None)
    env.pop('LUMA_DISPLAY_PROFILE_DIR', None)
    env['LUMA_THEME_STATE_DIR'] = str(run / 'appearance')
    # Resolve once for this session, including future Shell/worker restarts.
    # Font registration remains local to Luma Qt applications.
    env['LUMA_FONT_PROFILE'] = str(FONT_PROFILE.resolve())
    env.update(XDG_RUNTIME_DIR=str(xdg_runtime), XDG_CONFIG_HOME=str(run / "config"),
               XDG_CACHE_HOME=str(run / "cache"), XDG_DATA_HOME=str(run / "data"), XDG_STATE_HOME=str(run / "state"),
               LIBGL_ALWAYS_SOFTWARE="1", WINIT_UNIX_BACKEND="x11",
               QT_QUICK_BACKEND="software", QT_QPA_PLATFORM="wayland",
               QT_WAYLAND_DISABLE_WINDOWDECORATION="1", RUST_LOG="info")
    env.update(XDG_SESSION_TYPE="wayland", XDG_CURRENT_DESKTOP="Luma")
    if reader_runtime:
        env['QT_LINUX_ACCESSIBILITY_ALWAYS_ON'] = '1'
    for name in ("GTK_IM_MODULE", "QT_IM_MODULE", "XMODIFIERS", "IBUS_ADDRESS"):
        env.pop(name, None)
    if args.headless:
        env.pop("WINIT_UNIX_BACKEND", None)
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("WAYLAND_SOCKET", None)
    env.pop("DISPLAY", None)
    env.pop("XAUTHORITY", None)
    env.pop("XDG_ACTIVATION_TOKEN", None)
    env.pop("DESKTOP_STARTUP_ID", None)
    env.pop("SESSION_MANAGER", None)
    env.pop("LUMA_NOTIFICATION_FD", None)
    env.pop("LUMA_AUDIO_SERVER", None)
    env.pop("LUMA_POWER_PROFILES_ADDRESS", None)
    env.pop("LUMA_BLUETOOTH_ADDRESS", None)
    env.pop("LUMA_NETWORK_MANAGER_ADDRESS", None)
    env.pop("LUMA_XWAYLAND_XIM", None)
    audio_server = f'unix:{args.audio_socket.absolute()}' if args.audio_socket else None
    if audio_server:
        env['PULSE_SERVER'] = audio_server
    # Native sessions must not consume F22 or F24 as private remote control markers.
    env.pop("LUMA_REMOTE_CANCEL_KEY", None)
    env.pop("LUMA_REMOTE_INPUT_SOURCE", None)
    env.pop("LUMA_REMOTE_INPUT_SUPERVISED", None)
    env.pop("LUMA_REMOTE_LAYOUT_CHANGES", None)
    source_epoch = secrets.token_hex(16) if args.with_remote else args.remote_input_source
    if source_epoch is not None:
        env['LUMA_REMOTE_INPUT_SOURCE'] = source_epoch
        env['LUMA_REMOTE_INPUT_SUPERVISED'] = '1'
    # Start our session bus after the profile and application display are known.
    for name in ('DBUS_SESSION_BUS_ADDRESS', 'DBUS_SESSION_BUS_PID', 'DBUS_SESSION_BUS_WINDOWID',
                 'DBUS_STARTER_ADDRESS', 'DBUS_STARTER_BUS_TYPE', 'AT_SPI_BUS_ADDRESS'):
        env.pop(name, None)
    children = []
    supervisor = None
    supervisor_metadata = None
    remote_source_failed = False
    exporter = gateway = None
    remote_files = None
    exporter_identity = None
    manifest = None
    reader = None
    xwayland_supervisor = None
    xwayland_state = dict(xwayland_status="disabled", xwayland_pid=None, xwayland_generation=None)

    display_leases = []
    session_profile = core_recovery.profile if core_recovery else None
    application_model_stop = threading.Event()
    application_model_wake = None
    application_model_worker = None
    application_service = None
    compositor = None
    logind_monitor = None
    logind_control = None
    session_bus = None
    appmenu = None
    notification_broker = None
    verified_fonts = None
    core_health = None
    frame_peer = None
    frame_supervisor = None
    recovery_channel = None
    capture_recovery = None
    screenshot_portal = None
    cast_portal = None
    portal_worker = portal_launcher = None
    reveal_worker = reveal_gateway = None
    browser_gateway = browser_process = None
    permission_owner = None
    core_unresponsive = False
    operator_stop = False
    xvfb = None
    backend_paths = None
    portal_documents = document_mount = portal_prefix = None
    worker_capability = secrets.token_hex(32)
    shell_health = None
    shell_started_ns = None
    shell_stop_reason = None
    widget_host = WidgetHost(runtime, widget_rows, sandbox=widget_sandbox) if widget_rows else None

    def save_manifest():
        temporary = run / "session.json.tmp"
        # The local collaboration client requires a private session record
        # even when the caller's default file mode is 0644.
        with temporary.open('w') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(json.dumps(manifest, indent=2) + "\n")
        temporary.replace(run / "session.json")
        if core_recovery:
            core_recovery.publish(manifest)

    def publish_shutdown():
        try:
            save_manifest()
        except OSError as error:
            print(f'Cannot update session shutdown status: {error}', file=sys.stderr)

    def check_stop():
        if args.verifier_pid and os.getppid() != args.verifier_pid and not operator_stop:
            if manifest is not None:
                manifest["session_stop_reason"] = "verifier_exited"
            stop(None, None)
        if operator_stop or (core_recovery and core_recovery.stopping):
            raise KeyboardInterrupt

    def wait_until(check, processes, timeout=20):
        end = time.monotonic() + timeout
        # Fast local sockets often appear within a few milliseconds.
        # Back off to the normal poll interval for slower services.
        delay = .005
        while time.monotonic() < end:
            check_stop()
            for child in processes:
                if child.poll() is not None:
                    raise RuntimeError(f"Process {child.args[0]} exited: {child.returncode}")
            if check():
                return
            time.sleep(delay)
            delay = min(.05, delay * 2)
        raise TimeoutError("Session readiness timed out; see the session logs")

    def launch(argv, name, process_env=None, pass_fds=(), hold_application=False, *, umask=-1):
        check_stop()
        if name == 'remote-exporter-1' and args.headless and args.exporter_log is not None:
            log, args.exporter_log = args.exporter_log, None
        else:
            log = (run / f"{name}.log").open("wb")
        try:
            process = subprocess.Popen(argv, env=process_env or env, cwd=ROOT,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                       pass_fds=pass_fds, umask=umask)
        finally:
            log.close()
        if hold_application:
            process = OwnedApplicationProcess(process, reap_authorized=False)
        children.append(process)
        return process

    def persist_supervisor():
        if supervisor_metadata is not None:
            temporary = run / 'remote-supervisor.json.tmp'
            temporary.write_text(json.dumps(supervisor_metadata, indent=2) + '\n')
            temporary.replace(run / 'remote-supervisor.json')

    def fail_remote_source(reason):
        nonlocal remote_source_failed
        remote_source_failed = True
        failure = dict(reason=reason, acknowledged=False, monotonic=time.monotonic())
        try:
            failure['remote_input'] = supervisor.source_failed(reason)
            failure['acknowledged'] = True
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
            # The invalid supervisor connection is closed by its owner. Core
            # supervisor EOF blocks input; this is not an acknowledged fence.
            failure['error'] = type(error).__name__
            print(f'Remote source failure was not acknowledged: {error}', file=sys.stderr)
        supervisor_metadata['source_failures'].append(failure)
        persist_supervisor()
        return failure['acknowledged']

    def stop(_signum, _frame):
        # Raising from a signal handler can interrupt subprocess.poll() after
        # it acquires its reap lock, leaving the cleanup wait blocked forever.
        nonlocal operator_stop
        operator_stop = True
        if core_recovery:
            core_recovery.request_stop(_signum, _frame)

    restart_requested = False
    ime_restart_requested = False
    remote_restart_requested = False
    xwayland_retry_requested = False
    logind_retry_requests = 0
    handled_logind_retry_requests = 0
    locker_retry_requests = 0
    handled_locker_retry_requests = 0

    def request_shell_restart(_signum, _frame):
        nonlocal restart_requested
        restart_requested = True

    def request_ime_restart(_signum, _frame):
        nonlocal ime_restart_requested
        ime_restart_requested = True

    def request_remote_restart(_signum, _frame):
        nonlocal remote_restart_requested
        remote_restart_requested = True

    def request_xwayland_retry(_signum, _frame):
        nonlocal xwayland_retry_requested
        xwayland_retry_requested = True

    def request_logind_retry(_signum, _frame):
        nonlocal logind_retry_requests
        logind_retry_requests += 1

    def request_locker_retry(_signum, _frame):
        nonlocal locker_retry_requests
        locker_retry_requests += 1

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGUSR1, request_shell_restart)
    signal.signal(signal.SIGUSR2, request_ime_restart)
    signal.signal(signal.SIGRTMIN, request_remote_restart)
    signal.signal(signal.SIGRTMIN + 1, request_xwayland_retry)
    signal.signal(signal.SIGRTMIN + 2, request_logind_retry)
    signal.signal(signal.SIGRTMIN + 3, request_locker_retry)
    try:
        check_stop()
        if args.files or args.file_upload or args.file_download:
            remote_files = FileTransfer(run / 'remote-files')
            remote_files.prepare()
            env['LUMA_REMOTE_FILE_ROOT'] = str(remote_files.path)
        new_profile = False
        if args.session_profile:
            if session_profile is None:
                try:
                    session_profile = SessionProfile(args.session_profile)
                    new_profile = session_profile.created
                except (OSError, RuntimeError) as error:
                    parser.error(f'Cannot use session profile: {error}')
                if core_recovery:
                    core_recovery.profile = session_profile
            env.update(session_profile.environment())
        # Give the session a directory handler even when the host's MIME
        # cache only lists other desktops. Profile preferences take priority.
        desktop_defaults = runtime / 'desktop-defaults'
        desktop_defaults.mkdir(mode=0o700)
        (desktop_defaults / 'luma-mimeapps.list').write_text(
            '[Default Applications]\ninode/directory=org.luma.Files.desktop;\n')
        configure_gtk_decorations(env, desktop_defaults)
        env['XDG_CONFIG_DIRS'] = os.pathsep.join((
            str(desktop_defaults), env.get('XDG_CONFIG_DIRS') or '/etc/xdg'))
        try:
            prepare_mime_preferences(env)
        except (OSError, ValueError) as error:
            print(f'Default application preferences could not be prepared: {error}', file=sys.stderr)
        if args.chromium_executable is not None:
            # Keep the optional entry for this run, including when XDG_DATA_HOME is persistent.
            browser_catalog = runtime / "browser-catalog"
            browser_profile = Path(env["XDG_CONFIG_HOME"]) / "luma-chromium"
            browser_command = [sys.executable, '-I', ROOT / 'scripts/browser_activation.py',
                               *(['--collaboration-browser'] if args.collaboration_browser else []),
                               args.chromium_executable, "--ozone-platform=wayland",
                               "--no-first-run", "--no-default-browser-check",
                               f"--user-data-dir={browser_profile}"]
            if args.with_ime:
                browser_command.extend(("--enable-wayland-ime", "--wayland-text-input-version=3"))
            web_types = ("text/html", "x-scheme-handler/http", "x-scheme-handler/https")
            # Chrome and Chromium report different Wayland app IDs. Only
            # recognize the installed Chrome binary and its distro launcher.
            is_chrome = args.chromium_executable in (
                Path('/opt/google/chrome/chrome').resolve(), Path('/opt/google/chrome/google-chrome').resolve())
            browser_ids = (("google-chrome",) if is_chrome else
                           ("chromium", "chromium-browser", "org.chromium.Chromium"))
            browser_entry = install_fixture_entry(browser_catalog, "org.luma.Chromium.desktop",
                                                  "Google Chrome" if is_chrome else "Luma Chromium",
                                                  browser_command, visible=True,
                                                  icon="google-chrome" if is_chrome else "chromium",
                                                  app_ids=browser_ids,
                                                  keywords=("web browser", "浏览器"), try_exec=str(args.chromium_executable),
                                                  uri_arguments=True, startup_notify=True, mime_types=web_types,
                                                  explicit_mime_types=installed_chrome_types(env, web_types) if is_chrome else ())
            # GIO uses MIME caches to discover fallback handlers for OpenURI.
            browser_entry.with_name('mimeinfo.cache').write_text(
                '[MIME Cache]\n' + ''.join(f'{mime}={browser_entry.name};\n' for mime in web_types))
            data_dirs = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
            env["XDG_DATA_DIRS"] = os.pathsep.join((str(browser_catalog), data_dirs))

        keyboard_path = (Path(env['XDG_CONFIG_HOME']) / keyboard_profile.NAME
                         if session_profile else None)
        keyboard_invalid = False
        keyboard_origin = 'default'
        keyboard_layout = ()
        keyboard_environment = {}
        if args.keyboard_layout is not None:
            keyboard_layout = (args.keyboard_layout, args.keyboard_variant or '')
            keyboard_origin = 'argument'
        elif keyboard_path is not None:
            try:
                selected = keyboard_profile.load(keyboard_path)
                if selected[0]:
                    keyboard_layout = selected
                    keyboard_origin = 'profile'
            except (OSError, ValueError):
                keyboard_invalid = True
                print('Saved keyboard layout is unavailable; using the session default.', file=sys.stderr)
        if keyboard_layout:
            keyboard_environment = dict(XKB_DEFAULT_RULES='evdev', XKB_DEFAULT_MODEL='pc105',
                                        XKB_DEFAULT_LAYOUT=keyboard_layout[0], XKB_DEFAULT_VARIANT=keyboard_layout[1],
                                        XKB_DEFAULT_OPTIONS='')
            env.update(keyboard_environment)
        if args.with_usage_time:
            Path(env['XDG_STATE_HOME']).mkdir(mode=0o700, exist_ok=True)
        if args.with_widget_manager:
            from widget_registry import ManagedWidgetHost
            widget_config = Path(env['XDG_CONFIG_HOME'])
            widget_config.mkdir(mode=0o700, exist_ok=True)
            widget_host = ManagedWidgetHost(runtime, widget_config, widget_sandbox)
        if args.with_remote_audio or args.with_remote_microphone:
            try:
                audio = AudioRuntime(runtime)
                daemon = audio.start(launch, microphone=args.with_remote_microphone)
            except AudioUnavailable as error:
                parser.error(str(error))
            wait_until(audio.socket.is_socket, [daemon], timeout=5)
            env.update(audio.client_environment())
            if args.with_remote_microphone:
                env['PULSE_SOURCE'] = MICROPHONE_SOURCE
            audio_server = env['PULSE_SERVER']
        token = secrets.token_urlsafe(32)
        token_path = runtime / "control.token"
        token_path.write_text(token)
        token_path.chmod(0o600)
        env["LUMA_CONTROL_TOKEN"] = token
        # The remote exporter selects only the compositor window. Reserve a
        # larger private backing screen so that its native pixels can grow.
        maximum_output = '3200x2400' if args.with_remote else (args.max_output_size or '1280x800')
        env['LUMA_MAX_OUTPUT_SIZE'] = maximum_output
        host_keyboard = {'schema': 1, 'status': 'disabled_headless' if args.headless else 'disabled_wayland'}
        if use_xvfb:
            display_lease = DisplayLease(100, 200)
            display_leases.append(display_lease)
            display = display_lease.number
            env["DISPLAY"] = f":{display}"
            env["XAUTHORITY"] = str(run / "Xauthority")
            subprocess.run(["xauth", "-f", env["XAUTHORITY"], "add", env["DISPLAY"],
                            ".", secrets.token_hex(16)], check=True, capture_output=True)
            backend_fds = (display_lease.fd, session_profile.fd) if session_profile else (display_lease.fd,)
            xvfb = launch(["Xvfb", env["DISPLAY"], "-screen", "0", maximum_output + 'x24',
                           "-nolisten", "tcp", "-auth", env["XAUTHORITY"], "-noreset"], "xvfb",
                          pass_fds=backend_fds)
            ready_deadline = time.monotonic() + 20
            wait_xserver(xvfb, display, timeout=ready_deadline - time.monotonic(), check_stop=check_stop)
            backend_paths = snapshot_xserver_paths(xvfb, display)
            (run / 'backend-display.json').write_text(json.dumps(backend_paths, indent=2) + '\n')
            # The socket and lock can exist before Xvfb answers client setup.
            # Finish backend readiness before spending the keymap's budget.
            run_input_setup('--probe-x11', 'xvfb-protocol', run, env, ready_deadline - time.monotonic(),
                            check_stop=check_stop)
            host_keyboard = {'schema': 1, 'status': 'disabled_remote'}
            if source_epoch is None:
                if keyboard_layout:
                    run_input_setup('--configure-x11-layout', 'keyboard-layout', run, env,
                                    ready_deadline - time.monotonic(), *keyboard_layout, check_stop=check_stop)
                try:
                    host_keyboard = private_x11_keyboard_profile(env, display_lease, xvfb)
                except Exception as error:
                    host_keyboard = {'schema': 1, 'status': 'inspection_failed',
                                     'error': type(error).__name__, 'message': str(error)}
                    (run / 'host-keyboard.json').write_text(json.dumps(host_keyboard, indent=2) + '\n')
                    raise
        (run / 'host-keyboard.json').write_text(json.dumps(host_keyboard, indent=2) + '\n')
        if use_xvfb and source_epoch is None and host_keyboard['status'] != 'enabled':
            raise RuntimeError('Private host keyboard inventory is unsupported; see host-keyboard.json')
        if source_epoch is not None and use_xvfb:
            run_input_setup('--configure-remote-keys', 'remote-keyboard', run, env, 3, *keyboard_layout,
                            check_stop=check_stop)
            env['LUMA_REMOTE_CANCEL_KEY'] = '202'
        xdisplay = None
        compositor_fds = ()
        if with_xwayland:
            xdisplay_lease = DisplayLease(200, 300)
            display_leases.append(xdisplay_lease)
            xdisplay = xdisplay_lease.number
            compositor_fds = (xdisplay_lease.fd,)
            env["LUMA_XWAYLAND_AUTH"] = str(run / "Xwayland-authority")
            env["LUMA_XWAYLAND_DISPLAY"] = str(xdisplay)
            env["PATH"] = str(ROOT / "scripts/compat-bin") + ":" + env["PATH"]
            compat_lib = ROOT / ".local/compat/usr/lib/x86_64-linux-gnu"
            env["LD_LIBRARY_PATH"] = str(compat_lib) + ":" + env.get("LD_LIBRARY_PATH", "")
            if fcitx_gtk_modules is not None:
                inherited_gtk_path = env.get("GTK_PATH")
                env["GTK_PATH"] = str(fcitx_gtk_modules) + (os.pathsep + inherited_gtk_path if inherited_gtk_path else "")
                use_gtk3_module(env, fcitx_gtk_modules, run/'gtk3-immodules.cache')
            elif stock_gtk4 is not None:
                env['GTK_PATH'] = str(stock_gtk4)
                env.pop('GTK_IM_MODULE_FILE', None)
            subprocess.run(["xauth", "-f", env["LUMA_XWAYLAND_AUTH"], "add", f":{xdisplay}",
                            ".", secrets.token_hex(16)], check=True, capture_output=True)
            Path(env["LUMA_XWAYLAND_AUTH"]).chmod(0o600)
            xwayland_supervisor = XwaylandSupervisor(
                runtime, xdisplay, ROOT/'.local/xwayland/bin/Xwayland', env['LUMA_XWAYLAND_AUTH'])
        compositor_env = headless_frame_environment(env, compositor=True) if args.headless else env.copy()
        if args.remote_stock_capture or (args.headless and source_epoch is not None):
            compositor_env['LUMA_REMOTE_INPUT_DELIVERY'] = 'control'
        elif args.remote_input_source is None:
            compositor_env.pop('LUMA_REMOTE_INPUT_DELIVERY', None)
        if 'LUMA_COMPOSITOR_LOG' in os.environ:
            compositor_env['RUST_LOG'] = os.environ['LUMA_COMPOSITOR_LOG']
        if args.with_remote and (use_xvfb or args.headless):
            compositor_env['LUMA_REMOTE_LAYOUT_CHANGES'] = '1'
        else:
            compositor_env.pop('LUMA_REMOTE_LAYOUT_CHANGES', None)
        # The seat knows its startup selection separately. Keep the original
        # XKB defaults available when a running session selects Session default.
        for name in keyboard_environment:
            if name in os.environ:
                compositor_env[name] = os.environ[name]
            else:
                compositor_env.pop(name)
        selected_layout, selected_variant = keyboard_layout or ('', '')
        compositor_env.update(LUMA_INITIAL_KEYBOARD_LAYOUT=selected_layout,
                              LUMA_INITIAL_KEYBOARD_VARIANT=selected_variant)
        compositor_env.pop('LUMA_PRIVATE_SHM_PRESENT', None)
        compositor_env['LUMA_SCROLL_PREFERENCE_PATH'] = str(Path(env['XDG_CONFIG_HOME']) / 'reverse-scrolling.json')
        compositor_env.pop('LUMA_SHORTCUT_PREFERENCE_PATH', None)
        if session_profile is not None:
            compositor_env['LUMA_SHORTCUT_PREFERENCE_PATH'] = str(Path(env['XDG_CONFIG_HOME']) / 'shortcuts.json')
        if args.with_x11_ime:
            compositor_env['LUMA_XWAYLAND_XIM'] = '1'
        if args.with_screen_keyboard:
            compositor_env['LUMA_SCREEN_KEYBOARD'] = '1'
        if args.clipboard or args.clipboard_send or args.clipboard_receive:
            compositor_env['LUMA_REMOTE_CLIPBOARD'] = '1'
        if args.session_locker is not None:
            compositor_env['LUMA_SESSION_LOCKER'] = str(args.session_locker)
            if args.remote_lock_on_leave:
                compositor_env['LUMA_REMOTE_LOCK_ON_LEAVE'] = '1'
            if core_recovery and core_recovery.generation > 1:
                compositor_env['LUMA_RECOVERY_START_LOCKED'] = (
                    'wait_for_logind' if args.with_logind_sleep_lock else '1')
        if args.with_lock_screen:
            compositor_env['LUMA_BUILTIN_LOCKER_WATCHDOG'] = '1'
            compositor_env['LUMA_LOCK_ACCESSIBILITY_HELPER'] = str(ROOT/'scripts/lock-accessibility.py')
            compositor_env['LUMA_LOCK_ACCESSIBILITY_BUS'] = f'unix:path={runtime / "bus"}'
        compositor_env.pop('LUMA_VIRTUAL_DUAL_OUTPUT', None)
        compositor_env.pop('LUMA_VIRTUAL_SECONDARY_SCALE', None)
        if args.with_virtual_dual_output:
            compositor_env['LUMA_VIRTUAL_DUAL_OUTPUT'] = '1'
            if args.virtual_secondary_scale is not None:
                compositor_env['LUMA_VIRTUAL_SECONDARY_SCALE'] = str(args.virtual_secondary_scale)
        compositor_env[WORKER_PID] = str(os.getpid())
        compositor_env[WORKER_CAPABILITY] = worker_capability
        if session_profile is not None:
            compositor_env['LUMA_WORKSPACE_LAYOUT_PATH'] = str(Path(env['XDG_STATE_HOME']) / 'workspaces.json')
            compositor_env['LUMA_WINDOW_PLACEMENT_PATH'] = str(Path(env['XDG_STATE_HOME']) / 'window-placements.json')
            if source_epoch is None:
                compositor_env['LUMA_DISPLAY_PROFILE_DIR'] = env['XDG_CONFIG_HOME']
        if args.headless:
            compositor_env['LUMA_HEADLESS'] = '1'
        elif args.host_wayland is not None:
            compositor_env.update(WAYLAND_DISPLAY=str(args.host_wayland), WINIT_UNIX_BACKEND='wayland')
        else:
            compositor_env['LUMA_PRIVATE_SHM_PRESENT'] = '1'
            if source_epoch is None:
                compositor_env[HOST_KEYBOARD_SOURCE] = str(host_keyboard['expected_source'])
        core_health, watchdog_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_NONBLOCK)
        with ExitStack() as peers:
            watchdog_fd = peers.enter_context(watchdog_peer).fileno()
            compositor_env['LUMA_CORE_HEALTH_FD'] = str(watchdog_fd)
            core_fds = (*compositor_fds, watchdog_fd)
            if args.headless and args.with_remote:
                frame_core, frame_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                frame_fd = peers.enter_context(frame_core).fileno()
                compositor_env['LUMA_HEADLESS_FRAME_FD'] = str(frame_fd)
                if interactive:
                    compositor_env['LUMA_HEADLESS_CURSOR'] = '1'
                core_fds += (frame_fd,)
                if args.recover_exporter:
                    recovery_channel, recovery_core = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                    recovery_fd = peers.enter_context(recovery_core).fileno()
                    compositor_env['LUMA_HEADLESS_RECOVERY_FD'] = str(recovery_fd)
                    core_fds += (recovery_fd,)
            if args.with_portal:
                screenshot_core, screenshot_portal = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                screenshot_fd = peers.enter_context(screenshot_core).fileno()
                compositor_env['LUMA_SCREENSHOT_FD'] = str(screenshot_fd)
                core_fds += (screenshot_fd,)
            if cast_runtime is not None:
                cast_core, cast_portal = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                cast_fd = peers.enter_context(cast_core).fileno()
                compositor_env['LUMA_SCREENCAST_FD'] = str(cast_fd)
                compositor_env['LUMA_SCREENCAST_REQUIRE_INDICATOR'] = '1'
                core_fds += (cast_fd,)
            if args.with_logind_lock:
                logind_control, lock_core = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                lock_fd = peers.enter_context(lock_core).fileno()
                compositor_env['LUMA_LOGIND_LOCK_FD'] = str(lock_fd)
                core_fds += (lock_fd,)
            compositor = launch([str(compositor_binary)], "compositor", process_env=compositor_env,
                                pass_fds=core_fds)
        wait_until(lambda: "LUMA_READY" in (run / "compositor.log").read_text(), children)
        if logind_control is not None:
            bus = args.logind_lock_socket or Path('/run/dbus/system_bus_socket')
            features = [feature for enabled, feature in (
                (args.with_logind_sleep_lock, 'sleep'), (args.with_logind_locked_hint, 'hint')
            ) if enabled]
            logind_monitor = LogindMonitor(logind_control, compositor.pid, bus, run/'logind-lock.json',
                                           features, launch, children)
        if source_epoch is not None:
            # This socket must be created in the compositor's actual parent.
            # It remains private to this process and is never passed to children.
            supervisor = RemoteSupervisor(runtime, source_epoch)
            if recovery_channel is not None:
                capture_recovery = CaptureRecovery(recovery_channel, supervisor)
            supervisor_metadata = dict(source_epoch=source_epoch, registered=True,
                                       registration=supervisor.snapshot, source_failures=[])
            persist_supervisor()
        with Path(f'/proc/{compositor.pid}/exe').open('rb') as executable:
            compositor_build = {'profile': args.profile,
                                'sha256': hashlib.file_digest(executable, 'sha256').hexdigest()}
        ready = next(line for line in (run / "compositor.log").read_text().splitlines()
                     if line.startswith("LUMA_READY "))
        env["WAYLAND_DISPLAY"] = ready.split()[1]
        host_window = None
        if use_xvfb:
            host_window = subprocess.check_output(['xdotool', 'search', '--pid', str(compositor.pid),
                                                   '--name', '^Luma Desktop$'], env=env, text=True).strip()
            if not host_window.isdecimal():
                raise RuntimeError('Cannot identify the private compositor output window')
        if xwayland_supervisor:
            def xwayland_running():
                nonlocal xwayland_state
                xwayland_state = xwayland_supervisor.observe(compositor.pid)
                return xwayland_state['xwayland_status'] == 'running'
            wait_until(xwayland_running, children)
        # The daemon uses its initial XDG roots for service discovery and its
        # environment for cold-started apps. The Xvfb display belongs to Core.
        (Path(env['XDG_DATA_HOME'])/'dbus-1/services').mkdir(parents=True, exist_ok=True)
        if args.with_document_portal:
            from portal_documents import reserve_bus_activation
            reserve_bus_activation(xdg_runtime, queue_permission_calls=modern_portal is not None)
        bus_socket = runtime/'bus'
        bus_address = f'unix:path={bus_socket}'
        # In a Flatpak session only the child mount namespace sees the
        # /run/user/<uid> alias. Applications verify the bus against their
        # XDG_RUNTIME_DIR. Outside clients need the original socket path.
        env['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={xdg_runtime / "bus"}'
        bus_env = external_environment(env, with_ime=args.with_ime, qt5_plugins=qt5_plugins)
        popup_preedit = args.with_remote and args.stock_ime and args.with_x11_ime
        if popup_preedit:
            # The stock GTK Fcitx frontend can commit inline preedit on X11
            # focus loss. Keep unconfirmed composition in the candidate popup.
            # Fcitx itself reads this option, so scope it to app environments.
            bus_env['FCITX_NO_PREEDIT_APPS'] = '.*'
        for name in ('DISPLAY', 'XAUTHORITY', 'WINIT_UNIX_BACKEND', 'LUMA_CONTROL_TOKEN'):
            bus_env.pop(name, None)
        if xdisplay is not None:
            bus_env.update(DISPLAY=f':{xdisplay}', XAUTHORITY=env['LUMA_XWAYLAND_AUTH'])
            if args.with_x11_ime:
                bus_env['XMODIFIERS'] = '@im=fcitx'
        bus_services = ServiceFallback(session_profile.directory) if session_profile else None
        session_bus = launch(['setpriv', '--pdeathsig', 'TERM', 'dbus-daemon', '--session', '--nofork',
                              f'--address={bus_address}'],
                             'session-bus', bus_env, hold_application=True)
        wait_until(bus_socket.is_socket, children)
        subprocess.run(['dbus-send', '--session', '--print-reply', '--reply-timeout=2000',
                        '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus.GetId'],
                       env=bus_env, check=True, capture_output=True, timeout=3)
        # Persist the first-login default across restarts. Existing profiles
        # and unprofiled sessions keep local menus unless explicitly enabled.
        export_menus = args.desktop_preview
        if session_profile:
            menu_pref = Path(env['XDG_CONFIG_HOME'])/'luma/qt-appmenu.json'
            if new_profile:
                menu_pref.parent.mkdir(mode=0o700, exist_ok=True)
                write_private_json(menu_pref, dict(version=1, enabled=True))
            try:
                export_menus = read_private_json(menu_pref, 1024) == dict(version=1, enabled=True)
            except (OSError, ValueError):
                pass
        if args.with_qt_appmenu is not None:
            export_menus = args.with_qt_appmenu
        if export_menus:
            lib = ROOT/'.local/compat/usr/lib'
            registrar_env = dict(bus_env, PYTHONPATH=str(lib/'python3/dist-packages'),
                                 GI_TYPELIB_PATH=str(lib/'x86_64-linux-gnu/girepository-1.0'),
                                 LD_LIBRARY_PATH=str(lib/'x86_64-linux-gnu'))
            appmenu = AppMenuSupervisor(runtime, run, launch, children, registrar_env)
        # The registrar announces readiness independently. Validate fonts
        # while its processes start, before launching any Shell clients.
        with suppress(OSError, ValueError, KeyError, TypeError):
            verified_fonts = prepare_verified_profile(env['LUMA_FONT_PROFILE'], session_stamp=run.stat())
        if export_menus:
            wait_until(appmenu.ready, children)
        notification_broker = NotificationBroker(bus_address, Path(env['XDG_CONFIG_HOME'])/'luma/notification-quiet')
        ime = None
        xim_rebind = None
        xim_requested = None
        xim_deadline_ns = None
        ime_started_xwayland_generation = None
        if args.with_ime:
            config = Path(env['XDG_CONFIG_HOME']) / 'fcitx5'
            config.mkdir(parents=True, exist_ok=True)
            try:
                with (config / 'profile').open('x') as initial_ime:
                    initial_ime.write('[Groups/0]\nName=Default\nDefault Layout=us\nDefaultIM=pinyin\n'
                                      '[Groups/0/Items/0]\nName=keyboard-us\nLayout=\n'
                                      '[Groups/0/Items/1]\nName=pinyin\nLayout=\n[GroupOrder]\n0=Default\n')
            except FileExistsError:
                pass
            ime_env = dict(env, WAYLAND_DEBUG=os.environ.get('LUMA_IME_WAYLAND_DEBUG', '0'))
            ime_env.pop('DISPLAY', None)
            ime_command = ['/usr/bin/python3', 'scripts/launch-ime.py', '--ui=classicui']
            if args.stock_ime:
                ime_command.append('--stock')
            if ime_backports_root:
                ime_command.append('--backports')
            if args.with_x11_ime:
                ime_env.update(DISPLAY=f':{xdisplay}', XAUTHORITY=env['LUMA_XWAYLAND_AUTH'])
                ime_command.append('--xwayland-xim')
                env['XMODIFIERS'] = '@im=fcitx'
            ime = launch(ime_command, 'ime', ime_env)
            def ime_ready():
                with ControlClient(runtime) as control:
                    state = control.state()['state']
                    return state['input_method_pid'] == ime.pid and state['input_method_connected']
            wait_until(ime_ready, children)
            if args.with_x11_ime:
                ime_started_xwayland_generation = xwayland_state['xwayland_generation']
            if not args.with_x11_ime:
                env['GTK_IM_MODULE'] = 'wayland'
        qt_env = dict(env)
        qt_env['LD_LIBRARY_PATH'] = qt_base_environment['LD_LIBRARY_PATH']
        for key in ('LUMA_QT_GUI_LIBRARY', 'LUMA_QT_GUI_LIBRARY_SHA256',
                    'LUMA_QT_XDG_SHELL_PLUGIN', 'LUMA_QT_XDG_SHELL_PLUGIN_SHA256'):
            if key in qt_base_environment:
                qt_env[key] = qt_base_environment[key]
        shell_env = dict(qt_env, LD_LIBRARY_PATH=shell_qt_environment['LD_LIBRARY_PATH'],
                         LUMA_SHELL_INPUT_RECEIPTS='1', LUMA_SHELL_STATE_LOG=str(run / "shell-state.json"))
        shell_env['LUMA_HEADLESS_PREVIEW'] = '1' if interactive else '0'
        if interactive:
            # Core sends frame callbacks for presented Shell surfaces, including
            # the first frame after unlock. A slow software frame is not a hide:
            # Qt's visibility heuristic would expose the wallpaper again on
            # every callback, making each subsequent frame a full repaint.
            # Keep frame pacing and the Shell health check, and leave other
            # clients' Wayland settings alone.
            shell_env['QT_WAYLAND_FRAME_CALLBACK_TIMEOUT'] = '0'
        shell_qml_seeded = False
        if args.profile == 'release' and not (ROOT/'shell/Shell.qmlc').is_file():
            from workspace_qml import seed
            shell_qml_seeded = seed(ROOT, run, shell_env)
        shell_env.pop('LUMA_WIDGET_SNAPSHOT', None)
        if widget_host:
            shell_env['LUMA_WIDGET_SNAPSHOT'] = str(widget_host.path)
        shell_env.pop('LUMA_APPMENU_REGISTRAR', None)
        shell_env.pop('LUMA_APPMENU_REGISTRAR_FILE', None)
        if appmenu and xdisplay is not None:
            shell_env['LUMA_APPMENU_REGISTRAR_FILE'] = str(appmenu.path)
        if audio_server:
            shell_env['LUMA_AUDIO_SERVER'] = audio_server
        if args.power_profiles_socket:
            shell_env['LUMA_POWER_PROFILES_ADDRESS'] = 'unix:path=' + quote(str(args.power_profiles_socket.absolute()))
        if args.bluetooth_socket:
            shell_env['LUMA_BLUETOOTH_ADDRESS'] = 'unix:path=' + quote(str(args.bluetooth_socket.absolute()))
        if args.network_manager_socket:
            shell_env['LUMA_NETWORK_MANAGER_ADDRESS'] = 'unix:path=' + quote(str(args.network_manager_socket.absolute()))
        for key in ('LUMA_QT_GUI_LIBRARY', 'LUMA_QT_GUI_LIBRARY_SHA256',
                    'LUMA_QT_XDG_SHELL_PLUGIN', 'LUMA_QT_XDG_SHELL_PLUGIN_SHA256', 'LUMA_GUI_NOTIFY_SHA256'):
            shell_env[key] = shell_qt_environment[key]

        def launch_shell(name):
            nonlocal shell_health, shell_started_ns, shell_stop_reason
            parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET | socket.SOCK_NONBLOCK)
            notification_peer, notification_child = socket.socketpair()
            try:
                fd = child.fileno()
                notification_fd = notification_child.fileno()
                child_env = dict(shell_env, LUMA_SHELL_HEALTH_FD=str(fd), LUMA_NOTIFICATION_FD=str(notification_fd))
                child_fds = (fd, notification_fd)
                with verified_profile_fd(verified_fonts) as font_fd:
                    if font_fd is not None:
                        child_env[VERIFIED_FONTS_FD_ENV] = str(font_fd)
                        child_fds += (font_fd,)
                    process = launch([str(ROOT / ".local/venv/bin/python"), "shell/launch.py"], name,
                                     child_env, pass_fds=child_fds)
            except BaseException:
                parent.close()
                notification_peer.close()
                raise
            finally:
                child.close()
                notification_child.close()
            notification_broker.attach(notification_peer)
            shell_health = parent
            shell_started_ns = time.monotonic_ns()
            shell_stop_reason = None
            return process

        install_terminal(run, env, backend=args.terminal_backend)
        # Only the generation that acquired a brand-new profile owns its
        # initial layout. A missing file on an older profile means no pins.
        if new_profile or args.desktop_preview:
            from appearance_preferences import Preferences
            # Keep the pointer and the native Dock targets aligned on remote links.
            # Explicit preferences on an existing profile are never rewritten here.
            appearance = Preferences(translucent_menu_bar=True, translucent_dock=True,
                                     translucent_popups=True, application_blur=True,
                                     dock_magnification=not args.direct_desktop,
                                     wallpaper_click='always')
            pins = ['org.luma.Files.desktop']
            if (Path(env['XDG_DATA_HOME'])/'applications/org.luma.Terminal.desktop').is_file():
                pins.append('org.luma.Terminal.desktop')
            pins.extend(['org.luma.Notes.desktop', 'org.luma.Settings.desktop'])
            pin_file = Path(env['XDG_CONFIG_HOME'])/'luma/dock-pins.json'
            pin_file.parent.mkdir(mode=0o700, exist_ok=True)
            write_private_json(pin_file, dict(version=1, entries=pins))
            write_private_json(pin_file.with_name("appearance.json"), appearance.document())
        if not modern_portal:
            shell = launch_shell("shell")
        application_model = SessionApplications(data_home=env["XDG_DATA_HOME"], environment=env)
        # Pin our built-in client explicitly. Arbitrary desktop entries must
        # retain their own Qt/PySide libraries and need no project bootstrap.
        document_access = 'LUMA_AGENT_DOCUMENTS=' + ('1' if args.agent_documents else '0')
        notes_command = ['/usr/bin/env', document_access, *[
            key + '=' + qt_base_environment[key]
            for key in ('LD_LIBRARY_PATH', 'LUMA_QT_GUI_LIBRARY', 'LUMA_QT_GUI_LIBRARY_SHA256',
                        'LUMA_QT_XDG_SHELL_PLUGIN', 'LUMA_QT_XDG_SHELL_PLUGIN_SHA256')
            if key in qt_base_environment
        ], str(ROOT / '.local/venv/bin/python'), str(ROOT / 'shell/main.py'), '--demo']
        install_fixture_entry(env["XDG_DATA_HOME"], "org.luma.Notes.desktop", "Luma Notes",
            notes_command,
            visible=True, app_ids=["org.luma.Probe"], keywords=['text editor', '笔记', 'biji'],
            # Offer Notes in Open With without claiming the user's text default.
            file_argument=True, explicit_mime_types=['text/plain'],
            icon=ROOT/'ui/icons/notes.png')
        settings_command = ['/usr/bin/env', 'LUMA_SETTINGS_STATE_LOG=' + str(run / 'display-settings.json'),
            'LUMA_WIDGET_MANAGER=' + ('1' if args.with_widget_manager else '0'),
            'LUMA_USAGE_TIME=' + ('1' if args.with_usage_time else '0'),
            'LUMA_SCREEN_READER=' + ('1' if reader_runtime else '0'),
            'LUMA_KEYBOARD_PROFILE=' + (str(keyboard_path) if keyboard_path else ''),
            'LUMA_KEYBOARD_STARTUP=' + json.dumps(dict(origin=keyboard_origin, selection=keyboard_layout)),
            str(ROOT / '.local/venv/bin/python'), str(ROOT / 'settings/main.py')]
        if shell_qml_seeded:
            # Keep the private bytecode directory out of unrelated applications.
            settings_command.insert(1, 'QML_DISK_CACHE_PATH=' + shell_env['QML_DISK_CACHE_PATH'])
        if audio_server:
            settings_command.insert(1, 'LUMA_AUDIO_SERVER=' + audio_server)
        install_fixture_entry(env["XDG_DATA_HOME"], "org.luma.Settings.desktop", "System Settings",
            settings_command, visible=True, app_ids=["org.luma.Settings"], keywords=['preferences', '设置', 'shezhi'],
            desktop_actions=settings_desktop_actions(settings_command),
            icon=ROOT/'ui/icons/settings.png')
        files_command = ['/usr/bin/env', document_access, *[
            key + '=' + qt_base_environment[key]
            for key in ('LD_LIBRARY_PATH', 'LUMA_QT_GUI_LIBRARY', 'LUMA_QT_GUI_LIBRARY_SHA256',
                        'LUMA_QT_XDG_SHELL_PLUGIN', 'LUMA_QT_XDG_SHELL_PLUGIN_SHA256', 'LUMA_GUI_NOTIFY_SHA256')
            if key in qt_base_environment
        ], 'LUMA_SHELL_INPUT_RECEIPTS=1', str(ROOT / '.local/venv/bin/python'), str(ROOT / 'files/main.py')]
        install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.Files.desktop', 'Files',
            files_command, visible=True, app_ids=['org.luma.Files'], file_arguments=True, mime_types=['inode/directory'],
            keywords=['file manager', '文件', 'wenjian'], icon=ROOT/'ui/icons/files.png',
            desktop_actions=[
                ('NewWindow', 'New Window', [*files_command, '--new-window']),
                # Keep action identities stable. Shell checks folder availability on menu open.
                *[('Open' + name, name, [*files_command, '--place', name])
                  for name in ('Desktop', 'Documents', 'Downloads')],
                ('OpenFilesystem', 'Filesystem', [*files_command, '--directory', '/']),
                ('OpenTrash', 'Open Trash', [*files_command, '--trash']),
                ('ReviewEmptyTrash', 'Empty Trash…', [*files_command, '--review-empty-trash']),
            ])
        if args.with_screen_text or args.with_context_assistant:
            text_command = [str(ROOT/'.local/venv/bin/python'), str(ROOT/'screen_text/main.py')]
        if args.with_screen_text:
            install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.ScreenText.desktop', 'Screen Text',
                                  text_command, visible=True, app_ids=['org.luma.ScreenText'],
                                  keywords=['OCR', '屏幕文字', 'pingmuwenzi'])
        if args.with_context_assistant:
            install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.ContextAssistant.desktop', 'Context Assistant',
                                  [*text_command, '--assistant'], visible=True, app_ids=['org.luma.ContextAssistant'],
                                  keywords=['offline assistant', '上下文助手', 'shangxiawenzhushou'])
        if args.with_continuity:
            transfer_command = [str(ROOT/'.local/venv/bin/python'), str(ROOT/'continuity/main.py')]
            install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.Continuity.desktop', 'Luma Transfer',
                                  transfer_command, visible=True, app_ids=['org.luma.Continuity'],
                                  keywords=['pair devices', 'continuity', '跨设备', '传输'])
        env.pop('LUMA_MANAGED_NOTES', None)
        env.pop('LUMA_MANAGED_FILES_TABS', None)
        demo = None
        if args.with_demo:
            demo_env = dict(qt_env, LUMA_TEST_INPUT_LOG=str(run / "input.txt"),
                            LUMA_IME_STATE_LOG=str(run / 'qt-ime.json'))
            if shell_qml_seeded:
                demo_env['QML_DISK_CACHE_PATH'] = shell_env['QML_DISK_CACHE_PATH']
            demo_env.pop("LUMA_CONTROL_TOKEN", None)
            demo_env.pop('LUMA_MANAGED_NOTES', None)
            demo_env.pop('LUMA_APPLICATION_INSTANCE', None)
            demo = launch([str(ROOT / ".local/venv/bin/python"), "shell/main.py", "--demo"], "demo", demo_env,
                          hold_application=True)
            application_model.track(demo, 'org.luma.Notes.desktop', 'default', 'Luma Notes', ['org.luma.Probe'])
        app_env = dict(env)
        # Only Luma's own clients draw their title bars. Let other Qt apps
        # use the decorations shipped with their own Wayland platform plugin.
        if 'QT_WAYLAND_DISABLE_WINDOWDECORATION' not in os.environ:
            app_env.pop('QT_WAYLAND_DISABLE_WINDOWDECORATION', None)
        else:
            app_env['QT_WAYLAND_DISABLE_WINDOWDECORATION'] = os.environ['QT_WAYLAND_DISABLE_WINDOWDECORATION']
        if args.with_portal:
            app_env.setdefault('QT_WAYLAND_DECORATION', 'adwaita')
            if app_env['QT_WAYLAND_DECORATION'] == 'adwaita':
                app_env['XDG_DATA_DIRS'] = os.pathsep.join((str(ROOT / 'ui/qt'), app_env['XDG_DATA_DIRS']))
        if popup_preedit:
            app_env['FCITX_NO_PREEDIT_APPS'] = bus_env['FCITX_NO_PREEDIT_APPS']
        app_env.pop("LUMA_CONTROL_TOKEN", None)
        app_env.pop("DISPLAY", None)
        if cast_runtime is not None:
            from screencast_runtime import client_environment as cast_client_environment
            app_env = cast_client_environment(app_env, cast_runtime, runtime/'pipewire-client')
        gtk = gtk4 = chromium = x11 = None
        if args.with_gtk or args.with_x11 or args.with_gtk4 or args.with_gtk4_x11:
            compat = ROOT / ".local/compat/usr"
            gtk_env = dict(app_env, GDK_BACKEND="wayland", GTK_CSD="1",
                           WAYLAND_DEBUG=os.environ.get("LUMA_CLIENT_WAYLAND_DEBUG", "0"),
                           PYTHONPATH=str(compat / "lib/python3/dist-packages"),
                           GI_TYPELIB_PATH=str(compat / "lib/x86_64-linux-gnu/girepository-1.0"),
                           LD_LIBRARY_PATH=str(compat / "lib/x86_64-linux-gnu") + ":" + app_env.get("LD_LIBRARY_PATH", ""),
                           LUMA_GTK_STATE_LOG=str(run / "gtk-state.json"),
                           LUMA_GTK_GEOMETRY_LOG=str(run / "gtk-geometry.json"))
            if args.with_gtk or args.with_x11:
                install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.GtkProbe.desktop', 'GTK Probe',
                                      ['/usr/bin/python3', str(ROOT / 'tests/clients/gtk_probe.py')])
            if args.with_gtk:
                gtk = launch(["/usr/bin/python3", "tests/clients/gtk_probe.py"], "gtk", gtk_env,
                             hold_application=True)
                application_model.track(gtk, 'org.luma.GtkProbe.desktop', 'validation', 'GTK Probe', ['gtk_probe.py'])
            if args.with_gtk4 or args.with_gtk4_x11:
                command = ['/usr/bin/python3', str(ROOT / 'tests/clients/gtk4_menu_probe.py')]
                install_fixture_entry(env['XDG_DATA_HOME'], 'org.luma.Gtk4MenuProbe.desktop', 'GTK 4 Menu Probe', command)
                gtk4_env = dict(gtk_env, GSK_RENDERER='cairo')
                if args.with_gtk4_x11:
                    gtk4_env.update(DISPLAY=f':{xdisplay}', XAUTHORITY=env['LUMA_XWAYLAND_AUTH'], GDK_BACKEND='x11')
                    gtk4_env.pop('WAYLAND_DISPLAY', None)
                gtk4 = launch(command, 'gtk4', gtk4_env, hold_application=True)
                application_model.track(gtk4, 'org.luma.Gtk4MenuProbe.desktop', 'validation', 'GTK 4 Menu Probe',
                                        ['org.luma.Gtk4MenuProbe'])
            if args.with_x11:
                x11_env = dict(gtk_env, DISPLAY=f":{xdisplay}", XAUTHORITY=env["LUMA_XWAYLAND_AUTH"],
                               GDK_BACKEND="x11", LUMA_GTK_TITLE="Luma X11 Probe",
                               LUMA_GTK_STATE_LOG=str(run / "x11-state.json"),
                               LUMA_GTK_GEOMETRY_LOG=str(run / "x11-geometry.json"))
                x11_env.pop("WAYLAND_DISPLAY", None)
                # Keep the built-in X11 probe on XIM so it exercises the
                # service even when installed apps have a GTK D-Bus module.
                x11_env['GTK_IM_MODULE'] = 'xim' if args.with_x11_ime else 'gtk-im-context-simple'
                x11 = launch(["/usr/bin/python3", "tests/clients/gtk_probe.py"], "x11", x11_env,
                             hold_application=True)
                application_model.track(x11, 'org.luma.GtkProbe.desktop', 'validation-x11', 'GTK Probe', ['Gtk_probe.py'])
        if args.with_chromium:
            ime_flags = ['--enable-wayland-ime', '--wayland-text-input-version=3'] if args.with_ime else []
            chromium_page = (ROOT / "tests/clients/chromium.html").as_uri()
            chromium_env = app_env.copy()
            trace_flags = []
            if os.environ.get('LUMA_CHROMIUM_INPUT_TRACE') == '1':
                chromium_page += '?luma-input-trace=1'
                chromium_env['WAYLAND_DEBUG'] = 'client'
                trace_flags = ['--enable-logging=stderr']
            chromium = launch([str(args.chromium_executable or 'chromium'), "--ozone-platform=wayland", "--disable-gpu",
                               *ime_flags, *trace_flags,
                               "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
                               "--disable-component-update", "--password-store=basic",
                               "--user-data-dir=" + str(run / "chromium-profile"),
                               "--window-size=640,480", "--app=" + chromium_page],
                              "chromium", chromium_env)
        application_model.save(run / 'application-launches.json')
        recovery = None
        if session_profile is not None:
            recovery = ApplicationRecovery(Path(env['XDG_STATE_HOME']) / 'applications.json', {
                'org.luma.Notes.desktop': (tuple(notes_command), 'org.luma.Probe'),
                'org.luma.Settings.desktop': (tuple(settings_command), 'org.luma.Settings'),
                'org.luma.Files.desktop': (tuple(files_command), 'org.luma.Files'),
            }, restore=args.restore_apps)
        documents = (DocumentRecovery(Path(env['XDG_STATE_HOME']) / 'document-recovery.json')
                     if args.restore_documents else None)
        if args.with_portal:
            portal_worker, portal_launcher = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        if args.files or args.file_upload:
            reveal_worker, reveal_gateway = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        application_service = ApplicationService(application_model, runtime, run, app_env,
            with_ime=args.with_ime, qt5_plugins=qt5_plugins,
            bootstrap_capability=worker_capability, recovery=recovery,
            file_reveals=(reveal_worker, tuple(files_command)) if reveal_worker else None,
            files_fonts=(tuple(files_command), verified_fonts) if verified_fonts is not None else None,
            notes_cache=(tuple(notes_command), shell_env['QML_DISK_CACHE_PATH']) if shell_qml_seeded else None,
            document_recovery=documents, portal_socket=portal_worker,
            usage_state=env['XDG_STATE_HOME'] if args.with_usage_time else None,
            owned_processes=[process for process in (demo, gtk, gtk4, x11) if process is not None])
        worker_capability = None
        portal_backend=portal_frontend=portal_permission=None
        if args.with_portal:
            from portal_frontend import environment as portal_environment
            from portal_frontend_build import verify as portal_frontend_binary
            portal_env,portal_prefix=portal_environment(env)
            if modern_portal:
                from portal_upstream_runtime import environment as modern_portal_environment

                if 'LD_LIBRARY_PATH' in env:
                    portal_env['LD_LIBRARY_PATH'] = env['LD_LIBRARY_PATH']
                else:
                    portal_env.pop('LD_LIBRARY_PATH', None)
                portal_env = modern_portal_environment(portal_env, modern_portal, runtime)
                frontend_binary = modern_portal/'libexec/xdg-desktop-portal'
            else:
                frontend_binary = portal_frontend_binary(upstream=args.with_upstream_portal)
            if args.with_document_portal:
                protect_document_database(portal_env['XDG_DATA_HOME'])
            launch_portal_store = partial(launch, umask=0o077)
            permission_owner = PortalNameOwner('org.freedesktop.impl.portal.PermissionStore', portal_env)
            permission_binary = str(frontend_binary.with_name('xdg-permission-store'))
            permission_command = [permission_binary]
            if modern_portal:
                permission_command = ['/usr/bin/python3', 'scripts/portal_permission_bridge.py',
                                      permission_binary, str(runtime)]
            portal_permission = PortalProcess('permission',
                ['setpriv', '--pdeathsig', 'TERM', *permission_command],
                portal_env, None, launch_portal_store, children, run, owner=permission_owner)
            wait_until(portal_permission.ready, children)
            if args.with_document_portal:
                from portal_documents import DocumentMount, DocumentPortal
                document_mount = DocumentMount(xdg_runtime, portal_prefix, bus_address, run)
                document_binary = str(frontend_binary.with_name('xdg-document-portal'))
                document_command = [document_binary, '--verbose']
                if modern_portal:
                    document_command = ['/usr/bin/python3', 'scripts/portal_document_receipts.py',
                                        document_binary, str(runtime)]
                portal_documents = DocumentPortal('documents',
                    ['setpriv', '--pdeathsig', 'TERM', *document_command],
                    portal_env, None, launch_portal_store, children, run, owner=document_mount)
                wait_until(portal_documents.ready, children)
            screenshot_fd = screenshot_portal.fileno()
            launch_fd = portal_launcher.fileno()
            backend_fds = (screenshot_fd, launch_fd)
            cast_arguments = []
            frontend_env = portal_env
            if cast_portal is not None:
                from screencast_runtime import environment as cast_environment
                cast_fd = cast_portal.fileno()
                backend_fds += (cast_fd,)
                cast_arguments = ['--screencast-fd', str(cast_fd), '--screencast-dir', str(cast_directory)]
                frontend_env = cast_environment(portal_env, cast_runtime, cast_directory)
                if 'LD_LIBRARY_PATH' in portal_env:
                    frontend_env['LD_LIBRARY_PATH'] = portal_env['LD_LIBRARY_PATH']
                else:
                    frontend_env.pop('LD_LIBRARY_PATH', None)
            if args.with_upstream_portal or cast_portal is not None:
                descriptors = runtime/'portal-descriptors'
                descriptors.mkdir(mode=0o700)
                config = (ROOT/'portal/luma.portal').read_text()
                if cast_portal is not None:
                    config = config.replace('Interfaces=', 'Interfaces=org.freedesktop.impl.portal.ScreenCast;', 1)
                if args.with_upstream_portal:
                    config = config.replace('Interfaces=', 'Interfaces=org.freedesktop.impl.portal.Lockdown;', 1)
                    # Both the descriptor and its selection config are read from this directory.
                    (descriptors/'portals.conf').write_text('[preferred]\ndefault=luma\n')
                (descriptors/'luma.portal').write_text(config)
                frontend_env = dict(frontend_env, XDG_DESKTOP_PORTAL_DIR=str(descriptors))
            portal_backend = PortalProcess('backend',
                ['/usr/bin/python3', 'scripts/portal_backend.py', '--state-log', str(run/'portal-state.json'),
                 '--screenshot-fd', str(screenshot_fd), '--open-uri-fd', str(launch_fd),
                 '--frontend-executable', str(frontend_binary), *(['--screen-text'] if args.with_screen_text else []),
                 *(['--document-portal'] if args.with_document_portal else []),
                 *(['--with-file-manager'] if args.with_upstream_portal else []),
                 *(['--observe-portal-launches'] if modern_portal or args.with_upstream_portal else []),
                 *(['--observe-chooser-hints'] if modern_portal else []),
                 *(['--prime-mime-monitor'] if modern_portal else []),
                 *cast_arguments],
                qt_env, 'LUMA_PORTAL_READY', launch, children, run, pass_fds=backend_fds)
            wait_until(portal_backend.ready, children)
            # Debian installs chromium.desktop, but Chromium registers its
            # reverse-DNS ID with the host portal. Keep the fallback private
            # to the frontend and lower priority than any packaged entry.
            chromium_entry = Path('/usr/share/applications/chromium.desktop')
            data_dirs = frontend_env.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share'
            if (modern_portal and '/usr/share' in data_dirs.split(os.pathsep)
                    and chromium_entry.is_file() and os.access('/usr/bin/chromium', os.X_OK)
                    and not chromium_entry.with_name('org.chromium.Chromium.desktop').exists()):
                aliases = runtime/'portal-applications'
                (aliases/'applications').mkdir(parents=True, mode=0o700)
                (aliases/'applications/org.chromium.Chromium.desktop').symlink_to(chromium_entry)
                frontend_env = dict(frontend_env, XDG_DATA_DIRS=data_dirs + os.pathsep + str(aliases))
            portal_frontend = PortalProcess('frontend',
                ['setpriv', '--pdeathsig', 'TERM', str(frontend_binary), '--verbose'],
                frontend_env, 'org.freedesktop.portal.Desktop acquired', launch, children, run)
            wait_until(portal_frontend.ready, children)
            if modern_portal:
                # Let GIO claim its directory watcher before the Shell and catalog.
                wait_until(lambda: 'LUMA_PORTAL_MIME_PROBED' in portal_backend.log.read_text(errors='replace'),
                           children, timeout=5)
                shell = launch_shell("shell")

        # Release bundles already ship Files bytecode. Only warm the
        # session cache when the preview would otherwise compile on demand.
        files_cache = None
        if (interactive and args.with_remote and not (ROOT/'files/Files.qmlc').is_file()
                and not qt_env.get('QML_DISABLE_DISK_CACHE')):
            try:
                files_cache = launch([str(ROOT/'.local/venv/bin/python'), 'scripts/cache-files-qml.py'],
                                     'files-cache', dict(qt_env, QT_QPA_PLATFORM='offscreen'), umask=0o077)
            except OSError as error:
                print(f'Could not prepare Files QML cache: {error}', file=sys.stderr)

        # Closing the supervisor end interrupts the worker's idle selector.
        try:
            stop_reader, application_model_wake = socket.socketpair()
        except OSError:
            stop_reader = None  # Fall back to polling the stop event.
        application_model_worker = threading.Thread(target=application_service.serve,
            args=(application_model_stop, stop_reader), daemon=True, name='luma-applications')
        application_model_worker.start()

        def portal_state():
            documents = (portal_documents.state() if portal_documents else
                         dict(portal_documents='not_started', portal_documents_pid=None, portal_document_state=None))
            if not portal_backend:
                return dict(portal_status='disabled', portal_backend_pid=None, portal_frontend_pid=None,
                            portal_permission_pid=None, **documents)
            status = next((component.status for component in (portal_documents, portal_permission, portal_backend,
                                                                portal_frontend)
                           if component is not None and component.status != 'running'), 'running')
            return dict(portal_status=status, **portal_permission.state(), **portal_backend.state(),
                        **portal_frontend.state(), **documents)
        if args.agent_browser:
            browser_gateway, peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with peer:
                # Never inherit the user's browser profile, desktop bus, session
                # credentials or the authority to issue Core control commands.
                home = run/'agent-browser-home'
                home.mkdir(mode=0o700)
                browser_env = agent_browser_environment(env, home, desktop_defaults)
                browser_process = launch([str(ROOT/'.local/venv/bin/python'), '-B', 'scripts/agent_browser.py',
                                          str(args.agent_browser), str(peer.fileno())],
                                         'agent-browser', browser_env, (peer.fileno(),), umask=0o077)
                browser_gateway.settimeout(10)
                if browser_gateway.recv(16) != b'ready':
                    raise RuntimeError('Managed browser service unavailable')
                browser_gateway.settimeout(None)
        remote_generation = 0
        exporter_generation = 0
        remote_layout_poll = 0
        gateway_port = args.remote_port
        gateway_token = None
        gateway_pids = set()
        remote_environment = None
        rfb_socket = runtime / 'rfb.sock'

        def remote_pids():
            return [process.pid for process in (exporter, gateway) if process is not None and process.poll() is None]

        def stop_gateway(*, signalled=False):
            nonlocal gateway
            if gateway is not None:
                if not signalled and gateway.poll() is None:
                    gateway.terminate()
                try:
                    gateway.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    gateway.kill()
                    gateway.wait()
                if gateway in children:
                    children.remove(gateway)
                gateway = None
            (run / 'remote-url').unlink(missing_ok=True)
            (run / 'remote.json').unlink(missing_ok=True)
            if manifest is not None:
                manifest['remote'] = None

        def start_exporter(next_source=None):
            nonlocal exporter, exporter_identity, remote_environment, exporter_generation, frame_supervisor
            if exporter is not None or os.path.lexists(rfb_socket):
                raise RuntimeError('Cannot replace an exporter within an existing source epoch')
            remote_environment = {key: value for key, value in env.items()
                                  if not key.startswith(('LUMA_FENCE_', 'X11VNC_')) and key not in (
                                      'LUMA_CONTROL_TOKEN', 'WAYLAND_DISPLAY', 'LD_PRELOAD',
                                      'MAX_KEYREPEAT', 'MODTWEAK_LOWEST', 'SET_DEFER',
                                      'LUMA_REMOTE_RECONNECT_TOKEN')}
            remote_environment.update(XDG_SESSION_TYPE='wayland' if args.headless else 'x11',
                                      LD_LIBRARY_PATH=str(exporter_build.libdir),
                                      LUMA_REMOTE_INPUT_SOURCE=next_source or source_epoch)
            exporter_generation += 1
            if args.headless:
                frame_supervisor, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                frame_supervisor.settimeout(1)
                with frame_peer, receiver:
                    fds = (frame_peer.fileno(), receiver.fileno())
                    exporter = launch([str(exporter_build.binary), *map(str, fds), str(rfb_socket)],
                                      f'remote-exporter-{exporter_generation}',
                                      headless_frame_environment(remote_environment), fds)
            else:
                if args.remote_stock_capture:
                    # The compositor receives input separately, so the capture
                    # process cannot use x11vnc's recent-input timing reduction.
                    capture_options = ['-viewonly', '-rfbversion', '3.8', '-nocursorpos',
                                       '-wait', '8', '-defer', '0']
                else:
                    remote_environment.update(LUMA_FENCE_PROTO='1', LUMA_FENCE_MODIFIERS='1')
                    # Send updates immediately during recent input and retain the
                    # idle cadence. Keep the legacy exporter on its checked XKB path.
                    capture_options = ['-setdefer', '-1', '-clear_all',
                                       '-xkb', '-noadd_keysyms', '-cursor_drag']
                exporter = launch([str(exporter_build.binary), '-display', env['DISPLAY'],
                                   '-auth', env['XAUTHORITY'], '-unixsock', str(rfb_socket),
                                   '-id', host_window, '-xrandr', 'resize',
                                   '-rfbport', '0', '-rfbportv6', '0', '-forever', '-shared', '-nopw',
                                   # Scheduling hints only; not measured end-to-end rates.
                                   '-speeds', '0,100000,1',
                                   '-nosel', '-noxrecord', '-nowireframe', '-noscrollcopyrect',
                                   # Accept large MIT-SHM changes, including full-window damage.
                                   '-xdamage', '-xd_area', '0', '-noremote', *capture_options],
                                  f'remote-exporter-{exporter_generation}', remote_environment)
            wait_until(rfb_socket.exists, [exporter])
            exporter_identity = exporter_build.verify_process(exporter, rfb_socket, next_source or source_epoch)
            if capture_recovery is not None:
                capture_recovery.track(rfb_socket, exporter_identity)

        def start_gateway():
            nonlocal gateway, remote_generation
            stop_gateway()
            current = exporter_build.verify_process(exporter, rfb_socket, source_epoch)
            if current != exporter_identity:
                raise SourceFailure('source_identity_mismatch', 'Exporter identity changed; refusing gateway restart')
            remote_generation += 1
            # The gateway loads the bundled websockify directly. Avoid importing
            # the host's optional NumPy stack for WebSocket framing.
            gateway = launch(['/usr/bin/python3', '-B', '-S', 'remote/gateway_entry.py', 'remote/gateway.py', '--run', str(run),
                              '--socket', str(rfb_socket), '--source-epoch', source_epoch,
                              '--exporter-pid', str(exporter.pid),
                              '--exporter-start-ticks', exporter_identity['start_ticks'],
                              *(['--view-only-capture'] if args.remote_stock_capture or args.headless else []),
                              *(['--interactive-preview'] if interactive else []),
                              *(['--low-bandwidth'] if args.low_bandwidth else []),
                              *(['--listen-port', str(gateway_port)] if gateway_port is not None else []),
                              *args.gateway_idle_flags,
                              *(['--password-file', str(args.remote_password_file)] if args.remote_password_file else []),
                              *(['--https-origin', args.remote_https_origin] if args.remote_https_origin else []),
                              *(['--follow-window'] if follow_remote_window else []),
                              *(['--ime'] if args.with_ime else []),
                              *(['--audio'] if args.with_remote_audio else []),
                              *(['--microphone'] if args.with_remote_microphone else []),
                              *transfers,
                              *(['--reveal-fd', str(reveal_gateway.fileno())] if reveal_gateway else []),
                              *(['--agent-browser-fd', str(browser_gateway.fileno())] if browser_gateway else []),
                              *(['--video-address', args.remote_video_address, '--video-window', host_window,
                                 '--video-runtime', os.environ.get('LUMA_WEBRTC_RUNTIME', str(ROOT / '.local/webrtc'))]
                                if args.remote_video_address else []),
                              *(['--video-client-address', args.remote_video_client_address]
                                if args.remote_video_client_address is not None else []),
                              *(['--video-turn-config', str(args.remote_video_turn_config)] if args.remote_video_turn_config else [])],
                             f'remote-gateway-{remote_generation}',
                             dict(remote_environment, LUMA_REMOTE_RECONNECT_TOKEN=gateway_token)
                             if gateway_token else remote_environment,
                             tuple(s.fileno() for s in (reveal_gateway, browser_gateway) if s))
            gateway_pids.add(gateway.pid)
            if frame_supervisor is not None:
                lifetime = os.pidfd_open(gateway.pid)
                try:
                    if socket.send_fds(frame_supervisor, [gateway.pid.to_bytes(4, sys.byteorder)], [lifetime]) != 4:
                        raise RuntimeError('Incomplete capture gateway registration')
                    if capture_recovery is not None:
                        capture_recovery.permit_gateway(gateway.pid, lifetime)
                finally:
                    os.close(lifetime)
            # This is HTTP readiness only. The core may still be draining an
            # old owner, so the browser must use the gateway's live /session.
            wait_until(lambda: (run / 'remote.json').exists(), [exporter, gateway])
            metadata = json.loads((run / 'remote.json').read_text())
            expected = dict(pid=gateway.pid, source_epoch=source_epoch, exporter_pid=exporter.pid,
                            exporter_start_ticks=exporter_identity['start_ticks'])
            if any(str(metadata.get(key)) != str(value) for key, value in expected.items()):
                raise RuntimeError('Gateway readiness metadata does not match this source')
            if gateway_port is not None and metadata.get('port') != gateway_port:
                raise RuntimeError('Gateway readiness metadata does not match the requested port')
            if use_xvfb:
                subprocess.run(['xdotool', 'windowfocus', '--sync', host_window],
                               env=env, check=True, capture_output=True)
            return metadata

        def recover_headless_exporter():
            nonlocal exporter, exporter_identity, frame_supervisor, frame_peer
            nonlocal source_epoch, gateway_port, gateway_token
            old = exporter
            stage = 'retirement_unconfirmed'
            try:
                check_stop()
                if manifest['remote_exporter_restarts'] >= capture_recovery.restart_limit:
                    stage = 'restart_limit'
                    raise SourceFailure('exporter_exited', 'Capture replacement limit reached')
                if remote_circuit_open:
                    stage = 'gateway_unavailable'
                    raise SourceFailure('exporter_exited', 'Gateway recovery was already suspended')
                if (old.returncode is None or old.pid != exporter_identity['pid']
                        or source_epoch != exporter_identity['source_epoch']):
                    stage = 'exporter_identity_mismatch'
                    raise SourceFailure('source_identity_mismatch', 'Unconfirmed capture exit')
                # Reaping the adapter does not prove that the previous owner
                # has stopped delivering input. Wait for both acknowledgements.
                terminal = capture_recovery.retire()
                stop_gateway()
                manifest.update(remote_status='recovering_exporter', remote_pids=remote_pids())
                save_manifest()
                wait_until(lambda: capture_recovery.drained(terminal, check_stop), [compositor], timeout=2)
                stage = 'socket_identity_mismatch'
                if os.path.lexists(run / 'remote-source-fault.json'):
                    raise SourceFailure('source_identity_mismatch', 'Capture source fault recorded')
                frame_supervisor.close()
                frame_supervisor = None
                capture_recovery.remove_retired(rfb_socket, exporter_identity)
                children.remove(old)
                exporter = exporter_identity = None
                stage = 'exporter_start_failed'
                next_source = secrets.token_hex(16)
                frame_core, frame_peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
                with frame_core, frame_peer:
                    start_exporter(next_source)
                    check_stop()
                    stage = 'frame_bind_unconfirmed'
                    capture_recovery.bind(frame_core, next_source, terminal)
                source_epoch = next_source
                supervisor_metadata.update(source_epoch=source_epoch, remote_input=supervisor.snapshot)
                manifest.update(remote_input_source=source_epoch, remote_exporter=exporter_identity)
                # Never carry over a layout change's reconnect token.
                gateway_port, gateway_token = args.remote_port, None
                stage = 'gateway_unconfirmed'
                metadata = start_gateway()

                def registered():
                    state = supervisor.status(check_stop)
                    if (state['phase'] == 'blocked' or state['capture_gateway_pid'] != gateway.pid
                            or not state['capture_frame_required'] or state['capture_replacing']):
                        raise RuntimeError('New capture gateway lost its authorization')
                    return state['owner_pid'] == gateway.pid

                wait_until(registered, [compositor, exporter, gateway], timeout=2)
                persist_supervisor()
                manifest.update(remote=metadata, remote_status='running', remote_error=None,
                                remote_exporter_recovery_error=None, remote_pids=remote_pids())
                manifest['remote_restarts'] += 1
                manifest['remote_exporter_restarts'] += 1
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                check_stop()
                manifest['remote_exporter_recovery_error'] = stage
                fail_remote_source(error.reason if isinstance(error, SourceFailure)
                                   else 'source_configuration_changed')
                stop_gateway()
                if exporter is not None and exporter is not old:
                    exporter.terminate()
                    try:
                        exporter.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        exporter.kill()
                        exporter.wait()
                if frame_supervisor is not None:
                    frame_supervisor.close()
                    frame_supervisor = None
                capture_recovery.close()
                print(f'Capture replacement stopped at {stage} ({type(error).__name__})', file=sys.stderr)

        def change_remote_keyboard_layout(pending, state):
            nonlocal exporter, exporter_identity, source_epoch, gateway_port, gateway_token
            change = pending['next']
            current = pending['current']
            revision = change['revision']
            if state['phase'] not in ('draining', 'fenced') or not state['changing_layout']:
                raise RuntimeError('The old remote keyboard layout is not retiring')
            terminal = state['expected_terminal']
            if type(terminal) is not int or terminal < 1:
                raise RuntimeError('The retiring remote lease has no terminal boundary')
            link = (run/'remote-url').read_text().strip()
            port = manifest['remote']['port']
            query = re.escape(f'?lite=1&hd={int(not args.low_bandwidth)}') if interactive else ''
            match = re.fullmatch(rf'http://127\.0\.0\.1:{port}/{query}#token=([A-Za-z0-9_-]{{43}})', link)
            if match is None:
                raise RuntimeError('Cannot preserve the remote browser session')
            identity = exporter_build.verify_process(exporter, rfb_socket, source_epoch)
            if identity != exporter_identity:
                raise SourceFailure('source_identity_mismatch', 'The retiring exporter identity changed')
            stop_gateway()
            deadline = time.monotonic() + 2
            while True:
                _, state = supervisor.keyboard_layout_status(check_cancel=check_stop)
                if (state['phase'] == 'fenced' and state['terminal_count'] == terminal
                        and state['owner_peer_id'] is None and not state['marker_down']):
                    break
                if state['phase'] == 'blocked' or time.monotonic() >= deadline or exporter.poll() is not None:
                    raise RuntimeError('The old remote input did not reach its terminal boundary')
                time.sleep(.05)
            if exporter.poll() is not None:
                raise SourceFailure('exporter_exited', 'The retiring exporter exited before the supervised stop')
            if reported_source_fault() is not None:
                raise SourceFailure('source_identity_mismatch', 'The old gateway reported an exporter identity fault')
            next_source = secrets.token_hex(16)
            if args.headless:
                # This adapter only reads pixels. Keep its private frame channel,
                # but verify the same process and socket before rotating input.
                if exporter_build.verify_process(exporter, rfb_socket, source_epoch) != identity:
                    raise SourceFailure('source_identity_mismatch', 'The headless capture process changed')
                exporter_identity = dict(identity, source_epoch=next_source)
                remote_environment['LUMA_REMOTE_INPUT_SOURCE'] = next_source
                applied = True
            else:
                applied = replace_x11_layout(identity, current, change, next_source)
            layout = supervisor.commit_keyboard_layout(next_source, revision, applied)
            source_epoch = next_source
            supervisor_metadata['source_epoch'] = source_epoch
            supervisor_metadata['remote_input'] = supervisor.snapshot
            gateway_port, gateway_token = port, match[1]
            manifest.update(remote_input_source=source_epoch, remote_keyboard_layout=layout,
                            remote_exporter=exporter_identity)
            try:
                manifest.update(remote=start_gateway(), remote_status='running', remote_error=None)
            except SourceFailure:
                raise
            except (RuntimeError, TimeoutError, OSError, ValueError, subprocess.SubprocessError) as error:
                # An already verified exporter can wait for the normal gateway retry.
                stop_gateway()
                manifest.update(remote_status='recovering_gateway', remote_error=type(error).__name__)
            manifest['remote_pids'] = remote_pids()
            persist_supervisor()
            save_manifest()

        def replace_x11_layout(identity, current, change, next_source):
            nonlocal exporter, exporter_identity
            revision = change['revision']
            exporter.terminate()
            try:
                exporter.wait(timeout=2)
            except subprocess.TimeoutExpired:
                exporter.kill()
                exporter.wait(timeout=2)
            children.remove(exporter)
            exporter = None
            if os.path.lexists(rfb_socket):
                info = rfb_socket.lstat()
                if (not stat.S_ISSOCK(info.st_mode)
                        or (info.st_dev, info.st_ino) != (identity['rfb_socket_dev'], identity['rfb_socket_inode'])):
                    raise SourceFailure('source_identity_mismatch', 'The retiring exporter socket changed')
                rfb_socket.unlink()
            exporter_identity = None

            def install_layout(selection, phase):
                names = (selection['layout'], selection['variant']) if selection['layout'] else ()
                run_input_setup('--configure-remote-keys', f'remote-keyboard-{revision}-{phase}', run, env, 3, *names,
                                check_stop=check_stop)

            applied = True
            try:
                install_layout(change, 'apply')
            except (RuntimeError, TimeoutError, OSError, subprocess.SubprocessError):
                install_layout(current, 'restore')
                applied = False
            # Only the new, verified exporter may give the next source its owner.
            start_exporter(next_source)
            return applied

        def reported_source_fault():
            path = run / 'remote-source-fault.json'
            if exporter_identity is None or not path.exists():
                return None
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(fd, 'rb') as stream:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        return None
                    data = stream.read(4097)
                if len(data) > 4096:
                    return None
                fault = json.loads(data)
                if not isinstance(fault, dict):
                    return None
                expected = dict(source_epoch=source_epoch, exporter_pid=exporter_identity['pid'],
                                exporter_start_ticks=exporter_identity['start_ticks'],
                                reason='exporter_identity_mismatch')
                if (any(str(fault.get(key)) != str(value) for key, value in expected.items()) or
                        type(fault.get('gateway_pid')) is not int or fault['gateway_pid'] not in gateway_pids):
                    return None
                return fault
            except (OSError, ValueError):
                return None

        remote_metadata = None
        initial_remote_status = 'disabled'
        initial_remote_error = None
        if args.with_remote:
            try:
                start_exporter()
                remote_metadata = start_gateway()
                initial_remote_status = 'running'
            except (RuntimeError, TimeoutError, OSError, ValueError, subprocess.SubprocessError) as error:
                initial_remote_error = type(error).__name__
                stop_gateway()
                if isinstance(error, SourceFailure) or exporter_identity is None or exporter.poll() is not None:
                    reason = (error.reason if isinstance(error, SourceFailure) else
                              'exporter_exited' if exporter is not None and exporter.poll() is not None else
                              'source_configuration_changed')
                    fail_remote_source(reason)
                    initial_remote_status = 'source_blocked'
                else:
                    initial_remote_status = 'restart_limited'
                print(f'Remote startup failed; preserving applications: {error}', file=sys.stderr)
        usage_process = (launch(['/usr/bin/python3', 'scripts/usage_time.py'], 'usage-time',
                                {key: value for key, value in env.items() if key != 'LUMA_CONTROL_TOKEN'})
                         if args.with_usage_time else None)
        reader_enabled = args.with_orca or args.with_orca_runtime is not None
        if core_recovery:
            previous_reader = core_recovery.last_manifest.get('screen_reader', {})
            reader_enabled = previous_reader.get('requested_enabled', reader_enabled)
        reader = (ScreenReader(runtime, reader_runtime, env, launch, children.remove, enabled=reader_enabled)
                  if reader_runtime else None)
        reader_state = reader.state if reader else dict(status='disabled')
        host_backend, backend_label = (
            ('headless', 'Mesa software / Smithay surfaceless EGL') if args.headless else
            ('x11', 'Xvfb + Mesa software / Smithay winit') if use_xvfb else
            ('wayland', 'Wayland + Mesa software / Smithay winit')
        )
        manifest = {"session_pid": os.getpid(), "display": env.get("DISPLAY"),
                    "host_backend": host_backend,
                    "collaboration_browser": args.collaboration_browser,
                    "agent_browser": browser_process is not None,
                    "agent_documents": args.agent_documents,
                    "session_status": "running", "session_failure": None,
                    "session_profile": str(session_profile.path) if session_profile else None,
                    "usage_time_pid": usage_process.pid if usage_process else None,
                    "host_window": int(host_window) if host_window is not None else None,
                    "max_output_size": maximum_output,
                    "session_start_ticks": Path('/proc/self/stat').read_text().split(') ', 1)[1].split()[19],
                    "xauthority": env.get("XAUTHORITY"), "runtime": str(runtime), "xdg_runtime_dir": str(xdg_runtime),
                    "wayland_display": env["WAYLAND_DISPLAY"], "compositor_pid": compositor.pid,
                    "session_lock": "pam" if args.with_lock_screen else
                                    "external" if args.session_locker else "disabled",
                    "remote_lock_on_leave": args.remote_lock_on_leave,
                    "locker_retry_supported": args.session_locker is not None,
                    "logind_lock": args.with_logind_lock,
                    "logind_sleep_lock": args.with_logind_sleep_lock,
                    "logind_locked_hint": args.with_logind_locked_hint,
                    "logind_lock_retry_supported": logind_monitor is not None,
                    **(logind_monitor.snapshot() if logind_monitor else
                       dict(logind_lock_pid=None, logind_lock_status='disabled')),
                    "dbus_pid": session_bus.pid,
                    "compositor_build": compositor_build,
                    "keyboard_layout": keyboard_layout[0] if keyboard_layout else None,
                    "keyboard_variant": (keyboard_layout[1] or None) if keyboard_layout else None,
                    "keyboard_layout_origin": keyboard_origin, "keyboard_layout_invalid": keyboard_invalid,
                    "host_keyboard": host_keyboard,
                    "shell_pid": shell.pid, "demo_pid": demo.pid if demo else None,
                    "qt_wayland": args.qt_wayland,
                    "qt_build": qt_build,
                    "gtk3_runtime": None,
                    "font_profile": env['LUMA_FONT_PROFILE'],
                    "shell_qt_build": shell_qt_build,
                    "gtk_pid": gtk.pid if gtk else None, "chromium_pid": chromium.pid if chromium else None,
                    "gtk4_pid": gtk4.pid if gtk4 else None,
                    "x11_pid": x11.pid if x11 else None, "xwayland_display": f":{xdisplay}" if xdisplay is not None else None,
                    "xwayland_authority": env.get("LUMA_XWAYLAND_AUTH"),
                    **xwayland_state,
                    "ime_pid": ime.pid if ime else None, "ime_versions": ime_versions, "x11_ime": args.with_x11_ime,
                    "stock_ime": args.stock_ime,
                    "terminal_backend": args.terminal_backend,
                    "ime_backports_root": str(ime_backports_root) if ime_backports_root else None,
                    "screen_reader": reader_state,
                    **portal_state(),
                    "remote": remote_metadata, "remote_restarts": 0,
                    "remote_restart_requests": 0, "remote_restart_request_outcome": None,
                    "remote_status": initial_remote_status, "remote_error": initial_remote_error,
                    "remote_input_source": source_epoch, "remote_supervisor": supervisor_metadata,
                    "remote_exporter": exporter_identity, "recover_exporter": args.recover_exporter,
                    "remote_exporter_restarts": 0, "remote_exporter_recovery_error": None,
                    "remote_pids": remote_pids(),
                    "dbus_address": bus_address,
                    "backend": backend_label, "gpu_validation": False}
        manifest["shell_restarts"] = 0
        manifest["shell_status"] = "starting"
        manifest["shell_qml_seeded"] = shell_qml_seeded
        manifest["shell_last_exit"] = None
        manifest["shell_watchdog_observation_gap"] = None
        manifest["shell_started_ns"] = shell_started_ns
        manifest["shell_ready_ns"] = None
        manifest["ime_restarts"] = 0
        manifest["ime_status"] = "running" if ime else "disabled"
        manifest["ime_last_exit"] = None
        manifest["widgets"] = widget_host.state() if widget_host else {"status": "disabled"}
        from session_memory import release_startup_heap
        release_startup_heap()
        save_manifest()
        if not core_recovery:
            print(str(run), flush=True)
        restarts = []
        circuit_open = False
        startup_retries = 0
        health_retries = 0
        healthy_since_ns = next_probe_ns = probe_sent_ns = restart_deadline_ns = None
        shell_probe_written = False
        shell_watchdog_observation_gap = shell_timeout_details = None
        shell_early_sample = None
        last_shell_check_ns = time.monotonic_ns()
        ime_restarts = []
        ime_circuit_open = False
        ime_restart_deadline_ns = None
        remote_restarts = []
        remote_circuit_open = initial_remote_status in ('restart_limited', 'source_blocked')
        core_probe_sent_ns = None
        core_probe_written = False
        core_watchdog_observation_gap = None
        core_early_sample = None
        next_core_probe_ns = last_core_check_ns = time.monotonic_ns()
        while True:
            check_stop()
            if files_cache is not None and files_cache.poll() is not None:
                children.remove(files_cache)
                files_cache = None
            if browser_process is not None and browser_process.poll() is not None:
                manifest['agent_browser'] = False
                browser_process = None
                browser_gateway.close()
                browser_gateway = None
                save_manifest()
            response = watchdog_reply(core_health)
            if response == b'S':
                manifest['session_stop_reason'] = 'emergency_shortcut'
                stop(None, None)
                check_stop()
            if usage_process and manifest['usage_time_pid'] is not None and usage_process.poll() is not None:
                (runtime/'usage-time.ready').unlink(missing_ok=True)
                manifest['usage_time_pid'] = None
                save_manifest()
            if reader and reader.tick():
                save_manifest()
            if portal_frontend:
                portal_permission.tick()
                permission_ready = portal_permission.status == 'running'
                documents_ready = True
                if portal_documents:
                    peer = portal_backend.process
                    if (portal_documents.process is None or portal_documents.process.poll() is not None):
                        # End all requests owned by the old mount generation before restarting.
                        if peer is not None and peer.poll() is None:
                            peer.kill()
                    portal_documents.tick(enabled=permission_ready)
                    documents_ready = portal_documents.status == 'running'
                dependencies_ready = permission_ready and documents_ready
                portal_backend.tick(enabled=dependencies_ready)
                portal_frontend.tick(enabled=dependencies_ready and portal_backend.status == 'running')
                observed_portal = portal_state()
                if any(manifest[key] != value for key, value in observed_portal.items()):
                    manifest.update(observed_portal)
                    save_manifest()
            for component, process in (('display_backend', xvfb), ('compositor', compositor), ('session_bus', session_bus)):
                if process is None:
                    continue
                exit_code = process.poll()
                if exit_code is not None:
                    manifest['session_failure'] = dict(component=component, pid=process.pid, exit_code=exit_code,
                                                       detected_ns=time.monotonic_ns())
                    if process is session_bus:
                        raise RuntimeError(f"Session bus exited: {exit_code}")
                    raise RuntimeError(f"Core process {process.args[0]} exited: {exit_code}")
            if xwayland_supervisor:
                observed = xwayland_supervisor.observe(compositor.pid)
                if observed != xwayland_state:
                    xwayland_state = observed
                    manifest.update(xwayland_state)
                    save_manifest()
                if xwayland_retry_requested:
                    xwayland_retry_requested = False
                    if observed['xwayland_status'] in ('failed', 'restart_limited'):
                        compositor.send_signal(signal.SIGUSR1)
            if appmenu:
                appmenu.tick()
            now_ns = time.monotonic_ns()
            if bus_services and not bus_services.tick(session_bus, now_ns):
                bus_services = None
            if widget_host:
                widget_host.poll(now_ns)
                widget_state = widget_host.state()
                if manifest['widgets'] != widget_state:
                    manifest['widgets'] = widget_state
                    save_manifest()
            core_check_ns = time.monotonic_ns()
            core_check_gap_ns = core_check_ns - last_core_check_ns
            last_core_check_ns = core_check_ns
            if core_probe_sent_ns is not None:
                if response == b'A':
                    next_core_probe_ns = core_probe_sent_ns + PROBE_INTERVAL_NS
                    core_probe_sent_ns = None
                    core_watchdog_observation_gap = None
                elif core_watchdog_observation_gap is None and core_check_gap_ns >= PROBE_INTERVAL_NS:
                    # The observer itself was absent for an entire probe interval.
                    # Keep the outstanding probe and give it one observed window.
                    core_watchdog_observation_gap = dict(
                        probe_sent_ns=core_probe_sent_ns, observed_ns=core_check_ns,
                        gap_ns=core_check_gap_ns, deadline_ns=core_check_ns + CORE_PROBE_TIMEOUT_NS)
                    if core_early_sample is None:
                        core_early_sample = stalled_process_sample(compositor.pid)
                    manifest['core_watchdog_observation_gap'] = core_watchdog_observation_gap
                    save_manifest()
                elif core_check_ns >= (core_watchdog_observation_gap['deadline_ns'] if core_watchdog_observation_gap
                                       else core_probe_sent_ns + CORE_PROBE_TIMEOUT_NS):
                    sample = stalled_process_sample(compositor.pid)
                    # Sampling can block while the peer recovers. Keep a
                    # queued reply available for normal processing next tick.
                    if watchdog_reply(core_health, socket.MSG_PEEK) not in (b'A', b'S'):
                        core_unresponsive = True
                        manifest['session_failure'] = dict(component='compositor', pid=compositor.pid,
                                                           reason='health_timeout', probe_sent_ns=core_probe_sent_ns,
                                                           probe_written=core_probe_written, detected_ns=core_check_ns,
                                                           supervisor_check_gap_ns=core_check_gap_ns,
                                                           observation_gap=core_watchdog_observation_gap,
                                                           early_process_sample=core_early_sample, process_sample=sample)
                        compositor.kill()
                        raise RuntimeError("Compositor event loop did not answer its watchdog probe")
                elif core_early_sample is None and core_check_ns - core_probe_sent_ns >= CORE_PROBE_TIMEOUT_NS // 2:
                    core_early_sample = stalled_process_sample(compositor.pid)
            elif core_check_ns >= next_core_probe_ns:
                try:
                    core_probe_written = core_health.send(b'P') == 1
                except (BlockingIOError, ConnectionError):
                    core_probe_written = False
                core_probe_sent_ns = core_check_ns
                core_early_sample = None
            pending_logind_retries = logind_retry_requests
            retry_logind = pending_logind_retries != handled_logind_retry_requests
            handled_logind_retry_requests = pending_logind_retries
            if logind_monitor and logind_monitor.tick(retry_requested=retry_logind):
                manifest.update(logind_monitor.snapshot())
                save_manifest()
            pending_locker_retries = locker_retry_requests
            if pending_locker_retries != handled_locker_retry_requests:
                with suppress(BlockingIOError, ConnectionError):
                    if core_health.send(b'R') == 1:
                        handled_locker_retry_requests = pending_locker_retries
            if restart_requested:
                restart_requested = False
                restarts.clear()
                circuit_open = False
                startup_retries = 0
                health_retries = 0
                if shell.poll() is None and shell_stop_reason is None:
                    shell_stop_reason = 'restart_requested'
                    if manifest['shell_ready_ns'] is None:
                        shell.kill()
                    else:
                        restart_deadline_ns = time.monotonic_ns() + SHELL_RESTART_GRACE_NS
                        shell.terminate()
            exit_code = shell.poll()
            shell_check_ns = time.monotonic_ns()
            shell_check_gap_ns = shell_check_ns - last_shell_check_ns
            last_shell_check_ns = shell_check_ns
            if exit_code is not None and not circuit_open:
                previous_exit = manifest["shell_last_exit"]
                if previous_exit is None or previous_exit["generation"] != manifest["shell_restarts"]:
                    manifest["shell_last_exit"] = dict(pid=shell.pid, exit_code=exit_code,
                                                       detected_ns=time.monotonic_ns(),
                                                       generation=manifest["shell_restarts"],
                                                       reason=shell_stop_reason or 'process_exit')
                    if shell_stop_reason == 'health_timeout':
                        manifest["shell_last_exit"].update(shell_timeout_details)
                manifest["shell_ready_ns"] = None
                if shell_health is not None:
                    shell_health.close()
                    shell_health = None
                healthy_since_ns = next_probe_ns = probe_sent_ns = restart_deadline_ns = None
                shell_watchdog_observation_gap = shell_timeout_details = None
                shell_early_sample = None
                now = time.monotonic()
                restarts = [stamp for stamp in restarts if now - stamp < 10]
                # A startup timeout can outlast the crash window. Also bound
                # the attempts since the last successful readiness report.
                if max(len(restarts), startup_retries, health_retries) < SHELL_RESTART_LIMIT:
                    restarts.append(now)
                    startup_retries += 1
                    if shell_stop_reason == 'health_timeout':
                        health_retries += 1
                    children.remove(shell)
                    shell = launch_shell(f"shell-{manifest['shell_restarts'] + 1}")
                    manifest["shell_pid"] = shell.pid
                    manifest["shell_restarts"] += 1
                    manifest["shell_status"] = "restarting"
                    manifest["shell_started_ns"] = shell_started_ns
                    save_manifest()
                elif manifest.get("shell_status") != "restart_limited":
                    circuit_open = True
                    manifest["shell_status"] = "restart_limited"
                    save_manifest()
            elif exit_code is None and restart_deadline_ns is not None:
                if time.monotonic_ns() >= restart_deadline_ns:
                    restart_deadline_ns = None
                    shell.kill()
            elif exit_code is None and shell_stop_reason is None:
                now_ns = shell_check_ns
                response = watchdog_reply(shell_health)
                if manifest["shell_ready_ns"] is None:
                    if response == b'R':
                        startup_retries = 0
                        manifest["shell_status"] = "running"
                        manifest["shell_ready_ns"] = now_ns
                        healthy_since_ns = next_probe_ns = now_ns
                        save_manifest()
                    elif now_ns - shell_started_ns >= SHELL_STARTUP_TIMEOUT_NS:
                        shell_stop_reason = 'startup_timeout'
                        shell.kill()
                elif probe_sent_ns is not None:
                    if response == b'A':
                        if now_ns - healthy_since_ns >= SHELL_HEALTH_RESET_NS:
                            health_retries = 0
                        next_probe_ns = probe_sent_ns + PROBE_INTERVAL_NS
                        probe_sent_ns = None
                        shell_watchdog_observation_gap = None
                    elif shell_watchdog_observation_gap is None and shell_check_gap_ns >= PROBE_INTERVAL_NS:
                        # The supervisor missed a whole interval of observations.
                        # Give the outstanding probe one window with the supervisor running.
                        shell_watchdog_observation_gap = dict(
                            probe_sent_ns=probe_sent_ns, observed_ns=now_ns, gap_ns=shell_check_gap_ns,
                            deadline_ns=now_ns + SHELL_PROBE_TIMEOUT_NS)
                        if shell_early_sample is None:
                            shell_early_sample = stalled_process_sample(shell.pid)
                        manifest['shell_watchdog_observation_gap'] = shell_watchdog_observation_gap
                        save_manifest()
                    elif now_ns >= (shell_watchdog_observation_gap['deadline_ns'] if shell_watchdog_observation_gap
                                   else probe_sent_ns + SHELL_PROBE_TIMEOUT_NS):
                        sample = stalled_process_sample(shell.pid)
                        if watchdog_reply(shell_health, socket.MSG_PEEK) != b'A':
                            shell_stop_reason = 'health_timeout'
                            shell_timeout_details = dict(probe_sent_ns=probe_sent_ns, probe_written=shell_probe_written,
                                                         supervisor_check_gap_ns=shell_check_gap_ns,
                                                         observation_gap=shell_watchdog_observation_gap,
                                                         early_process_sample=shell_early_sample, process_sample=sample)
                            shell.kill()
                    elif shell_early_sample is None and now_ns - probe_sent_ns >= SHELL_PROBE_TIMEOUT_NS // 2:
                        shell_early_sample = stalled_process_sample(shell.pid)
                elif now_ns >= next_probe_ns:
                    try:
                        shell_probe_written = shell_health.send(b'P') == 1
                    except (BlockingIOError, ConnectionError):
                        shell_probe_written = False
                    probe_sent_ns = now_ns
                    shell_early_sample = None
            if ime_restart_requested:
                ime_restart_requested = False
                ime_restarts.clear()
                ime_circuit_open = False
                if ime and ime.poll() is None and ime_restart_deadline_ns is None:
                    ime_restart_deadline_ns = time.monotonic_ns() + IME_RESTART_GRACE_NS
                    ime.terminate()
                    manifest['ime_status'] = 'restarting'
                    save_manifest()
            ime_exit = ime.poll() if ime else None
            if ime_exit is not None and not ime_circuit_open:
                reason = 'restart_requested' if ime_restart_deadline_ns is not None else 'process_exit'
                manifest['ime_last_exit'] = dict(pid=ime.pid, exit_code=ime_exit, reason=reason)
                ime_restart_deadline_ns = None
                now = time.monotonic()
                ime_restarts = [stamp for stamp in ime_restarts if now - stamp < 10]
                if len(ime_restarts) < 5:
                    ime_restarts.append(now)
                    children.remove(ime)
                    ime = launch(ime_command, f"ime-{manifest['ime_restarts'] + 1}", ime_env)
                    if args.with_x11_ime:
                        ime_started_xwayland_generation = (xwayland_state['xwayland_generation']
                                                           if xwayland_state['xwayland_status'] == 'running' else None)
                    manifest['ime_pid'] = ime.pid
                    manifest['ime_restarts'] += 1
                    manifest['ime_status'] = 'restarting'
                    save_manifest()
                else:
                    ime_circuit_open = True
                    manifest['ime_status'] = 'restart_limited'
                    save_manifest()
            elif ime and ime_exit is None:
                if ime_restart_deadline_ns is not None:
                    # Repeated restart requests leave the original deadline intact.
                    if time.monotonic_ns() >= ime_restart_deadline_ns:
                        ime.kill()
                elif manifest['ime_status'] != 'running':
                    manifest['ime_status'] = 'running'
                    save_manifest()
            if args.with_x11_ime:
                target = None
                if (xwayland_state['xwayland_status'] == 'running' and ime.poll() is None
                        and xwayland_state['xwayland_generation'] != ime_started_xwayland_generation):
                    target = (xwayland_state['xwayland_generation'], ime.pid)
                if xim_rebind:
                    if target != xim_requested or now_ns >= xim_deadline_ns:
                        if xim_rebind.poll() is None:
                            with suppress(ProcessLookupError):
                                os.killpg(xim_rebind.pid, signal.SIGKILL)
                    if xim_rebind.poll() is not None:
                        children.remove(xim_rebind)
                        xim_rebind = None
                if target and target != xim_requested and xim_rebind is None:
                    generation, pid = target
                    xim_rebind = launch(['/usr/bin/python3', 'scripts/restore-x11-ime.py'],
                                        f'xim-rebind-{generation}-{pid}', ime_env)
                    xim_requested = target
                    xim_deadline_ns = now_ns + 5_000_000_000
            if supervisor is not None and not remote_source_failed:
                try:
                    supervisor.check_connection()
                except (OSError, RuntimeError) as error:
                    remote_source_failed = True
                    remote_circuit_open = True
                    stop_gateway()
                    manifest['remote_status'] = 'source_blocked'
                    manifest['remote_error'] = 'supervisor_connection_lost'
                    manifest['remote_pids'] = remote_pids()
                    supervisor_metadata['connection_error'] = str(error)
                    persist_supervisor()
                    save_manifest()
            if args.with_remote and exporter is not None and exporter.poll() is not None and not remote_source_failed:
                manifest['remote_exporter_exit_code'] = exporter.returncode
                if capture_recovery is None:
                    fail_remote_source('exporter_exited')
                    stop_gateway()
                else:
                    recover_headless_exporter()
                if remote_source_failed:
                    remote_circuit_open = True
                    manifest['remote_status'] = 'source_blocked'
                manifest['remote_pids'] = remote_pids()
                save_manifest()
            if args.with_remote and not remote_source_failed:
                fault = reported_source_fault()
                if fault is not None:
                    fail_remote_source('source_identity_mismatch')
                    stop_gateway()
                    remote_circuit_open = True
                    manifest['remote_status'] = 'source_blocked'
                    manifest['remote_source_fault'] = fault
                    manifest['remote_pids'] = remote_pids()
                    save_manifest()
            if (args.with_remote and (use_xvfb or args.headless) and not remote_source_failed and not remote_circuit_open
                    and time.monotonic() >= remote_layout_poll):
                remote_layout_poll = time.monotonic() + .5
                try:
                    pending, layout_state = supervisor.keyboard_layout_status(check_cancel=check_stop)
                    check_stop()
                    if pending['next'] is not None:
                        change_remote_keyboard_layout(pending, layout_state)
                except (RuntimeError, TimeoutError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                    check_stop()
                    print(f'Remote keyboard change stopped: {error}', file=sys.stderr)
                    fail_remote_source(error.reason if isinstance(error, SourceFailure)
                                       else 'source_configuration_changed')
                    stop_gateway()
                    remote_circuit_open = True
                    manifest.update(remote_status='source_blocked', remote_error=type(error).__name__,
                                    remote_pids=remote_pids())
                    save_manifest()
            if args.with_remote and remote_restart_requested:
                remote_restart_requested = False
                manifest['remote_restart_requests'] += 1
                manifest['remote_restart_request_outcome'] = (
                    'source_blocked' if remote_source_failed else 'gateway_restart_requested')
                if not remote_source_failed:
                    remote_restarts.clear()
                    remote_circuit_open = False
                    stop_gateway()
                save_manifest()
            if args.with_remote and not remote_source_failed and not remote_circuit_open and (gateway is None or gateway.poll() is not None):
                now = time.monotonic()
                remote_restarts = [stamp for stamp in remote_restarts if now - stamp < 10]
                if len(remote_restarts) < 5:
                    remote_restarts.append(now)
                    try:
                        manifest['remote'] = start_gateway()
                        manifest['remote_status'] = 'running'
                        manifest['remote_error'] = None
                    except (RuntimeError, TimeoutError, OSError, ValueError, subprocess.SubprocessError) as error:
                        # Gateway restart must preserve the exporter and apps.
                        manifest['remote_status'] = 'restart_limited'
                        manifest['remote_error'] = type(error).__name__
                        remote_circuit_open = True
                        stop_gateway()
                        if isinstance(error, SourceFailure) or exporter.poll() is not None:
                            fail_remote_source(error.reason if isinstance(error, SourceFailure) else 'exporter_exited')
                            manifest['remote_status'] = 'source_blocked'
                    manifest['remote_restarts'] += 1
                else:
                    remote_circuit_open = True
                    manifest['remote_status'] = 'restart_limited'
                    stop_gateway()
                manifest['remote_pids'] = remote_pids()
                save_manifest()
            if (shell_health is not None and shell_stop_reason is None and manifest['shell_ready_ns'] is None
                    and watchdog_reply(shell_health, socket.MSG_PEEK) != b''):
                # Observe the replacement's readiness as soon as it arrives.
                # Keep checking the other supervised services every 100 ms.
                startup = select.poll()
                startup.register(shell_health, select.POLLIN)
                startup.poll(100)
            else:
                time.sleep(0.1)
    except KeyboardInterrupt:
        operator_stop = True
        return 0
    except Exception as error:
        if manifest is not None and manifest['session_failure'] is None:
            manifest['session_failure'] = dict(component='session_supervisor', error=type(error).__name__,
                                               detected_ns=time.monotonic_ns())
        raise
    finally:
        signal.signal(signal.SIGTERM, core_recovery.request_stop if core_recovery else signal.SIG_IGN)
        signal.signal(signal.SIGINT, core_recovery.request_stop if core_recovery else signal.SIG_IGN)
        gateway_signalled = False
        if gateway is not None:
            try:
                # Close browser ingress while the supervisor still waits for the Core fence.
                if gateway.poll() is None:
                    gateway.terminate()
                gateway_signalled = True
            except OSError as error:
                print(f'Cannot begin remote gateway shutdown: {error}', file=sys.stderr)
        if widget_host:
            widget_host.close()
            if manifest is not None:
                manifest['widgets'] = widget_host.state()
        if manifest is not None:
            manifest['session_status'] = 'stopping'
            manifest['remote'] = None
            if supervisor is not None:
                manifest['remote_status'] = 'stopping'
            publish_shutdown()
        if reader:
            # Keep application accessibility objects and the session bus
            # available until the screen reader finishes its exit.
            try:
                reader.close()
            except OSError as error:
                print(f'Cannot complete ordered screen reader shutdown: {error}', file=sys.stderr)
        application_model_stop.set()
        if application_model_wake is not None:
            application_model_wake.close()
        forced_core_stop = False
        if (operator_stop and core_health is not None and compositor is not None
                and compositor.poll() is None and not core_answers_stop_probe(core_health)):
            # A stopped Core cannot finish application retirement or the remote fence.
            # Application leaders still require a retirement ACK or confirmation of Core exit.
            try:
                os.killpg(compositor.pid, signal.SIGKILL)
                forced_core_stop = True
            except ProcessLookupError:
                pass
        if shell_health is not None:
            shell_health.close()
        if notification_broker is not None:
            notification_broker.close()
        if appmenu:
            appmenu.close()
        if core_health is not None:
            core_health.close()
        if logind_monitor is not None:
            logind_monitor.close()
        if logind_control is not None:
            logind_control.close()
        if frame_supervisor is not None:
            frame_supervisor.close()
        if frame_peer is not None:
            frame_peer.close()
        if screenshot_portal is not None:
            screenshot_portal.close()
        if cast_portal is not None:
            cast_portal.close()
        if portal_launcher is not None:
            portal_launcher.close()
        if portal_worker is not None and application_model_worker is None:
            portal_worker.close()
        if reveal_gateway is not None:
            reveal_gateway.close()
        if browser_gateway is not None:
            browser_gateway.close()
        if reveal_worker is not None and application_model_worker is None:
            reveal_worker.close()
        if permission_owner is not None:
            permission_owner.close()
        if supervisor is not None:
            try:
                if forced_core_stop:
                    supervisor_metadata['source_failures'].append(dict(
                        reason='session_shutdown', acknowledged=False, stop_probe_unanswered=True,
                        monotonic=time.monotonic()))
                    persist_supervisor()
                elif not core_unresponsive and compositor.poll() is None:
                    fail_remote_source('session_shutdown')
                else:
                    reason = 'compositor_unresponsive' if core_unresponsive else 'compositor_exited'
                    supervisor_metadata['source_failures'].append(dict(
                        reason=reason, acknowledged=False, monotonic=time.monotonic()))
                    persist_supervisor()
            except Exception as error:
                print(f'Remote supervisor shutdown failed: {error}', file=sys.stderr)
            finally:
                # Closing only after the request preserves the distinction
                # between accepted quarantine and supervisor-loss fallback.
                supervisor.close()
        if capture_recovery is not None:
            capture_recovery.close()
        elif recovery_channel is not None:
            recovery_channel.close()
        if gateway is not None:
            try:
                stop_gateway(signalled=gateway_signalled)
            except OSError as error:
                print(f'Cannot close remote gateway during shutdown: {error}', file=sys.stderr)
        if remote_files is not None and gateway is None:
            try:
                remote_files.cleanup_staging()
            except OSError:
                print('Cannot clean staged remote uploads during shutdown', file=sys.stderr)
        if application_model_worker is not None:
            application_model_worker.join(timeout=7)
        for process in reversed(children):
            if process is session_bus:
                # The daemon's activated processes can remain in this group
                # after the daemon dies. Keep its leader reserved until cleanup.
                session_bus.stop()
            elif process is not xvfb and process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
        # No registered numeric PID may be released after an unacknowledged
        # retirement while its compositor can still classify new connections.
        if compositor is not None:
            try:
                compositor.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(compositor.pid, signal.SIGKILL)
                compositor.wait()
            if core_unresponsive:
                manifest['session_failure']['exit_code'] = compositor.returncode
            if forced_core_stop and manifest is not None:
                manifest['core_shutdown'] = dict(reason='stop_unresponsive', exit_code=compositor.returncode)
        if application_model_worker is not None and application_model_worker.is_alive():
            application_model_worker.join(timeout=7)
        if (core_recovery and manifest and manifest['session_failure']
                and application_model_worker is not None and application_model_worker.is_alive()):
            manifest['session_failure']['cleanup_incomplete'] = 'application_service'
        if application_service is not None and not (application_model_worker and application_model_worker.is_alive()):
            application_service.compositor_exited()
        for process in children:
            if isinstance(process, OwnedApplicationProcess):
                process.reap_authorized = True
        # winit owns a live connection to this backend until the compositor has
        # exited. Closing it during the compositor's destruction can panic in
        # the X11 window destructor, even when all session processes are gone.
        if xvfb is not None and xvfb.poll() is None:
            os.killpg(xvfb.pid, signal.SIGTERM)
        for process in reversed(children):
            if process is session_bus:
                continue
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        if session_bus is not None:
            session_bus.finish()
        if backend_paths is not None:
            cleanup = cleanup_xserver_paths(xvfb, backend_paths)
            (run / 'backend-display-cleanup.json').write_text(json.dumps(cleanup, indent=2) + '\n')
        if xwayland_supervisor is not None and compositor is not None:
            xwayland_supervisor.close(compositor.pid)
        (run / 'remote-url').unlink(missing_ok=True)
        (run / 'remote.json').unlink(missing_ok=True)
        if args.with_document_portal:
            from portal_documents import unmount as unmount_documents
            if document_mount is not None:
                document_mount.close()
            cleanup=unmount_documents(xdg_runtime,portal_prefix,document_mount.state if document_mount else None)
            (run/'document-cleanup.json').write_text(json.dumps(cleanup,indent=2)+'\n')
        if xdg_runtime != runtime and xdg_runtime.is_symlink() and xdg_runtime.readlink() == runtime:
            xdg_runtime.unlink()
        shutil.rmtree(runtime)
        for lease in display_leases:
            lease.close()
        if session_profile is not None and core_recovery is None:
            session_profile.close()
        if manifest is not None:
            manifest['session_status'] = 'failed' if manifest['session_failure'] else 'stopped'
            manifest['session_finished_ns'] = time.monotonic_ns()
            if xwayland_supervisor:
                manifest.update(xwayland_status='stopped', xwayland_pid=None)
            manifest['remote_pids'] = []
            manifest['logind_lock_pid'] = None
            if logind_monitor is not None:
                manifest['logind_lock_status'] = 'stopped'
            if supervisor is not None:
                manifest['remote_status'] = 'source_blocked'
            manifest['shell_status'] = 'stopped'
            manifest['shell_ready_ns'] = None
            if reader_state['status'] in ('off', 'starting', 'running', 'stopping'):
                reader_state.update(status='stopped', orca_pid=None, speech_dispatcher_pid=None)
            for key in ('ime_status', 'portal_status', 'portal_documents'):
                if manifest[key] == 'running':
                    manifest[key] = 'stopped'
            for key in ('portal_status', 'portal_documents'):
                if manifest[key] in ('restarting', 'restart_limited'):
                    manifest[key] = 'stopped'
            publish_shutdown()


if __name__ == "__main__":
    sys.exit(main())
