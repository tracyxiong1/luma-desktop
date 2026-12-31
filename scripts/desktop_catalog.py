"""Desktop-entry discovery and conservative Exec expansion, without a shell.

File-free launches remove file/URL field codes. Explicit URI launches expand
them without a shell. Terminal entries use an independent Wayland terminal.
"""
from dataclasses import dataclass
from functools import cached_property, lru_cache
from types import MappingProxyType
import hashlib
import json
import os
from pathlib import Path
import shutil
import re
import stat
import unicodedata
from urllib.parse import urlsplit, unquote_to_bytes, quote_from_bytes

MAX_FILES = 4096
MAX_ENTRIES = 512
MAX_FILE_BYTES = 131072

# run-session uses this same ID for different executables. It is valid within
# one session but cannot identify a launcher in the version-1 Dock preferences.
SESSION_BROWSER_ID = 'org.luma.Chromium.desktop'

# A matching process can suggest a *separate* installed launcher for pinning.
# Check the selected desktop file as well, since XDG overrides can reuse its ID.
SYSTEM_BROWSER_COMMANDS = {
    'google-chrome.desktop': '/usr/bin/google-chrome-stable %U',
    'chromium.desktop': '/usr/bin/chromium %U',
}


class EntryError(ValueError):
    pass


def unescape(value, *, list_item=False):
    result, index = [], 0
    escapes = {'s': ' ', 'n': '\n', 't': '\t', 'r': '\r', '\\': '\\'}
    if list_item:
        escapes[';'] = ';'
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


def desktop_paths(environment, observe_directory=None):
    """Yield the first path per ID, including hidden or malformed overrides."""
    seen, count = set(), 0
    for root in data_roots(environment):
        directory = root/'applications'
        for current, dirs, files in os.walk(directory, followlinks=False):
            current = Path(current)
            if observe_directory is not None:
                observe_directory(current)
            dirs.sort()
            prefix = None
            for name in sorted(files):
                if not name.endswith('.desktop'):
                    continue
                count += 1
                if count > MAX_FILES:
                    raise EntryError('Application directory exceeds the 4096-file limit')
                if prefix is None:
                    prefix = ''.join(part + '-' for part in current.relative_to(directory).parts)
                identity = prefix + name
                if identity not in seen:
                    seen.add(identity)
                    yield identity, current/name


def resolve_entry_path(desktop_id, environment):
    if not isinstance(desktop_id, str) or Path(desktop_id).name != desktop_id or not desktop_id.endswith('.desktop'):
        return None
    return next((path for identity, path in desktop_paths(environment) if identity == desktop_id), None)


def _locale(environment):
    return environment.get('LC_ALL') or environment.get('LC_MESSAGES') or environment.get('LANG') or 'C'


def locale_keys(environment):
    locale = _locale(environment)
    base, _, modifier = locale.partition('@')
    base = base.split('.', 1)[0]
    language = base.split('_', 1)[0]
    candidates = [base + '@' + modifier, base, language + '@' + modifier, language] if modifier else [base, language]
    return list(dict.fromkeys(key for key in candidates if key not in ('C', 'POSIX', '')))


def localized(values, key, environment, *, decode=unescape):
    for locale in locale_keys(environment):
        if key+'['+locale+']' in values:
            return decode(values[key+'['+locale+']'])
    return decode(values.get(key, ''))


def search_keywords(value):
    # An escaped semicolon belongs to its item. Leave escape validation to
    # the same decoder used for single string values.
    items = re.finditer(r'(?:\\[\s\S]|[^;\\])+|\\\Z', value)
    keywords = (unescape(item[0], list_item=True).strip() for item in items)
    return tuple(dict.fromkeys(word for word in keywords if word and len(word.encode()) <= 64))[:12]


def chinese_names(values, name):
    names = []
    for key in sorted(values):
        if not re.fullmatch(r'Name\[zh(?:[_@-][\w@.-]+)?\]', key):
            continue
        try:
            alias = unescape(values[key])
        except EntryError:
            continue
        if alias and alias != name and len(alias.encode()) <= 256 and alias not in names and '\x00' not in alias:
            names.append(alias)
            if len(names) == 4:
                break
    return tuple(names)


