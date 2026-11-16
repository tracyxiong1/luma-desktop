#!/usr/bin/env python3
"""Real SQLite durability/capacity checks; local cache fixtures are not Core proof.

No compositor, GUI or accepted-input authority is simulated by the disk tests.
The separate verify-application-service.py exercises real exec-gate processes.
"""
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
import traceback
import subprocess
import sys

from application_journal import ApplicationJournal, JournalConflict, JournalError, U64_MAX
from application_model import SessionApplications, install_fixture_entry, process_start
from application_service import ApplicationService, LaunchPlan, LaunchSlot, MAX_PLANS, MAX_LAUNCHES
from application_content import current_identity, FIELDS

ROOT = Path(__file__).resolve().parents[1]


def expect_error(kind, callback):
    try:
        callback()
    except kind as error:
        return str(error)
    raise AssertionError(f'{kind.__name__} was not raised')


def main():
    out = ROOT/'.local/verification'/f'application-journal-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    out.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), *[ROOT/'scripts'/name for name in ('application_journal.py',
        'application_service.py','application_content.py','application_exec_gate.py','desktop_catalog.py',
        'application_model.py','application_process.py','native_window_owners.py')]]
    result = dict(scope='real private SQLite files, WAL transactions, reopen, storage failure and bounded local cache fixtures; no Core/GUI/authorization claim',
                  checks=[], source_sha256={str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sources})
    journals = []
    owned = []
    core, worker, incarnation = 'a'*32, '1', 'b'*32
    fingerprint = 'c'*64
    def opened(path, generation=worker, owner=incarnation):
        item = ApplicationJournal(path, core, generation, owner)
        journals.append(item)
        return item
    try:
        journal = opened(out/'private'/'history.sqlite3')
        assert journal.db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert journal.db.execute('PRAGMA synchronous').fetchone()[0] == 2
        assert journal.path.stat().st_mode & 0o777 == 0o600
        assert journal.path.parent.stat().st_mode & 0o777 == 0o700
        first, _ = journal.reserve('1', '0'*32, 'first.desktop', fingerprint, None, 'new')
        old_ids = []
        for index in range(1000):
            action = f'{index+1:032x}'
            plan, fresh = journal.reserve('1', action, 'item.desktop', fingerprint, None, 'new')
            assert fresh
            journal.finish(plan['plan_id'], None, dict(plan_id=plan['plan_id'], instance=plan['instance'], execution_state='unaccepted'))
            journal.retire_instance(plan['instance'])
            old_ids.append(plan['plan_id'])
        assert len(set(old_ids)) == 1000 and journal.plan(first['plan_id'])['terminal'] == 0
        assert journal.stats['journal_plans'] == 1001 and journal.stats['retired_plans'] == 1000
        high = dict(journal.stats)
        replay, fresh = journal.reserve('1', '00000000000000000000000000000001', 'item.desktop', fingerprint, None, 'new')
        assert not fresh and replay['terminal'] == 1 and journal.stats == high
        expect_error(JournalConflict, lambda: journal.reserve('1', '00000000000000000000000000000001', 'changed.desktop', fingerprint, None, 'new'))
        result['checks'].append(dict(name='1000 completed actions retain UUID tombstones while oldest unresolved action remains', passed=True, counters=journal.stats))

        second_worker = opened(journal.path, '2', 'd'*32)
        replay, fresh = second_worker.reserve('1', '00000000000000000000000000000001', 'item.desktop', fingerprint, None, 'new')
        assert not fresh and replay['worker_generation'] == '1'
        new_shell, fresh = second_worker.reserve('2', '00000000000000000000000000000001', 'item.desktop', fingerprint, None, 'new')
        assert fresh and new_shell['plan_id'].startswith('0000000000000002')
        second_worker.close()
        result['checks'].append(dict(name='UUID uniqueness crosses worker generations but preserves original Shell generation domain', passed=True))

        journal.update_plan(first['plan_id'], 'prepared')
        journal.update_plan(first['plan_id'], 'claim_requested')
        journal.update_plan(first['plan_id'], 'claim_granted', launch_id='1', claim_id='1', execution_mode='spawn_once')
        journal.spawn_attempt(first['plan_id'])
        journal.close()
        journal = opened(out/'private'/'history.sqlite3')
        assert journal.instance(first['instance'])['spawn_attempted'] == 1
        # A process restart cannot turn this recorded attempt into a new one.
        journal.update_plan(first['plan_id'], 'claim_granted')
        expect_error(JournalConflict, lambda: journal.spawn_attempt(first['plan_id']))
        expect_error(JournalError, lambda: ApplicationJournal(journal.path, core, worker, 'different-incarnation'))
        result['checks'].append(dict(name='reopen and unknown spawn outcome preserve attempt and reject another service incarnation', passed=True))

        before = journal.plan(first['plan_id'])
        def rollback():
            with journal.transaction():
                journal.db.execute('UPDATE plans SET phase=? WHERE core_epoch=? AND plan_id=?', ('incorrect',core,first['plan_id']))
                raise RuntimeError('deliberate transaction interruption')
        expect_error(RuntimeError, rollback)
        assert journal.plan(first['plan_id']) == before
        journal.db.execute('PRAGMA query_only=ON')
        expect_error(JournalError, lambda: journal.update_plan(first['plan_id'], 'incorrect'))
        journal.db.execute('PRAGMA query_only=OFF')
        assert journal.plan(first['plan_id']) == before
        pages = journal.db.execute('PRAGMA page_count').fetchone()[0]
        journal.db.execute(f'PRAGMA max_page_count={pages}')
        def full():
            with journal.transaction():
                journal.set_meta('bounded-full-test', 'x'*(16*1024*1024))
        error = expect_error(JournalError, full)
        assert journal.plan(first['plan_id']) == before
        journal.db.execute('PRAGMA max_page_count=1073741823')
        journal.close()
        journal = opened(out/'private'/'history.sqlite3')
        assert journal.instance(first['instance'])['spawn_attempted'] == 1
        assert journal.plan(first['plan_id']) == before
        result['checks'].append(dict(name='real rollback, query-only and SQLite page-limit failures preserve original attempt across reopen', passed=True, page_limit_error=error))

        counter = opened(out/'limits'/'counter.sqlite3')
        with counter.transaction():
            counter.set_meta(counter.prefix+'plan_high_water', str(U64_MAX-1))
            counter.set_meta(counter.prefix+'slot_high_water', str(U64_MAX-1))
        edge, _ = counter.reserve('1', 'e'*32, 'edge.desktop', fingerprint, None, 'new')
        assert edge['plan_sequence'] == str(U64_MAX) and edge['instance'].endswith('ffffffffffffffff')
        expect_error(JournalConflict, lambda: counter.reserve('1', 'f'*32, 'edge.desktop', fingerprint, None, 'new'))
        assert counter.action('1', 'f'*32) is None
        result['checks'].append(dict(name='u64 counters use text and reject overflow without allocating a partial UUID', passed=True))

        with tempfile.TemporaryDirectory(prefix='luma-journal-hot-cache-') as temporary:
            base = Path(temporary)
            (base/'control.token').write_text('local-fixture-only')
            service = ApplicationService(SessionApplications(environment={}), base, out/'cache', {})
            service.run.mkdir()
            service.worker_generation = worker
            service.worker_control = object()  # no Core or authorization path
            service.journal = opened(base/'private'/'cache.sqlite3')
            replies = []
            deferred_id = None
            lost_once = set()
            from desktop_catalog import EntryError
            def reply(command, **values):
                assert command == 'worker_finish_plan'
                replies.append(dict(command=command, **values))
                retired = values['plan_id'] != deferred_id
                if values['plan_id'] in lost_once:
                    lost_once.remove(values['plan_id'])
                    raise EntryError('local finish ACK loss; no execution simulated')
                return dict(status='accepted', plan_id=values['plan_id'], plan_sequence=values['plan_sequence'],
                    retired=retired, already_retired=False, state='retired' if retired else 'prepared',
                    **({'launch_id':values['launch_id']} if 'launch_id' in values else {}))
            service.worker_request = reply
            live = LaunchSlot('live.desktop', 'local-live-instance', 'Live', instance_generation='1', spawned=True,
                              execution_state='executed')
            # This local sentinel is never treated as an owned process or PID.
            class Live:
                closed = False
                def poll(self): return None
            live.process = Live()
            service.slots[live.instance] = live
            service.journal.adopt(live.instance, live.desktop_id, os.getpid(), '1', '1')
            def add(action, *, existing=False):
                desktop = live.desktop_id if existing else 'short.desktop'
                row, _ = service.journal.reserve('1',action,desktop,fingerprint,live.instance if existing else None,
                                                 'existing' if existing else 'new')
                plan = LaunchPlan(action,row['plan_id'],worker,row['instance'],desktop,fingerprint,
                    row['mode'],core,'1',row['plan_sequence'])
                service.plans[plan.plan_id] = plan
                service.preparations[('1',action)] = plan.plan_id
                service.plan_queue.append(plan.plan_id)
                if not existing:
                    service.slots[plan.instance] = LaunchSlot(desktop,plan.instance,'Short')
                if existing:
                    service.journal.update_plan(plan.plan_id,'claim_granted',launch_id=row['plan_sequence'],claim_id=row['plan_sequence'],execution_mode='existing')
                    service.commits[plan.plan_id] = dict(plan_id=plan.plan_id,instance=plan.instance,launch_id=row['plan_sequence'])
                return plan
            deferred = add('0'*32)
            deferred_id = deferred.plan_id
            maxima = dict(plans=0,slots=0)
            for index in range(600):
                plan = add(f'{index+1:032x}', existing=index<400)
                if index == 0:
                    lost_once.add(plan.plan_id)
                service.reclaim_plans(force=True)
                if plan.plan_id in service.plans:
                    service.reclaim_plans(force=True)
                assert plan.plan_id not in service.plans
                maxima['plans'] = max(maxima['plans'],len(service.plans))
                maxima['slots'] = max(maxima['slots'],len(service.slots))
                assert len(service.plans) < MAX_PLANS and len(service.slots) < MAX_LAUNCHES
            assert deferred_id in service.plans and len(service.plans) == 1 and len(service.slots) == 2
            row = service.journal.action('1', '00000000000000000000000000000001')
            assert row['terminal'] and row['launch_id']
            # A terminal commit is served from the DB, with no Core call.
            count = len(replies)
            duplicate = service.commit_launch(dict(plan_id=row['plan_id'],worker_generation=worker,
                                                   instance=row['instance'],launch_id=row['launch_id']))
            assert duplicate['launch_id'] == row['launch_id'] and len(replies) == count
            assert len(service.preparations) == 1 and not service.commits
            service.selector.close()
            service.journal.close()
            result['checks'].append(dict(name='local cache fixture: 400 completed Shows and 200 empty slots reclaim around oldest pending; lost finish reply retained; terminal commit never reclaims execution', passed=True,
                scope='explicit local finish-response fixture only, not real Core acceptance or Popen',max_hot=maxima))

        for scenario in ('normal','content','content-changed'):
            with tempfile.TemporaryDirectory(prefix='luma-journal-gate-') as temporary:
                base = Path(temporary)
                (base/'control.token').write_text('local-fixture-only')
                run = out/('gate-'+scenario); run.mkdir()
                marker = run/'target.json'
                program = run/'target.py'
                program.write_text('import os,json,time,sys\nfrom pathlib import Path\np=Path("/proc/self/stat").read_text().rsplit(") ",1)[1].split()\nPath(os.environ["JOURNAL_GATE_MARKER"]).write_text(json.dumps({"pid":os.getpid(),"start_ticks":p[19],"argv":sys.argv[1:]}))\ntime.sleep(10)\n')
                environment = dict(os.environ, XDG_DATA_HOME=str(run/'data'),XDG_DATA_DIRS=str(run/'empty-data'),
                                   JOURNAL_GATE_MARKER=str(marker))
                entry_path = install_fixture_entry(run/'data','org.luma.JournalGate.desktop','Journal Gate',
                                      [sys.executable,str(program)],visible=True)
                content_fields={}
                if scenario!='normal':
                    document=run/'literal 中文.txt';document.write_text('original')
                    raw_name=os.fsencode(run)+b'/raw-\xff.txt'
                    fd=os.open(raw_name,os.O_WRONLY|os.O_CREAT,0o600);os.write(fd,b'raw');os.close(fd)
                    documents=[document,Path(os.fsdecode(raw_name))]
                    content_fields=dict(content=dict(version=1,sources=[dict(uri=p.as_uri(),
                        identity=dict(zip(FIELDS,current_identity(p.lstat()))),
                        target_identity=dict(zip(FIELDS,current_identity(p.stat()))))for p in documents]))
                    entry_path.write_text('\n'.join(line+' %F'if line.startswith('Exec=')else line
                        for line in entry_path.read_text().splitlines())+'\n')
                service = ApplicationService(SessionApplications(environment=environment),base,run,environment)
                service.worker_generation = worker
                class LocalControl:
                    epoch = core
                    def close(self): pass
                service.worker_control = LocalControl()
                service.journal = opened(base/'private'/'gate.sqlite3')
                calls = []
                def local_ack(command, **values):
                    calls.append(dict(command=command, **values))
                    if command == 'worker_prepare_plan':
                        row = service.journal.plan(values['plan_id'])
                        assert row['phase'] == 'reserved' and row['shell_generation'] == values['shell_generation']
                        return dict(plan_id=values['plan_id'],plan_sequence=values['plan_sequence'],instance_generation='1')
                    if command == 'worker_claim_launch':
                        row = service.journal.plan(values['plan_id'])
                        assert row['phase'] == 'claim_requested'
                        return dict(launch_id='1',claim_id='1',instance=row['instance'],instance_generation='1',execution_mode='spawn_once')
                    if command == 'worker_register_instance':
                        row = service.journal.instance(values['instance'])
                        assert row['spawn_attempted'] == 1 and row['phase'] == 'gated' and not marker.exists()
                        assert row['pid'] == values['pid'] and row['start_ticks'] == process_start(row['pid']) == values['start_ticks']
                        if scenario=='content-changed':document.write_text('changed after prepare, before GO')
                        return dict(registered=True,instance_generation='1')
                    if command == 'worker_instance_status':
                        return {}
                    if command == 'retire_instance':
                        return dict(retired_generation='1')
                    if command == 'worker_finish_plan':
                        return dict(plan_id=values['plan_id'],plan_sequence=values['plan_sequence'],launch_id='1',
                                    retired=True,already_retired=False,state='retired')
                    raise AssertionError(command)
                service.worker_request = local_ack
                prepared = service.prepare_launch(dict(request_id='a'*32,desktop_id='org.luma.JournalGate.desktop',
                                                       core_epoch=core,shell_generation='1',**content_fields))
                assert prepared['core_epoch'] == core and prepared['shell_generation'] == '1'
                original_popen, original_write = subprocess.Popen, os.write
                def checked_popen(*args, **kwargs):
                    row = service.journal.instance(prepared['instance'])
                    assert row['spawn_attempted'] == 1 and row['phase'] == 'spawn_attempted' and not marker.exists()
                    calls.append(dict(command='actual_Popen',phase=row['phase']))
                    return original_popen(*args,**kwargs)
                def checked_write(fd, data):
                    if data == b'GO\n':
                        row = service.journal.instance(prepared['instance'])
                        assert row['phase'] == 'go_requested' and not marker.exists()
                        assert any(call['command']=='worker_register_instance' for call in calls)
                        calls.append(dict(command='actual_GO',pid=row['pid'],phase=row['phase']))
                    return original_write(fd,data)
                try:
                    subprocess.Popen, os.write = checked_popen, checked_write
                    service.commit_launch(dict(plan_id=prepared['plan_id'],worker_generation=worker,
                                               instance=prepared['instance'],launch_id='1'))
                finally:
                    subprocess.Popen, os.write = original_popen, original_write
                    owned.extend(service.children)
                slot = service.slots[prepared['instance']]
                deadline = time.monotonic()+3
                while time.monotonic()<deadline:
                    service.read_exec_status(slot)
                    if slot.execution_state=='exec_failed' or(marker.exists()and slot.execution_state=='executed'):break
                    time.sleep(.01)
                if scenario=='content-changed':
                    assert slot.execution_state=='exec_failed' and not marker.exists()
                    assert 'changed before execution' in slot.detail
                    observed=dict(pid=slot.identity.pid,start_ticks=slot.identity.start_ticks,execution_state=slot.execution_state,detail=slot.detail)
                else:
                    assert marker.exists() and slot.execution_state=='executed'
                    observed = json.loads(marker.read_text())
                    assert observed == dict(pid=slot.identity.pid,start_ticks=slot.identity.start_ticks,
                        argv=[str(p)for p in documents]if scenario=='content'else[])
                service.reclaim_plans(force=True)
                assert not service.plans and len(service.slots)==1
                original_count = sum(c['command']=='actual_Popen' for c in calls)
                service.commit_launch(dict(plan_id=prepared['plan_id'],worker_generation=worker,
                                           instance=prepared['instance'],launch_id='1'))
                assert sum(c['command']=='actual_Popen' for c in calls) == original_count == 1
                slot.process.stop(grace=0)
                assert service.retire(slot)
                slot.process.finish()
                service.reclaim_slots()
                assert not service.slots and slot.process.closed and not Path('/proc',str(observed['pid'])).exists()
                assert service.journal.instance(prepared['instance'])['retired'] == 1
                service.selector.close(); service.journal.close()
                (run/'call-order.json').write_text(json.dumps(calls,indent=2)+'\n')
                result['checks'].append(dict(name='real gate and journal: durable attempt before Popen, PID before local register ACK, durable GO intent before same-PID exec; terminal commit no second spawn',
                    passed=True,scenario=scenario,scope='Core replies are explicit local stubs solely for worker I/O ordering; not input/authorization validation',observed=observed,cleanup=True))
        result['passed'] = True
    except Exception as error:
        result.update(passed=False,error=str(error),traceback=traceback.format_exc())
    finally:
        for journal in journals:
            journal.close()
        for process in owned:
            if not process.closed:
                # Only this verifier's processes; no compositor/PID ledger exists.
                process.reap_authorized = True
                process.finish()
        result['sources_unchanged'] = all(hashlib.sha256(p.read_bytes()).hexdigest()==result['source_sha256'][str(p.relative_to(ROOT))] for p in sources)
        result['passed'] = result.get('passed',False) and result['sources_unchanged']
        (out/'result.json').write_text(json.dumps(result,indent=2)+'\n')
        print(json.dumps(result,indent=2))
        print(out)
    if not result['passed']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
