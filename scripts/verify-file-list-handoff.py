#!/usr/bin/env python3
"""Check the gateway slot at the boundary between listing and downloading."""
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
        assert status == 200 and data == {'files': []}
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


if __name__ == '__main__':
    check(stale=True)
    check()
    check(disconnect=True)
    print('stale listing withheld and immediate download keeps its own slot')
