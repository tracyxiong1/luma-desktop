"""Start the release desktop on an independent headless output and verify a rendered Shell."""
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import wait

ROOT = Path(__file__).resolve().parents[1]
headless = runpy.run_path(str(ROOT / 'scripts/verify-headless.py'))
with tempfile.TemporaryDirectory(dir=ROOT / '.local/verification') as work:
    base = Path(work)
    home, run = base / 'home', base / 'live'
    home.mkdir(mode=0o700)
    with headless['SESSION']['launch'](run, home, None, extra_args=[
            '--headless', '--profile', 'release']) as (process, session):
        with ControlClient(session['runtime']) as control:
            wait(lambda: headless['visible'](control, 'org.luma.Probe'), 'Notes window')
            wait(lambda: any(w['pid'] == session['shell_pid'] and w['shell_panel'] == 'dock'
                             and w['mapped'] and w['buffer']
                             for w in control.state()['state']['windows']), 'Shell Dock')
            headless['check_backend'](run, session, control)
            assert session['remote_input_source'] is None
    assert process.returncode == 0
print('Release compositor, Shell Dock and Notes rendered and shut down cleanly.')
