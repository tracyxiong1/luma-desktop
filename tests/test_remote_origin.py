from argparse import ArgumentTypeError
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from remote_origin import https_origin


class RemoteOriginTests(unittest.TestCase):
    def test_normalizes_browser_origin(self):
        cases = {
            'HTTPS://Desk.Example:443/': 'https://desk.example',
            'https://127.0.0.1:18443': 'https://127.0.0.1:18443',
            'https://[0:0::1]:8443': 'https://[::1]:8443',
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(https_origin(value), expected)

    def test_rejects_values_other_than_an_exact_https_origin(self):
        cases = (
            'http://localhost:8443', 'https://user@localhost', 'https://*.example',
            'https://localhost/path', 'https://localhost/?query', 'https://localhost/#fragment',
            'https://localhost:65536', 'https://localhost:0', 'https://999.0.0.1',
            'https://[::g]', 'https://a..example', 'https://local\nhost',
        )
        for value in cases:
            with self.subTest(value=value), self.assertRaises(ArgumentTypeError):
                https_origin(value)
