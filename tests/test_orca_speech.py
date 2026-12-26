from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts'))
from validation_orca import OrcaSpeech


class SpeechTests(unittest.TestCase):
    def setUp(self):
        self.reader = OrcaSpeech.__new__(OrcaSpeech)
        self.reader.speech_log = Path(self.enterContext(TemporaryDirectory()))/'speech.log'
        self.message = 'No applications found'
        self.append('No applications found')
        self.mark = (self.reader.speech_log.stat().st_size, 0)

    def append(self, text, events=('701 BEGIN', '702 END')):
        with self.reader.speech_log.open('a') as log:
            log.write(f'Incoming text: |<speak>{text}</speak>|\n')
            for event in events:
                log.write(f'12:00:00 speechd: Event from output module while speaking: |{event}\n')

    def test_isolated_phrase_with_marks_then_another_utterance(self):
        self.append('notification <mark name="0:2"/>No <mark name="3:15"/>applications found.')
        self.append('Unavailable')
        actual = self.reader.single_synthesis(self.mark, self.message)
        self.assertEqual(actual['text'], 'notification No applications found.')

    def test_no_match_aborted_or_duplicate_speech_fails(self):
        for sequences in ([], [['701 BEGIN']], [['701 BEGIN', '703 STOP']],
                          [['701 BEGIN', '702 END']] * 2,
                          [['701 BEGIN', '703 STOP'], ['701 BEGIN', '702 END']]):
            mark = (self.reader.speech_log.stat().st_size, 0)
            for events in sequences:
                self.append(self.message, events)
            with self.subTest(sequences=sequences), self.assertRaisesRegex(AssertionError, 'one complete'):
                self.reader.single_synthesis(mark, self.message)
