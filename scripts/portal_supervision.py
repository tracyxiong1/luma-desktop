"""Restart each portal process while its session-owned dependencies are available."""
import time


class PortalProcess:
    def __init__(self, component, command, environment, marker, launch, children, run, *, pass_fds=()):
        self.component, self.command, self.environment = component, command, environment
        self.marker, self.pass_fds = marker, pass_fds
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
                and self.marker in self.log.read_text(errors='replace')):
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
