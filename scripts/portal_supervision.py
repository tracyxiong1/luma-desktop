"""Restart each portal process while its session-owned dependencies are available."""
import subprocess
import time


class PortalNameOwner:
    """Check the launched process owns a private bus name without blocking the supervisor."""
    def __init__(self, name, environment):
        self.name, self.environment = name, environment
        self.query = None
        self.expected = None

    def ready(self, process):
        if self.query is None:
            try:
                self.query = subprocess.Popen([
                    'dbus-send', '--session', '--print-reply=literal', '--reply-timeout=500',
                    '--dest=org.freedesktop.DBus', '/org/freedesktop/DBus',
                    'org.freedesktop.DBus.GetConnectionUnixProcessID', 'string:'+self.name,
                ], env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                return False
            self.expected = process
            return False
        code = self.query.poll()
        if code is None:
            return False
        result = self.query.stdout.read().split()
        self.query.stdout.close()
        self.query = None
        return code == 0 and self.expected is process and result == [b'uint32', str(process.pid).encode()]

    def close(self):
        if self.query is not None:
            if self.query.poll() is None:
                self.query.kill()
            self.query.wait()
            self.query.stdout.close()
            self.query = None


class PortalProcess:
    def __init__(self, component, command, environment, marker, launch, children, run, *,
                 pass_fds=(), owner=None):
        self.component, self.command, self.environment = component, command, environment
        self.marker, self.pass_fds = marker, pass_fds
        self.owner = owner
        self.launch, self.children, self.run = launch, children, run
        self.process = None
        self.last_exit = None
        self.status = 'starting'
        self.restarts = 0
        self.retry_window = []
        self.start()

    def start(self):
        name = f'portal-{self.component}'
        if self.restarts:
            name += f'-{self.restarts}'
        self.process = self.launch(self.command, name, self.environment, pass_fds=self.pass_fds)
        self.log = self.run/(name+'.log')
        self.deadline = time.monotonic() + 10

    def ready(self):
        if (self.process is not None and self.process.poll() is None
                and (self.owner.ready(self.process) if self.owner else
                     self.marker in self.log.read_text(errors='replace'))):
            self.status = 'running'
            return True
        return False

    def tick(self, enabled=True):
        now = time.monotonic()
        if self.process is not None:
            code = self.process.poll()
            if code is None:
                if self.status != 'running' and not self.ready() and now >= self.deadline:
                    self.process.kill()
                return
            self.last_exit = code
            self.children.remove(self.process)
            self.process = None

        if not enabled:
            self.status = 'restarting'
            return
        self.retry_window = [started for started in self.retry_window if now - started < 20]
        if len(self.retry_window) >= 3:
            self.status = 'restart_limited'
        else:
            self.status = 'restarting'
            if not self.retry_window or now - self.retry_window[-1] >= 0.25:
                self.retry_window.append(now)
                self.restarts += 1
                try:
                    self.start()
                except OSError as error:
                    print(f'Cannot restart the portal {self.component}: {error}', flush=True)

    def state(self):
        return {f'portal_{self.component}_pid': self.process.pid if self.status == 'running' else None,
                f'portal_{self.component}_restarts': self.restarts,
                f'portal_last_{self.component}_exit': self.last_exit}
