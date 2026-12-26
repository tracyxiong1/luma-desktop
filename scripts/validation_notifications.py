"""AT-SPI observations for short-lived Shell notifications."""


def showing_event(a11y, checkpoint, name, *, service=None):
    names = {}
    for entry in a11y.request('events', after=checkpoint):
        if service is not None and entry['sender'] != service:
            continue
        key = entry['sender'], entry['path']
        if entry['member'] == 'PropertyChange' and entry['args'][:3] == ['accessible-name', 0, 0]:
            names[key] = entry['args'][3]
        if (entry['member'] == 'StateChanged' and entry['args'][:2] == ['showing', 1]
                and names.get(key) == name):
            return entry
    return None


def transient_node(a11y, checkpoint, service, name, role, *, focused=False):
    # Two full walks can outlive the notice. Use the event only for
    # discovery, then read the live object from the same Shell.
    shown = showing_event(a11y, checkpoint, name, service=service)
    if not shown:
        return None
    item = a11y.request('node', path=shown['path'])
    states = item.get('states', [])
    if (not item.get('error') and item.get('service') == service and item.get('path') == shown['path']
            and item.get('name') == name and item.get('role') == role
            and 'showing' in states and 'visible' in states and (not focused or 'focused' in states)):
        return item
    return None
