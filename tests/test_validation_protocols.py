from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'scripts'), *sys.path]):
    from validation_protocols import client_protocols


class ClientProtocols(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.names = ('xdg-shell', 'xdg-activation', 'primary-selection', 'text-input')

    def test_full_sdk_uses_qt_names_without_a_registry(self):
        sdk = self.root/'.local/qt-sdk/share/qt6/wayland/protocols'
        sdk.mkdir(parents=True)
        paths = client_protocols(self.root, *self.names)
        self.assertEqual(paths['primary-selection'], sdk/'wp-primary-selection/wp-primary-selection-unstable-v1.xml')
        self.assertEqual(paths['text-input'], sdk/'text-input/v3/text-input-unstable-v3.xml')
        self.assertTrue(all(p.is_relative_to(sdk) for p in paths.values()))

    def test_preview_and_ci_use_one_locked_set(self):
        (self.root/'Cargo.lock').write_text('[[package]]\nname = "wayland-protocols"\nversion = "1.2.3"\n')
        cache = self.root/'.local/cargo/registry/src/index'

        def xmls(version):
            base = cache/f'wayland-protocols-{version}/protocols'
            return [base/p for p in ('stable/xdg-shell/xdg-shell.xml', 'staging/xdg-activation/xdg-activation-v1.xml',
                                     'unstable/primary-selection/primary-selection-unstable-v1.xml',
                                     'unstable/text-input/text-input-unstable-v3.xml')]

        for p in [*xmls('1.2.2'), *xmls('1.2.3')[:-1]]:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.touch()
        with self.assertRaisesRegex(FileNotFoundError, '1.2.3'):
            client_protocols(self.root, *self.names)
        missing = xmls('1.2.3')[-1]
        missing.parent.mkdir(parents=True)
        missing.touch()
        self.assertEqual(client_protocols(self.root, *self.names), dict(zip(self.names, xmls('1.2.3'))))
