"""Choose a hosted suite after checking the full change, including both sides of renames."""
import json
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
    'scripts/luma-terminal.py', 'scripts/terminal_session.py', 'ui/foot/foot.ini',
    'scripts/bootstrap-vte-terminal.sh', 'scripts/terminal-package-cache.sh',
    'dependencies/terminal-vte-packages.txt', 'dependencies/terminal-vte-packages.sha256',
    'scripts/releasectl.py', 'scripts/release_archive.py', 'scripts/release_deb.py',
    'tests/test_devbox_install.py',
}


def devbox_check(event, ref, paths):
    if ref.startswith('refs/tags/'):
        return event == 'push' and publishable(ref.removeprefix('refs/tags/'))
    return event in ('pull_request', 'push') and any(
        path in DEVBOX_PATHS or path.startswith('dependencies/devbox-')
        or (path.startswith('.github/ci/') and 'devbox' in path) for path in paths)


# These drivers only serve cases in one PR group (or the mandatory smoke
# checks). Changes to shared fixtures and multi-group drivers still run full.
PR_PROBES = {
    'scripts/verify-agent-desktop.py': 'collaboration',
    'scripts/verify-chrome-text-roundtrip.py': 'input',
    'scripts/verify-chromium-paste-menu.py': 'input',
    'scripts/verify-codex-collaboration.py': 'collaboration',
    'scripts/verify-desktop-handoff.py': 'viewer',
    'scripts/verify-editor-paste.py': 'input',
    'scripts/verify-gtk3-runtime.py': 'apps',
    'scripts/verify-headless-remote.py': 'recovery',
    'scripts/verify-launch-token.py': 'apps',
    'scripts/verify-shell-frame.py': 'apps',
    'scripts/verify-viewer-tools.py': 'viewer',
}


DESKTOP_CHECKS = {
    'scripts/check-ci.sh',
    'scripts/check-desktop-release.sh',
    'scripts/check_changes.py',
    'scripts/check_source.py',
    'scripts/ci_desktop.py',
    'scripts/measure-latency.py',
    'scripts/measure-workflows.py',
    'scripts/preview_grid.py',
    'scripts/releasectl.py',
    'scripts/verify-desktop-startup.py',
    'scripts/verify-launch-proxy.py',
    'scripts/verify-preview-recovery.py',
    'scripts/verify-release-bundle.py',
    'scripts/verify-remote-input-integration.py',
    'scripts/verify-remote-release-bundle.py',
    'scripts/verify-transport.py',
    'scripts/verify-viewer-selection.py',
    'scripts/selection_fixture.py',
    'scripts/validation_apps.py',
    'scripts/validation_dock.py',
    'scripts/validation_protocols.py',
    'scripts/validation_remote.py',
    'scripts/verify-session-profile.py',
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


def pr_groups(path):
    """Map product changes to the interactions they exercise in the hosted desktop."""
    if path in PR_PROBES:
        return {PR_PROBES[path]}
    core = 'crates/luma-compositor/src/'
    if path.startswith(('scripts/agent', 'scripts/collaborat', 'skills/luma-desktop/',
                        'remote/collaboration', 'remote/assistance', 'remote/dashboard/',
                        'remote/browser_bridge', 'remote/annotations', 'tests/test_agent',
                        'tests/test_collaborat', 'tests/test_remote_collaboration')):
        return {'collaboration'}
    if path in ('remote/input_owner.py', 'remote/input_state.py'):
        return {'collaboration', 'input', 'viewer'}
    if path in ('remote/gateway.py', 'remote/transport.py', 'remote/rfb_capture.py',
                'remote/headless_capture.c', 'scripts/remote_exporter.py'):
        return {'viewer', 'recovery'}
    if path in ('remote/wheel-input.js', 'remote/video.js', 'remote/canvas-damage.js',
                'remote/touchpad.js', 'remote/touchpad-pointer.js'):
        return {'display'}
    if path.startswith(('remote/clipboard', 'remote/quick-clipboard', 'remote/text-input')):
        return {'viewer', 'input'}
    if path.startswith(('remote/', 'scripts/remote_', 'tests/remote-', 'tests/test_remote_')):
        return {'viewer'}
    if path.startswith(core + 'backend') or path in (core + 'state.rs', core + 'main.rs'):
        return {'apps', 'display', 'input', 'recovery'}
    if path.startswith((core + 'render', core + 'scrolling', core + 'pointer_focus',
                        'scripts/wallpaper', 'shell/Wallpaper', 'ui/Luma/Wallpaper')):
        return {'display'}
    if path.startswith((core + 'clipboard', core + 'remote_clipboard', core + 'protected_paste',
                        core + 'remote_text_input', core + 'ime_gate', core + 'state/input_popup_wire',
                        'ime/', 'scripts/fcitx_', 'scripts/launch-ime', 'scripts/stock_ime',
                        'scripts/keyboard_profile')):
        return {'input'}
    if path.startswith((core + 'remote_', core + 'session_lock', 'session-lock/', 'scripts/session_')):
        return {'collaboration', 'viewer', 'input', 'recovery'}
    if path.startswith(('shell/note', 'shell/Note', 'ui/Luma/TextCommands', 'shell/Clipboard')):
        return {'input'}
    if path.startswith(('shell/', 'scripts/application_', 'scripts/launcher_', 'scripts/gtk3_')):
        return {'apps'}
    if application_change(path):
        return {'apps', 'input', 'display'}
    return set()


def select(event, ref, paths, forced=False):
    # A new/rewritten branch, manual run, schedule or tag needs the full baseline.
    if forced or not paths or event not in ('pull_request', 'push') or ref.startswith('refs/tags/'):
        return 'full'
    if all(map(documentation, paths)):
        return 'docs'
    if devbox_check(event, ref, paths):
        return 'full'
    if any(p.startswith(('.github/', 'harness/')) or p in DESKTOP_CHECKS for p in paths):
        return 'full'
    if event == 'pull_request':
        if any(p.startswith(('dependencies/smithay/', 'dependencies/qt-wayland/', 'protocols/'))
               or p in {'luma', 'scripts/run-session.py', 'scripts/run-session.sh'} for p in paths):
            return 'full'
        groups = set()
        for path in paths:
            groups.update(pr_groups(path))
        return '+'.join(['pr', *sorted(groups)])
    if any(p in PR_PROBES or application_change(p) for p in paths):
        return 'full'
    return 'smoke'


if __name__ == '__main__':
    changes = subprocess.check_output(['git', 'diff', '--name-only', '--no-renames', '-z', sys.argv[1], 'HEAD'])
    paths = [os.fsdecode(name) for name in changes.split(b'\0') if name]
    suite = select(os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'], paths,
                   os.environ.get('FORCED') == 'true')
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print(f'suite={suite}', file=output)
        if suite != 'docs':
            desktop = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'scripts/ci_desktop.py'))
            print('stages=' + json.dumps(desktop['stages'](suite)), file=output)
        if devbox_check(os.environ['GITHUB_EVENT_NAME'], os.environ['GITHUB_REF'], paths):
            print('devbox=true', file=output)
    print(f'Checked {len(paths)} paths. Selected {suite}.')
