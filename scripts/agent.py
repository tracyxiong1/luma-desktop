"""Manage named, independent Luma sessions. A desktop is not a Unix security boundary."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time

from collaborate import Unavailable, private_file, read_session, status
from session_owner import matches_owner


ROOT = Path(__file__).resolve().parents[1]
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}')


def private_directory(path, create=False):
    if create:
        path.mkdir(parents=True, mode=0o700, exist_ok=True)
    mode = path.lstat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        raise Unavailable('not_private')
    return path


def check_name(name):
    if not NAME.fullmatch(name):
        raise Unavailable('invalid_name')
    return name


def ticks(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(') ', 1)[1].split()[19]


class Selected:
    """A session explicitly added to this dashboard invocation, never owned or stopped."""
    def __init__(self, path):
        self.directory = private_directory(path.expanduser().absolute())
        session, _ = read_session(self.directory)
        self.pid, self.ticks = session['session_pid'], session['session_start_ticks']
        self.generation = f'local-{self.pid}-{self.ticks}'
        self.name = f'local.{self.pid}'  # Outside the managed name grammar.

    def resolve(self):
        session, url = read_session(self.directory)
        if (session.get('session_pid'), session.get('session_start_ticks')) != (self.pid, self.ticks):
            raise Unavailable('session_changed')
        return session, url

    def info(self):
        result = dict(name=self.name, generation=self.generation, directory=str(self.directory))
        try:
            session, _ = self.resolve()
            view = status(session)
            result.update(state=view['state'], locked=view['locked'], port=session['remote']['port'],
                          browser=bool(session.get('agent_browser')),
                          documents=bool(session.get('agent_documents')))
            attention = self.attention(session)
            if attention and not view['locked']:
                result['assistance'] = attention['reason']
                result['original_host'] = attention.get('ticket') is None
        except Unavailable as error:
            result['state'] = str(error)
        except (OSError, ValueError, RuntimeError, KeyError):
            result['state'] = 'unavailable'
        return result

    def attention(self, session):
        try:
            item = json.loads(private_file(self.directory/'agent-attention.json'))
            if item.get('pid') == session['remote']['pid'] and item.get('reason') in (
                    'login', 'approval', 'decision', 'other'):
                return item
        except (Unavailable, OSError, ValueError, AttributeError):
            pass
        return {}

    def operator_entry(self):
        session, url = self.resolve()
        ticket = self.attention(session).get('ticket')
        if isinstance(ticket, str) and re.fullmatch(r'[a-zA-Z0-9_-]{43}', ticket):
            return url + '&assist=' + ticket
        return url


class Desktop(Selected):
    def __init__(self, parent, record):
        generation = record['generation']
        if (not isinstance(generation, str) or not re.fullmatch(r'run-[a-zA-Z0-9_-]{8,32}', generation)
                or type(record['pid']) is not int or record['pid'] < 2 or not isinstance(record['ticks'], str)):
            raise Unavailable('invalid_record')
        self.generation = generation
        self.name = parent.name
        self.directory = private_directory(parent/generation)/'session'
        self.pid = record['pid']
        self.ticks = record['ticks']

    def running(self):
        process = Path('/proc')/str(self.pid)
        try:
            if not matches_owner(process, dict(session_start_ticks=self.ticks)):
                return False
            args = (process/'cmdline').read_bytes().split(b'\0')
            return ((process/'cwd').resolve() == ROOT
                    and args[args.index(b'--output-dir') + 1] == os.fsencode(self.directory))
        except (IndexError, ValueError, OSError):
            return False

    def resolve(self):
        if not self.running():
            raise Unavailable('ended')
        return super().resolve()

    def stop(self):
        if not self.running():
            raise Unavailable('ended')
        # Pin the process before rechecking the recorded identity and arguments.
        fd = os.pidfd_open(self.pid)
        try:
            if not self.running():
                raise Unavailable('session_changed')
            signal.pidfd_send_signal(fd, signal.SIGTERM)
            if not select.select([fd], [], [], 20)[0]:
                raise Unavailable('still_stopping')
        finally:
            os.close(fd)


def load(root, name, expected=None):
    try:
        parent = private_directory(root/check_name(name))
        desk = Desktop(parent, json.loads(private_file(parent/'current.json')))
    except FileNotFoundError:
        raise Unavailable('unknown_desktop') from None
    except (KeyError, ValueError, TypeError):
        raise Unavailable('invalid_record') from None
    if expected is not None and desk.generation != expected:
        raise Unavailable('session_changed')
    return desk


def listing(root):
    rows = []
    for parent in sorted(root.iterdir()):
        if NAME.fullmatch(parent.name) and not parent.is_symlink() and (parent/'current.json').is_file():
            try:
                rows.append(load(root, parent.name).info())
            except (Unavailable, OSError):
                rows.append(dict(name=parent.name, state='unavailable'))
    return rows


@contextmanager
def exclusive(parent):
    fd = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Unavailable('operation_pending') from None
        yield
    finally:
        os.close(fd)


def start(root, args):
    browser = args.browser.expanduser().absolute() if args.browser else None
    if browser and (not browser.is_file() or not os.access(browser, os.X_OK)):
        raise Unavailable('invalid_browser')
    parent = private_directory(root/check_name(args.name), create=True)
    with exclusive(parent):
        if (parent/'current.json').exists():
            previous = load(root, args.name)
            if previous.running():
                raise Unavailable('already_running')
            # A live supervisor with changed arguments must never be replaced.
            try:
                if ticks(previous.pid) == previous.ticks:
                    raise Unavailable('check_previous_run')
            except (FileNotFoundError, ProcessLookupError):
                pass
        run = Path(tempfile.mkdtemp(prefix='run-', dir=parent))
        home = private_directory(run/'home', create=True)
        username = pwd.getpwuid(os.getuid()).pw_name
        env = dict(HOME=str(home), USER=username, LOGNAME=username, LANG='C.UTF-8',
                   PATH='/usr/local/bin:/usr/bin:/bin', PYTHONDONTWRITEBYTECODE='1')
        command = ([str(ROOT/'scripts/run-session.sh'), '--profile', 'release', '--direct-desktop']
                   if args.minimal else [str(ROOT/'luma'), 'desktop'])
        command.extend(['--output-dir', str(run/'session')])
        if browser:
            command.extend(['--agent-browser', str(browser)])
        for feature in ('clipboard', 'files', 'low_bandwidth', 'agent_documents'):
            if getattr(args, feature):
                prefix = '--with-remote-' if args.minimal and feature in ('clipboard', 'files') else '--'
                command.append(prefix + feature.replace('_', '-'))
        with (run/'supervisor.log').open('xb') as log:
            child = subprocess.Popen(command, env=env, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        try:
            record = dict(generation=run.name, pid=child.pid, ticks=ticks(child.pid))
            desk = Desktop(parent, record)
            deadline = time.monotonic() + 60
            while child.poll() is None and time.monotonic() < deadline:
                try:
                    desk.resolve()
                except (Unavailable, OSError):
                    time.sleep(.1)
                    continue
                (run/'record').write_text(json.dumps(record))
                (run/'record').replace(parent/'current.json')
                return desk.info()
            raise StartupFailure(run/'supervisor.log')
        except BaseException:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=20)
            raise


class StartupFailure(Unavailable):
    def __init__(self, path):
        super().__init__('start_failed')
        self.log = str(path)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(prog='luma agent', description=__doc__, allow_abbrev=False)
    parser.add_argument('--root', type=Path, default=ROOT/'.local/agents', help='private managed session registry')
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('list', help='list managed desktops without revealing credentials')
    dashboard = sub.add_parser('dashboard', allow_abbrev=False,
                               help='serve an authenticated operator dashboard on loopback until interrupted')
    dashboard.add_argument('--session', type=Path, action='append', default=[],
                           help='also show this explicit local session, without managing its lifetime')
    for action, description in (
            ('start', 'start an independent desktop and print its directory and generation'),
            ('status', 'check one managed desktop without joining it'),
            ('use', 'start a passive JSON-lines viewer for this run'),
            ('stop', 'stop the selected managed desktop and its applications')):
        child = sub.add_parser(action, help=description, allow_abbrev=False)
        child.add_argument('name')
        if action == 'start':
            child.add_argument('--minimal', action='store_true', help='Wayland only, without XWayland or Fcitx text input')
            child.add_argument('--browser', type=Path, help='enable a dedicated managed Chromium, e.g. /usr/bin/chromium')
            child.add_argument('--documents', dest='agent_documents', action='store_true',
                               help='allow bounded foreground Notes and Files reads by the controller')
            for feature in ('clipboard', 'files', 'low-bandwidth'):
                child.add_argument('--' + feature, action='store_true')
        else:
            child.add_argument('--generation', help='require this exact run, as returned by list')
        if action == 'use':
            child.add_argument('--stdio', action='store_true', required=True)
    args = parser.parse_args()
    try:
        root = private_directory(args.root.expanduser().absolute(), create=args.action in ('start', 'dashboard')).resolve()
    except FileNotFoundError:
        if args.action == 'list':
            print(json.dumps(dict(desktops=[])))
            return
        raise Unavailable('unknown_desktop') from None
    if args.action == 'dashboard':
        from agent_dashboard import serve
        extra = {desk.name: desk for desk in map(Selected, args.session)}

        def rows():
            managed = listing(root)
            directories = {row.get('directory') for row in managed}
            return [*managed, *(desk.info() for desk in extra.values() if str(desk.directory) not in directories)]

        def entry(name, generation):
            desk = extra.get(name) if generation.startswith('local-') else load(root, name, generation)
            if desk is None or desk.generation != generation:
                raise Unavailable('session_changed')
            return desk.operator_entry()

        return serve(root, rows, entry)
    if args.action == 'list':
        result = dict(desktops=listing(root))
    elif args.action == 'start':
        result = start(root, args)
    else:
        desk = load(root, args.name, args.generation)
        if args.action == 'use':
            desk.resolve()
            os.execv(ROOT/'luma', ['luma', 'collaborate', str(desk.directory), '--stdio'])
        if args.action == 'stop':
            with exclusive(desk.directory.parent.parent):
                load(root, args.name, desk.generation).stop()
            result = dict(name=desk.name, generation=desk.generation, state='stopped')
        else:
            result = desk.info()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    try:
        main()
    except StartupFailure as error:
        print(json.dumps(dict(error=str(error), private_log=error.log)))
        sys.exit(1)
    except (Unavailable, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(json.dumps(dict(error=str(error) if isinstance(error, Unavailable) else 'registry_unavailable')))
        sys.exit(1)
