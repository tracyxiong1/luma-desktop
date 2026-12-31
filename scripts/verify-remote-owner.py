#!/usr/bin/env python3
"""Check delayed old retirement during acquire with two deterministic threads.

The coordinator is real; core replies and its already-fenced starting snapshot
are synthetic. No HTTP, WebSocket, exporter, X11 or compositor is started.
--expect old-race passes only when the historical bad behavior is reproduced;
that result is a negative control, not a functioning product acceptance.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
import traceback

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'remote'), str(ROOT / 'scripts')]


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check(module):
    source = 'f' * 32
    owner = module.InputOwner.__new__(module.InputOwner)
    owner.source_epoch = source
    owner.delivery = 'host'
    owner._request_lock = threading.Lock()
    owner._state_lock = threading.Lock()
    owner._owner = (9, os.getpid(), 1)
    owner._closing = False
    owner._failure = None
    owner._socket = None
    old = module.Lease(source, 1, 'old', 1, 0, 1)
    owner._lease = old
    owner._acquiring = False
    owner._retiring = False
    owner._retire_reason = None
    owner._terminal_deadline = None
    owner._output_sequence = 0
    owner._event = lambda *_args, **_values: None
    state = dict(enabled=True, phase='fenced', allows_input=False,
                 source_epoch=source, owner_peer_id=9, owner_pid=os.getpid(),
                 owner_generation=1, lease_generation=1, lease_owner_generation=1,
                 browser_lease='old', previous_terminal=0, expected_terminal=1,
                 terminal_count=1, marker_down=False)
    owner._remote = state
    owner._refresh = lambda _deadline: dict(state)
    entered, finished = threading.Event(), threading.Event()
    outcome = {}

    def old_http_context():
        try:
            if not entered.wait(2):
                raise AssertionError('Acquire did not enter the synthetic RPC')
            outcome['during_rpc_status'] = owner.status()
            try:
                owner.mark_retiring(old, 'late_old_http_disconnect')
                outcome['old_mark'] = 'accepted'
            except module.OwnerError as error:
                outcome['old_mark'] = 'rejected'
                outcome['old_error'] = error.reason
        except BaseException:
            outcome['worker_error'] = traceback.format_exc()
        finally:
            finished.set()

    def rpc(command, _deadline, **_fields):
        if command != 'remote_input_acquire':
            raise AssertionError('Unexpected control command: ' + command)
        # Events force the old request between the new grant's precheck and
        # reply handling. The timeout bounds a broken fixture, not ordering.
        entered.set()
        if not finished.wait(2):
            raise AssertionError('Old request did not finish during the RPC')
        return {'status': 'accepted', 'remote_input': dict(
            state, phase='active', allows_input=True, lease_generation=2,
            browser_lease='new', previous_terminal=1, expected_terminal=2)}

    owner._rpc = rpc
    worker = threading.Thread(target=old_http_context, name='late-old-context', daemon=True)
    worker.start()
    try:
        new = owner.acquire('new')
        outcome.update(new_lease=dict(new.__dict__), new_pump_allowed=owner.pump_allowed(new),
                       retiring=owner._retiring, status=owner.status())
    except BaseException:
        outcome['main_error'] = traceback.format_exc()
    finally:
        worker.join(3)
        outcome['worker_joined'] = not worker.is_alive()
    return outcome


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=ROOT / 'remote/input_owner.py')
    parser.add_argument('--expect', choices=('fixed', 'old-race'), default='fixed')
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args()
    output = (args.output_dir or ROOT / '.local/verification' /
              f'remote-owner-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}').resolve()
    local = (ROOT / '.local').resolve()
    if output == local or not output.is_relative_to(local):
        parser.error('--output-dir must be below this repository .local')
    if output.exists():
        parser.error('Preserve the old evidence; choose a new output directory')
    output.mkdir(parents=True, mode=0o700)
    source = args.source.resolve()
    result = dict(scope='two real threads, synthetic core replies; no HTTP, browser, exporter or compositor',
                  command=[sys.executable, *sys.argv], expectation=args.expect,
                  source=str(source), fixture_sha256=digest(__file__), passed=False,
                  started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    try:
        code = source.read_bytes()
        result['source_sha256'] = hashlib.sha256(code).hexdigest()
        (output / 'input-owner-source.py').write_bytes(code)
        spec = importlib.util.spec_from_loader('remote_owner_under_test', loader=None)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        exec(compile(code, str(source), 'exec'), module.__dict__)
        outcome = check(module)
        result['outcome'] = outcome
        completed = (outcome.get('worker_joined') and not outcome.get('worker_error') and
                     not outcome.get('main_error'))
        fixed = (outcome.get('old_mark') == 'rejected' and outcome.get('old_error') == 'stale_connection' and
                 outcome.get('new_pump_allowed') is True and outcome.get('retiring') is False and
                 outcome.get('during_rpc_status', {}).get('input_ready') is False)
        old_race = (outcome.get('old_mark') == 'accepted' and outcome.get('new_pump_allowed') is False and
                    outcome.get('retiring') is True)
        result['passed'] = bool(completed and (fixed if args.expect == 'fixed' else old_race))
        result['negative_control'] = args.expect == 'old-race'
    except BaseException:
        result['traceback'] = traceback.format_exc()
    finally:
        result['source_unchanged'] = source.is_file() and digest(source) == result.get('source_sha256')
        result['fixture_unchanged'] = digest(__file__) == result['fixture_sha256']
        result['passed'] = result['passed'] and result['source_unchanged'] and result['fixture_unchanged']
        result['ended_utc'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        (output / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(output / 'result.json', flush=True)
        print(json.dumps({key: result[key] for key in ('passed', 'expectation', 'source_unchanged', 'fixture_unchanged')}))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
