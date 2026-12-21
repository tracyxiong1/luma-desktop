import unittest

from shell.menu_label import menu_label


class MenuLabelTests(unittest.TestCase):
    def setUp(self):
        self.window = dict(title='home — Files', backend='wayland', app_id='org.luma.Files',
                           launch_instance_generation='1')
        self.app = dict(name=self.window['title'], identity_source='window', desktop_id=None)
        self.launch = dict(instance_generation='1', desktop_id='org.luma.Files.desktop',
                           name='Files', state='running_no_window')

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
