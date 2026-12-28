"""Presentation only. Menu actions always retain the compositor's window target."""

import os


BROWSER_EXECUTABLES = {
    os.path.realpath('/opt/google/chrome/chrome'): 'google-chrome.desktop',
    os.path.realpath('/usr/lib/chromium/chromium'): 'chromium.desktop',
}


def browser_entry(window, catalog):
    """Identify the package for presentation, never the owner of a window."""
    if not window or window.get('backend') != 'wayland':
        return None
    pid = window.get('pid')
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        executable = os.readlink(f'/proc/{pid}/exe')
    except OSError:
        return None
    desktop_id = BROWSER_EXECUTABLES.get(executable)
    return catalog.get(desktop_id) if desktop_id else None


def external_browser_entry(window, application, catalog):
    """Resolve only display metadata for unclaimed native browser windows."""
    if (not window or not application or application.get('identity_source') != 'window'
            or application.get('desktop_id') or window.get('launch_instance_generation') is not None):
        return None
    return browser_entry(window, catalog)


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
