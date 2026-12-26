"""Cross-check the ScreenCast consent fixture against the private gateway's accepted seat calls."""
import json
import struct


TRIALS = ('cancel_only', 'cancel_first', 'approve_first', 'delayed_click', 'click_only')


def check_source(desk, order):
    state = desk.control.request('remote_input_status')['remote_input']
    assert state['delivery'] == 'control' and state['phase'] == 'active' and state['allows_input']
    assert state['browser_lease'] == desk.remote.lease and not desk.remote.buttons
    for field in ('source_epoch', 'owner_generation', 'lease_generation', 'terminal_count'):
        assert state[field] == desk.remote.active[field], field
    canvas = desk.state()['output_canvas']
    assert canvas['configuration_id'] == canvas['presented_configuration_id']
    source = dict(configuration=canvas['configuration_id'], owner=state['owner_generation'],
                  lease=state['lease_generation'])
    assert order.setdefault('source', source) == source


def verify_batches(run, order):
    """Require one exact RFB message and one accepted seat RPC per isolated Start."""
    delivery = json.loads((run/'remote-delivery.json').read_bytes())
    assert not delivery['truncated']
    sent = [event for line in (run/'rfb-input.jsonl').read_text().splitlines()
            if (event := json.loads(line))['kind'] == 'rfb_sent']
    assert [event['label'] for event in sent if event['label'] in TRIALS] == list(TRIALS)
    point = order['cancel_first']['point']
    z, enter = [b''.join(struct.pack('!BBHI', 4, down, 0, key) for down in (1, 0))
                for key in (ord('z'), 0xff0d)]
    mouse = b''.join(struct.pack('!BBHH', 5, mask, *point) for mask in (0, 1, 0))
    packets = (z+enter, z+enter+mouse, z+enter+mouse, z+mouse, mouse)
    last = 0
    for label, expected, count in zip(TRIALS, packets, (4, 7, 7, 5, 3), strict=True):
        case = order[label]
        start, end = case['ready_us'], case['reply_us']
        assert last < start < end and case['point'] == point, label
        batch = [event for event in sent if start <= event['time_ns']//1000 <= end]
        assert len(batch) == 1 and batch[0]['label'] == label, label
        assert batch[0]['bytes'] == len(expected) and batch[0]['hex'] == expected.hex(), label
        rows = [row for row in delivery['seat'] if row[1] >= start and row[0] <= end]
        assert len(rows) == 1, (label, rows)
        begin, accepted, size = rows[0]
        assert batch[0]['time_ns']//1000 <= begin <= accepted <= end and size == count, (label, rows)
        case.update(sent_us=batch[0]['time_ns']//1000, seat_us=[begin, accepted], events=size)
        last = end
