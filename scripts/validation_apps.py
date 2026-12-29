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


@contextmanager
def desktop(base, *, scale=1, x11=False, ime=False, cpus=None, extra_env=None):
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
                run, home, None, demo=False, extra_args=flags, extra_env=extra_env))
        finally:
            if cpus is not None:
                os.sched_setaffinity(0, previous)
        with (ControlClient(live['runtime']) as control, sync_playwright() as driver,
              headless_viewer(driver, 'chromium', (1360, 934), scale) as (page, _)):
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
