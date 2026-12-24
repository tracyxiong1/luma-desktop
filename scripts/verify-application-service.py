#!/usr/bin/env python3
"""Real no-core rejection, exec-gate pipes and non-reaping process lifecycle.

This does not simulate compositor acceptance or claim GUI/first-map coverage.
"""
import hashlib
import json
import os
from pathlib import Path
import secrets
import select
import socket
import subprocess
import tempfile
import threading
import time
import traceback

from application_model import SessionApplications, install_fixture_entry, process_start
from application_process import OwnedApplicationProcess
from application_service import ApplicationService, MAX_OUTPUT
from desktop_catalog import DesktopEntry, EntryError
from validation import wait

ROOT = Path(__file__).resolve().parents[1]


def main():
    run = ROOT/'.local/verification'/f'application-service-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    run.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'scripts'/name for name in ('native_window_owners.py', 'application_service.py',
        'application_process.py', 'application_exec_gate.py', 'application_content.py', 'application_journal.py', 'application_model.py', 'desktop_catalog.py')],
        ROOT/'tests/clients/application_process_tree.py']
    result = dict(scope='real private application socket without a compositor; real exec-gate pipes and owned processes; no GUI or accepted-Core-claim assertion',
                  checks=[], source_sha256={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})
    stop = threading.Event()
    worker = None
    failures, owned, descriptors = [], [], []
    try:
        with tempfile.TemporaryDirectory(prefix='luma-application-service-') as temporary:
            runtime = Path(temporary)
            token = secrets.token_hex(16)
            (runtime/'control.token').write_text(token)
            environment = dict(os.environ, XDG_RUNTIME_DIR=str(runtime), XDG_DATA_HOME=str(run/'data'),
                               XDG_DATA_DIRS=str(run/'empty-system-data'), XDG_CURRENT_DESKTOP='Luma')
            service = ApplicationService(SessionApplications(environment=environment), runtime, run, environment)
            service.catalog = {str(index):DesktopEntry('a'*240+str(index)+'.desktop', Path('/tmp/test.desktop'),
                '字'*256, '字'*512, '', '/bin/true', '', (), '') for index in range(512)}
            service.catalog_errors = [{'desktop_id':'a'*245+'.desktop', 'error':'x'*256} for _ in range(32)]
            snapshot = service.snapshot()
            encoded = (json.dumps(dict(event='snapshot', epoch=service.epoch, revision=1, state=snapshot), ensure_ascii=False)+'\n').encode()
            assert len(encoded) < MAX_OUTPUT-4096 and len(snapshot['catalog']) < 512 and len(snapshot['catalog_errors']) == 33
            result['checks'].append(dict(name='bounded complete catalogue envelope including entry fingerprints', passed=True, bytes=len(encoded)))
            executable = runtime/'display-probe'
            executable.write_text('#!/bin/sh\nexit 0\n')
            executable.chmod(0o700)
            desktop = 'org.luma.DisplayProbe.desktop'
            install_fixture_entry(run/'data', desktop, 'Display Probe', [str(executable)], visible=True)
            service.refresh()
            rows = service.display_catalog()
            assert rows is service.display_catalog()
            assert next(row for row in service.snapshot()['catalog'] if row['desktop_id'] == desktop)['state'] == 'available'
            executable.chmod(0o600)
            try:
                service.entry_plan(service.catalog[desktop])
            except EntryError:
                pass
            else:
                raise AssertionError('cached metadata allowed a non-executable launch')
            wait(lambda: any(row['desktop_id'] == desktop and row['launch_blocked']
                             for row in service.snapshot()['catalog']), 'external permission change reaches the catalog')
            (run/'data'/'applications'/desktop).unlink()
            service.refresh()
            assert all(row['desktop_id'] != desktop for row in service.snapshot()['catalog'])
            result['checks'].append(dict(name='display cache never authorizes launches and refreshes on removal', passed=True))

            def serve():
                try:
                    service.serve(stop)
                except Exception:
                    failures.append(traceback.format_exc())
            worker = threading.Thread(target=serve, name='application-service-verification')
            worker.start()
            wait(lambda:(runtime/'applications.sock').exists(), 'application socket')
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(3); peer.connect(str(runtime/'applications.sock'))
                reader = peer.makefile('rb')
                sequence = 0
                epoch = None
                def request(command, **values):
                    nonlocal sequence
                    sequence += 1
                    peer.sendall((json.dumps(dict(command=command, id=sequence, epoch=epoch, **values))+'\n').encode())
                    while True:
                        reply = json.loads(reader.readline())
                        if reply.get('event') == 'reply' and reply.get('id') == sequence:
                            return reply
                hello = request('hello', version=1, token=token)
                assert hello['status'] == 'accepted'; epoch = hello['epoch']
                requests = [dict(command='refresh', id=number, epoch=epoch) for number in range(100, 140)]
                peer.sendall(b''.join((json.dumps(request)+'\n').encode() for request in requests))
                replies = set()
                while len(replies) < len(requests):
                    response = json.loads(reader.readline())
                    if response.get('event') == 'reply':
                        assert response['status'] == 'accepted'; replies.add(response['id'])
                assert replies == set(range(100, 140))
                sequence = 140
                result['checks'].append(dict(name='40 buffered requests drain without an extra byte', passed=True))
                marker = run/'must-not-execute'
                install_fixture_entry(run/'data', 'org.luma.Denied.desktop', 'Denied Probe',
                                      ['/usr/bin/touch', str(marker)], visible=True)
                old = request('launch', desktop_id='org.luma.Denied.desktop')
                prepared = request('prepare_launch', request_id=secrets.token_hex(16), desktop_id='org.luma.Denied.desktop')
                committed = request('commit_launch', plan_id=secrets.token_hex(16), worker_generation='1', instance='unknown', launch_id='1')
                assert all(reply['status'] == 'rejected' for reply in (old, prepared, committed))
                assert not marker.exists() and not service.children and not service.slots
                result['checks'].append(dict(name='legacy launch and unauthorised prepare/commit never Popen without Core', passed=True,
                                             replies=[old, prepared, committed]))
                reader.close()
            for invalid in [dict(command='hello', id=1, version=1, token='错误'), dict(command='hello', id=1, version=1, token=[]), [], {'id':True}]:
                with socket.socket(socket.AF_UNIX) as peer:
                    peer.settimeout(2); peer.connect(str(runtime/'applications.sock'))
                    peer.sendall((json.dumps(invalid)+'\n').encode()); assert peer.recv(1) == b''
            with socket.socket(socket.AF_UNIX) as peer:
                peer.settimeout(2); peer.connect(str(runtime/'applications.sock'))
                peer.sendall(b'['*2000+b'0'+b']'*2000+b'\n'); assert peer.recv(1) == b''
            assert worker.is_alive() and not failures
            result['checks'].append(dict(name='invalid authentication and deeply nested messages close only their peer', passed=True))
            stop.set(); worker.join(timeout=7)
            assert not worker.is_alive() and not failures and not (runtime/'applications.sock').exists()

            def gate(command):
                read_go, write_go = os.pipe2(os.O_CLOEXEC)
                read_status, write_status = os.pipe2(os.O_CLOEXEC)
                try:
                    process = OwnedApplicationProcess(subprocess.Popen(['/usr/bin/python3',
                        str(ROOT/'scripts/application_exec_gate.py'), '--go-fd', str(read_go),
                        '--status-fd', str(write_status), '--', *command], env=service.environment,
                        start_new_session=True, pass_fds=(read_go, write_status),
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL), reap_authorized=False)
                finally:
                    os.close(read_go); os.close(write_status)
                owned.append(process); descriptors.extend([write_go, read_status])
                return process, write_go, read_status
            def close(fd):
                os.close(fd); descriptors.remove(fd)
            def status(fd):
                assert select.select([fd], [], [], 3)[0]
                data = os.read(fd, 2048); close(fd)
                return data
            denied = run/'gate-no-go'
            process, go, pipe = gate(['/usr/bin/touch', str(denied)])
            ticks = process_start(process.pid)
            assert ticks and process.poll() is None and not denied.exists()
            close(go)
            failure = json.loads(status(pipe))
            wait(lambda:process.poll() is not None, 'gate EOF exit')
            assert process.returncode == 125 and not denied.exists() and failure['status'] == 'exec_failed'
            process.finish()
            assert not process.closed and process_start(process.pid) == ticks
            process.reap_authorized = True; process.finish()
            result['checks'].append(dict(name='gate EOF never executes; exited PID remains reserved until reap authorization', passed=True, pid=process.pid, start_ticks=ticks, status=failure))

            program = run/'target.py'
            program.write_text('import json,os,time\nfrom pathlib import Path\np=Path("/proc/self/stat").read_text().rsplit(") ",1)[1].split()\nPath(os.environ["GATE_MARKER"]).write_text(json.dumps({"pid":os.getpid(),"start_ticks":p[19]}))\ntime.sleep(10)\n')
            marker = run/'executed.json'
            service.environment['GATE_MARKER'] = str(marker)
            process, go, pipe = gate(['/usr/bin/python3', str(program)])
            ticks = process_start(process.pid)
            assert not marker.exists()
            os.write(go, b'GO\n'); close(go)
            assert status(pipe) == b''
            wait(marker.exists, 'same-PID exec marker')
            observed = json.loads(marker.read_text())
            assert observed == dict(pid=process.pid, start_ticks=ticks) and process.poll() is None
            process.reap_authorized = True; process.finish()
            result['checks'].append(dict(name='explicit GO execs in the original PID/start ticks and closes status descriptor', passed=True, observed=observed))

            process, go, pipe = gate([str(run/'nonexistent-executable')])
            os.write(go, b'GO\n'); close(go)
            failure = json.loads(status(pipe))
            wait(lambda:process.poll() is not None, 'exec failure')
            assert failure['errno'] == 2 and process.returncode == 125
            process.reap_authorized = True; process.finish()
            result['checks'].append(dict(name='exec error is explicit and cannot be reported as executed', passed=True, status=failure))

            tree_file = run/'tree.json'
            process = OwnedApplicationProcess(subprocess.Popen(['/usr/bin/python3',
                str(ROOT/'tests/clients/application_process_tree.py'), str(tree_file)], start_new_session=True), reap_authorized=False)
            owned.append(process)
            wait(tree_file.exists, 'same-group descendant')
            tree = json.loads(tree_file.read_text())
            wait(lambda:process.poll() == 7, 'nonreaping leader status')
            ticks = process_start(process.pid)
            process.finish()
            assert not process.closed and process_start(process.pid) == ticks
            process.reap_authorized = True; process.finish()
            wait(lambda:not Path('/proc', str(tree['leader'])).exists() and not Path('/proc', str(tree['child'])).exists(), 'group cleanup', 5)
            result['checks'].append(dict(name='TERM-resistant same-group child is killed before leader is reaped', passed=True, pids=tree))
            result['cleanup'] = all(process.closed and not Path('/proc',str(process.pid)).exists() for process in owned)
            assert result['cleanup']
            result['passed'] = True
    except Exception as error:
        result.update(passed=False, error=str(error), traceback=traceback.format_exc())
    finally:
        stop.set()
        if worker:
            worker.join(timeout=7)
        for fd in descriptors:
            os.close(fd)
        for process in owned:
            if not process.closed:
                # This verifier has no compositor or registered PID ledger.
                process.reap_authorized = True; process.finish()
        result['worker_failures'] = failures
        result['sources_unchanged'] = all(hashlib.sha256(path.read_bytes()).hexdigest()==result['source_sha256'][str(path.relative_to(ROOT))] for path in sources)
        result['passed'] = result.get('passed', False) and result['sources_unchanged'] and not failures
        (run/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(json.dumps({key:result.get(key) for key in ['passed','checks','error','cleanup','worker_failures']}, indent=2))
        print(run)
    if not result['passed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
