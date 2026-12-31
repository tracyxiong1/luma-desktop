"""Replace the AppMenu bus owner while retaining its private X11 registry."""
import socket
import time


class AppMenuSupervisor:
    def __init__(self, runtime, run, launch, children, environment):
        self.directory = runtime/'appmenu'
        self.directory.mkdir(mode=0o700)
        self.path = self.directory/'registrar'
        self.log = run/'appmenu-registrar.log'
        self.launch, self.children, self.environment = launch, children, environment
        # run-session supplies these only for a configured private XWayland.
        # Keep its registry even while the display is starting or recovering.
        self.has_x11 = 'DISPLAY' in environment or 'XAUTHORITY' in environment
        self.registry = self.frontend = self.channel = None
        self.owner = None
        self.restarts = []
        self.start()

    def spawn(self, mode, name, fd):
        return self.launch(['setpriv', '--pdeathsig', 'TERM', '/usr/bin/python3',
                            'scripts/appmenu_registrar.py', mode, str(fd)],
                           name, self.environment, pass_fds=(fd,))

    def start(self):
        if self.registry is None:
            self.close()
            self.channel, worker = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with worker:
                if self.has_x11:
                    self.registry = self.spawn('--registry-fd', 'appmenu-window-registry', worker.fileno())
                else:
                    self.frontend = self.spawn('--wayland-fd', 'appmenu-registrar', worker.fileno())
        if self.registry:
            launcher, worker = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
            with launcher, worker:
                socket.send_fds(self.channel, [b'R'], [launcher.fileno()], socket.MSG_DONTWAIT)
                self.frontend = self.spawn('--frontend-fd', 'appmenu-registrar', worker.fileno())
        self.deadline = time.monotonic() + 5

    def publish(self, owner):
        if self.owner != owner:
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text((owner or '') + '\n')
            temporary.replace(self.path)
            self.owner = owner

    def ready(self):
        with self.log.open() as stream:
            line = stream.readline(128)
        if line.startswith('READY :') and line.endswith('\n') and self.frontend.poll() is None:
            self.publish(line.removeprefix('READY ').strip())
        return self.owner

    def tick(self):
        if self.registry and self.registry.poll() is not None:
            self.children.remove(self.registry)
            self.registry = None
            self.close()
            if self.frontend and self.frontend.poll() is None:
                self.frontend.kill()
        if self.frontend:
            if self.frontend.poll() is None:
                if (self.registry or not self.has_x11) and (
                        self.owner or self.ready() or time.monotonic() < self.deadline):
                    return
                self.frontend.kill()
                self.publish(None)
                return
            self.children.remove(self.frontend)
            self.frontend = None
            self.publish(None)
        now = time.monotonic()
        self.restarts = [started for started in self.restarts if now - started < 20]
        if len(self.restarts) < 3 and (not self.restarts or now - self.restarts[-1] >= 0.25):
            self.restarts.append(now)
            try:
                self.start()
            except OSError as error:
                print(f'Cannot restart AppMenu Registrar: {error}', flush=True)

    def close(self):
        if self.channel:
            self.channel.close()
            self.channel = None
