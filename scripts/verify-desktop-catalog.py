#!/usr/bin/env python3
"""Specification edge cases and real argv execution for the desktop catalog."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from application_model import install_fixture_entry
from desktop_catalog import EntryError, expand_exec, scan_catalog

ROOT = Path(__file__).resolve().parents[1]


def main():
    result = {'checks': [], 'scope': 'desktop-entry parsing, XDG discovery and real argument execution'}
    run = ROOT/'.local/verification'/f'desktop-catalog-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, mode=0o700)
    result['source_sha256'] = {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                             for path in [Path(__file__), ROOT/'scripts/desktop_catalog.py', ROOT/'scripts/application_model.py']}
    def record(name):
        result['checks'].append({'name': name, 'passed': True}); print(name, flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix='luma-desktop-catalog-') as temporary:
            base = Path(temporary)
            user, first, second = [base/path for path in ['user', 'first', 'second']]
            environment = dict(os.environ, XDG_DATA_HOME=str(user), XDG_DATA_DIRS=f'{first}:relative:{second}', XDG_CURRENT_DESKTOP='Luma', LANG='zh_CN.UTF-8', LC_ALL='', LC_MESSAGES='')
            def entry(root, identity, extra='', name='Test', executable='/bin/true'):
                path = root/'applications'/identity
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f'[Desktop Entry]\nType=Application\nName={name}\nExec={executable}\n'+extra)
                return path
            entry(second, 'override.desktop', name='System')
            entry(first, 'override.desktop', name='First')
            entry(user, 'override.desktop', name='User')
            entry(second, 'deleted.desktop')
            entry(user, 'deleted.desktop', 'Hidden=true\n')
            entry(first, 'nested/app.desktop', name='Nested')
            entries, errors = scan_catalog(environment)
            assert not errors and entries['override.desktop'].name == 'User'
            assert 'deleted.desktop' not in entries and entries['nested-app.desktop'].path.name == 'app.desktop'
            record('user and ordered system roots win by desktop-file ID; Hidden masks lower entries; nested IDs use hyphens; relative data roots are ignored')
            entry(first, 'hidden.desktop', 'NoDisplay=true\n')
            entry(first, 'other.desktop', 'OnlyShowIn=XFCE;\n')
            entry(first, 'excluded.desktop', 'NotShowIn=Luma;\n')
            entry(first, 'missing.desktop', 'TryExec=luma-deliberately-missing-executable\n')
            entry(first, 'luma.desktop', 'OnlyShowIn=Luma;\nName[zh_CN]=中文应用\nName[zh]=中文\n')
            entries, errors = scan_catalog(environment)
            assert not errors and entries['luma.desktop'].name == '中文应用'
            assert not {'hidden.desktop', 'other.desktop', 'excluded.desktop', 'missing.desktop'}.intersection(entries)
            record('NoDisplay, desktop visibility and TryExec filters are applied; locale-specific names use the requested language and territory')
            tool = first/'probe-tool'
            tool.write_text('#!/bin/sh\nexit 0\n')
            tool.chmod(0o700)
            path = entry(first, 'changing.desktop', f'TryExec={tool}\n', name='Before')
            assert scan_catalog(environment)[0]['changing.desktop'].name == 'Before'
            tool.chmod(0o600)
            assert 'changing.desktop' not in scan_catalog(environment)[0]
            tool.chmod(0o700)
            stamp = path.stat()
            path.write_text(path.read_text().replace('Before', 'Edited'))
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            assert scan_catalog(environment)[0]['changing.desktop'].name == 'Edited'
            assert scan_catalog(dict(environment, LANG='C', LC_ALL='C', LANGUAGE=''))[0]['luma.desktop'].name == 'Test'
            path.unlink()
            record('repeated scans notice TryExec permissions, same-size edits with restored mtime and locale changes')
            entry(first, 'localized-search.desktop', r'''GenericName[zh]=文件管理器
Keywords=default;
Keywords[zh_CN]=wenjian;literal\;semicolon;trailing\\;wenjian;
''')
            entry(first, 'broken-search.desktop', r'''GenericName=bad\q
Keywords=bad\q;
''')
            install_fixture_entry(user, 'generated-search.desktop', 'Generated', ['/bin/true'], visible=True,
                                  keywords=['term;end', 'back\\slash', '两行\n关键词'])
            entries, errors = scan_catalog(environment)
            assert not errors
            assert entries['localized-search.desktop'].generic_name == '文件管理器'
            assert entries['localized-search.desktop'].keywords == ('wenjian', 'literal;semicolon', 'trailing\\')
            assert entries['generated-search.desktop'].keywords == ('term;end', 'back\\slash', '两行\n关键词')
            assert not entries['broken-search.desktop'].generic_name and not entries['broken-search.desktop'].keywords
            assert entries['broken-search.desktop'].argv(environment) == ['/bin/true']
            record('localized search metadata decodes string lists and malformed optional fields leave valid apps launchable')
            entry(first, 'translated-search.desktop', r'''Name[zh_CN]=重庆地图
Name[zh_HK]=bad\q
Name[zh_TW]=重慶地圖
Name[fr]=Plan
''', name='Atlas Editor')
            foreign, errors = scan_catalog(environment | {'LANG': 'fr_CA.UTF-8'})
            assert not errors
            translation = foreign['translated-search.desktop']
            assert translation.name == 'Plan' and translation.chinese_names == ('重庆地图', '重慶地圖')
            assert translation.public()['chinese_names'] == translation.chinese_names
            record('valid alternate Chinese labels survive unrelated locale selection and malformed translations')
            entry(first, 'ordered.desktop', 'OnlyShowIn=Luma;\nNotShowIn=Other;\n')
            entries, _ = scan_catalog(environment | {'XDG_CURRENT_DESKTOP': 'Luma:Other'})
            assert 'ordered.desktop' in entries
            entries, _ = scan_catalog(environment | {'XDG_CURRENT_DESKTOP': 'Other:Luma'})
            assert 'ordered.desktop' not in entries
            record('the first matching XDG_CURRENT_DESKTOP name determines inclusion before later include/exclude matches')

            entry(user, 'override.desktop', 'Name=Duplicate\n')
            entries, errors = scan_catalog(environment)
            assert 'override.desktop' not in entries and any(error['desktop_id']=='override.desktop' for error in errors)
            record('malformed higher-priority entries produce a diagnostic and never fall through to a lower launch command')
            fifo = user/'applications/pipe.desktop'
            os.mkfifo(fifo)
            entry(first, 'pipe.desktop', name='Fallback')
            entries, errors = scan_catalog(environment)
            assert 'pipe.desktop' not in entries
            assert any(error == {'desktop_id': 'pipe.desktop', 'error': 'Desktop entry is not a regular file'}
                       for error in errors)
            record('discovery skips non-regular desktop entries promptly and preserves XDG override priority')
            for code in 'fFuU':
                assert expand_exec('/bin/echo before %'+code+' after', 'Name', '', '/tmp/test.desktop') == ['/bin/echo', 'before', 'after']
            assert expand_exec('/bin/echo %c %k %i %% %d %D %n %N %v %m', 'A %k name', 'icon with space', '/tmp/file name.desktop') == ['/bin/echo', 'A %k name', '/tmp/file name.desktop', '--icon', 'icon with space', '%']
            record('file-free launches remove one file or URL placeholder; names, locations, icons and literal percent expand once into intact arguments')
            for literal in ('中文', 'x' * 1025):
                command = '/bin/echo "" ' + literal + ' %c %k %i %U'
                for name in ('first', 'second'):
                    path, uri = '/tmp/' + name + '.desktop', 'https://example.org/' + name
                    argv = expand_exec(command, name, name, path, [uri])
                    assert argv == ['/bin/echo', '', literal, name, path, '--icon', name, uri], argv
                    argv.clear()
            record('repeated Exec syntax keeps empty arguments and expands current metadata and URIs independently')
            for command in ['/bin/echo %Z', '/bin/echo %', '/bin/echo %F %u', '/bin/echo pre%F', '/bin/echo "%c"', '/bin/echo unquoted;command', "/bin/echo 'single quote'", 'VAR=bad arg', '/bin/echo "partial"suffix', '/bin/echo "unclosed']:
                try:
                    expand_exec(command, 'name', '', '/tmp/test.desktop')
                except EntryError:
                    continue
                raise AssertionError('Unsafe or unsupported command accepted: '+command)
            record('unknown or ambiguous field codes, shell syntax, partial quotes, unclosed quotes and executable assignments are rejected')
            arguments = ['space argument', 'quote"here', 'literal$HOME', '`touch forbidden`', 'a\\b', '100%', 'single\'quote', '中文', '']
            path = install_fixture_entry(user, 'argv.desktop', 'Literal', [sys.executable, '-c', 'import json,sys;print(json.dumps(sys.argv[1:],ensure_ascii=False))', *arguments], visible=True)
            entries, errors = scan_catalog(environment)
            actual = json.loads(subprocess.check_output(entries['argv.desktop'].argv(environment), text=True))
            assert actual == arguments, actual
            result['actual_arguments'] = actual
            record('a real process receives quoted spaces, quote marks, dollars, backticks, backslashes, percent, Unicode and empty arguments literally')
            entry(first, 'terminal.desktop', 'Terminal=true\n')
            entry(first, 'dbus.desktop', 'DBusActivatable=true\n')
            entry(first, 'bad-directory.desktop', 'Path=relative\n')
            entry(first, 'bad-executable.desktop', executable='/luma/missing/application')
            entries, _ = scan_catalog(environment)
            assert entries['terminal.desktop'].terminal
            no_terminal = dict(environment, PATH=str(base/'empty-path'))
            for identity in ['terminal.desktop', 'dbus.desktop', 'bad-directory.desktop', 'bad-executable.desktop']:
                try:
                    entries[identity].argv(no_terminal)
                except EntryError as error:
                    if identity == 'terminal.desktop':
                        assert 'requires the foot' in str(error)
                    continue
                raise AssertionError('Unsupported launch accepted: '+identity)
            record('a missing terminal, unsupported D-Bus activation, relative working directories and missing executables fail explicitly before spawning')
            entry(first, 'long-name.desktop', name='中'*100)
            entry(first, 'control-name.desktop', name='Line\\nBreak')
            entry(first, 'unsupported+identity.desktop')
            entry(first, 'valid-name.desktop', name='中'*85)
            entries, _ = scan_catalog(environment)
            assert entries['valid-name.desktop'].argv(environment)==['/bin/true']
            for identity in ['long-name.desktop', 'control-name.desktop', 'unsupported+identity.desktop']:
                assert entries[identity].unsupported
                try:
                    entries[identity].argv(environment)
                except EntryError:
                    continue
                raise AssertionError('Unregisterable identity launched: '+identity)
            record('core identity byte/character limits are checked before spawning; 255-byte Unicode names work while 300-byte names, controls and unsupported desktop IDs fail explicitly')

        result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=repr(error))
    (run/'result.json').write_text(json.dumps(result, indent=2, ensure_ascii=False)+'\n')
    print(run, flush=True)
    if not result['passed']:
        raise SystemExit(result['error'])


if __name__ == '__main__':
    main()
