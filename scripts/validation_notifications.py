"""Live Shell geometry and AT-SPI observations for notification checks."""


def notification_button_point(output, panel):
    # Output state can change before the Shell publishes its new layout.
    # Never scale the old header with the new output's pixel ratio.
    if (output['configuration_id'] != output['presented_configuration_id']
            or output.get('pending_configuration_id') is not None
            or panel.get('width') != output['width']):
        return None
    box = panel.get('notification_button')
    if not box or box['width'] <= 0 or box['height'] <= 0:
        return None
    if not (0 <= box['x'] <= panel['width'] - box['width']
            and 0 <= box['y'] <= panel['height'] - box['height']):
        return None
    x = round((box['x'] + box['width']/2) * output['scale'])
    y = round((box['y'] + box['height']/2) * output['scale'])
    if 0 <= x < output['physical_width'] and 0 <= y < output['physical_height']:
        return x, y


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
