"""Session-owned launch records; process inspection stays outside the compositor."""
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re

from control_client import ControlClient
from desktop_catalog import identity_error, resolve_entry_path


@dataclass(frozen=True)
class Launch:
    pid: int
    start_ticks: str
    desktop_id: str
    instance: str
    name: str
    app_ids: tuple[str, ...]
    x11_app_ids: tuple[str, ...] = ()
    x11_instance_generation: str | None = None

    def matches(self, window, successor=None):
        if successor:
            # A launcher handing off its GUI does not change the saved launch
            # record. Only group a surface already bound by Core to this exact
            # generation and the live, held Wayland or XRes client.
            pid, generation = successor
            owner = window.get('x11_owner') if window['backend'] == 'x11' else window
            return (generation is not None and window.get('launch_instance_generation') == generation
                    and (owner or {}).get('pid') == pid and window['app_id'] in self.app_ids)
        if (window['backend'] == 'x11' and window.get('x11_document_root')
                and self.x11_instance_generation is not None
                and window.get('launch_instance_generation') == self.x11_instance_generation):
            # Core has already verified the XRes owner, instance and class.
            return True
        if self.pid != window['pid']:
            return False
        if (window['backend'] == 'wayland' and self.x11_instance_generation is not None
                and window.get('launch_instance_generation') == self.x11_instance_generation
                and (window.get('gtk_application') or {}).get('id') in self.app_ids):
            # Only use GTK's alternate ID after Core verified this specific
            # surface against the registered D-Bus owner and held process.
            return True
        if window['backend'] != 'x11' or self.x11_instance_generation is None:
            return window['app_id'] in self.app_ids
        return (window.get('x11_owner') is not None
                and window.get('launch_instance_generation') == self.x11_instance_generation
                and window['app_id'] in self.x11_app_ids)


