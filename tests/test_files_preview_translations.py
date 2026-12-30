"""Quick Preview labels and worker messages stay in their own translation contexts."""
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'files'), *sys.path]):
    from menu_translations import FilesTranslator


class PreviewTranslationsTest(unittest.TestCase):
    def test_preview_labels_and_placeholders(self):
        translator = FilesTranslator()
        panel = (ROOT/'files/FilePreviewPanel.qml').read_text(encoding='utf-8')
        labels = set(re.findall(r'qsTr\("([^"]+)"\)', panel))
        self.assertTrue({'Fit Width', 'Contents', 'Find', 'No matches.', 'Close'} <= labels)
        for label in labels:
            with self.subTest(label=label):
                value = translator.translate('FilePreviewPanel', label)
                self.assertTrue(value)
                self.assertCountEqual(re.findall(r'%\d+', value), re.findall(r'%\d+', label))

    def test_worker_messages_are_scoped(self):
        translate = FilesTranslator().translate
        self.assertEqual(translate('FilePreviewMessage', 'Image copied.'), '已拷贝图像。')
        self.assertEqual(translate('FilePreviewMessage', 'Page label not found.'), '未找到页面标签。')
        self.assertIsNone(translate('FilePreviewMessage', 'Find'))
        self.assertIsNone(translate('FilePreviewMessage', 'Close.pdf'))
        self.assertIsNone(translate('QPlatformTheme', 'Close'))
