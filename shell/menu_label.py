"""Presentation only. Menu actions always retain the compositor's window target."""

import os
from collections import Counter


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


def launched_browser_icon(window, application, launch, catalog):
    """Artwork for a browser run by another launcher. Preserve its actual target."""
    if (not launch or application.get('identity_source') != 'window' or application.get('desktop_id')
            or window.get('backend') != 'wayland' or not window.get('launch_instance_generation')
            or window['launch_instance_generation'] != launch.get('instance_generation')
            or launch.get('state') not in ('starting', 'running_no_window', 'running')
            or not window.get('pid') or window['pid'] != launch.get('pid')
            or window.get('app_id_truncated')):
        return ''
    # Never replace a declared icon or infer one from the page title. An app
    # ID alone is a client claim, so require a matching package executable.
    source = catalog.get(launch.get('desktop_id'))
    package = (window.get('app_id') or '') + '.desktop'
    if (not source or source.get('icon') or source.get('launch_blocked')
            or package not in BROWSER_EXECUTABLES.values()):
        return ''
    # The Dock refreshes on every snapshot. Only check the live executable
    # when this catalog has a usable icon for the requested package.
    entry = catalog.get(package)
    if (not entry or entry.get('desktop_id') != package or not entry.get('system_browser_launcher')
            or entry.get('launch_blocked') or not entry.get('icon')):
        return ''
    return entry['icon'] if browser_entry(window, catalog) is entry else ''


BUILTIN_NAMES = {
    'org.luma.Files.desktop': 'Files',
    'org.luma.Terminal.desktop': 'Luma Terminal',
    'org.luma.Settings.desktop': 'System Settings',
    'org.luma.Notes.desktop': 'Luma Notes',
    'org.luma.ScreenText.desktop': 'Screen Text',
    'org.luma.ContextAssistant.desktop': 'Context Assistant',
    'org.luma.Continuity.desktop': 'Luma Transfer',
}


def application_label(desktop_id, name, translate):
    if translate and name and BUILTIN_NAMES.get(desktop_id) == name:
        return translate('BuiltinApplication', name)
    return name


def workspace_summaries(state, translate=None):
    """Count open root windows across displays. Only launch names are safe to show."""
    overview = state.get('overview') or {}
    if overview.get('scope') != 'workspace':
        return {}
    counts = {key: 0 for key in overview.get('workspaces', ())}
    labels = {key: Counter() for key in counts}
    windows = {w['id']: w for w in state.get('windows', ())
               if w.get('role') == 'application' and w.get('mapped') and w.get('workspace') in counts}
    for app in state.get('applications', ()):
        # A window-sourced application name can be a document or tab title.
        trusted = (app.get('identity_source') in ('session_launch', 'portal_launch')
                   and app.get('desktop_id') and app.get('name'))
        for root in app.get('root_window_ids', ()):
            window = windows.pop(root, None)
            if not window:
                continue
            key = window['workspace']
            counts[key] += 1
            # Windows on other desktops are naturally invisible. Do not name
            # minimized windows or those hidden on the current desktop.
            if (trusted and not window.get('minimized')
                    and (key != overview.get('active_workspace') or window.get('visible'))):
                labels[key][application_label(app['desktop_id'], app['name'], translate)] += 1
    return {key: dict(count=count, primary=max(labels[key], key=labels[key].get, default=''))
            for key, count in counts.items()}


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
