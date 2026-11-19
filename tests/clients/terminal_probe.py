#!/usr/bin/env python3
"""Report the actual PTY, command arguments and input of a launched CLI."""
import curses
import json
import os
from pathlib import Path
import sys


def main():
    destination = Path(os.environ['LUMA_APPLICATION_STATE_DIR']) / 'terminal.json'
    with open('/dev/tty', 'rb') as terminal:
        assert os.isatty(terminal.fileno())
    curses.setupterm()
    state = dict(pid=os.getpid(), parent=os.getppid(), argv=sys.argv[1:], cwd=os.getcwd(),
                 tty=[os.ttyname(fd) for fd in (0, 1, 2)], term=os.environ['TERM'],
                 terminal_size=list(os.get_terminal_size()), lines=[])

    def publish():
        temporary = destination.with_suffix('.tmp')
        temporary.write_text(json.dumps(state, ensure_ascii=False))
        temporary.replace(destination)

    publish()
    print('Luma terminal input', flush=True)
    for line in sys.stdin:
        line = line.rstrip('\n')
        state['lines'].append(line)
        publish()
        if line == 'fail':
            return 23
        print('Received: ' + line, flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
