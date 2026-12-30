"""Check directional session grants with and without a prepared gateway."""
import argparse
from http.client import HTTPResponse
import json
from pathlib import Path
import socket
import sys
from threading import BoundedSemaphore, Lock
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'remote'), str(ROOT/'scripts')]
from transfer_options import add_transfer_options
from transfer_permissions import FILE_ROUTES, TransferPermissions

UPLOAD = {'/files/upload', '/files/upload-directory', '/files/upload/resume', '/files/upload/progress', '/files/reveal'}
DOWNLOAD = {'/files/list', '/files/download', '/files/archive', '/files/archive-directory'}


def permissions(*options):
    parser = argparse.ArgumentParser()
    add_transfer_options(parser)
    return TransferPermissions.from_args(parser.parse_args(options))


class TransferPermissionTests(unittest.TestCase):
    def test_default_and_bidirectional_aliases(self):
        disabled = permissions()
        self.assertIsNone(disabled.file_capability())
        self.assertIsNone(disabled.clipboard_capability(image=True))
        self.assertFalse(any(disabled.allows_file(path) for path in FILE_ROUTES))
        self.assertFalse(any(disabled.allows_clipboard(op) for op in ('send', 'receive')))
        self.assertEqual(permissions('--files'), permissions('--file-upload', '--file-download'))
        self.assertEqual(permissions('--clipboard'), permissions('--clipboard-send', '--clipboard-receive'))
        both = permissions('--files', '--clipboard', '--clipboard-send')
        self.assertEqual(both, TransferPermissions(True, True, True, True))
        self.assertFalse(both.allows_file('/files/unknown'))
        self.assertFalse(both.allows_clipboard('unknown'))

    def test_file_grants_alone(self):
        self.assertCountEqual(FILE_ROUTES, UPLOAD | DOWNLOAD)
        for option, routes in (('--file-upload', UPLOAD), ('--file-download', DOWNLOAD)):
            with self.subTest(option=option):
                grants = permissions(option)
                files = grants.file_capability()
                self.assertEqual((files['upload'], files['download']), (routes == UPLOAD, routes == DOWNLOAD))
                self.assertEqual({path for path in FILE_ROUTES if grants.allows_file(path)}, routes)
                self.assertIsNone(grants.clipboard_capability(image=True))

    def test_clipboard_grants_alone(self):
        for direction in ('send', 'receive'):
            with self.subTest(direction=direction):
                grants = permissions('--clipboard-' + direction)
                self.assertIsNone(grants.file_capability())
                clipboard = grants.clipboard_capability(image=True)
                self.assertEqual(clipboard['max_bytes'], 256 * 1024)
                self.assertEqual(clipboard['html_max_bytes'], 3072)
                self.assertEqual(grants.clipboard_capability(image=False)['max_bytes'], 3072)
                self.assertGreater(clipboard['png_max_bytes'], 0)
                self.assertNotIn('png_max_bytes', grants.clipboard_capability(image=False))
                for op in ('send', 'receive'):
                    self.assertEqual(grants.allows_clipboard(op), op == direction)
                    self.assertEqual(clipboard[op], op == direction)
                    self.assertEqual(clipboard['html_' + op], op == direction)


@unittest.skipUnless((ROOT/'.local/remote/usr/lib/python3/dist-packages/websockify/__init__.py').is_file(),
                     'requires the prepared remote runtime')
class GatewayTransferTests(unittest.TestCase):
    def post_without_lease(self, grants, path, body=b'{}', headers=''):
        from gateway import Handler
        server = SimpleNamespace(transfers=grants, files=object(), clipboard_image=True, clipboard_image_lock=Lock(),
                                 clipboard_text_slots=BoundedSemaphore(2), cookie_name='fixture',
                                 logins=SimpleNamespace(lookup={'test': 'active'}.get),
                                 password_login=None, https_host=None,
                                 state_lock=Lock(), connection=None, input_owner=None)
        client, peer = socket.socketpair()
        with client, peer:
            client.settimeout(3)
            client.sendall((f'POST {path} HTTP/1.0\r\nHost: localhost\r\nOrigin: http://localhost\r\n'
                            f'Cookie: fixture=test\r\n{headers}Content-Length: {len(body)}\r\n\r\n').encode() + body)
            Handler(peer, ('127.0.0.1', 1), server)
            with HTTPResponse(client) as response:
                response.begin()
                return response.status, json.loads(response.read())['error']

    def test_disabled_direction_rejected_before_lease_and_allowed_direction_still_requires_one(self):
        stale = (409, 'stale_connection')
        for routes, op_allowed, grants in (
            (UPLOAD, 'receive', permissions('--file-upload', '--clipboard-receive')),
            (DOWNLOAD, 'send', permissions('--file-download', '--clipboard-send')),
        ):
            for path in FILE_ROUTES:
                with self.subTest(grants=grants, path=path):
                    expected = stale if path in routes else (403, 'files_disabled')
                    self.assertEqual(self.post_without_lease(grants, path), expected)
            for op in ('send', 'receive'):
                with self.subTest(grants=grants, operation=op):
                    expected = stale if op == op_allowed else (403, 'clipboard_disabled')
                    body = json.dumps(dict(operation=op, text='test', html='<b>test</b>')).encode()
                    self.assertEqual(self.post_without_lease(grants, '/clipboard', body), expected)
                    headers = (f'X-Luma-Clipboard-Operation: {op}\r\nX-Luma-Clipboard-Sequence: 1\r\n'
                               'Content-Type: image/png\r\n')
                    data = bytes(45) if op == 'send' else b''
                    self.assertEqual(self.post_without_lease(grants, '/clipboard/png', data, headers), expected)
