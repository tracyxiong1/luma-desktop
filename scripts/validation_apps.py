"""Real desktop input for disposable application checks."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import runpy
import shutil

from playwright.sync_api import sync_playwright

from application_model import install_fixture_entry
from control_client import ControlClient
from validation import wait
from validation_remote import ViewerInput, headless_viewer


ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
CODE_APP_IDS = ('code', 'com.microsoft.VSCode')


@contextmanager
def desktop(base, *, scale=1, x11=False, ime=False, cpus=None, extra_env=None, launcher=None, mac_keys=False):
    if not __debug__:
        raise RuntimeError('Application checks require assertions')
    home, run = base/'home', base/'session'
    home.mkdir(mode=0o700)
    flags = ['--direct-desktop', '--profile', 'release']
    if x11:
        flags.append('--with-xwayland')
    if ime:
        flags.append('--with-ime')
        if x11:
            flags.append('--with-x11-ime')
    with ExitStack() as stack:
        # Only the desktop and its children inherit the CPU limit. Restore
        # the driver even if the session fails before opening its socket.
        previous = os.sched_getaffinity(0)
        try:
            if cpus is not None:
                os.sched_setaffinity(0, cpus)
            process, live = stack.enter_context(SESSION['launch'](
                run, home, None, demo=False, extra_args=flags, extra_env=extra_env, launcher=launcher))
        finally:
            if cpus is not None:
                os.sched_setaffinity(0, previous)
        with (ControlClient(live['runtime']) as control, sync_playwright() as driver,
              headless_viewer(driver, 'chromium', (1360, 934), scale) as (page, _)):
            if mac_keys:
                # Exercise the viewer's Mac branch. Host interception and a
                # physical Mac keyboard still need a separate device check.
                page.add_init_script("Object.defineProperty(navigator, 'platform', {value: 'MacIntel'})")
            try:
                page.goto((run/'remote-url').read_text().strip())
            except Exception:
                raise RuntimeError('Could not open the private desktop viewer') from None
            page.locator('body[data-state=connected]').wait_for(timeout=25000)
            desk = SESSION['Desktop'](run, live, control, ViewerInput(page))
            wait(lambda: desk.state()['outputs'][0]['scale'] == scale, 'requested output scale')
            yield desk, page
    assert process.returncode == 0, 'Unclean desktop shutdown'


def executable(name):
    binary = shutil.which(name)
    if not binary:
        raise FileNotFoundError(name)
    return str(Path(binary).absolute())


def code_command(base, doc, binary=None):
    # Run Code directly with a private profile, without the CLI wrapper.
    binary = binary or executable(os.getenv('LUMA_TEST_CODE', '/usr/share/code/code'))
    user = base/'user'
    (user/'User').mkdir(parents=True)
    (user/'User/settings.json').write_text(json.dumps({
        'telemetry.telemetryLevel': 'off', 'update.mode': 'none',
        'workbench.startupEditor': 'none', 'workbench.tips.enabled': False,
        'extensions.autoCheckUpdates': False, 'extensions.autoUpdate': False,
    }))
    return [binary, '--ozone-platform=wayland', '--disable-gpu', '--disable-extensions',
            '--skip-welcome', '--skip-release-notes', '--user-data-dir', user,
            '--extensions-dir', base/'extensions', doc]


def launch(desk, command):
    # The org.luma namespace inherits the internal Shell environment. These
    # fixtures must exercise the normal third-party environment policy.
    entry = 'org.example.AppTest.desktop'
    install_fixture_entry(desk.run/'data', entry, 'Local application test', command, visible=True)
    desk.request_app(entry)


def foreground(desk, match=lambda w: True):
    return next((w for w in desk.state()['windows'] if w['role'] == 'application'
                 and w['mapped'] and w['visible'] and w['buffer'] and w['active'] and match(w)), None)


def saved(path, value):
    # Some editors append one final newline on save. Never strip other content.
    try:
        data = path.read_bytes()
        return data == value.encode() or (not value.endswith('\n') and data == (value + '\n').encode())
    except FileNotFoundError:
        return False


def readback_result(path, before, expected):
    """Classify a failed synthetic save without exposing bytes or lengths."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return 'missing'
    if data == before:
        return 'unchanged'
    text = data.rstrip(b'\r\n')
    want = expected.encode().rstrip(b'\r\n')
    if not text:
        return 'blank'
    if text == want:
        return 'matched' if data == expected.encode() else 'line-ending'
    if before.rstrip(b'\r\n') in text:
        return 'residual'
    if text in want:
        return 'partial'
    if want in text:
        return 'extra'
    return 'changed'


def save_edit(desk, doc, value, stage, operation, *, modified=None, timeout=6):
    """Require a new, byte-exact save and, where observable, a dirty-to-clean transition."""
    assert not saved(doc, value), 'a previous save could mask a missed paste or key'
    before = doc.read_bytes()
    step = 'modified'
    try:
        if modified is not None:
            wait(lambda: modified(True), 'Editor received the edit')
        step = 'readback'
        desk.send('key', 'ctrl+s')
        wait(lambda: saved(doc, value), 'exact contents in the original file', timeout)
        if modified is not None:
            # The file can change before the editor has finished saving.
            # Do not reuse its dirty indicator on the following edit.
            step = 'clean'
            wait(lambda: modified(False), 'Editor finished saving the edit')
    except AssertionError:
        print('CI_EDITOR_SAVE', stage, operation, step, readback_result(doc, before, value), flush=True)
        raise


def startup_result(run, desktop_id):
    """Classify a failed launch without disclosing arguments, titles, paths or raw logs."""
    try:
        state = json.loads((run/'application-service-state.json').read_text())
        launches = [item for item in state['launches'] if item['desktop_id'] == desktop_id]
        if len(launches) != 1:
            return 'unconfirmed'
        item, = launches
        if item.get('window_ids'):
            return 'other-window'
        logs = [path for path in (run/'applications').glob('*/output.log')
                if path.parent.name == item.get('instance') and not path.parent.is_symlink()
                and path.is_file() and not path.is_symlink()]
        if len(logs) == 1:
            with logs[0].open('rb') as stream:
                output = stream.read(16384)
            for pattern, reason in ((b'SUID sandbox helper binary', 'sandbox-helper'),
                                    (b'No usable sandbox', 'sandbox-unavailable'),
                                    (b'Failed to move to new namespace', 'namespace'),
                                    (b'Failed to fully launch dbus-proxy', 'nested-sandbox'),
                                    (b'error while loading shared libraries', 'library'),
                                    (b'Failed to connect to Wayland display', 'display'),
                                    (b'Unable to find default local file monitor type', 'file-monitor'),
                                    (b'ENAMETOOLONG', 'path-length')):
                if pattern in output:
                    return reason
        return 'exited' if item.get('exit_code') is not None else 'no-window'
    except (OSError, KeyError, TypeError, ValueError):
        return 'unconfirmed'