_QUOTED_LITERAL_PREFIX = re.compile(r'[^"\\`$]*')


def _tokenize_exec(value):
    """Desktop Exec double-quote rules differ from POSIX shlex single quotes."""
    if '\\' in value:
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
            # Long session entries contain quoted paths and environment values.
            # Copy the literal prefix at once. Leave the delimiter, escapes and
            # forbidden characters for the same checks as the rest of the token.
            literal = _QUOTED_LITERAL_PREFIX.match(value, index)
            argument.append(literal.group())
            index = literal.end()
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
    return tuple(result)


# Cache only the syntax. Field values and launch permissions can change on every request.
_cached_exec_tokens = lru_cache(maxsize=128)(_tokenize_exec)


def tokenize_exec(value):
    return _cached_exec_tokens(value) if len(value) <= 4096 else _tokenize_exec(value)


def normalize_uri(uri, *, reveal_local_file=False):
    """Only an explicit Files lookup may discard browser navigation metadata."""
    try:length=len(uri.encode('utf-8'))if isinstance(uri,str)else 0
    except UnicodeError as error:raise EntryError('URIs must be valid UTF-8')from error
    if (not isinstance(uri,str) or not uri or length>16384
            or any(ord(c)<=32 or ord(c)==127 for c in uri)
            or re.search(r'%(?![0-9a-fA-F]{2})',uri)):
        raise EntryError('Invalid or oversized URI')
    try:parts=urlsplit(uri)
    except ValueError as error:raise EntryError('Invalid URI')from error
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9+.-]*',parts.scheme):raise EntryError('An absolute URI is required')
    if parts.scheme.lower()!='file':return uri,None
    if parts.netloc.lower() not in ('', 'localhost'):
        raise EntryError('Only local file URIs without a query or fragment are supported')
    if not reveal_local_file and (parts.query or parts.fragment):
        raise EntryError('Only local file URIs without a query or fragment are supported')
    raw=unquote_to_bytes(parts.path)
    if not raw.startswith(b'/')or b'\0'in raw:raise EntryError('Invalid local file URI')
    return 'file://'+quote_from_bytes(raw,safe='/'),os.fsdecode(raw)


def parse_local_uri_list(payload, source, *, max_bytes, max_items):
    """Return local path and URI pairs in offer order, with duplicate paths removed."""
    if len(payload) > max_bytes:
        raise EntryError(f'The {source} file list is too large.')
    paths = {}
    for line in payload.splitlines():
        if not line or line.startswith(b'#'):
            continue
        try:
            _, path = normalize_uri(line.decode('utf-8'))
        except ValueError:
            path = None
        if not path or not Path(path).name or any(part in ('.', '..') for part in path.split('/')):
            raise EntryError(f'The {source} must contain only local file locations.')
        path = Path(path)
        paths.setdefault(str(path), path.as_uri())
        if len(paths) > max_items:
            raise EntryError(f'The {source} can contain at most {max_items} files.')
    if not paths:
        raise EntryError(f'The {source} did not provide a file list.')
    return paths


def expand_exec(value, name, icon, path, uris=()):
    if not isinstance(uris,(tuple,list))or len(uris)>64:raise EntryError('At most 64 URI arguments are supported')
    targets=[normalize_uri(uri)for uri in uris]
    if sum(len(uri.encode())for uri,_ in targets)>65536:raise EntryError('URI arguments exceed 64 KiB')
    arguments, file_codes = [], 0
    for token_index,(token, quoted) in enumerate(tokenize_exec(value)):
        if "%" not in token:
            arguments.append(token)
            continue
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
            if token_index==0:raise EntryError('The executable cannot contain field codes')
            if quoted:
                raise EntryError('Field codes inside quoted arguments are unsupported')
            if code in 'fFuU':
                file_codes += 1
                if token != '%'+code or file_codes > 1:
                    raise EntryError('File field codes require one separate argument')
                if code in 'fu'and len(targets)>1:raise EntryError('This application accepts one file or URI at a time')
                if code in 'fF'and any(local is None for _,local in targets):raise EntryError('This application accepts local files only')
                arguments.extend(local if code in 'fF'else uri for uri,local in targets)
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
    if targets and not file_codes:raise EntryError('This application does not declare file or URI arguments')
    if not arguments or not arguments[0] or '=' in arguments[0]:
        raise EntryError('Invalid application executable')
    return arguments


