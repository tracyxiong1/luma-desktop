import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]/'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    import qt_runtime
    from releasectl import bundle_environment
    select = runpy.run_path(str(SCRIPTS/'select-workspace-qt.py'))['select']


class WorkspaceSelection(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='luma workspace ')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.script = self.root/'scripts/env.sh'
        self.script.parent.mkdir()
        shutil.copyfile(SCRIPTS/'env.sh', self.script)
        self.active = self.root/'.local/qt-wayland'
        self.builds = self.active.parent/'qt-wayland-builds'
        self.marker = self.builds/'workspace-selection'
        self.old = self.builds/'build-previous/runtime'
        self.prefix = self.builds/'build-candidate/runtime'
        for folder in self.old, self.prefix:
            folder.mkdir(parents=True)
        self.active.symlink_to(self.old)
        self.libraries = self.enterContext(patch.object(qt_runtime, 'runtime_libraries'))
        self.validate = self.enterContext(patch.object(qt_runtime, 'validate_build'))

    def fresh(self, **environment):
        command = 'source scripts/env.sh && printf "%s" "${LUMA_QT_RUNTIME_PREFIX:-}"'
        return subprocess.run(['bash', '-euc', command], cwd=self.root, env=dict(PATH='/usr/bin:/bin', **environment),
                              capture_output=True, text=True)

    def test_pins_new_shells_without_retargeting_old_or_installed_launches(self):
        self.assertEqual(self.fresh().stdout, '')
        select(self.active, self.prefix)
        self.validate.assert_called_once_with(self.prefix, self.libraries.return_value)
        self.assertEqual(self.active.resolve(), self.old)
        self.assertEqual(self.marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.fresh().stdout, str(self.prefix))
        self.assertEqual(self.fresh(LUMA_QT_RUNTIME_PREFIX='/explicit').stdout, '/explicit')
        self.assertEqual(self.fresh(LUMA_ENV_ROOT=str(self.root)).stdout, '')
        with patch.dict(os.environ, LUMA_QT_RUNTIME_PREFIX=str(self.prefix)):
            self.assertNotIn('LUMA_QT_RUNTIME_PREFIX', bundle_environment())
        select(self.active, None)
        select(self.active, None)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.fresh().stdout, '')

    def test_activation_retires_the_old_selection(self):
        select(self.active, self.prefix)
        self.active.unlink()
        self.active.mkdir()
        self.assertEqual(self.fresh().stdout, '')

    def test_rejects_unsealed_or_foreign_choices_and_never_executes_marker_text(self):
        select(self.active, self.prefix)
        original = self.marker.read_bytes()
        other = self.root/'build-other/runtime'
        other.mkdir(parents=True)
        (self.builds/'build-link').symlink_to(other.parent)
        for invalid in (self.old, other, self.builds/'build-link/runtime'):
            with self.assertRaises(ValueError):
                select(self.active, invalid)
        self.validate.side_effect = ValueError('bad build')
        with self.assertRaises(ValueError):
            select(self.active, self.prefix)
        self.assertEqual(original, self.marker.read_bytes())
        for invalid in ('', f'{self.old}\n../foreign\n', f'{self.old}\n$(touch executed)\n'):
            self.marker.write_text(invalid)
            self.assertNotEqual(self.fresh().returncode, 0)
        self.assertFalse((self.root/'executed').exists())
