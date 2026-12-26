#!/usr/bin/env python3
"""Check cached and unconditional control replies across two real window-set changes."""
import argparse
import json
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient, SnapshotPoller
from control_frames import FRAME_BYTES
from releasectl import Releases
from remote_measurement import check_capture
from validation import wait


SCRIPTS = Path(__file__).resolve().parent
IDLE = runpy.run_path(str(SCRIPTS/'measure-idle-windows.py'))
HEADLESS = runpy.run_path(str(SCRIPTS/'verify-headless.py'))
digest = IDLE['IDLE']['digest']


class CountReplies:
    """Count bytes actually read after the authenticated hello, without saving contents."""
    def __init__(self, stream):
        self.bytes = 0
        self.stream = stream
        self.sendall = stream.sendall
        self.close = stream.close

    def recv(self, size):
        data = self.stream.recv(size)
        self.bytes += len(data)
        return data


def read(client):
    count = client.socket.bytes
    start = time.monotonic_ns()
    current = client.state()
    duration = time.monotonic_ns() - start
    return current, dict(ns=duration, bytes=client.socket.bytes-count, revision=current['revision'])


def phase(report, full, poller, demo_pid, fixture_pid, expect_full):
    previous = poller.snapshot
    windows = wait(lambda: IDLE['window_ids'](full.state()['state'], demo_pid, fixture_pid),
                   'all expected windows have committed buffers')
    results = []
    report['phases'].append(dict(windows=windows, samples=results))
    for _ in range(32):
        old = poller.snapshot
        before, left = read(full)
        actual, middle = read(poller)
        after, right = read(full)
        assert before is not after
        assert left['revision'] <= middle['revision'] <= right['revision']
        assert all(view['epoch'] == full.epoch == poller.epoch and
                   IDLE['window_ids'](view['state'], demo_pid, fixture_pid) == windows
                   for view in (before, actual, after))
        for other in (before, after):
            if other['revision'] == actual['revision']:
                assert other == actual
        assert left['bytes'] > 0 and right['bytes'] > 0 and middle['bytes'] > 0
        same = old is not None and old['revision'] == middle['revision']
        assert (old is actual) == (same and not expect_full)
        if old is actual:
            assert middle['bytes'] < 1024
        for observation in [left, right] + ([] if old is actual else [middle]):
            assert (observation['bytes'] > FRAME_BYTES) == (fixture_pid is not None)
        results.append(dict(before=left, poll=middle, after=right, reused=old is actual))
    assert previous is None or previous['revision'] < results[0]['poll']['revision']
    assert not results[0]['reused']
    assert any(x['before']['revision'] == x['after']['revision'] == y['poll']['revision']
               for y, x in zip(results, results[1:]))
    return windows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', required=True, nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--expect-full', action='store_true', help='compositor predates conditional snapshots')
    args = parser.parse_args()
    if not __debug__:
        parser.error('Assertions required')
    store, name = args.installed_bundle
    product, manifest, launch = HEADLESS['SESSION']['installed_launch'](store, name)
    parent = SCRIPTS.parent/'.local/verification'
    parent.mkdir(parents=True, exist_ok=True)
    base = Path(tempfile.mkdtemp(prefix='snapshot-polling-', dir=parent))
    print(base, flush=True)
    run, home = base/'live', base/'home'
    home.mkdir(mode=0o700)
    sources = [Path(__file__), *(SCRIPTS/f for f in (
        'measure-idle-windows.py', 'measure-idle-resources.py', 'verify-headless.py', 'verify-session-profile.py',
        'validation_launch.py', 'validation_remote.py', 'remote_measurement.py', 'control_client.py', 'control_frames.py'))]
    report = dict(passed=False, expect_full=args.expect_full, phases=[], commit=manifest['commit'],
                  payload_sha256=manifest['payload']['sha256'], sources={f.name: digest(f) for f in sources})
    try:
        with launch(run, home, None, remote=True, extra_args=['--headless']) as (process, session):
            report['capture'] = check_capture(session, 'headless', product, manifest)
            exe = Path('/proc', str(session['compositor_pid']), 'exe')
            assert exe.resolve(strict=True) == (product/'target'/manifest['profile']/'luma-compositor').resolve()
            report['core_sha256'] = digest(exe)
            assert report['core_sha256'] == session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as fixture, ControlClient(session['runtime']) as full, \
                    SnapshotPoller(session['runtime']) as poller:
                report['backend'] = HEADLESS['check_backend'](run, session, fixture)
                for client in (full, poller):
                    client.socket = CountReplies(client.socket)

                def sample(pid=None):
                    return phase(report, full, poller, session['demo_pid'], pid, args.expect_full)

                start = sample()
                with IDLE['long_titles'](product, fixture, session, run) as pid:
                    assert start[0] in sample(pid)
                assert sample() == start
        assert process.returncode == 0 and not (run/'remote-url').exists()
        report['passed'] = True
    finally:
        try:
            report['sealed_after_run'] = Releases(Path(store)).validate(name) == (product, manifest)
            report['sources_unchanged'] = all(report['sources'][f.name] == digest(f) for f in sources)
        finally:
            report['passed'] &= bool(report.get('sealed_after_run') and report.get('sources_unchanged'))
            (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    assert report['passed']


if __name__ == '__main__':
    main()
