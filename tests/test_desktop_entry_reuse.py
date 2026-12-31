"""Catalog metadata can be reused only under the original file and locale."""
import os
import shutil
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'scripts'), *sys.path]):
    from desktop_catalog import EntryError, desktop_paths, expand_exec, find_executable, read_entry, scan_catalog


class DesktopMetadata(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.entry = self.root / 'notes.desktop'
        self.tool = self.root / 'app'
        self.tool.touch(mode=0o700)
        self.env = dict(LANG='C', PATH=str(self.root), XDG_CURRENT_DESKTOP='Luma')
        self.entry.write_text('[Desktop Entry]\nType=Application\nOnlyShowIn=Luma;\nTryExec=app\n'
                              'Name=Notes\nName[fr]=Carnet\nExec=app %k\nActions=New;\n'
                              '[Desktop Action New]\nName=New\nName[fr]=Nouveau\nExec=app -n\n')

    def read(self, **options):
        return read_entry(self.entry.name, self.entry, self.env, **options)

    def test_flattened_ids_keep_first_override_and_observe_nested_directories(self):
        apps = self.root / 'applications'
        nested = apps / 'one' / 'two'
        nested.mkdir(parents=True)
        winner = apps / 'one-two-app.desktop'
        for entry in (winner, nested / 'app.desktop', nested / 'second.desktop'):
            entry.touch()
        env = dict(XDG_DATA_HOME=str(self.root), XDG_DATA_DIRS=str(self.root / 'unused'))
        visited = []
        self.assertEqual(list(desktop_paths(env, visited.append)), [
            (winner.name, winner), ('one-two-second.desktop', nested / 'second.desktop')])
        self.assertEqual(visited, [apps, apps / 'one', nested])
        with patch('desktop_catalog.MAX_FILES', 2):
            with self.assertRaises(EntryError):
                list(desktop_paths(env))

    def test_invalid_tryexec_skips_only_the_malformed_entry(self):
        apps = self.root / 'applications'
        apps.mkdir()
        data = self.entry.read_bytes()
        (apps / 'bad.desktop').write_bytes(data.replace(b'TryExec=app', b'TryExec=app\x00suffix'))
        (apps / 'good.desktop').write_bytes(data)
        env = dict(self.env, XDG_DATA_HOME=str(self.root), XDG_DATA_DIRS=str(self.root / 'unused'))
        entries, errors = scan_catalog(env)
        self.assertEqual(list(entries), ['good.desktop'])
        self.assertEqual(errors, [])

    def test_explicit_path_rechecks_permissions_and_link_targets(self):
        link = self.root/'alias'
        link.symlink_to(self.tool)
        command = str(self.root) + '/./alias'
        self.assertEqual(find_executable(command, self.env), str(link))
        self.tool.chmod(0o600)
        self.assertIsNone(find_executable(command, self.env))
        self.tool.chmod(0o700)
        self.assertEqual(find_executable(command, self.env), str(link))
        link.unlink()
        link.symlink_to(self.root, target_is_directory=True)
        self.assertIsNone(find_executable(command, self.env))
        link.unlink()
        self.assertIsNone(find_executable(command, self.env))

    def test_search_prefixes_do_not_cache_results_or_normalize_the_path(self):
        before = self.root/'first'
        before.mkdir()
        early = before/'app'
        searches = [f'{before}/:{self.root}', f'{before}//:{before}:{self.root}', f'{self.root}:{before}',
                    f'{before}:{self.root}::', '', str(before), '/long/' + 'x'*4096 + ':' + str(self.root)]

        def check():
            for path in searches:
                self.assertEqual(find_executable('app', dict(PATH=path)), shutil.which('app', path=path))

        check()
        early.mkdir()
        check()
        early.rmdir()
        early.touch(mode=0o700)
        check()
        early.chmod(0o600)
        check()
        self.tool.unlink()
        check()

    def test_reuse_preserves_locale_and_fresh_public_rows(self):
        first = self.read()
        first.public()['name'] = 'changed'
        self.assertIs(self.read(), first)
        self.assertEqual(self.read().name, 'Notes')
        self.env['LC_MESSAGES'] = 'fr_CA.UTF-8'
        localized = self.read()
        self.assertEqual((localized.name, localized.action('New').name), ('Carnet', 'Nouveau'))
        self.env['LC_ALL'] = 'C'
        self.assertEqual(self.read(), first)

    def test_same_bytes_under_another_id_or_path_use_new_identity(self):
        first = self.read()
        copy = self.root / 'second.desktop'
        copy.write_bytes(self.entry.read_bytes())
        moved = read_entry(self.entry.name, copy, self.env)
        self.assertEqual(moved.argv(self.env)[1], str(copy))
        renamed = read_entry(copy.name, copy, self.env)
        self.assertEqual((renamed.desktop_id, renamed.app_ids), (copy.name, ('second',)))
        self.assertEqual(first.argv(self.env)[1], str(self.entry))

    def test_visibility_and_try_exec_are_live_even_on_a_cache_hit(self):
        first = self.read()
        self.env['XDG_CURRENT_DESKTOP'] = 'Other'
        self.assertIsNone(self.read())
        self.assertEqual(self.read(for_handlers=True), first)
        self.tool.chmod(0o600)
        self.assertIsNone(self.read(for_handlers=True))
        self.tool.chmod(0o700)
        self.env['PATH'] = str(self.root / 'other')
        self.assertIsNone(self.read(for_handlers=True))

    def test_same_size_and_time_do_not_hide_new_command(self):
        first = self.read()
        stat = self.entry.stat()
        self.entry.write_text(self.entry.read_text().replace('app %k', 'app %c'))
        os.utime(self.entry, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(self.entry.stat().st_size, stat.st_size)
        self.assertEqual(self.read().argv(self.env)[1], 'Notes')
        self.assertNotEqual(self.read(), first)

    def test_long_quoted_launcher_arguments_preserve_boundaries_and_recheck_access(self):
        prefix = 'QT_PATH=' + '部署 folder/' * 140
        command = f'"app" "{prefix}" "" %c %k'
        self.entry.write_text(self.entry.read_text().replace('Exec=app %k', 'Exec='+command))
        entry = self.read()
        self.assertEqual(entry.argv(self.env), [str(self.tool), prefix, '', 'Notes', str(self.entry)])
        self.tool.chmod(0o600)
        with self.assertRaises(EntryError):
            entry.argv(self.env)

    def test_long_quoted_prefix_keeps_escape_and_rejection_rules(self):
        prefix = '环境 ' * 400
        start = 'app "'+prefix
        argv = expand_exec(start + r'\\$ and \\"" ""', 'Notes', '', self.entry)
        self.assertEqual(argv, ['app', prefix+'$ and "', ''])
        for suffix in ('$HOME"', '`cmd`"', '%c"', '"suffix', r'\\q"', r'\q"', ''):
            with self.subTest(suffix=suffix), self.assertRaises(EntryError):
                expand_exec(start+suffix, 'Notes', '', self.entry)

    def test_large_entry_bypasses_metadata_cache(self):
        self.entry.write_text(self.entry.read_text()+'#'+'x'*32768+'\n')
        first = self.read()
        self.assertEqual(first, self.read())
        self.assertIsNot(first, self.read())