@lru_cache(maxsize=4)
def _search_prefixes(path):
    # Only cache PATH syntax, never file existence, type or permission.
    return tuple(os.path.join(directory, '') for directory in dict.fromkeys(path.split(os.pathsep)))


@lru_cache(maxsize=32)
def _executable_path(value):
    # Reuse only the parsed path on repeated catalog checks. Never cache
    # filesystem metadata, a resolved symlink or an access decision.
    return Path(value)


def find_executable(value, environment):
    if '\x00' in value:
        return None
    if '/' in value:
        path = _executable_path(value) if type(value) is str and len(value) <= 512 else Path(value)
        return str(path) if path.is_absolute() and path.is_file() and os.access(path, os.X_OK) else None
    path = environment.get('PATH', os.defpath)
    if not path or len(path) > 4096:
        return shutil.which(value, path=path)
    for prefix in _search_prefixes(path):
        candidate = prefix + value
        if os.access(candidate, os.X_OK) and os.path.exists(candidate) and not os.path.isdir(candidate):
            return candidate
    return None


def check_script_interpreter(executable, environment):
    """Reject a definite missing interpreter without launching the application."""
    try:
        with open(executable, 'rb',
                  opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK | os.O_NOCTTY)) as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return
            header = source.read(256)
    except OSError:
        # Execute-only files and other formats are handled by the actual launch.
        return
    first_line, newline, _ = header.partition(b'\n')
    if not first_line.startswith(b'#!') or (not newline and len(header) == 256):
        return
    command = re.split(rb'[ \t]+', first_line[2:].strip(b' \t'), maxsplit=1)
    interpreter = command[0]
    # Relative interpreters depend on the eventual process's working directory.
    if interpreter.startswith(b'/') and b'\0' not in interpreter:
        if find_executable(os.fsdecode(interpreter), environment) is None:
            raise EntryError('The application script interpreter is missing or cannot be executed')

    if interpreter not in (b'/usr/bin/env', b'/bin/env') or len(command) != 2:
        return
    argument = command[1]
    if split := re.match(rb'-S[ \t]+', argument):
        argument = re.split(rb'[ \t]', argument[split.end():], maxsplit=1)[0]
    # Leave env options, assignments and quoted or escaped split strings to env.
    if not re.fullmatch(rb'[A-Za-z0-9_./+][A-Za-z0-9_./+-]*', argument):
        return
    program = os.fsdecode(argument)
    if not Path(program).is_absolute():
        search_path = environment.get('PATH', os.defpath)
        if '/' in program or any(not Path(folder).is_absolute() for folder in search_path.split(os.pathsep)):
            return
    if find_executable(program, environment) is None:
        raise EntryError('The application script interpreter is missing or cannot be executed')


@dataclass(frozen=True)
class DesktopAction:
    id: str
    name: str
    command: str


