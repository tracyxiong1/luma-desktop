"""Small synchronous client for one persistent Luma JSON-lines viewer. Python 3.10+."""
import argparse
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import time


class Refused(RuntimeError):
    def __init__(self, result):
        self.result = result
        super().__init__(result.get('error') or result.get('outcome') or 'check_result')


def executable(value=None):
    value = value or os.environ.get('LUMA_CLI')
    if not value:
        candidate = Path(__file__).resolve().parents[3]/'luma'
        value = candidate if candidate.is_file() else shutil.which('luma')
    if not value:
        raise ValueError('Set LUMA_CLI to the absolute path of the trusted Luma executable')
    return str(Path(value).expanduser().resolve(strict=True))


class Client:
    """Use one per task, from a single thread. No automatic retries or control requests."""

    def __init__(self, session=None, *, name=None, generation=None, root=None, luma=None):
        if session is not None and name is None and generation is None and root is None:
            args = ['collaborate', str(Path(session).expanduser().absolute())]
        elif (session is None and isinstance(name, str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}', name)
              and isinstance(generation, str) and re.fullmatch(r'run-[a-zA-Z0-9_-]{8,32}', generation)):
            registry = ['--root', str(Path(root).expanduser().absolute())] if root is not None else []
            args = ['agent', *registry, 'use', name, '--generation', generation]
        else:
            raise ValueError('Specify one session directory or a managed name and generation')
        self.command = [executable(luma), *args, '--stdio']
        self.process = None

    def __enter__(self):
        if self.process is not None:
            raise RuntimeError('already started')
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        encoding='utf-8', bufsize=1)
        return self

    def __exit__(self, *_):
        child = self.process
        if child:
            try:
                child.stdin.close()
                child.wait(timeout=10)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                child.terminate()
                child.wait(timeout=5)
            finally:
                child.stdout.close()
                self.process = None

    def send(self, action, **args):
        """Return the raw reply. Never retry on a transport failure."""
        if self.process is None:
            raise RuntimeError('open the client with a with statement')
        message = json.dumps(dict(action=action, **args), allow_nan=False)
        try:
            self.process.stdin.write(message + '\n')
            self.process.stdin.flush()
            if not select.select([self.process.stdout], [], [], 60)[0]:
                raise TimeoutError()
            result = json.loads(self.process.stdout.readline())
            if not isinstance(result, dict):
                raise ValueError()
            return result
        except (OSError, ValueError):
            # The next line could belong to this command. Do not continue on
            # an ambiguous transport or retry an input that might have arrived.
            self.__exit__()
            raise Refused(dict(error='check_result', outcome='unknown')) from None

    def call(self, action, **args):
        """Raise on refusal, timeout or any uncertain outcome. Inspect .result for a decision."""
        result = self.send(action, **args)
        if result.get('error') or result.get('outcome') in ('timeout', 'unknown', 'failed', 'target_lost',
                                                            'needs_decision'):
            raise Refused(result)
        return result

    def act(self, observed, action, **args):
        """Use this observation exactly. No fresh target is silently substituted."""
        key = 'scene' if action.startswith(('window.', 'workspace.')) else 'target'
        if not observed.get(key) or key in args:
            raise ValueError('missing or ambiguous observation')
        return self.call(action, **{key: observed[key]}, **args)

    def wait(self, *, timeout_ms=5000, **until):
        return self.call('wait', until=until, timeout_ms=timeout_ms)

    def assistance(self, observed, *, reason, task, timeout=300, notify=None):
        """Pause for explicit human return. The caller decides how to continue on the fresh state."""
        if not 0 < timeout <= 900:
            raise ValueError('invalid timeout')
        event = self.act(observed, 'needs_human', reason=reason, task=task)
        if notify:
            notify(event)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = self.call('resume', event=event['event'])
            if result.get('resumed'):
                return result
            time.sleep(.8)
        self.send('cancel_help', event=event['event'])
        raise Refused(dict(error='human_timeout', outcome='timeout'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('session', help='authorized Luma run directory')
    parser.add_argument('--luma', help='absolute path to the trusted luma executable')
    args = parser.parse_args()
    with Client(args.session, luma=args.luma) as client:
        for line in sys.stdin:
            request = json.loads(line)
            result = client.send(**request)
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if request['action'] == 'exit':
                break


if __name__ == '__main__':
    main()
