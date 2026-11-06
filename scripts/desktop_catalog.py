"""Desktop-entry discovery and conservative Exec expansion, without a shell.

Only application launching is supported: file/URL field codes are removed.
D-Bus activation and terminal programs have visible unsupported states.
"""
from configparser import ConfigParser, Error as ConfigError
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import unicodedata

MAX_FILES = 4096
MAX_ENTRIES = 512
MAX_FILE_BYTES = 131072


class EntryError(ValueError):
    pass


def unescape(value):
    result, index = [], 0
    escapes = {'s': ' ', 'n': '\n', 't': '\t', 'r': '\r', '\\': '\\'}
    while index < len(value):
        character = value[index]
        if character == '\\':
            index += 1
            if index == len(value) or value[index] not in escapes:
                raise EntryError('Invalid desktop-entry escape')
            character = escapes[value[index]]
        result.append(character)
        index += 1
    return ''.join(result)


def identity_error(desktop_id, name, instance=None):
    """Match the compositor's UTF-8 byte and character contract before launch."""
    allowed = 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-'
    if (not desktop_id.endswith('.desktop') or len(desktop_id) <= len('.desktop')
            or len(desktop_id.encode()) > 256 or any(character not in allowed for character in desktop_id)):
        return 'This desktop file ID is not supported by Luma application identities'
    if not name or len(name.encode()) > 256 or any(unicodedata.category(character)=='Cc' for character in name):
        return 'Application names must fit 256 UTF-8 bytes and contain no control characters'
    if instance is not None and (not instance or len(instance.encode()) > 128 or any(character not in allowed for character in instance)):
        return 'Invalid application instance identifier'
    return ''


def data_roots(environment):
    home = environment.get('XDG_DATA_HOME') or str(Path(environment.get('HOME') or Path.home())/'.local/share')
    directories = environment.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share'
    return list(dict.fromkeys(Path(path) for path in [home, *directories.split(':')]
                              if path and Path(path).is_absolute()))


def desktop_paths(environment):
    """Yield the first path per ID, including hidden or malformed overrides."""
    seen, count = set(), 0
    for root in data_roots(environment):
        directory = root/'applications'
        for current, dirs, files in os.walk(directory, followlinks=False):
            dirs.sort()
            for name in sorted(files):
                if not name.endswith('.desktop'):
                    continue
                count += 1
                if count > MAX_FILES:
                    raise EntryError('Application directory exceeds the 4096-file limit')
                path = Path(current)/name
                identity = path.relative_to(directory).as_posix().replace('/', '-')
                if identity not in seen:
                    seen.add(identity)
                    yield identity, path


def resolve_entry_path(desktop_id, environment):
    if not isinstance(desktop_id, str) or Path(desktop_id).name != desktop_id or not desktop_id.endswith('.desktop'):
        return None
    return next((path for identity, path in desktop_paths(environment) if identity == desktop_id), None)


def locale_keys(environment):
    locale = environment.get('LC_ALL') or environment.get('LC_MESSAGES') or environment.get('LANG') or 'C'
    base, _, modifier = locale.partition('@')
    base = base.split('.', 1)[0]
    language = base.split('_', 1)[0]
    candidates = [base + '@' + modifier, base, language + '@' + modifier, language] if modifier else [base, language]
    return list(dict.fromkeys(key for key in candidates if key not in ('C', 'POSIX', '')))


def localized(values, key, environment):
    for locale in locale_keys(environment):
        if key+'['+locale+']' in values:
            return unescape(values[key+'['+locale+']'])
    return unescape(values.get(key, ''))


def tokenize_exec(value):
    """Desktop Exec double-quote rules differ from POSIX shlex single quotes."""
    value = unescape(value)
    result, index = [], 0
    reserved = set("'\\><~|&;$*?#()`\n\r")
    while index < len(value):
        if value[index] in ' \t':
            index += 1
            continue
        quoted = value[index] == '"'
        argument = []
        if quoted:
            index += 1
            while index < len(value) and value[index] != '"':
                character = value[index]
                if character == '\\':
                    index += 1
                    if index == len(value) or value[index] not in '\\"`$':
                        raise EntryError('Invalid quoted Exec escape')
                    character = value[index]
                elif character in '`$':
                    raise EntryError('Exec dollar signs and backticks must be escaped')
                argument.append(character)
                index += 1
            if index == len(value):
                raise EntryError('Unclosed Exec quote')
            index += 1
            if index < len(value) and value[index] not in ' \t':
                raise EntryError('Exec arguments must be quoted in whole')
        else:
            while index < len(value) and value[index] not in ' \t':
                character = value[index]
                if character in reserved or character == '"':
                    raise EntryError('Exec reserved characters require double quotes')
                argument.append(character)
                index += 1
        result.append((''.join(argument), quoted))
    if not result:
        raise EntryError('No application command is configured')
    return result


