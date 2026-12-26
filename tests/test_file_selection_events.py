"""Nonvisual tests of the Files selection notification queue."""
from pathlib import Path
import unittest

from PySide6.QtCore import QCoreApplication, QObject, Property, QUrl, Slot
from PySide6.QtQml import QQmlComponent, QQmlEngine

ROOT = Path(__file__).resolve().parents[1]


class Row(QObject):
    @Property(bool, constant=True)
    def visible(self):
        return True


class Receiver(QObject):
    @Slot(QObject, 'QVariantList')
    def notify_accessible_selection(self, view, items):
        self.delivered = [item.objectName() for item in items]


class FileSelectionEventsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_reusing_a_delegate_cannot_transfer_its_queued_selection(self):
        engine = QQmlEngine()
        component = QQmlComponent(engine)
        # Load the real queue next to the probe without creating a visual item.
        component.setData(b'import QtQml\nFileSelectionEvents { view: null }',
                          QUrl.fromLocalFile(str(ROOT/'files/SelectionProbe.qml')))
        self.assertTrue(component.isReady(), component.errorString())
        receiver = Receiver()
        timer = component.createWithInitialProperties(dict(fileBrowser=receiver, publishAllowed=True))
        self.assertIsNotNone(timer, component.errorString())
        row, other = Row(), Row()
        other.setObjectName('c')
        for selected_again, expected in ((False, ['c']), (True, ['c', 'b'])):
            row.setObjectName('a')
            timer.queue(row, True)
            timer.queue(other, True)
            timer.retire(row)
            row.setObjectName('b')
            if selected_again:
                timer.queue(row, True)
            receiver.delivered = None
            timer.stop()
            timer.triggered.emit()
            self.assertEqual(receiver.delivered, expected)
