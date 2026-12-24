"""Checks shared by the 320 × 480 primary-display reflow scenarios."""


def fills_compact_primary(output, window):
    # Dock height varies with the space available to its icons.
    if not window or window['layout_pending'] or (output['width'], output['height']) != (320, 480):
        return False
    area = output['work_area']
    return (area['width'] == 320 and 332 <= area['height'] < 480
            and all(window[key] == area[key] for key in ('x', 'y', 'width', 'height')))
