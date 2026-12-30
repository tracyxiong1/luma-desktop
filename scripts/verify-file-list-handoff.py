#!/usr/bin/env python3
"""Check the gateway slot at the boundary between consecutive file operations."""
from pathlib import Path
import sys
import threading
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'remote'))
from gateway import Handler


def check(*, stale=False, disconnect=False):
    handler = Mock(path='/files/list')
    store = handler.server.files
    store.lock = threading.Lock()
    owner = handler.server.input_owner
    owner.transfer_generation.side_effect = [1, 2 if stale else 1]
    handler.lease_connection.return_value.stop.is_set.return_value = False
    handler.server.stopping.is_set.return_value = False

    def listing(query, tracked):
        assert store.lock.locked()
        return {'files': []}

    def respond(status, data, *, close):
        assert close
        if stale:
            assert status == 409 and data == {'error': 'stale_connection'}
            return
        assert status == 200 and data == {'files': [], 'lock_generation': 1}
        # Model the next handler acquiring the slot as soon as the client
        # receives the list, before the first response writer returns.
        assert store.lock.acquire(blocking=False), 'completed list still blocks the download'
        if disconnect:
            raise BrokenPipeError

    store.list_outbox.side_effect = listing
    handler.json_response.side_effect = respond
    Handler.file_operation(handler, 'browser', {})
    handler.json_response.assert_called_once()
    assert owner.transfer_generation.call_count == 2
    assert store.lock.locked() == (not stale)
    if not stale:
        store.lock.release()


def check_upload(path, *, live=False, pause=False):
    handler = Mock(path=path)
    store = handler.server.files
    store.lock = threading.Lock()
    handler.lease_connection.return_value.stop.is_set.return_value = False
    handler.server.stopping.is_set.return_value = False
    ticket = 'a' * 32
    handler.headers = {'X-Luma-Upload': ticket, 'X-Luma-Upload-Size': '10', 'X-Luma-Upload-Offset': '0'}
    directory = path == '/files/upload-directory'
    handler.file_manifest_length.return_value = 2 if directory else 0
    handler.file_upload_length.return_value = 2
    handler.rfile.read1.return_value = b'{}'
    store.upload_directory.return_value = 'test'
    handler.file_upload_header.return_value = ('test.txt', 10)
    store.active_upload_offset.return_value = 4
    store.upload_progress.return_value = dict(offset=0, complete=False)
    store.resume_upload.return_value = dict(offset=10, complete=True)
    if live or pause:
        store.lock.acquire()

    def respond(status, data, *, close):
        assert close
        if live or pause:
            assert status == 200 and data == {'offset': 4}
            assert store.lock.locked()
        else:
            assert status == (200 if path.endswith('/progress') else 201)
            assert store.lock.acquire(blocking=False), path

    handler.json_response.side_effect = respond
    Handler.file_operation(handler, 'browser', dict(ticket=ticket, name='test.txt', size=10, live=live, pause=pause))
    handler.json_response.assert_called_once()
    assert store.lock.locked()
    store.lock.release()


if __name__ == '__main__':
    check(stale=True)
    check()
    check(disconnect=True)
    check_upload('/files/upload/progress', live=True)
    check_upload('/files/upload/progress', pause=True)
    for endpoint in ('/files/upload/progress', '/files/upload/resume', '/files/upload', '/files/upload-directory'):
        check_upload(endpoint)
    print('file handoff, stale listing, disconnect and active upload checks passed')
