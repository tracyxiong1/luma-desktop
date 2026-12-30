"""Check display-language preferences, live QML bindings and translation coverage."""
from collections import Counter
import gc
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch
import weakref

from PySide6.QtCore import QCoreApplication, QLocale, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/name) for name in ('scripts', 'files', 'shell')] + sys.path):
    from appearance import Appearance, WindowTranslator
    from appearance_preferences import Preferences, parse_preference
    from dialog_translations import DialogTranslator
    from menu_translations import FilesTranslator
    from panel_translations import PanelTranslator


class LanguageTests(unittest.TestCase):
    def setUp(self):
        app = QCoreApplication.instance() or QCoreApplication([])
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=config, LUMA_THEME_STATE_DIR=''))
        self.enterContext(patch('appearance.configure', return_value=({}, {})))
        self.enterContext(patch.object(Appearance, 'apply_palette'))
        self.system = self.enterContext(patch.object(QLocale, 'system', return_value=QLocale('en_US')))
        self.theme = Appearance(app, translator=PanelTranslator, multiple_engines=True)
        self.addCleanup(self.theme.deleteLater)
        self.addCleanup(self.theme.apply, Preferences(language='en'))

    def test_legacy_and_invalid_preferences(self):
        legacy = dict(version=1, scheme='dark', reduce_motion=False)
        self.assertEqual(parse_preference(legacy, self.theme.source), Preferences(mode='dark'))
        self.assertEqual(Preferences(mode='dark').document(), legacy)
        for invalid in (None, {}, 1, False, [], '', 'fr', 'zh-TW'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse_preference(dict(legacy, language=invalid), self.theme.source)

    def test_save_merges_with_other_writes_and_keeps_the_previous_choice_on_failure(self):
        theme = self.theme
        theme.path.write_text(json.dumps(Preferences(mode='dark', high_contrast=True).document()))
        self.assertTrue(theme.chooseLanguage('zh-CN'))
        saved = theme.path.read_bytes()
        self.assertEqual(json.loads(saved), Preferences(mode='dark', high_contrast=True, language='zh-CN').document())
        self.assertFalse(theme.chooseLanguage('invalid'))
        with patch('appearance.os.replace', side_effect=OSError):
            self.assertFalse(theme.chooseLanguage('en'))
        self.assertEqual(theme.path.read_bytes(), saved)
        self.assertEqual(theme.language, 'zh-CN')
        self.assertTrue(theme.choose('light'))
        self.assertEqual(json.loads(theme.path.read_bytes())['language'], 'zh-CN')
        self.assertTrue(theme.chooseLanguage('system'))
        self.assertNotIn('language', json.loads(theme.path.read_bytes()))

    def test_open_engines_refresh_and_closed_engines_are_released(self):
        def new_view():
            engine = QQmlEngine()
            self.theme.bind_engine(engine)
            component = QQmlComponent(engine)
            component.setData(b'''import QtQml
                QtObject {
                    property string text: qsTranslate("WindowTitleBar", "Close") + " " +
                                          qsTranslate("Displays", "Display language")
                    property string draft: ""
                }''', QUrl())
            self.assertTrue(component.isReady(), component.errorString())
            return engine, component, component.create()

        first, second = new_view(), new_view()
        second[2].setProperty('draft', '草稿 %1')
        self.assertEqual(first[2].property('text'), 'Close Display language')
        self.assertTrue(self.theme.chooseLanguage('zh-CN'))
        for view in (first, second):
            self.assertEqual(view[2].property('text'), '关闭 界面语言')
        reference = weakref.ref(first[0])
        del first
        gc.collect()
        self.assertIsNone(reference())
        self.assertTrue(self.theme.chooseLanguage('en'))
        self.assertEqual(second[2].property('text'), 'Close Display language')
        self.assertEqual(second[2].property('draft'), '草稿 %1')

    def test_system_choice_respects_script_and_keeps_regional_formats(self):
        before = QLocale().name()
        for name, label in (('zh_CN', '关闭'), ('zh_SG', '关闭'), ('zh_TW', 'Close'), ('de_DE', 'Close')):
            with self.subTest(name=name):
                self.system.return_value = QLocale(name)
                self.theme.apply(Preferences(language='en'))
                self.assertEqual(QCoreApplication.translate('WindowTitleBar', 'Close'), 'Close')
                self.theme.apply(Preferences(language='system'))
                self.assertEqual(QCoreApplication.translate('WindowTitleBar', 'Close'), label)
                self.assertEqual(QLocale().name(), before)


class CatalogTests(unittest.TestCase):
    def test_qml_literals_have_translations_in_the_app_that_loads_them(self):
        literal = re.compile(r"""\bqs(?:Translate\(\s*["']([^"']+)["']\s*,|Tr\()\s*("[^"\n]*"|'[^'\n]*')""")
        for folders, catalog in [
            (('shell', 'settings', 'ui/Luma'), PanelTranslator.labels | WindowTranslator.labels),
            (('files',), FilesTranslator.contexts),
            (('portal', 'screen_text', 'continuity'), DialogTranslator.labels),
        ]:
            for folder in folders:
                for file in (ROOT/folder).glob('*.qml'):
                    for context, quoted in literal.findall(file.read_text()):
                        context = context or file.stem
                        self.assertIn(quoted[1:-1], catalog.get(context, {}), f'{file.name} / {context}')

    def test_translations_preserve_substitutions(self):
        def tokens(label):
            return Counter(re.findall(r'%(?:[1-9]\d*|n)|\{\w+\}', label))
        for catalog in (WindowTranslator.labels, PanelTranslator.labels, FilesTranslator.contexts, DialogTranslator.labels):
            for context, entries in catalog.items():
                for source, translation in entries.items():
                    # The home window uses 个人 instead of the account's directory basename.
                    if (context, source) == ('Files', '%1 — Files'):
                        continue
                    self.assertTrue(translation.strip(), (context, source))
                    self.assertEqual(tokens(source), tokens(translation), (context, source, translation))


if __name__ == '__main__':
    unittest.main()