def read_actions(parser, values, environment, dbus_name):
    actions = []
    for identifier in dict.fromkeys(values.get('Actions', '').split(';')):
        if not re.fullmatch(r'[A-Za-z0-9-]{1,64}', identifier):
            continue
        section = 'Desktop Action '+identifier
        if section not in parser:
            continue
        group = parser[section]
        try:
            name = localized(group, 'Name', environment)
        except EntryError:
            continue
        command = group.get('Exec', '')
        if not name or len(name.encode()) > 256 or any(unicodedata.category(c) == 'Cc' for c in name):
            continue
        if not dbus_name and not command:
            continue
        actions.append(DesktopAction(identifier, name, command))
        if len(actions) == 16:
            break
    return tuple(actions)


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
    mime_types: tuple[str, ...] = ()
    generic_name: str = ''
    keywords: tuple[str, ...] = ()
    chinese_names: tuple[str, ...] = ()
    terminal: bool = False
    dbus_name: str = ''
    actions: tuple[DesktopAction, ...] = ()
    startup_notify: bool = False
    isolated: bool = False
    explicit_mime_types: tuple[str, ...] = ()

    def action(self, identifier):
        action = next((item for item in self.actions if item.id == identifier), None)
        if action is None:
            raise EntryError('This desktop action is no longer available')
        return action

    def argv(self, environment, uris=(), action=None, *, check_interpreter=False):
        if self.unsupported:
            raise EntryError(self.unsupported)
        if self.dbus_name:
            raise EntryError('This application is opened through the session D-Bus')
        argv = expand_exec(self.command if action is None else action.command, self.name, self.icon, self.path, uris)
        executable = find_executable(argv[0], environment)
        if executable is None:
            raise EntryError('Application executable is missing or is not executable')
        if check_interpreter:
            check_script_interpreter(executable, environment)
        argv[0] = executable
        if self.directory and (not Path(self.directory).is_absolute() or not Path(self.directory).is_dir()):
            raise EntryError('Application working directory is unavailable')
        if self.terminal:
            if environment.get('LUMA_TERMINAL_BACKEND') == 'vte':
                from terminal_session import vte_command

                terminal = vte_command(environment)
            else:
                executable = find_executable('foot', environment)
                if executable is None:
                    raise EntryError('This application requires the foot Wayland terminal')
                terminal = [executable]
            argv = [*terminal, '--app-id='+self.desktop_id.removesuffix('.desktop'),
                    '--title='+self.name, '--', *argv]
        return argv

    def public(self):
        entry = {'desktop_id': self.desktop_id, 'name': self.name, 'comment': self.comment,
                'generic_name': self.generic_name, 'keywords': self.keywords, 'unsupported': self.unsupported}
        if (self.command == SYSTEM_BROWSER_COMMANDS.get(self.desktop_id)
                and self.path == Path('/usr/share/applications') / self.desktop_id
                and not (self.terminal or self.dbus_name or self.directory)):
            entry['system_browser_launcher'] = True
        if self.icon and len(self.icon.encode()) <= 4096 and self.icon.isprintable():
            entry['icon'] = self.icon
        if self.chinese_names:
            entry['chinese_names'] = self.chinese_names
        if self.file_drop_capability:
            entry['file_drop_capability'] = self.file_drop_capability
        return entry

    @cached_property
    def file_drop_capability(self):
        if not self.mime_types or self.unsupported:
            return ''
        if not self.dbus_name:
            try:
                arguments = tokenize_exec(self.command)[1:]
            except EntryError:
                return ''
            if not any(not quoted and token in ('%f', '%F', '%u', '%U') for token, quoted in arguments):
                return ''
        declared = json.dumps(sorted(set(self.mime_types)), ensure_ascii=True, separators=(',', ':'))
        return hashlib.sha256(declared.encode()).hexdigest()


def _parse_groups(raw):
    # The Shell uses URI and identity helpers without parsing desktop files.
    from configparser import ConfigParser

    parser = ConfigParser(interpolation=None, delimiters=('=',), strict=True)
    parser.optionxform = str
    parser.read_string(raw.decode('utf-8'))
    if parser.defaults() or 'Desktop Entry' not in parser:
        raise EntryError('Missing Desktop Entry group')
    return MappingProxyType({name: MappingProxyType(dict(parser[name])) for name in parser.sections()})


@lru_cache(maxsize=64)
def _cached_groups(raw):
    parser = _parse_groups(raw)

    # Keep at most one immutable entry with each parsed file. Two identical
    # files can still produce different IDs, %k paths or translated actions.
    @lru_cache(maxsize=1)
    def metadata(identity, path, locale):
        return _entry_metadata(identity, path, parser, {'LC_ALL': locale})

    return parser, metadata


