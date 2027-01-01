"""Measure only the launched desktop, service and Chrome trees over a settled connection."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import runpy
import select
import time


class PeerResources:
    def __init__(self, session, peer):
        self.roots = {'luma': {'session': session.pid}, peer: {}}
        self.peer = peer
        self.pending = {}
        self.guest_started = {}
        self.guest_members = {}
        self.meter = runpy.run_path(str(Path(__file__).with_name('measure-idle-resources.py')))

    def queue_guest(self, name, command, *, isolated):
        # Both Sway and Luma run native Wayland guests. Keep the endpoint
        # chosen by the launcher across deferred startup and PID registration.
        if name not in self.roots:
            raise ValueError(f'unknown Chrome endpoint {name}')
        if name in self.pending:
            raise ValueError(f'duplicate Chrome guest for {name}')
        self.pending[name] = (command, isolated)

    @contextmanager
    def guest(self, name, start):
        # Keep both desktops up. Launch only the Chrome under test so the
        # preceding endpoint's diagnostics cannot age it or share its PSS.
        command, environment = self.pending.pop(name)
        with ExitStack() as cleanup:
            process = start(command, isolated=environment, cleanup=cleanup, guest=name)
            yield
            if process.poll() is not None:
                raise RuntimeError(f'{name} Chrome exited before cleanup')
            group = self.meter['process_groups']({'guest': process.pid})['guest']
            members = self.guest_members[name]
            members.update((pid, p['start_ticks']) for pid, p in group.items())
        # Chrome normally reaps its helpers. Do not time another endpoint
        # while a measured renderer remains alive after its parent exits.
        deadline = time.monotonic() + 3
        for pid, tick in members.items():
            try:
                fd = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                current = self.meter['process_stat'](pid)
                if current and current['start_ticks'] == tick:
                    poll = select.poll()
                    poll.register(fd, select.POLLIN)
                    if not poll.poll(max(0, (deadline - time.monotonic()) * 1000)):
                        raise RuntimeError(f'{name} Chrome worker {pid} did not exit')
            finally:
                os.close(fd)

    def record(self, command, process, *, guest=None):
        endpoint = self.peer if guest is None else guest
        role = Path(command[0]).name if guest is None else 'guest'
        if guest is None and any(str(arg).startswith('--ozone-platform=') for arg in command):
            raise ValueError('missing Chrome endpoint')
        roots = self.roots[endpoint]
        if role in roots or process.pid in roots.values():
            raise ValueError(f'duplicate measured process for {endpoint} / {role}')
        roots[role] = process.pid
        if role == 'guest':
            self.guest_started[endpoint] = time.monotonic()
            self.guest_members[endpoint] = {}

    def measure(self, name, page, proxy, path):
        roots = self.roots[name]
        if 'guest' not in roots or len(roots) < 2:
            raise ValueError('missing measured desktop or guest')
        connection = proxy.latest()
        # Let cursor, focus and any final refinements settle. Do this after
        # the common workload, before any Luma-only diagnostics.
        page.wait_for_timeout(4000)
        samples = []
        for offset in (0, 5, 10, 15):
            if offset:
                page.wait_for_timeout(max(0, (samples[0]['monotonic'] + offset - time.monotonic()) * 1000))
            groups, coherent = self.meter['snapshot_process_groups'](roots)
            if any(pid not in groups[role] for role, pid in roots.items()) or not all(coherent.values()):
                raise RuntimeError(f'{name} process tree changed during sampling')
            for role, pid in roots.items():
                if samples and groups[role][pid]['start_ticks'] != samples[0]['components'][role][pid]['start_ticks']:
                    raise RuntimeError(f'{name} process root changed during sampling')
            if connection is not proxy.latest() or connection['closed']:
                raise RuntimeError(f'{name} disconnected during idle sampling')
            samples.append(dict(monotonic=time.monotonic(), components=groups, coherent=coherent,
                                bytes=connection['sent_down']))
        path.write_text(json.dumps(samples) + '\n')
        summary = self.meter['summarize'](samples)
        summary['sent_down'] = samples[-1]['bytes'] - samples[0]['bytes']
        summary['guest_age_s'] = round(samples[0]['monotonic'] - self.guest_started[name], 3)
        summary['clock_ticks'] = self.meter['CLOCK_TICKS']
        for sample in samples:
            self.guest_members[name].update((pid, p['start_ticks']) for pid, p in sample['components']['guest'].items())
        return summary
