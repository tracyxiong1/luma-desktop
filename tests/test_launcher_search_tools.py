"""Local calculator, Settings entry points and popup ownership rules."""
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'shell'), str(ROOT/'scripts'), *sys.path]):
    from launch_owners import LaunchOwners
    from search_calculation import calculate
    from settings_sections import SETTINGS_ID, desktop_actions, startup_section, take_shortcuts


class CalculatorTests(unittest.TestCase):
    def test_decimal_arithmetic(self):
        for text, expected in [('24*7', '168'), ('(2+3) × −4', '-20'), ('18÷3 / 2', '3'),
                               ('.28 + .02', '0.3'), ('0.1+0.2', '0.3'), ('2 - 3 * -4', '14'),
                               ('(2. + 6) / 5', '1.6'), ('99*0', '0')]:
            with self.subTest(text=text):
                self.assertEqual(calculate(text), dict(value=expected, approximate=False))
        self.assertEqual(calculate('1/3'), dict(value='0.'+'3'*24, approximate=True))

    def test_only_complete_bounded_expressions(self):
        for text in ('', 'Notes', '24', '-12', '2026.pdf', '? 1+2', '>> 1+2', '1 +', '123 45+6',
                     '(1 + 2', '1..2+3', '1+2..', '2(3+4)', '2**32', '1/0', '0/0', '2//3',
                     '("1"+2)', '1+2;copy()', '1+2 = 3', '__import__("os")', '2+float("inf")',
                     '3.14e2 + 1', '(1+2)' * 40, '1+' * 32 + '2', '(' * 9 + '1+2' + ')' * 9,
                     '9'*24+'*100', '9'*25+'-1', '1/'+'9'*24+'/100'):
            with self.subTest(text=text):
                self.assertEqual(calculate(text), {})


class SettingsShortcutTests(unittest.TestCase):
    def test_only_authorized_settings_actions_are_reserved_from_the_normal_menus(self):
        search = dict(desktop_action='OpenSearch', entry_fingerprint='a'*64)
        display = dict(desktop_action='OpenDisplays', entry_fingerprint='b'*64, launch_blocked=True)
        other = dict(desktop_action='Other', entry_fingerprint='c'*64)
        settings = dict(desktop_id=SETTINGS_ID, actions=[search, display, other])
        unrelated = dict(desktop_id='other.desktop', actions=[search])
        self.assertEqual(take_shortcuts([settings, unrelated]), {'OpenSearch': 'a'*64})
        self.assertEqual(settings['actions'], [other])
        self.assertEqual(unrelated['actions'], [search])
        blocked = dict(desktop_id=SETTINGS_ID, actions=[search], launch_blocked=True)
        self.assertFalse(take_shortcuts([blocked]))
        self.assertNotIn('actions', blocked)
        self.assertFalse(take_shortcuts([unrelated]))

    def test_the_registered_commands_and_the_settings_allowlist_match(self):
        original = ['python', 'settings/main.py']
        actions = desktop_actions(original)
        self.assertEqual([key for key, _, _ in actions], ['OpenSearch', 'OpenDisplays'])
        self.assertEqual(original, ['python', 'settings/main.py'])
        for (key, title, command), page in zip(actions, ['search', 'displays'], strict=True):
            self.assertEqual(command[:-1], original)
            self.assertEqual(startup_section(command[-1:]), page)
        for args in ([], ['--section=search', '--section=displays'], ['--section=anything'], ['--section=../search'],
                     ['search'], ['--section=search', 'extra'], ['--section=Search']):
            self.assertIsNone(startup_section(args))

    def test_only_live_file_search_or_the_control_center_can_use_the_fixed_shortcut(self):
        directory = SimpleNamespace(popup_visible=True, fileMode=True)
        desktop = SimpleNamespace(_directory=directory)
        owner = SimpleNamespace(desktop=desktop)
        item = SimpleNamespace(property={'launchOwnerKey': 'settings:OpenSearch'}.get)
        popup = SimpleNamespace(property={'settingsActionItem': item}.get)

        def accepted(action='OpenSearch', button=item, source=popup, app=SETTINGS_ID):
            return LaunchOwners.settings_shortcut(owner, source, button, app, action)

        self.assertTrue(accepted())
        self.assertFalse(accepted(app='other.desktop'))
        self.assertFalse(accepted(action='Other'))
        self.assertFalse(accepted(source=None))
        self.assertFalse(accepted(button=object()))
        directory.popup_visible = False
        self.assertFalse(accepted())
        directory.popup_visible = True
        directory.fileMode = False
        self.assertFalse(accepted())
        self.assertFalse(accepted(action='OpenDisplays'))
        item.property = {'launchOwnerKey': 'settings:OpenDisplays'}.get
        self.assertFalse(accepted(action='OpenDisplays'))
        center = SimpleNamespace(property={'settingsActionItem': item, 'bridge': desktop}.get)
        self.assertTrue(accepted(action='OpenDisplays', source=center))
