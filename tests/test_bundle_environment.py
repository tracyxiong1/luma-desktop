import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from releasectl import bundle_environment


class BundleEnvironmentTests(unittest.TestCase):
    def test_sourcing_producer_keeps_the_same_bundle_search_paths(self):
        original = {
            'PATH': '/usr/bin:/bin',
            'PKG_CONFIG_PATH': '/opt/custom/lib/pkgconfig:/usr/local/lib/pkgconfig',
            'LIBRARY_PATH': '/opt/custom/lib',
            'LD_LIBRARY_PATH': ':/opt/custom/lib:',
        }
        loaded = subprocess.check_output(
            ['/bin/bash', '-c', 'source "$1" && /usr/bin/env -0', 'bash', str(ROOT/'scripts/env.sh')],
            env=original,
        )
        inherited = dict(item.decode().split('=', 1) for item in loaded.split(b'\0') if item)
        with patch.dict(os.environ, inherited, clear=True):
            selected = bundle_environment()
        for key, value in original.items():
            self.assertEqual(selected[key], value)
        for key in ('LUMA_ENV_ROOT', 'CARGO_HOME', 'RUSTUP_HOME', 'PKG_CONFIG_SYSROOT_DIR'):
            self.assertNotIn(key, selected)

    def test_preserves_explicit_overrides_and_removes_project_paths(self):
        local = Path('/another/checkout/.local')
        inherited = {
            'LUMA_ENV_ROOT': str(local.parent),
            'PKG_CONFIG_PATH': str(local/'sysroot/usr/lib/x86_64-linux-gnu/pkgconfig'),
            'PATH': f'{local}/venv/bin:/usr/bin:{local}/venv/bin:/opt/custom/bin',
            'CARGO_HOME': '/opt/custom/cargo',
            'RUSTUP_HOME': '/opt/custom/rustup',
            'PKG_CONFIG_SYSROOT_DIR': '/opt/custom/sysroot',
        }
        with patch.dict(os.environ, inherited, clear=True):
            selected = bundle_environment()
        self.assertEqual(selected['PATH'], '/usr/bin:/opt/custom/bin')
        self.assertNotIn('PKG_CONFIG_PATH', selected)
        for key in ('CARGO_HOME', 'RUSTUP_HOME', 'PKG_CONFIG_SYSROOT_DIR'):
            self.assertEqual(selected[key], inherited[key])


if __name__ == '__main__':
    unittest.main()