def expand_exec(value, name, icon, path):
    arguments, file_codes = [], 0
    for token, quoted in tokenize_exec(value):
        expanded, index = [], 0
        while index < len(token):
            if token[index] != '%':
                expanded.append(token[index]); index += 1
                continue
            index += 1
            if index == len(token):
                raise EntryError('Incomplete Exec field code')
            code = token[index]; index += 1
            if code == '%':
                expanded.append('%')
                continue
            if quoted:
                raise EntryError('Field codes inside quoted arguments are unsupported')
            if code in 'fFuU':
                file_codes += 1
                if token != '%'+code or file_codes > 1:
                    raise EntryError('File field codes require one separate argument')
            elif code == 'i':
                if token != '%i':
                    raise EntryError('The icon field code requires a separate argument')
                if icon:
                    arguments.extend(['--icon', icon])
            elif code in 'ck':
                expanded.append(name if code == 'c' else str(path))
            elif code not in 'dDnNvm':
                raise EntryError('Unsupported Exec field code: %'+code)
        value = ''.join(expanded)
        if value or not token:
            arguments.append(value)
    if not arguments or not arguments[0] or '=' in arguments[0]:
        raise EntryError('Invalid application executable')
    return arguments


def find_executable(value, environment):
    if '/' in value:
        path = Path(value)
        return str(path) if path.is_absolute() and path.is_file() and os.access(path, os.X_OK) else None
    return shutil.which(value, path=environment.get('PATH', os.defpath))


@dataclass(frozen=True)
class DesktopEntry:
    desktop_id: str
    path: Path
    name: str
    comment: str
    icon: str
    command: str
    directory: str
    app_ids: tuple[str, ...]
    unsupported: str

    def argv(self, environment):
        if self.unsupported:
            raise EntryError(self.unsupported)
        argv = expand_exec(self.command, self.name, self.icon, self.path)
        executable = find_executable(argv[0], environment)
        if executable is None:
            raise EntryError('Application executable is missing or is not executable')
        argv[0] = executable
        if self.directory and (not Path(self.directory).is_absolute() or not Path(self.directory).is_dir()):
            raise EntryError('Application working directory is unavailable')
        return argv

    def public(self):
        return {'desktop_id': self.desktop_id, 'name': self.name, 'comment': self.comment,
                'unsupported': self.unsupported}


def read_entry(identity, path, environment):
    with path.open('rb') as source:
        raw = source.read(MAX_FILE_BYTES+1)
    if len(raw) > MAX_FILE_BYTES:
        raise EntryError('Desktop entry exceeds the 128 KiB limit')
    parser = ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    parser.optionxform = str
    parser.read_string(raw.decode('utf-8'))
    if parser.defaults() or 'Desktop Entry' not in parser:
        raise EntryError('Missing Desktop Entry group')
    values = parser['Desktop Entry']
    if values.get('Type') != 'Application' or any(values.get(key) == 'true' for key in ('Hidden', 'NoDisplay')):
        return None
    for key in ('Hidden', 'NoDisplay', 'DBusActivatable', 'Terminal'):
        if key in values and values[key] not in ('true', 'false'):
            raise EntryError('Invalid boolean value for '+key)
    desktops = environment.get('XDG_CURRENT_DESKTOP', '').split(':')
    only = values.get('OnlyShowIn')
    included, excluded = set((only or '').split(';')), set(values.get('NotShowIn', '').split(';'))
    if (included & excluded)-{''}:
        raise EntryError('A desktop cannot be in both OnlyShowIn and NotShowIn')
    visible = only is None
    for desktop in desktops:
        if desktop and desktop in included:
            visible = True; break
        if desktop and desktop in excluded:
            visible = False; break
    if not visible:
        return None
    if values.get('TryExec') and find_executable(unescape(values['TryExec']), environment) is None:
        return None
    name = localized(values, 'Name', environment)
    if not name or len(name) > 256 or '\x00' in name:
        raise EntryError('Application name is missing or exceeds its limit')
    if len(identity) > 256:
        raise EntryError('Desktop file ID exceeds its limit')
    unsupported = identity_error(identity, name)
    if not unsupported and values.get('DBusActivatable') == 'true':
        unsupported = 'D-Bus application activation is not available yet'
    elif not unsupported and values.get('Terminal') == 'true':
        unsupported = 'Launching applications in a terminal is not available yet'
    hints = [identity.removesuffix('.desktop')]
    # These are declared protocol hints checked against this exact launched PID,
    # never a global WM_CLASS/name/PID-based application identity heuristic.
    if values.get('StartupWMClass'):
        hints.append(unescape(values['StartupWMClass']))
    hints.extend(unescape(values.get('X-Luma-AppIds', '')).split(';'))
    hints = list(dict.fromkeys(hint for hint in hints if hint and len(hint.encode()) <= 512
                               and not any(unicodedata.category(character)=='Cc' for character in hint)))
    return DesktopEntry(identity, path, name, localized(values, 'Comment', environment)[:512],
                        unescape(values.get('Icon', '')), values.get('Exec', ''),
                        unescape(values.get('Path', '')), tuple(hints), unsupported)


def scan_catalog(environment):
    entries, errors = {}, []
    try:
        for identity, path in desktop_paths(environment):
            try:
                entry = read_entry(identity, path, environment)
                if entry is not None:
                    if len(entries) >= MAX_ENTRIES:
                        raise EntryError('Application directory exceeds the 512-entry limit')
                    entries[identity] = entry
            except (OSError, UnicodeError, ConfigError, EntryError) as error:
                errors.append({'desktop_id': identity[:256], 'error': str(error)[:256]})
    except (OSError, EntryError) as error:
        errors.append({'desktop_id': '', 'error': str(error)[:256]})
    return entries, errors[:32]
