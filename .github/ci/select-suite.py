"""Choose a hosted suite after checking the full change, including both sides of renames."""
import os
from pathlib import Path, PurePosixPath
import runpy
import subprocess
import sys


publishable = runpy.run_path(str(Path(__file__).resolve().parents[2]/'scripts/release_channels.py'))['publishable']


DEVBOX_PATHS = {
    '.github/ci/select-suite.py', 'harness/cli.py', 'scripts/release.py', 'scripts/release_channels.py',
    'tests/test_release_channels.py',
    '.github/workflows/ci.yml', '.github/workflows/publish-devbox.yml',
    '.github/ci/build-release.sh', '.github/ci/build-qt.sh', '.github/ci/prepare-debs.py',
    'scripts/install-devbox.sh', 'scripts/devbox_launcher.py', 'scripts/package_devbox.py',
    'scripts/releasectl.py', 'scripts/release_archive.py', 'scripts/release_deb.py',
    'tests/test_devbox_install.py',
}


def devbox_check(event, ref, paths):
    if ref.startswith('refs/tags/'):
        return event == 'push' and publishable(ref.removeprefix('refs/tags/'))
    return event in ('pull_request', 'push') and any(
        path in DEVBOX_PATHS or path.startswith('dependencies/devbox-')
        or (path.startswith('.github/ci/') and 'devbox' in path) for path in paths)


DESKTOP_CHECKS = {
    'scripts/check-ci.sh',
    'scripts/check-desktop-release.sh',
    'scripts/check_changes.py',
    'scripts/check_source.py',
    'scripts/ci_desktop.py',
    'scripts/releasectl.py',
    'scripts/verify-agent-desktop.py',
    'scripts/verify-codex-collaboration.py',
    'scripts/verify-desktop-handoff.py',
    'scripts/verify-desktop-startup.py',
    'scripts/verify-headless-remote.py',
    'scripts/verify-launch-proxy.py',
    'scripts/verify-release-bundle.py',
    'scripts/verify-remote-input-integration.py',
    'scripts/verify-remote-release-bundle.py',
    'scripts/verify-transport.py',
    'scripts/verify-viewer-selection.py',
    'scripts/verify-viewer-tools.py',
    'scripts/selection_fixture.py',
    'scripts/validation_apps.py',
    'scripts/validation_dock.py',
    'scripts/validation_protocols.py',
    'scripts/validation_remote.py',
    'scripts/verify-session-profile.py',
    'scripts/verify-chrome-text-roundtrip.py',
    'scripts/verify-chromium-paste-menu.py',
    'scripts/verify-editor-paste.py',
    'scripts/verify-gtk3-runtime.py',
    'scripts/verify-launch-token.py',
    'scripts/verify-shell-frame.py',
    'tests/clients/dbus_launcher_probe.py',
    'tests/clients/launch_token_probe.c',
    'tests/clients/selection_protocol.c',
}

# Select the suite for the code under test as well as for the driver. A
# Rust module can have both a file (ime_gate.rs) and a directory of children.
APPLICATION_MODULES = {
    'applications', 'content_input', 'dock_keyboard', 'focus', 'gtk_shell', 'handlers',
    'ime_gate', 'input', 'keyboard_layout', 'launch_intents', 'modal', 'pointer_focus',
    'protected_paste', 'remote_input', 'remote_seat', 'remote_seat_events', 'remote_text_input', 'render',
    'scrolling', 'shell_input', 'switcher', 'switcher_input', 'window_owners', 'x11_layout', 'x11_startup_notifications',
    'xdg_activation', 'xwayland',
}
APPLICATION_PATHS = {
    'crates/luma-compositor/src/render/backdrop_blur.frag',
    'remote/input_owner.py', 'remote/input_state.py', 'remote/rfb_capture.py', 'remote/transport.py',
    'remote/text-input.js', 'remote/viewer.js', 'remote/wheel-input.js',
    'scripts/gtk3_runtime.py', 'scripts/keyboard_profile.py', 'scripts/launch-ime.py',
    'scripts/launcher_pinyin.py', 'scripts/native_window_owners.py', 'scripts/restore-x11-ime.py',
    'scripts/run-session.py', 'scripts/run-session.sh', 'scripts/stock_ime_runtime.py',
    'scripts/xwayland_supervision.py', 'shell/catalog_search.py', 'shell/launch_actions.py',
    'shell/launch_owners.py', 'shell/main.py', 'shell/Shell.qml', 'shell/switcher_actions.py',
    'scripts/wallpaper.py', 'shell/WallpaperWindow.qml', 'ui/Luma/WallpaperImage.qml',
}


def application_change(path):
    prefix = 'crates/luma-compositor/src/'
    if path.startswith(prefix) and path.endswith('.rs'):
        module = path[len(prefix):-3]
        return (module.split('/', 1)[0] in APPLICATION_MODULES
                or module.startswith(('clipboard_', 'remote_clipboard', 'state/input_popup_wire')))
    return (path in APPLICATION_PATHS or path.startswith(('ime/', 'scripts/application_', 'scripts/fcitx_',
                                                         'dependencies/smithay/', 'dependencies/qt-wayland/')))


def documentation(path):
    return (path in {'README.md', 'README.zh-CN.md', 'CHANGELOG.md', 'CONTRIBUTING.md', 'SECURITY.md'}
            or (path.startswith('docs/') and PurePosixPath(path).suffix == '.md'))


def select(event, ref, paths, forced=False):
    # A new/rewritten branch, manual run, schedule or tag needs the full baseline.
    if forced or not paths or event not in ('pull_request', 'push') or ref.startswith('refs/tags/'):
        return 'full'
    if all(map(documentation, paths)):
        return 'docs'
    if devbox_check(event, ref, paths):
        return 'full'
    if any(p.startswith('.github/') or p in DESKTOP_CHECKS or application_change(p) for p in paths):
        return 'full'
    return 'smoke'


if __name__ == '__main__':
    changes = subprocess.check_output(['git', 'diff', '--name-only', '--no-renames', '-z', sys.argv[1], 'HEAD'])
    paths = [os.fsdecode(name) for name in changes.split(b'\0') if name]
    suite = select(os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'], paths,
                   os.environ.get('FORCED') == 'true')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'suite={suite}', file=output)
        if devbox_check(os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'], paths):
            print('devbox=true', file=output)
    print(f'Checked {len(paths)} paths. Selected {suite}.')