def read_entry(identity, path, environment, *, for_handlers=False):
    with open(path, 'rb', opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK | os.O_NOCTTY)) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise EntryError('Desktop entry is not a regular file')
        raw = source.read(MAX_FILE_BYTES+1)
    if len(raw) > MAX_FILE_BYTES:
        raise EntryError('Desktop entry exceeds the 128 KiB limit')
    parser, metadata = _cached_groups(raw) if len(raw) <= 32 * 1024 else (_parse_groups(raw), None)
    values = parser['Desktop Entry']
    if (values.get('Type') != 'Application' or values.get('Hidden')=='true'
            or(not for_handlers and values.get('NoDisplay')=='true')):
        return None
    for key in ('Hidden', 'NoDisplay', 'DBusActivatable', 'Terminal', 'StartupNotify'):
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
    if not visible and not for_handlers:
        return None
    if values.get('TryExec') and find_executable(unescape(values['TryExec']), environment) is None:
        return None
    # The file, desktop visibility and TryExec are checked on every read.
    if metadata is not None:
        return metadata(identity, path, _locale(environment))
    return _entry_metadata(identity, path, parser, environment)


def _entry_metadata(identity, path, parser, environment):
    values = parser['Desktop Entry']
    name = localized(values, 'Name', environment)
    if not name or len(name) > 256 or '\x00' in name:
        raise EntryError('Application name is missing or exceeds its limit')
    if len(identity) > 256:
        raise EntryError('Desktop file ID exceeds its limit')
    unsupported = identity_error(identity, name)
    dbus_name = ''
    if values.get('DBusActivatable') == 'true':
        dbus_name = identity.removesuffix('.desktop')
        if not unsupported and not re.fullmatch(r'[A-Za-z_-][A-Za-z0-9_-]*(\.[A-Za-z_-][A-Za-z0-9_-]*)+', dbus_name):
            unsupported = 'This application does not have a valid D-Bus name'
    hints = [identity.removesuffix('.desktop')]
    # These are declared protocol hints checked against this exact launched PID,
    # never a global WM_CLASS/name/PID-based application identity heuristic.
    if values.get('StartupWMClass'):
        hints.append(unescape(values['StartupWMClass']))
    hints.extend(unescape(values.get('X-Luma-AppIds', '')).split(';'))
    hints = list(dict.fromkeys(hint for hint in hints if hint and len(hint.encode()) <= 512
                               and not any(unicodedata.category(character)=='Cc' for character in hint)))
    # Broken optional search metadata must not hide an otherwise valid app.
    try:
        generic_name = localized(values, 'GenericName', environment)[:128]
    except EntryError:
        generic_name = ''
    try:
        keywords = localized(values, 'Keywords', environment, decode=search_keywords)
    except EntryError:
        keywords = ()
    declared = tuple(dict.fromkeys(x for x in values.get('MimeType', '').split(';') if x))
    explicit = tuple(dict.fromkeys(x for x in values.get('X-Luma-ExplicitMimeType', '').split(';')
                                   if x and x not in declared))
    return DesktopEntry(identity, path, name, localized(values, 'Comment', environment)[:512],
                        unescape(values.get('Icon', '')), values.get('Exec', ''),
                        unescape(values.get('Path', '')), tuple(hints), unsupported,
                        declared + explicit, explicit_mime_types=explicit,
                        generic_name=generic_name, keywords=keywords, chinese_names=chinese_names(values, name),
                        terminal=values.get('Terminal') == 'true', dbus_name=dbus_name,
                        actions=read_actions(parser, values, environment, dbus_name),
                        startup_notify=values.get('StartupNotify') == 'true',
                        isolated=any(values.get(key) for key in ('X-Flatpak', 'X-SnapInstanceName')))


def scan_catalog(environment, *, for_handlers=False, observe_directory=None):
    from configparser import Error as ConfigError

    entries, errors = {}, []
    try:
        for identity, path in desktop_paths(environment, observe_directory):
            try:
                entry = read_entry(identity, path, environment, for_handlers=for_handlers)
                if entry is not None:
                    if len(entries) >= MAX_ENTRIES:
                        raise EntryError('Application directory exceeds the 512-entry limit')
                    entries[identity] = entry
            except (OSError, UnicodeError, ConfigError, EntryError) as error:
                errors.append({'desktop_id': identity[:256], 'error': str(error)[:256]})
    except (OSError, EntryError) as error:
        errors.append({'desktop_id': '', 'error': str(error)[:256]})
    return entries, errors[:32]