def process_start(pid):
    # Check the UID and read stat through the same proc directory, even if
    # the process exits between the two operations. Never reuse a prior read.
    name = str(pid)
    if not name.isascii() or not name.isdecimal():
        return None
    directory = descriptor = None
    try:
        directory = os.open('/proc/' + name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        if os.fstat(directory).st_uid != os.getuid():
            return None
        descriptor = os.open('stat', os.O_RDONLY | os.O_CLOEXEC, dir_fd=directory)
        raw = os.read(descriptor, 16385)
        if len(raw) > 16384 or not raw.startswith(name.encode() + b' (') or not raw.endswith(b'\n'):
            return None
        # comm is arbitrary bytes and can include both parentheses and
        # newlines. Only decode field 22 (starttime), indexed from field 3.
        ticks = raw.rsplit(b') ', 1)[1].split(maxsplit=20)[19]
        return ticks.decode('ascii') if ticks.isdigit() else None
    except (OSError, IndexError):
        return None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if directory is not None:
            os.close(directory)


def install_fixture_entry(data_home, desktop_id, name, argv, *, visible=False, app_ids=(), file_argument=False,
                          file_arguments=False, uri_argument=False, uri_arguments=False, startup_notify=False,
                          mime_types=(), keywords=(), try_exec=None, icon=None, desktop_actions=(), explicit_mime_types=()):
    """Install an explicit entry in this session's data tree; fixtures default hidden."""
    if Path(desktop_id).name != desktop_id or not desktop_id.endswith('.desktop'):
        raise ValueError('Invalid desktop file ID')
    def argument(value):
        value = str(value).replace('%', '%%')
        for character in ['\\', '"', '`', '$']:
            value = value.replace(character, '\\' + character)
        return '"' + value + '"'
    def exec_command(args):
        # Desktop string escaping is applied after Exec argument quoting.
        return ' '.join(argument(value) for value in args).replace('\\', '\\\\')

    if sum((file_argument, file_arguments, uri_argument, uri_arguments)) > 1:
        raise ValueError('Choose a single desktop entry argument type')
    command = exec_command(argv)
    if file_argument:
        command += ' %f'
    elif file_arguments:
        command += ' %F'
    elif uri_argument:
        command += ' %u'
    elif uri_arguments:
        command += ' %U'
    def desktop_string(value):
        for char, escaped in (('\\', '\\\\'), ('\n', '\\n'), ('\r', '\\r'), ('\t', '\\t')):
            value = value.replace(char, escaped)
        return value
    action_ids, action_sections = [], []
    for identifier, label, action_argv in desktop_actions:
        if not re.fullmatch(r'[A-Za-z0-9-]{1,64}', identifier) or identifier in action_ids:
            raise ValueError('Invalid desktop action ID')
        action_ids.append(identifier)
        action_sections.append(f'\n[Desktop Action {identifier}]\nName={desktop_string(label)}\n'
                               f'Exec={exec_command(action_argv)}\n')
    destination = Path(data_home)/'applications'/desktop_id
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text('[Desktop Entry]\nType=Application\nNoDisplay=' + ('false' if visible else 'true')
                           + '\nName=' + name + '\nExec=' + command + '\n'
                           + ('StartupNotify=true\n' if startup_notify else '')
                           + ('TryExec=' + desktop_string(try_exec) + '\n' if try_exec else '')
                           + ('Icon=' + desktop_string(str(icon)) + '\n' if icon else '')
                           + ('X-Luma-AppIds=' + ';'.join(app_ids) + ';\n' if app_ids else '')
                           + ('MimeType=' + ';'.join(mime_types) + ';\n' if mime_types else '')
                           + ('X-Luma-ExplicitMimeType=' + ';'.join(explicit_mime_types) + ';\n' if explicit_mime_types else '')
                           + ('Keywords=' + ';'.join(desktop_string(word).replace(';', '\\;') for word in keywords) + ';\n'
                              if keywords else '')
                           + ('Actions=' + ';'.join(action_ids) + ';\n' if action_ids else '')
                           + ''.join(action_sections))
    return destination


class SessionApplications:
    def __init__(self, records=(), data_home=None, environment=None):
        self.environment = dict(os.environ if environment is None else environment)
        self.data_home = Path(data_home or self.environment.get('XDG_DATA_HOME', Path.home()/'.local/share'))
        self.environment['XDG_DATA_HOME'] = str(self.data_home)
        self.records = list(records)
        self.owned = set()

    def track(self, process, desktop_id, instance, name, app_ids, *,
              x11_app_ids=(), x11_instance_generation=None):
        error = identity_error(desktop_id, name, instance)
        if error:
            raise RuntimeError(error)
        if resolve_entry_path(desktop_id, self.environment) is None:
            raise RuntimeError('The launch record requires an installed desktop file ID')
        ticks = process_start(process.pid)
        if ticks is None or process.poll() is not None:
            raise RuntimeError('Cannot identify the newly launched application process')
        record = Launch(process.pid, ticks, desktop_id, instance, name, tuple(app_ids),
                        tuple(x11_app_ids), x11_instance_generation)
        self.records.append(record)
        return record

    def save(self, destination):
        destination = Path(destination)
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps([asdict(r) for r in self.records], indent=2) + '\n')
        temporary.replace(destination)

    def update(self, control, *, metadata_request=None, portal_presentations=(), successors=None):
        # Snapshot reads and worker mutations use separate connections. Core
        # checks the original registered peer/PID/generation, not its bearer ID.
        send=metadata_request or control.request
        def mutate(command, **values):
            reply=send(command,**values)
            if reply.get('status')!='accepted':
                raise RuntimeError('Application metadata rejected: '+str(reply.get('reason','unknown')))
            return reply
        state = control.state()['state']
        if 'applications' not in state:
            raise RuntimeError('Application model unsupported by this compositor build')
        applications = {a['id']: a for a in state['applications']}
        live = {r for r in self.records if process_start(r.pid) == r.start_ticks}
        portal = {r for r in portal_presentations if process_start(r.pid) == r.start_ticks}
        current_ids = {w['id'] for w in state['windows']}
        self.owned.intersection_update(current_ids)
        for window in state['windows']:
            if window['role'] != 'application' or (not window['mapped'] and not window['app_id']):
                continue
            matches = {r for r in live if r.matches(window, successors and successors.get(r.instance))}
            source = 'session_launch'
            if not matches and window['backend'] == 'wayland':
                matches = {r for r in portal if r.matches(window)}
                source = 'portal_launch'
            if len(matches) != 1:
                if window['id'] in self.owned:
                    mutate('unbind_application', window=window['id'])
                    self.owned.discard(window['id'])
                continue
            record = matches.pop()
            application = applications.get(window['application'], {})
            if application.get('identity_source') == source and (
                    application.get('desktop_id'), application.get('instance'), application.get('name')) == (
                    record.desktop_id, record.instance, record.name):
                continue
            reply = mutate('bind_application', window=window['id'], pid=window['pid'],
                app_id=window['app_id'], backend=window['backend'], desktop_id=record.desktop_id,
                instance=record.instance, name=record.name, identity_source=source)
            if reply['status'] == 'accepted':
                self.owned.add(window['id'])
        return state

    def serve(self, runtime, stopped, status_path):
        """Optional model work cannot block or end the session supervisor."""
        control = None
        previous = None
        try:
            while not stopped.is_set():
                try:
                    if control is None:
                        control = ControlClient(runtime)
                    self.update(control)
                    status = {'status': 'running'}
                except (OSError, RuntimeError, ValueError) as error:
                    if control is not None:
                        control.close()
                        control = None
                    status = {'status': 'reconnecting', 'error': type(error).__name__}
                if status != previous:
                    path = Path(status_path)
                    temporary = path.with_suffix('.tmp')
                    temporary.write_text(json.dumps(status) + '\n')
                    temporary.replace(path)
                    previous = status
                stopped.wait(.25)
        finally:
            if control is not None:
                control.close()
