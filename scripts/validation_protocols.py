"""Locate one set of Wayland XMLs for native verification clients."""
import tomllib

# The Qt SDK and upstream wayland-protocols use different paths.
PROTOCOLS = {
    'xdg-shell': ('xdg-shell/xdg-shell.xml', 'stable/xdg-shell/xdg-shell.xml'),
    'xdg-activation': ('xdg-activation/xdg-activation-v1.xml', 'staging/xdg-activation/xdg-activation-v1.xml'),
    'primary-selection': ('wp-primary-selection/wp-primary-selection-unstable-v1.xml',
                          'unstable/primary-selection/primary-selection-unstable-v1.xml'),
    'text-input': ('text-input/v3/text-input-unstable-v3.xml', 'unstable/text-input/text-input-unstable-v3.xml'),
}


def client_protocols(root, *names):
    sdk = root/'.local/qt-sdk/share/qt6/wayland/protocols'
    if sdk.is_dir():
        return {name: sdk/PROTOCOLS[name][0] for name in names}

    # CI and worktree previews build the compositor but omit the Qt SDK.
    # Use the exact dependency already fetched for that build, even if a
    # shared Cargo cache also contains other versions.
    with (root/'Cargo.lock').open('rb') as stream:
        packages = tomllib.load(stream)['package']
    version, = (p['version'] for p in packages if p['name'] == 'wayland-protocols')
    registry = root/'.local/cargo/registry/src'
    for upstream in sorted(registry.glob(f'*/wayland-protocols-{version}/protocols')):
        paths = {name: upstream/PROTOCOLS[name][1] for name in names}
        if all(path.is_file() for path in paths.values()):
            return paths
    raise FileNotFoundError(f'Build the compositor first to install wayland-protocols {version} XMLs')
