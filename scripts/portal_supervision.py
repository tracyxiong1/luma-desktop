"""Restart the public portal while its session-owned dependencies are available."""
import time


class PortalFrontend:
    def __init__(self, binary, environment, launch, children, run):
        self.binary, self.environment = binary, environment
        self.launch, self.children, self.run = launch, children, run
        self.process = None
        self.last_exit = None
        self.status = 'starting'
        self.restarts = 0
        self.retry_window = []
        self.start()

    def start(self):
        name = 'portal-frontend' if not self.restarts else f'portal-frontend-{self.restarts}'
        self.process = self.launch(['setpriv', '--pdeathsig', 'TERM', str(self.binary), '--verbose'],
                                   name, self.environment)
        self.log = self.run/(name+'.log')
        self.deadline = time.monotonic() + 10

    def ready(self):
        if (self.process is not None and self.process.poll() is None
                and 'org.freedesktop.portal.Desktop acquired' in self.log.read_text(errors='replace')):
            self.status = 'running'
            return True
        return False

    def tick(self):
        now = time.monotonic()
        if self.process is not None:
            code = self.process.poll()
            if code is None:
                if self.status != 'running' and not self.ready() and now >= self.deadline:
                    self.process.kill()
                return self.state()
            self.last_exit = code
            self.children.remove(self.process)
            self.process = None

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
                    print(f'Cannot restart the portal frontend: {error}', flush=True)
        return self.state()

    def state(self):
        return dict(portal_status=self.status,
                    portal_frontend_pid=self.process.pid if self.status == 'running' else None,
                    portal_frontend_restarts=self.restarts, portal_last_frontend_exit=self.last_exit)
