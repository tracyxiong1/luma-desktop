"""The only Settings pages reachable via a Shell desktop action."""

SETTINGS_ID = 'org.luma.Settings.desktop'
SHORTCUTS = {
    'OpenSearch': ('File Search', 'search'),
    'OpenDisplays': ('Displays', 'displays'),
}


def desktop_actions(command):
    return [(key, title, [*command, '--section=' + section]) for key, (title, section) in SHORTCUTS.items()]


def startup_section(arguments):
    return next((section for _, section in SHORTCUTS.values() if arguments == ['--section=' + section]), None)


def take_shortcuts(catalog):
    """Reserve the fixed page actions for their dedicated controls only.

    Mutate the Shell's fresh snapshot before any Launcher or Dock model sees
    it. Leave the worker's catalog, ordinary actions and other apps intact.
    """
    entry = next((row for row in catalog if row['desktop_id'] == SETTINGS_ID), None)
    if not entry or 'actions' not in entry:
        return {}
    shortcuts, ordinary = {}, []
    for action in entry['actions']:
        key = action['desktop_action']
        if key not in SHORTCUTS:
            ordinary.append(action)
        elif not entry.get('launch_blocked') and not action.get('launch_blocked'):
            shortcuts[key] = action['entry_fingerprint']
    if ordinary:
        entry['actions'] = ordinary
    else:
        entry.pop('actions')
    return shortcuts
