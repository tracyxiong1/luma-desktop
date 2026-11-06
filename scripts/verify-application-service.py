#!/usr/bin/env python3
"""Real application-service sockets/processes without a graphical session."""
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import traceback

from application_model import SessionApplications, install_fixture_entry
from application_service import ApplicationService, MAX_OUTPUT
from desktop_catalog import DesktopEntry
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f'application-service-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'scripts/application_service.py', ROOT/'scripts/application_process.py', ROOT/'scripts/application_model.py', ROOT/'scripts/desktop_catalog.py', ROOT/'tests/clients/application_process_tree.py']
    result = dict(scope='real service sockets and owned child processes while no compositor socket is available', checks=[],
                  source_sha256={str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in sources})
    stop = threading.Event()
    service = worker = None
    launched = []
    failures = []
    try:
        with tempfile.TemporaryDirectory(prefix='luma-application-service-') as temporary:
            runtime = Path(temporary)
            token = secrets.token_hex(16)
            (runtime/'control.token').write_text(token)
            environment = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), XDG_DATA_HOME=str(run/'data'),
                               XDG_DATA_DIRS=str(run/'empty-system-data'), XDG_CURRENT_DESKTOP='Luma')
            model = SessionApplications(environment=environment)
            service = ApplicationService(model, runtime, run, environment)
            service.catalog = {str(index):DesktopEntry('a'*240+str(index)+'.desktop', Path('/tmp/test.desktop'),
                '字'*256, '字'*512, '', '/bin/true', '', (), '') for index in range(512)}
            service.catalog_errors = [{'desktop_id':'a'*245+'.desktop', 'error':'x'*256} for _ in range(32)]
            snapshot = service.snapshot()
            encoded = (json.dumps(dict(event='snapshot', epoch=service.epoch, revision=1, state=snapshot), ensure_ascii=False)+'\n').encode()
            assert len(encoded) < MAX_OUTPUT-4096 and len(snapshot['catalog']) < 512 and len(snapshot['catalog_errors'])==33
            result['checks'].append(dict(name='maximum localized metadata plus error diagnostics fits the full wire envelope and explicitly reports truncated results', passed=True, bytes=len(encoded), entries=len(snapshot['catalog'])))
            def serve():
                try:
                    service.serve(stop)
                except Exception:
                    failures.append(traceback.format_exc())
            worker = threading.Thread(target=serve, name='application-service-verification')
            worker.start()
            wait(lambda:(runtime/'applications.sock').exists(), 'application socket')
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(2)
                peer.connect(str(runtime/'applications.sock'))
                reader = peer.makefile('rb')
                peer.sendall((json.dumps(dict(command='hello', id=1, version=1, token=token))+'\n').encode())
                while True:
                    hello = json.loads(reader.readline())
                    if hello['event']=='reply': break
                assert hello['status']=='accepted'
                epoch = hello['epoch']
                requests = [dict(command='refresh', id=number, epoch=epoch) for number in range(100, 140)]
                peer.sendall(b''.join((json.dumps(request)+'\n').encode() for request in requests))
                replies = set()
                while len(replies) < len(requests):
                    response = json.loads(reader.readline())
                    if response['event']=='reply':
                        assert response['status']=='accepted'; replies.add(response['id'])
                assert replies == set(range(100, 140))
                result['checks'].append(dict(name='40 complete requests sent in one write all receive replies without an extra wake-up byte', passed=True))
                sequence = 200
                def request(command, **values):
                    nonlocal sequence
                    sequence += 1
                    peer.sendall((json.dumps(dict(command=command, id=sequence, epoch=epoch, **values))+'\n').encode())
                    while True:
                        response = json.loads(reader.readline())
                        if response.get('event')=='reply' and response.get('id')==sequence:
                            return response
                install_fixture_entry(run/'data', 'org.luma.Sleep.desktop', 'Lifetime Probe', ['/bin/sleep', '30'], visible=True)
                assert request('launch', desktop_id='org.luma.Sleep.desktop')['status']=='accepted'
                state = lambda:json.loads((run/'application-service-state.json').read_text())
                item = wait(lambda:next(iter(state()['launches']), None), 'actual launched process')
                launched.append(item['pid'])
                assert item['pid'] and Path('/proc',str(item['pid'])).exists()
                instance = item['instance']
                assert request('launch', desktop_id='org.luma.Sleep.desktop')['instance']==instance
                wait(lambda:state()['launches'][0]['state']=='running_no_window', 'live no-window process state')
                result['checks'].append(dict(name='repeated launch requests keep one directly owned process while window control is unavailable', passed=True))
                tree_path = run/'process-tree.json'
                install_fixture_entry(run/'data', 'org.luma.ProcessTree.desktop', 'Process Tree',
                    ['/usr/bin/python3', str(ROOT/'tests/clients/application_process_tree.py'), str(tree_path)], visible=True)
                assert request('launch', desktop_id='org.luma.ProcessTree.desktop')['status']=='accepted'
                wait(tree_path.exists, 'same-group descendant')
                tree = json.loads(tree_path.read_text())
                launched.extend([tree['leader'], tree['child']])
                wait(lambda:not Path('/proc', str(tree['leader'])).exists() and not Path('/proc', str(tree['child'])).exists(),
                     'exited leader and TERM-resistant child are reaped or gone', 5)
                result['checks'].append(dict(name='an exited direct leader retains its PID until its TERM-resistant same-group descendant is killed; retry/history cannot abandon the group', passed=True, pids=tree))
                reader.close()
            for invalid in [dict(command='hello', id=1, version=1, token='错误'), dict(command='hello', id=1, version=1, token=[]), [], {'id':True}]:
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(2);peer.connect(str(runtime/'applications.sock'))
                    peer.sendall((json.dumps(invalid)+'\n').encode()); assert peer.recv(1)==b''
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(2); peer.connect(str(runtime/'applications.sock'))
                peer.sendall(b'['*2000+b'0'+b']'*2000+b'\n')
                assert peer.recv(1)==b''
            assert worker.is_alive() and not failures and Path('/proc',str(launched[0])).exists()
            result['checks'].append(dict(name='malformed, non-ASCII and excessively nested authentication requests only close their own connection and preserve the live launched application', passed=True))
            stop.set(); worker.join(timeout=7)
            assert not worker.is_alive() and not failures
            result['cleanup'] = not (runtime/'applications.sock').exists() and all(not Path('/proc',str(pid)).exists() for pid in launched)
            assert result['cleanup']
            result['checks'].append(dict(name='stopping the service reaps its owned live process and removes only its private socket', passed=True))
            result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        stop.set()
        if worker:
            worker.join(timeout=7)
        result['worker_failures'] = failures
        result['launched_pids'] = launched
        result['sources_unchanged'] = all(hashlib.sha256(path.read_bytes()).hexdigest()==result['source_sha256'][str(path.relative_to(ROOT))] for path in sources)
        result['passed'] = result.get('passed', False) and result['sources_unchanged']
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(json.dumps({key:result.get(key) for key in ['passed','checks','error','cleanup','worker_failures']}, indent=2))
        print(run)
    if not result['passed']:
        raise SystemExit(result['error'])


if __name__=='__main__':
    main()
