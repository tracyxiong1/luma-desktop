#!/usr/bin/env python3
"""Verify service discovery, activation environment and private bus lifetime."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import time

from portal_runtime import verify as verify_dbus_runtime
from session_profile import SessionProfile
from validation import path_identity, wait

ROOT = Path(__file__).resolve().parents[1]
PROFILE_SERVICE = 'org.luma.ProfileBusProbe'
LATE_SERVICE = 'org.luma.LateBusProbe'
SYSTEM_SERVICE = 'org.luma.SystemBusProbe'
OUTER_SERVICE = 'org.luma.OuterBusProbe'

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def service_entry(data, name, report):
    directory = data/'dbus-1/services'
    directory.mkdir(parents=True, exist_ok=True)
    entry = directory/(name+'.service')
    temporary = entry.with_suffix('.tmp')
    fixture = ROOT/'tests/clients/dbus_service_probe.py'
    temporary.write_text(f'[D-BUS Service]\nName={name}\nExec=/usr/bin/python3 "{fixture}" {name} "{report}"\n')
    temporary.replace(entry)


def call(address, destination, path, interface, method, *args):
    return subprocess.check_output(['busctl', f'--address={address}', '--timeout=3', 'call',
                                    destination, path, interface, method, *args], text=True, timeout=5).strip()


def daemon(address, method, *args):
    name = 'org.freedesktop.DBus'
    return call(address, name, '/org/freedesktop/DBus', name, method, *args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--xwayland', action='store_true')
    parser.add_argument('--crash', action='store_true')
    parser.add_argument('--expected-baseline-failure', action='store_true')
    args = parser.parse_args()
    bundle = verify_dbus_runtime()
    base = ROOT/'.local/verification'/f'session-bus-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run, profile = base/'home', base/'desktop', base/'profile'
    home.mkdir(parents=True, mode=0o700)
    initial = SessionProfile(profile)
    initial.close()
    service_root = profile/'data'
    outer, system = base/'outer-data', base/'system-data'
    for directory, name in ((service_root, PROFILE_SERVICE), (outer, OUTER_SERVICE), (system, SYSTEM_SERVICE)):
        service_entry(directory, name, base/(name+'.json'))
    references = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in references]
    source_paths = [Path(__file__), ROOT/'tests/clients/dbus_service_probe.py', ROOT/'dependencies/portal/source.json',
                    *[ROOT/'scripts'/name for name in ('run-session.sh', 'run-session.py', 'session_profile.py',
                      'application_process.py', 'session_bus_services.py', 'portal_documents.py', 'portal_runtime.py', 'verify-session-profile.py')]]
    sources = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in source_paths}
    result = dict(passed=False, checks=[], xwayland=args.xwayland, crash=args.crash, source_sha256=sources)
    identities = {}

    def record(name, **details):
        result['checks'].append(dict(name=name, passed=True, **details))
        print(name, flush=True)

    try:
        environment = {'DBUS_SESSION_BUS_ADDRESS': 'unix:path='+str(base/'outer-bus-sentinel'),
                       'AT_SPI_BUS_ADDRESS': 'unix:path='+str(base/'outer-atspi-sentinel'),
                       'XDG_DATA_HOME': str(outer), 'XDG_DATA_DIRS': str(system), 'PYTHONPATH': str(bundle)}
        options = ('--with-x11',) if args.xwayland else ()
        with helpers.launch(run, home, profile, demo=False, extra_env=environment, extra_args=options) as (process, session):
            result['compositor_sha256'] = session['compositor_build']['sha256']
            address = session['dbus_address']
            names = daemon(address, 'ListActivatableNames')
            result['discovery'] = dict(profile=PROFILE_SERVICE in names, outer=OUTER_SERVICE in names,
                                       system=SYSTEM_SERVICE in names)
            if args.expected_baseline_failure:
                assert result['discovery'] == dict(profile=False, outer=True, system=True), result['discovery']
                return 0
            assert result['discovery'] == dict(profile=True, outer=False, system=True), result['discovery']
            assert address == 'unix:path='+str(Path(session['runtime'])/'bus') and session['dbus_pid'] != process.pid
            identities['bus'] = os.pidfd_open(session['dbus_pid'])
            record('the isolated bus discovers the private profile and selected system roots')

            service_entry(service_root, LATE_SERVICE, base/(LATE_SERVICE+'.json'))
            wait(lambda: LATE_SERVICE in daemon(address, 'ListActivatableNames'), 'new service discovers without restarting the bus')
            for name in (PROFILE_SERVICE, LATE_SERVICE, SYSTEM_SERVICE):
                assert daemon(address, 'NameHasOwner', 's', name) == 'b false'
                assert call(address, name, '/'+name.replace('.', '/'), 'org.freedesktop.Application',
                            'Activate', 'a{sv}', '0') == ''
                report = wait(lambda: helpers.read(base/(name+'.json')), 'actual D-Bus invocation is recorded')
                pid = int(daemon(address, 'GetConnectionUnixProcessID', 's', name).split()[1])
                identities[name] = os.pidfd_open(pid)
                assert report['pid'] == pid and report['group'] == session['dbus_pid'] and not report['control_token_present']
                actual = report['environment']
                for key, expected in {
                    'XDG_DATA_HOME': str(profile/'data'), 'XDG_CONFIG_HOME': str(profile/'config'),
                    'XDG_STATE_HOME': str(profile/'state'), 'XDG_RUNTIME_DIR': session['runtime'],
                    'XDG_SESSION_TYPE': 'wayland', 'WAYLAND_DISPLAY': session['wayland_display'],
                    'DISPLAY': session['xwayland_display'], 'XAUTHORITY': session['xwayland_authority'],
                    'AT_SPI_BUS_ADDRESS': None,
                }.items():
                    assert actual[key] == expected, (key, actual[key], expected)
                assert actual['DBUS_STARTER_ADDRESS'].split(',guid=')[0] == address
                assert report['connections'] == dict(wayland=True, x11=args.xwayland)
                record('D-Bus automatically starts the service and it connects to the intended application display',
                       service=name, connections=report['connections'])

            if args.crash:
                signal.pidfd_send_signal(identities['bus'], signal.SIGKILL)
                wait(lambda: process.poll() is not None, 'bus loss terminates the owning supervisor', 15)
                assert process.returncode != 0
                final = helpers.read(run/'session.json')
                assert final['session_failure']['component'] == 'session_bus' and final['session_status'] == 'failed'
                record('actual bus failure is reported by the supervisor and the session terminates')
        for name, fd in identities.items():
            assert select.select([fd], [], [], 3)[0], name
        assert [path_identity(path) for path in references] == before
        record('shutdown retires the bus and its original daemon-started services and leaves the reference display intact')
        assert all(hashlib.sha256((ROOT/name).read_bytes()).hexdigest() == digest for name, digest in sources.items())
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        for fd in identities.values():
            os.close(fd)
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
