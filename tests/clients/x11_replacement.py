"""Real X11 setup window and a separate test-only session entry for delaying its final bind."""
import os
from pathlib import Path
import runpy
import sys
import time

SCRIPTS = Path(__file__).resolve().parents[2]/'scripts'
sys.path.insert(0, str(SCRIPTS))

from validation import wait
from x11_test_client import X11Windows


def session(gate):
    from application_service import ApplicationService

    request = ApplicationService.worker_request

    def gated(self, command, **values):
        if command == 'worker_bind_window' and 'owner_binding' in values and (gate/'arm').exists():
            (gate/'arm').unlink()
            (gate/values['window']).touch()
            wait((gate/'release').exists, 'test released the final window binding', 6)
        return request(self, command, **values)

    ApplicationService.worker_request = gated
    sys.argv = [str(SCRIPTS/'run-session.py'), *sys.argv[3:]]
    runpy.run_path(sys.argv[0], run_name='__main__')


def client(late):
    x11 = X11Windows(os.environ['DISPLAY'], os.environ['XAUTHORITY'])
    try:
        setup = x11.create('Setup')
        x11.x.XSelectInput(x11.display, setup, 1 << 3)  # ButtonReleaseMask
        x11.map(setup)
        wait(lambda: any(e.type == 5 and not e.key.send_event and e.key.window == setup for e in x11.events()),
             'real pointer release in setup', 25)
        x11.destroy(setup)
        if late:
            # No candidate during the original click's one-second lifetime.
            time.sleep(1.1)
        editor = x11.create('Editor')
        x11.map(editor)
        while True:
            if x11.keys(editor, 'x'):
                (Path(os.environ['LUMA_APPLICATION_STATE_DIR'])/'typed').touch()
            time.sleep(.01)
    finally:
        x11.close()


if __name__ == '__main__':
    if sys.argv[1] == 'session':
        session(Path(sys.argv[2]))
    elif sys.argv[1] == 'client':
        client(sys.argv[2] == 'late')
