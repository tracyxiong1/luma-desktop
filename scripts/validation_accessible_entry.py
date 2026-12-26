"""Verify native Launcher openings in the Shell client's private Wayland trace."""
import re


# Qt Wayland can cache a seat even on pointer enter, before any button receipt.
# Include all device classes that call setLastInputDevice in Qt 6.11.3.
_CACHE = re.compile(r'(?:wl_pointer@\d+\.(?:enter|button)|wl_keyboard@\d+\.key'
                    r'|(?:wl_touch|zwp_tablet_tool_v2)@\d+\.down|luma_shell_(?:pointer|keyboard)_v1@\d+\.input)\(')
_BIND = re.compile(r'luma_shell_input_manager_v1@(\d+)\.bind_accessible_popup\('
                   r'xdg_popup@(\d+), wl_seat@(\d+), (\d+), (\d+), (\d+), (\d+)\)')


def _one(pattern, trace, label):
    matches = re.findall(pattern, trace)
    if len(matches) != 1:
        raise ValueError(f'Expected one {label} in Shell trace, found {len(matches)}')
    return matches[0]


def _identity(high, low):
    if not 0 <= high < 2**32 or not 0 <= low < 2**32 or not (high or low):
        raise ValueError('Invalid popup identity')
    return high << 32 | low


def check_accessible_entry(trace, openings):
    """Check the three AT-SPI Press openings before the optional keyboard suite."""
    binds = list(_BIND.finditer(trace))
    if len(openings) != 3 or len(binds) != 3 or trace.count('.bind_accessible_popup(') != 3:
        raise ValueError('Missing or unexpected native Launcher opening')
    prefix = trace[:binds[0].start()]
    registry = _one(r'wl_display@1\.get_registry\(new id wl_registry@(\d+)\)', prefix, 'initial registry')
    if cached := _CACHE.search(prefix):
        raise ValueError(f'Input device possibly cached before first AT-SPI opening via {cached[0][:-1]}')
    if re.search(r'luma_shell_input_manager_v1@\d+\.bind_popup\(', trace):
        raise ValueError('Unexpected physical input binding in AT-SPI suite')
    if trace.count('.popup_context(') != len(binds):
        raise ValueError('Each accessible popup must receive exactly one context')

    def bound(interface):
        pattern = rf'wl_registry@{registry}\.bind\(\d+, "{interface}", \d+, new id (?:\[unknown\]|{interface})@(\d+)\)'
        return int(_one(pattern, prefix, interface))

    manager, seat = bound('luma_shell_input_manager_v1'), bound('wl_seat')
    # Identify the fixture's existing Dock once. The title is diagnostic only.
    top = _one(r'xdg_toplevel@(\d+)\.set_title\("Luma"\)', prefix, 'Dock title')
    dock = _one(rf'xdg_surface@(\d+)\.get_toplevel\(new id xdg_toplevel@{top}\)', prefix, 'Dock role')
    if re.search(rf'(?:xdg_toplevel@{top}|xdg_surface@{dock}|luma_shell_input_manager_v1@{manager})\.destroy\('
                 rf'|wl_seat@{seat}\.release\(', trace):
        raise ValueError('An opening outlived its original parent, manager or seat')

    previous_invocation = previous_context = start = 0
    for index, (event, expected) in enumerate(zip(binds, openings)):
        owner, role, device, gh, gl, ih, il = map(int, event.groups())
        generation, invocation = _identity(gh, gl), _identity(ih, il)
        if not min(owner, role, device) or (owner, device) != (manager, seat) or generation != openings[0]['generation']:
            raise ValueError('Changed popup manager, seat or Shell generation')
        created = trace[start:event.start()]
        parent = _one(rf'xdg_surface@\d+\.get_popup\(new id xdg_popup@{role}, xdg_surface@(\d+), xdg_positioner@\d+\)',
                      created, 'Launcher role with the original Dock parent')
        if parent != dock or f'xdg_popup@{role}.destroy()' in created:
            raise ValueError('Launcher opened on the wrong parent or a retired role')
        end = binds[index + 1].start() if index + 1 < len(binds) else len(trace)
        segment = trace[event.end():end]
        # IDs can be reused after destroy. Check this lifetime in wire order.
        grab = _one(rf'xdg_popup@{role}\.grab\(([^)]*)\)', segment, 'popup grab')
        context = _one(rf'luma_shell_input_manager_v1@(\d+)\.popup_context\(xdg_popup@{role}, (\d+), (\d+)\)',
                       segment, 'popup context')
        destroyed = f'xdg_popup@{role}.destroy()'
        if (grab != f'wl_seat@{seat}, 0' or int(context[0]) != manager or segment.count(destroyed) != 1 or
                not 0 <= segment.find(f'xdg_popup@{role}.grab(')
                < segment.find(f'luma_shell_input_manager_v1@{manager}.popup_context(xdg_popup@{role},')
                < segment.find(destroyed)):
            raise ValueError('Expected zero-serial grab, matching context and popup destruction in order')
        identity = _identity(int(context[1]), int(context[2]))
        observed = (role, generation, invocation, identity)
        if (invocation <= previous_invocation or identity <= previous_context or
                observed != tuple(expected[key] for key in ('role', 'generation', 'invocation', 'context'))):
            raise ValueError('Reused or mismatched popup identity')
        previous_invocation, previous_context = invocation, identity
        start = event.end() + segment.index(destroyed) + len(destroyed)
    return dict(openings=len(binds), dock_surface=int(dock), manager=manager, seat=seat,
                cache_events_before_first_binding=0)
