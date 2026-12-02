"""Own a bounded sequence of isolated sessions under one private profile lease."""
import json
import os
from pathlib import Path
import signal
import time

RESTART_LIMIT = 2
RESTART_WINDOW_NS = 60 * 1_000_000_000
RECOVERABLE_COMPONENTS = ('compositor', 'display_backend', 'session_bus')


class CoreRecovery:
    def __init__(self, root):
        self.root = root
        self.profile = None
        self.generation = 1
        self.failures = []
        self.last_manifest = None
        self.stopping = False

    @property
    def directory(self):
        return self.root / f'generation-{self.generation:03d}'

    def request_stop(self, _signum, _frame):
        self.stopping = True

    def can_restart(self, failure):
        return (not self.stopping and failure is not None and failure.get('component') in RECOVERABLE_COMPONENTS
                and not failure.get('cleanup_incomplete')
                and sum(failure['detected_ns'] - time_ns < RESTART_WINDOW_NS for time_ns in self.failures)
                < RESTART_LIMIT)

    def publish(self, manifest):
        self.last_manifest = dict(manifest)
        mirror = dict(manifest, run_directory=str(self.directory),
                      core_recovery=dict(generation=self.generation, restart_limit=RESTART_LIMIT,
                                         restart_window_seconds=RESTART_WINDOW_NS // 1_000_000_000))
        failure = manifest.get('session_failure')
        if mirror['session_status'] in ('stopping', 'failed') and self.can_restart(failure):
            mirror.update(session_status='recovering', remote=None)
        elif (self.stopping and mirror['session_status'] == 'failed' and failure
              and failure['component'] in RECOVERABLE_COMPONENTS):
            mirror.update(session_status='stopped', remote=None)
        url = self.root/'remote-url'
        link = self.directory/'remote-url'
        try:
            contents = link.read_text() if mirror.get('remote') else None
        except FileNotFoundError:
            contents = None
        if contents:
            self.write_atomic(url, contents)
        else:
            url.unlink(missing_ok=True)
        self.write_atomic(self.root/'session.json', json.dumps(mirror, indent=2)+'\n')

    @staticmethod
    def write_atomic(path, contents):
        temporary = path.with_suffix(path.suffix+'.tmp')
        temporary.write_text(contents)
        temporary.replace(path)

    def run(self, launch):
        self.root.mkdir(parents=True, exist_ok=False, mode=0o700)
        handlers = {sig: signal.signal(sig, self.request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            self.publish(dict(session_pid=os.getpid(),
                              session_start_ticks=Path('/proc/self/stat').read_text().rsplit(') ', 1)[1].split()[19],
                              session_status='starting', session_failure=None, remote=None))
            print(str(self.root), flush=True)
            while not self.stopping:
                try:
                    code = launch(self)
                    if self.stopping and self.last_manifest['session_status'] in ('starting', 'recovering'):
                        self.publish(dict(self.last_manifest, session_status='stopped', remote=None))
                    return code
                except (Exception, SystemExit) as error:
                    manifest = self.last_manifest
                    failure = manifest.get('session_failure')
                    if manifest['session_status'] == 'failed' and self.can_restart(failure):
                        detected = failure['detected_ns']
                        self.failures = [stamp for stamp in self.failures if detected - stamp < RESTART_WINDOW_NS]
                        self.failures.append(detected)
                        self.generation += 1
                        print(f'Recovering after {failure["component"]} failure: {error}', flush=True)
                        self.publish(dict(manifest, session_status='recovering', session_failure=None))
                        continue
                    if self.stopping:
                        self.publish(dict(manifest, session_status='stopped', remote=None))
                        return 0
                    if manifest['session_status'] in ('starting', 'recovering'):
                        self.publish(dict(manifest, session_status='failed', remote=None,
                                          session_failure=dict(component='session_startup',
                                                               error=type(error).__name__,
                                                               detected_ns=time.monotonic_ns())))
                    raise
            self.publish(dict(self.last_manifest, session_status='stopped', remote=None))
            return 0
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
