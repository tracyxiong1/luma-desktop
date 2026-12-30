import unittest

from unittest.mock import patch

from shell.menu_label import BROWSER_EXECUTABLES, external_browser_entry, launched_browser_icon, menu_label


class MenuLabelTests(unittest.TestCase):
    def setUp(self):
        self.window = dict(title='home — Files', backend='wayland', app_id='org.luma.Files',
                           launch_instance_generation='1')
        self.app = dict(name=self.window['title'], identity_source='window', desktop_id=None)
        self.launch = dict(instance_generation='1', desktop_id='org.luma.Files.desktop',
                           name='Files', state='running_no_window')

    def test_x11_browser_presentation_requires_current_verified_owner(self):
        owner = dict(binding='1', pid=42, start_ticks='123', xwayland_generation='8')
        window = dict(backend='x11', pid=99, x11_owner=owner, xwayland_generation='8')
        catalog = {'google-chrome.desktop': dict(name='Google Chrome', icon='google-chrome')}
        path = next(path for path, key in BROWSER_EXECUTABLES.items() if key in catalog)
        def resolve(w, app=None, start='123'):
            return external_browser_entry(w, app or self.app, catalog,
                                          process_start=lambda pid: start if pid == 42 else None)

        with patch('shell.menu_label.os.readlink', return_value=path) as lookup:
            for change in (dict(x11_owner=None), dict(xwayland_generation='9'),
                           dict(x11_owner=dict(owner, start_ticks=None)),
                           dict(launch_instance_generation='1')):
                self.assertIsNone(resolve(dict(window, **change)))
            self.assertIsNone(resolve(window, dict(self.app, desktop_id='other.desktop')))
            lookup.assert_not_called()
            self.assertEqual(resolve(window), catalog['google-chrome.desktop'])
            lookup.assert_called_once_with('/proc/42/exe')
            self.assertIsNone(resolve(window, start='124'))
            self.assertIsNone(resolve(window, start=None))
            lookup.return_value = '/tmp/google-chrome'
            self.assertIsNone(resolve(window))

    def test_external_browser_presentation_requires_native_executable(self):
        window = dict(backend='wayland', app_id='google-chrome', pid=42)
        catalog = {'google-chrome.desktop': dict(name='Google Chrome', icon='google-chrome')}
        path = next(path for path, key in BROWSER_EXECUTABLES.items() if key in catalog)
        with patch('shell.menu_label.os.readlink', return_value=path) as lookup:
            self.assertEqual(external_browser_entry(window, self.app, catalog), catalog['google-chrome.desktop'])
            lookup.assert_called_once_with('/proc/42/exe')
            self.assertIsNone(external_browser_entry(window, self.app, {}))
            for change in (dict(backend='x11'), dict(launch_instance_generation='1'), dict(pid=None)):
                self.assertIsNone(external_browser_entry(dict(window, **change), self.app, catalog))
            lookup.return_value = '/tmp/google-chrome'
            self.assertIsNone(external_browser_entry(window, self.app, catalog))
            lookup.side_effect = FileNotFoundError()
            self.assertIsNone(external_browser_entry(window, self.app, catalog))

    def browser_artwork_fixture(self):
        window = dict(self.window, pid=42, app_id='chromium')
        launch = dict(self.launch, desktop_id='example.desktop', pid=42)
        catalog = {
            'example.desktop': dict(desktop_id='example.desktop'),
            'chromium.desktop': dict(desktop_id='chromium.desktop', system_browser_launcher=True, icon='chromium'),
        }
        return window, launch, catalog

    def test_browser_artwork_for_a_matching_unclaimed_launch_only(self):
        window, launch, catalog = self.browser_artwork_fixture()
        executable = next(path for path, key in BROWSER_EXECUTABLES.items() if key == 'chromium.desktop')
        with patch('shell.menu_label.os.readlink', return_value=executable) as lookup:
            for change in (dict(backend='x11'), dict(launch_instance_generation='9'), dict(pid=51),
                           dict(app_id='unrelated'), dict(app_id_truncated=True)):
                self.assertFalse(launched_browser_icon(dict(window, **change), self.app, launch, catalog))
            for change in (dict(desktop_id='chromium.desktop'), dict(identity_source='session_launch')):
                self.assertFalse(launched_browser_icon(window, dict(self.app, **change), launch, catalog))
            self.assertFalse(launched_browser_icon(window, self.app, dict(launch, state='failed'), catalog))
            lookup.assert_not_called()
            self.assertEqual(launched_browser_icon(window, self.app, launch, catalog), 'chromium')
            lookup.assert_called_once_with('/proc/42/exe')
            lookup.return_value = '/tmp/chromium'
            self.assertFalse(launched_browser_icon(window, self.app, launch, catalog))
            catalog['google-chrome.desktop'] = dict(desktop_id='google-chrome.desktop',
                                                    system_browser_launcher=True, icon='google-chrome')
            lookup.return_value = next(path for path, key in BROWSER_EXECUTABLES.items()
                                       if key == 'google-chrome.desktop')
            self.assertFalse(launched_browser_icon(window, self.app, launch, catalog))
            lookup.side_effect = FileNotFoundError()
            self.assertFalse(launched_browser_icon(window, self.app, launch, catalog))

    def test_unavailable_browser_artwork_never_reads_the_executable(self):
        for key, change in (('example.desktop', None), ('example.desktop', dict(icon='custom')),
                            ('example.desktop', dict(launch_blocked=True)), ('chromium.desktop', None),
                            ('chromium.desktop', dict(system_browser_launcher=False)),
                            ('chromium.desktop', dict(launch_blocked=True)), ('chromium.desktop', dict(icon='')),
                            ('chromium.desktop', dict(desktop_id='unrelated.desktop'))):
            with self.subTest(key=key, change=change), patch('shell.menu_label.os.readlink') as lookup:
                window, launch, catalog = self.browser_artwork_fixture()
                if change is None:
                    del catalog[key]
                else:
                    catalog[key].update(change)
                self.assertFalse(launched_browser_icon(window, self.app, launch, catalog))
                lookup.assert_not_called()

    def test_first_frame_matches_registered_name(self):
        registered = dict(self.app, name='Files', identity_source='session_launch',
                          desktop_id=self.launch['desktop_id'])
        for state in ('starting', 'running_no_window', 'running'):
            self.assertEqual(menu_label(self.window, self.app, [dict(self.launch, state=state)]),
                             menu_label(self.window, registered, []))

    def test_unrelated_or_stale_launch_keeps_window_name(self):
        for change in (dict(instance_generation='2'), dict(state='failed'),
                       dict(desktop_id='browser.desktop'), dict(name='')):
            self.assertEqual(menu_label(self.window, self.app, [dict(self.launch, **change)]),
                             self.app['name'])
        for change in (dict(backend='x11'), dict(app_id=''), dict(launch_instance_generation=None)):
            self.assertEqual(menu_label(dict(self.window, **change), self.app, [self.launch]),
                             self.app['name'])

    def test_first_run_dialog_without_app_id_needs_live_window_membership(self):
        window = dict(self.window, id=4, pid=42, app_id='')
        launch = dict(self.launch, desktop_id='google-chrome.desktop', name='Google Chrome',
                      pid=42, window_ids=[4], state='running')
        self.assertEqual(menu_label(window, self.app, [launch]), 'Google Chrome')
        for change in (dict(pid=43), dict(window_ids=[]), dict(window_ids=[5]),
                       dict(instance_generation='2'), dict(state='failed')):
            self.assertEqual(menu_label(window, self.app, [dict(launch, **change)]), self.app['name'])
        for change in (dict(app_id='other'), dict(backend='x11'), dict(app_id_truncated=True)):
            self.assertEqual(menu_label(dict(window, **change), self.app, [launch]), self.app['name'])

    def test_existing_names_take_precedence(self):
        self.assertEqual(menu_label(None, None, []), 'Desktop')
        self.assertEqual(menu_label(self.window, None, [self.launch]), self.window['title'])
        app = dict(self.app, identity_source='session_launch', name='Registered')
        self.assertEqual(menu_label(self.window, app, [self.launch]), 'Registered')

    def test_localized_builtin_matches_first_frame_and_preserves_custom_names(self):
        def translate(context, name):
            self.assertEqual((context, name), ('BuiltinApplication', 'Files'))
            return '文件管理器'

        registered = dict(self.app, name='Files', identity_source='session_launch',
                          desktop_id=self.launch['desktop_id'])
        self.assertEqual(menu_label(self.window, self.app, [self.launch], translate), '文件管理器')
        self.assertEqual(menu_label(self.window, registered, [], translate), '文件管理器')
        for custom in (dict(registered, desktop_id='other.desktop'), dict(registered, name='Archive')):
            self.assertEqual(menu_label(self.window, custom, [], translate), custom['name'])
        stale = dict(self.launch, instance_generation='2')
        self.assertEqual(menu_label(self.window, self.app, [stale], translate), self.window['title'])
