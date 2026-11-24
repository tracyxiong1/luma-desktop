#!/usr/bin/env python3
"""Verify Files name sorting, locale, and selection during a real directory refresh."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import tempfile
import traceback

from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
FOLDERS = ['Folder1', 'Folder2', 'Folder02', 'Folder10']
NUMERIC = ['file0.txt', 'FILE1.txt', 'file2.txt', 'file٢.txt', 'file２.txt', 'file02.txt', 'file10.txt']
MULTIPART = ['part01-page1.txt', 'part1-page2.txt', 'part1-page10.txt']
ACCENTS = ['Cafe\u03012.txt', 'Café2.txt']
RAW = [b'raw-\xff2.txt', b'raw-\xff02.txt']
ALPHABET = ['Aland2.txt', 'Zebra2.txt', 'Åland2.txt']
CITIES = ['上海2.txt', '北京2.txt', '广州2.txt']
COLLATION = {
    'zh_CN.UTF-8': ([ALPHABET[0], ALPHABET[2], ALPHABET[1]], [CITIES[1], CITIES[2], CITIES[0]]),
    'sv_SE.UTF-8': (ALPHABET, CITIES),
    'C.UTF-8': (ALPHABET, CITIES),
}


def exercise(base, remote_input, collation, report, record):
    home, profile, run = (base/name for name in ('home', 'profile', 'session'))
    work = home/'Sorted'
    work.mkdir(parents=True, mode=0o700)
    for name in reversed(FOLDERS):
        (work/name).mkdir()
    for name in reversed([*NUMERIC, *MULTIPART, *ACCENTS, *ALPHABET, *CITIES, *map(os.fsdecode, RAW)]):
        (work/name).write_bytes(b'x' if name == NUMERIC[0] else b'equal size')
    helpers, app_id = APP['helpers'], APP['FILES']

    def state():
        return APP['files_state'](run)

    def names():
        return [row['name'] for row in state()['rows']]

    def subset(expected):
        return [name for name in names() if name in expected]

    def selected():
        snapshot = state()
        return [snapshot['rows'][index]['name'] for index in snapshot['selected_rows']]

    with helpers.launch(run, home, profile, demo=False, remote=remote_input, extra_args=('--profile', 'release'),
                        extra_env={'LC_COLLATE': collation, 'LC_ALL': ''}) as (_, session):
        report['core_sha256'] = session['compositor_build']['sha256']
        with ControlClient(session['runtime']) as control:
            remote = RemoteInput(session, run, control) if remote_input else None
            try:
                desk = helpers.Desktop(run, session, control, remote)
                desk.open_app('Files', app_id)
                APP['expect_tabs'](run, [home], 0)
                APP['navigate'](desk, work)
                initial = APP['expect_tabs'](run, [work], 0)
                assert initial['sort'] == 0 and not initial['descending']
                report['initial_order'] = names()
                assert names()[:len(FOLDERS)] == FOLDERS, names()
                assert subset(NUMERIC) == NUMERIC
                assert subset(MULTIPART) == MULTIPART
                assert subset(ACCENTS) == ACCENTS
                assert subset([name.decode('utf-8', 'replace') for name in RAW]) == [
                    name.decode('utf-8', 'replace') for name in RAW]
                record('the real Name sort order handles folder numbers, Unicode digits, multiple numeric pieces and consistent filename ties')

                latin, cities = COLLATION[collation]
                assert subset(latin) == latin, names()
                assert subset(cities) == cities, names()
                record('the original reader applies the requested session collation to alphabetic and Chinese names')

                wait(lambda: state().get('ui', {}).get('listingFocused'), 'the actual listing has keyboard focus')
                desk.send('type', '--clearmodifiers', '--', 'file10')
                wait(lambda: selected() == ['file10.txt'], 'keyboard picks the real file10 row')
                generation = state()['generation']
                (work/'file3.txt').write_bytes(b'equal size')
                expected = [*NUMERIC[:-1], 'file3.txt', NUMERIC[-1]]
                wait(lambda: (value := state())['generation'] > generation and not value['busy']
                     and 'file3.txt' in names(), 'the real watch notices the new file')
                assert subset(expected) == expected and selected() == ['file10.txt']
                record('a live filesystem rescan inserts file3 before file10 and retains the original selection')

                def button(name):
                    wait(lambda: not (value := state())['busy'] and value['generation'] == value['ui'].get('generation'),
                         'current Files layout')
                    desk.control_click('files-state.json', app_id, name)

                before = names()
                button('descending')
                wait(lambda: state()['descending'] and not state()['busy'], 'Name descending')
                assert names() == [*reversed(FOLDERS), *reversed(before[len(FOLDERS):])]
                assert selected() == ['file10.txt']
                record('descending order reverses each group while keeping directories above files')

                button('sort')
                wait(lambda: state()['ui']['sortPopupVisible'], 'the real sort menu is open')
                desk.send('key', 'Down', 'Return')
                wait(lambda: (value := state())['sort'] == 1 and not value['busy']
                     and not value['ui']['sortPopupVisible'], 'Size descending')
                assert names()[-1] == 'file0.txt' and subset(expected) == list(reversed(expected))
                button('descending')
                wait(lambda: not state()['descending'] and not state()['busy'], 'Size ascending')
                assert names()[len(FOLDERS)] == 'file0.txt' and subset(expected) == expected
                assert selected() == ['file10.txt']
                record('size stays the primary key and uses the same natural name comparison for equal-sized entries')
            finally:
                if remote:
                    remote.close(control)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--collation', choices=COLLATION, default='C.UTF-8')
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-natural-sort-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    refs = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
    before = list(map(path_identity, refs))
    sources = ('files/scan.py', 'files/main.py', 'files/Files.qml', 'scripts/verify-files-natural-sort.py',
               'scripts/verify-application-recovery.py', 'scripts/verify-session-profile.py', 'scripts/validation_remote.py')

    def hashes():
        return {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in sources}

    report = dict(passed=False, remote_input=args.remote_input, collation=args.collation, checks=[], sources=hashes())

    def record(name):
        report['checks'].append(name)
        print(name, flush=True)

    try:
        exercise(base, args.remote_input, args.collation, report, record)
        assert before == list(map(path_identity, refs)) and hashes() == report['sources']
        record('the isolated session closes with the reference display untouched')
        report['passed'] = True
    except Exception:
        report['error'] = traceback.format_exc()
        print(report['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(report, indent=2)+'\n')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
