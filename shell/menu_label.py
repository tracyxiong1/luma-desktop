"""Presentation only. Menu actions always retain the compositor's window target."""

import os


BROWSER_EXECUTABLES = {
    os.path.realpath('/opt/google/chrome/chrome'): 'google-chrome.desktop',
    os.path.realpath('/usr/lib/chromium/chromium'): 'chromium.desktop',
}


def browser_entry(window, catalog, *, process_start=None):
    """Identify the package for presentation, never the owner of a window."""
    if not window:
        return None
    if window.get('backend') == 'x11':
        # _NET_WM_PID and WM_CLASS are client claims. Only use the XRes
        # binding for this XWayland generation and a still-live process.
        owner = window.get('x11_owner')
        if (not owner or not owner.get('binding') or not owner.get('start_ticks')
                or not owner.get('xwayland_generation')
                or owner['xwayland_generation'] != window.get('xwayland_generation')
                or process_start is None):
            return None
        pid = owner.get('pid')
    elif window.get('backend') == 'wayland':
        owner = None
        pid = window.get('pid')
    else:
        return None
    if type(pid) is not int or pid <= 0:
        return None
    try:
        executable = os.readlink(f'/proc/{pid}/exe')
    except OSError:
        return None
    desktop_id = BROWSER_EXECUTABLES.get(executable)
    if desktop_id and owner and process_start(pid) != owner['start_ticks']:
        return None
    return catalog.get(desktop_id) if desktop_id else None


def external_browser_entry(window, application, catalog, *, process_start=None):
    """Resolve only display metadata for unclaimed browser windows."""
    if (not window or not application or application.get('identity_source') != 'window'
            or application.get('desktop_id') or window.get('launch_instance_generation') is not None):
        return None
    return browser_entry(window, catalog, process_start=process_start)


BUILTIN_NAMES = {
    'org.luma.Files.desktop': 'Files',
    'org.luma.Terminal.desktop': 'Luma Terminal',
    'org.luma.Settings.desktop': 'System Settings',
    'org.luma.Notes.desktop': 'Luma Notes',
}


def application_label(desktop_id, name, translate):
    if translate and name and BUILTIN_NAMES.get(desktop_id) == name:
        return translate('BuiltinApplication', name)
    return name


def launcher_entry(entry, translate):
    name = application_label(entry['desktop_id'], entry['name'], translate)
    if name == entry['name']:
        return entry
    return dict(entry, name=name, keywords=[*entry.get('keywords', ()), entry['name']])


def menu_label(window, application, launches, translate=None):
    if not window:
        return 'Desktop'
    if not application:
        return window['title']
    # The first mapped frame can precede the application's desktop ID claim.
    # An unnamed first-run dialog instead needs explicit window membership
    # and the same process as its live launch. Never infer from the title.
    generation = window.get('launch_instance_generation')
    app_id = window.get('app_id')
    if (application.get('identity_source') == 'window' and not application.get('desktop_id')
            and window.get('backend') == 'wayland' and generation is not None):
        for launch in launches:
            if (launch.get('instance_generation') == generation
                    and launch['state'] in ('starting', 'running_no_window', 'running')
                    and launch.get('name')):
                if app_id and launch['desktop_id'] == app_id + '.desktop':
                    return application_label(launch['desktop_id'], launch['name'], translate)
                if (app_id == '' and not window.get('app_id_truncated')
                        and window.get('pid') and window['pid'] == launch.get('pid')
                        and window.get('id') in launch.get('window_ids', ())):
                    return application_label(launch['desktop_id'], launch['name'], translate)
    return application_label(application.get('desktop_id'), application['name'], translate)
