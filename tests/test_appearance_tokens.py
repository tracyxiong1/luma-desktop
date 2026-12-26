"""Shell and Settings can each share one immutable token graph per engine and revision."""
import gc
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import weakref

from PySide6.QtCore import QCoreApplication, QUrl
from PySide6.QtQml import QQmlComponent, QQmlEngine

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from appearance import Appearance
from appearance_preferences import Preferences


class AppearanceTokenTests(unittest.TestCase):
    def setUp(self):
        app = QCoreApplication.instance() or QCoreApplication([])
        config = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=config, LUMA_THEME_STATE_DIR=''))
        # Use real Qt bindings without registering GUI fonts in the unit-test process.
        self.enterContext(patch('appearance.configure', return_value=({}, {})))
        self.enterContext(patch.object(Appearance, 'apply_palette'))
        self.theme = Appearance(app)
        self.addCleanup(self.theme.deleteLater)

    def test_snapshot_tracks_preferences_and_releases_the_engine(self):
        theme = self.theme
        self.assertIsInstance(theme.tokens, dict)
        engine = QQmlEngine()
        theme.bind_token_engine(engine)
        with self.assertRaises(RuntimeError):
            theme.bind_token_engine(engine)
        engine.rootContext().setContextProperty('theme', theme)
        component = QQmlComponent(engine)
        component.setData(b"""import QtQml
            QtObject {
                property string data: JSON.stringify(theme.tokens)
                property string ink: theme.tokens.menuInk.muted
                property string accent: theme.tokens.colors.accent
                property int pageMargin: theme.tokens.space.page
                property int duration: theme.tokens.motion.control
                property bool frozen: Object.isFrozen(theme.tokens)
                    && Object.isFrozen(theme.tokens.material.glassMenuInk.light)
            }
        """, QUrl())
        self.assertTrue(component.isReady(), component.errorString())
        view = component.create()
        for preferences in (Preferences(), Preferences(translucent_popups=True),
                            Preferences(mode='dark', accent='teal'), Preferences(high_contrast=True)):
            theme.apply(preferences)
            self.assertTrue(theme.tokens.strictlyEquals(theme.tokens))
            self.assertTrue(view.property('frozen'))
            self.assertEqual(view.property('ink'), theme.token_values['menuInk']['muted'])
            self.assertEqual(view.property('accent'), theme.token_values['colors']['accent'])
            self.assertEqual(view.property('pageMargin'), theme.token_values['space']['page'])
            self.assertEqual(view.property('duration'), theme.token_values['motion']['control'])
            self.assertEqual(json.loads(view.property('data')), theme.token_values)
        previous = weakref.ref(theme.tokens)
        theme.apply(Preferences())
        engine.collectGarbage()
        self.assertIsNone(previous())
        reference = weakref.ref(engine)
        del view, component, engine
        gc.collect()
        self.assertIsNone(reference())
        self.assertIsInstance(theme.tokens, dict)
        another = QQmlEngine()
        theme.bind_token_engine(another)
        self.assertEqual(theme.tokens.toVariant(), theme.token_values)


if __name__ == '__main__':
    unittest.main()
