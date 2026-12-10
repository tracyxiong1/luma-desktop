"""Observe the actual XWM workers at the Core's shutdown boundary."""
from contextlib import contextmanager
from pathlib import Path
import re
import subprocess

from validation import owned_process, wait


ROOT = Path(__file__).resolve().parents[1]
ARMED = 'LUMA_DEBUGGER_SHUTDOWN_ARMED'
AFTER = 'LUMA_DEBUGGER_SHUTDOWN_THREADS='
STOP = 'LUMA_DEBUGGER_SHUTDOWN_STOP='
SERVER = 'LUMA_DEBUGGER_SHUTDOWN_SERVER='


@contextmanager
def observe_xwm_shutdown(pid, server_pid, log):
    source = ROOT/'crates/luma-compositor/src/xwayland/lifecycle.rs'
    line, = (number for number, text in enumerate(source.read_text().splitlines(), 1)
             if 'tracing::info!("LUMA_XWM_SHUTDOWN_COMPLETE")' in text)
    arguments = [
        'gdb', '-q', '-nx', '-nh', '-batch',
        '-iex', 'set debuginfod enabled off', '-iex', 'set auto-load python-scripts off',
        '-p', str(pid), '-ex', 'set pagination off', '-ex', 'set print frame-arguments none',
        '-ex', 'thread apply all bt 30', '-ex', f'break {source}:{line}',
        '-ex', 'handle SIGTERM nostop noprint pass',
        '-ex', f'python print({ARMED!r}, flush=True)', '-ex', 'continue',
        '-ex', f'python sal = gdb.selected_frame().find_sal(); print({STOP!r} + '
               'sal.symtab.fullname() + ":" + str(sal.line), flush=True)',
        '-ex', f'python print({AFTER!r} + ",".join(str(t.ptid[1]) '
               'for t in gdb.selected_inferior().threads()), flush=True)',
        '-ex', f'python print({SERVER!r} + open({f"/proc/{server_pid}/stat"!r}).read()'
               '.rsplit(") ", 1)[1].split()[0], flush=True)',
        '-ex', 'detach',
    ]
    with log.open('wb') as output, owned_process(arguments, stdout=output, stderr=subprocess.STDOUT) as debugger:
        wait(lambda: ARMED in log.read_text(errors='replace') or debugger.poll() is not None,
             'the shutdown breakpoint is armed', 10)
        initial = log.read_text(errors='replace').partition(ARMED)[0]
        if debugger.poll() is not None or 'Breakpoint 1 at' not in initial:
            raise AssertionError(f'Unable to arm the XWM shutdown breakpoint, see {log}')
        candidates = {'reader': [], 'waker': []}
        for thread in re.split(r'\n(?=Thread \d+ )', initial):
            lwp = re.search(r'\bLWP (\d+)\b', thread.partition('\n')[0])
            if lwp and 'xwm::fence::wake_loop' in thread:
                candidates['waker'].append(int(lwp[1]))
            elif lwp and 'xwm::fence::Reader::' in thread:
                candidates['reader'].append(int(lwp[1]))
        if any(len(tids) != 1 for tids in candidates.values()):
            raise AssertionError(f'Could not identify both XWM workers before shutdown, see {log}')
        workers = {kind: tids[0] for kind, tids in candidates.items()}

        def evidence():
            debugger.wait(timeout=3)
            trace = log.read_text(errors='replace')
            observed = re.search(rf'^{AFTER}([0-9,]+)$', trace, re.MULTILINE)
            if debugger.returncode != 0 or observed is None or f'{STOP}{source}:{line}' not in trace.splitlines():
                raise AssertionError(f'The shutdown breakpoint was never observed, see {log}')
            alive = [int(tid) for tid in observed[1].split(',')]
            server = re.search(rf'^{SERVER}(\w)$', trace, re.MULTILINE)
            paused = server is not None and server[1] == 'T'
            return dict(passed=paused and pid in alive and not (set(workers.values()) & set(alive)),
                        worker_threads=workers, threads_after_shutdown=alive, server_paused=paused,
                        debugger_log=log.name)

        yield evidence
