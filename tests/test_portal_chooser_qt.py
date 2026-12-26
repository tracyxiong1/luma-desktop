"""Keep the OpenURI chooser independent of Files' patched Qt selection."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
with patch.object(sys, 'path', [str(SCRIPTS), *sys.path]):
    from portal_qt import upstream_child_environment


class PortalChooserTests(unittest.TestCase):
    def test_only_the_application_chooser_leaves_the_project_runtime(self):
        private = dict(LUMA_QT_RUNTIME_PREFIX='/test qt', LUMA_QT_GUI_LIBRARY='/test qt/lib/libQt6Gui.so.6',
                       LUMA_QT_GUI_LIBRARY_SHA256='gui', LUMA_GUI_NOTIFY_SHA256='notify',
                       LUMA_QT_XDG_SHELL_PLUGIN='/test qt/plugins/wayland-shell-integration/libxdg-shell.so',
                       LUMA_QT_XDG_SHELL_PLUGIN_SHA256='plugin', LUMA_SHELL_INPUT_RECEIPTS='1',
                       QT_PLUGIN_PATH='/test qt/plugins', QT_QPA_PLATFORM_PLUGIN_PATH='/test qt/plugins/platforms')
        base = dict(XDG_RUNTIME_DIR='/private', QT_QPA_PLATFORM='wayland', WAYLAND_SOCKET='3',
                    LUMA_CHOOSER_UPDATE_FD='4', LD_LIBRARY_PATH='/test qt/lib:/wheel/lib:/test qt/lib:/sysroot')
        backend = {**base, **private}
        one = upstream_child_environment(backend)
        self.assertEqual(backend, {**base, **private})
        self.assertEqual(one, dict(base, LD_LIBRARY_PATH='/wheel/lib:/sysroot'))
        self.assertEqual(upstream_child_environment(one), one)
        one.update(WAYLAND_SOCKET='10', LUMA_CHOOSER_UPDATE_FD='11')
        self.assertEqual(backend, {**base, **private})
