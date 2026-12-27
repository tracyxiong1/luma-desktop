"""Launch validation clients through the ordinary Shell and application worker."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess

from application_model import install_fixture_entry, process_start
from validation import wait
from validation_shell_supervision import presented_shell

ROOT=Path(__file__).resolve().parents[1]


def build_fixture(build):
    build.mkdir(parents=True, exist_ok=True, mode=0o700)
    scanner = ROOT/'.local/sysroot/usr/bin/wayland-scanner'
    sdk = ROOT/'.local/qt-sdk/share/qt6/wayland/protocols'
    protocols = {
        'xdg-shell': sdk/'xdg-shell/xdg-shell.xml',
        'xdg-dialog': sdk/'xdg-dialog/xdg-dialog-v1.xml',
        'xdg-foreign': ROOT/'protocols/xdg-foreign-unstable-v2.xml',
        'fractional-scale': sdk/'fractional-scale/fractional-scale-v1.xml',
        'viewporter': sdk/'viewporter/viewporter.xml',
    }
    for name, protocol in protocols.items():
        for mode, suffix in [('client-header', '-client.h'), ('private-code', '.c')]:
            subprocess.run([str(scanner), mode, str(protocol), str(build/(name+suffix))], check=True)
    binary = build/'modal-protocol'
    subprocess.run(['cc', '-std=c11', '-O2', '-Wall', '-Wextra', '-Werror',
                    '-I'+str(ROOT/'.local/sysroot/usr/include'), '-I'+str(build),
                    str(ROOT/'tests/clients/modal_protocol.c'),
                    *(str(build/(name+'.c')) for name in protocols),
                    '-l:libwayland-client.so.0', '-o', str(binary)], check=True)
    return binary, {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in protocols.values()}


class LaunchedFixture:
    def __init__(self,run,launch,fifo):
        self.run,self.launch,self.pid=run,launch,launch['pid']
        self.fifo = fifo
        assert process_start(self.pid)==launch['start_ticks']
        self.pidfd=os.pidfd_open(self.pid)
        def opened():
            try:return (os.open(fifo,os.O_WRONLY|os.O_NONBLOCK),)
            except OSError:return None
        descriptor=wait(opened,'worker-launched fixture stdin ready')[0]
        self.stdin=os.fdopen(descriptor,'wb',buffering=0)

    def status(self):
        state=json.loads((self.run/'application-service-state.json').read_text())
        return next(item for item in state['launches']if item['instance']==self.launch['instance'])

    def poll(self):
        return self.status()['exit_code']

    def wait(self,timeout=10):
        found=wait(lambda:((code,)if(code:=self.poll())is not None else None),'worker observes original fixture exit',timeout)
        return found[0]

    def terminate(self):
        try:signal.pidfd_send_signal(self.pidfd,signal.SIGTERM)
        except ProcessLookupError:pass

    def close(self):
        self.stdin.close()
        os.close(self.pidfd)
        self.fifo.unlink(missing_ok=True)

    def wait_for_claims(self,control):
        def claimed():
            current=control.state()['state']
            windows=[w for w in current['windows']if w['pid']==self.pid and w['mapped']and w['role']=='application']
            groups=[a for a in current['applications']if a['desktop_id']==self.launch['desktop_id']and a['instance']==self.launch['instance']and a['identity_source']=='session_launch']
            return groups[0]if windows and len(groups)==1 and all(w['application']==groups[0]['id']for w in windows)else None
        return wait(claimed,'actual worker claims all original fixture windows')


def hover_launcher(control, run, send, evidence):
    """Recheck the presented Dock after host focus and each pointer move."""
    previous = None

    def hovered():
        nonlocal previous
        shown = presented_shell(control, run)
        if not shown:
            previous = None
            return False
        _, panels, shell, _ = shown
        dock, ui = panels['dock'], shell['switcher_ui']
        button = ui.get('buttons', {}).get('launcher')
        if (not button or not button['visible'] or not button['enabled'] or ui['active']
                or dock.get('layout_pending')
                or (ui['dock_width'], ui['dock_height']) != (dock['width'], dock['height'])):
            previous = None
            return False
        scale = shell['state']['outputs'][0]['scale']
        point = tuple(round((dock[k] - dock['geometry_offset'][k] + button[k] + button[size] / 2) * scale)
                      for k, size in (('x', 'width'), ('y', 'height')))
        target = (dock['id'], dock['x'], dock['y'], button, point)
        evidence.update(window=dock['id'], dock_x=dock['x'], dock_y=dock['y'],
                        launcher=button, point=point, hovered=ui['launcher_hovered'])
        if previous != target:
            previous = target
            send('mousemove', *point)
            return False
        return ui['launcher_hovered'] and control.request('metrics')['pointer_window'] == dock['id']

    wait(hovered, 'the pointer enters the Launcher on the settled Dock')


def launch_fifo_fixture(control, session, run, send_input, *, desktop_id, name, argv, app_ids,
                        environment=None, data_home=None, open_launcher=None):
    fifo=run/(desktop_id+'.stdin')
    os.mkfifo(fifo,0o600)
    command=['/usr/bin/env',*[key+'='+str(value)for key,value in(environment or{}).items()],
        '/usr/bin/python3',str(ROOT/'tests/clients/stdin_fixture.py'),str(fifo),*map(str,argv)]
    install_fixture_entry(data_home or run/'data',desktop_id,name,command,visible=True,app_ids=app_ids)
    def diagnostic():
        path=run/'shell-state.json'
        return json.loads(path.read_text())if path.exists()else{}
    if open_launcher is None:
        if session.get('remote') is None:
            send_input('windowfocus', '--sync', session['host_window'])
            wait(lambda: control.request('metrics')['native_host_keys']['focused'], 'actual native host focus')
        hover_launcher(control, run, send_input, {})
        send_input('click', 1)
    else:
        open_launcher()
    wait(lambda: diagnostic().get('switcher_ui', {}).get('catalog_popup_native_focused'),
         'actual Launcher receives native focus')
    send_input('key','ctrl+a');send_input('type','--clearmodifiers',name)

    def fixture_selected():
        state = diagnostic()
        matches = state.get('filtered_catalog', [])
        ui = state.get('switcher_ui', {})
        actions = ui.get('catalog_actions', {})
        result = actions.get('result') or {}
        # A fixture can replace the original application's entry under the
        # same desktop ID. Wait for the new name and the active search view.
        return (state.get('catalog_query') == name and len(matches) == 1
                and matches[0]['desktop_id'] == desktop_id and matches[0]['name'] == name
                and ui.get('catalog_popup_native_focused') and actions.get('search_focused')
                and actions.get('result_desktop_id') == desktop_id
                and result.get('visible') and result.get('enabled'))

    wait(fixture_selected, 'the new fixture is the active Launcher search result')
    send_input('key','Return')
    def launched():
        current=json.loads((run/'application-service-state.json').read_text())
        return next((entry for entry in current['launches']if entry['desktop_id']==desktop_id and entry.get('pid')and entry['state']=='running'),None)
    launch=wait(launched,'actual application worker launches fixture')
    fixture=LaunchedFixture(run,launch,fifo)
    fixture.wait_for_claims(control)
    return fixture
