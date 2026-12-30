#!/usr/bin/env python3
"""Exercise Files name filtering and explicit search in an isolated real desktop."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile
import time

from application_model import process_start
from validation import verification_root, wait
from validation_apps import SESSION, desktop, foreground


ROOT = Path(__file__).resolve().parents[1]
FILES = 'org.luma.Files'


def exercise(desk, page, home, out, result):
    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    def read():
        return SESSION['read'](desk.run/'files-state.json')

    def ui():
        return read().get('ui', {})

    def search():
        return ui().get('subfolderSearch') or {}

    def focused():
        return foreground(desk, lambda window: window['id'] == first['id'] and window['pid'] == first['pid'])

    def shot(name):
        page.wait_for_timeout(550)
        assert page.locator('body').get_attribute('data-state') == 'connected' and focused()
        result['screenshots'][name] = hashlib.sha256(page.screenshot(path=out/name)).hexdigest()

    def type_query(query):
        assert focused()
        old = ui()['nameFilterText']
        key('Meta+f')
        wait(lambda: ui()['nameFilterInput'].get('focused') and ui()['nameFilterSelection'] == old,
             'the name filter gets focus and the old query is selected')
        page.keyboard.type(query, delay=20)
        wait(lambda: ui()['nameFilterText'] == query, 'query text reaches Files')

    def expect(query, entries):
        expected = [dict(name=name, detail=folder, folder=False) for name, folder in entries]
        def matches():
            view = ui()
            scope = view.get('subfolderSearch') or {}
            return (view.get('nameFilterText') == query and scope.get('state') == 'ready'
                    and scope.get('results') == expected and scope.get('current') == (0 if entries else -1))
        wait(matches, 'exact visible result names and folders for ' + query)

    def location(path, name):
        state = read()
        return (state['path'] == str(path) and not state['busy'] and not state['error']
                and not state['ui'].get('subfolderSearch') and not state['ui']['nameFilterOpen']
                and [state['rows'][i]['name'] for i in state['selected_rows']] == [name])

    def back(query):
        key('Alt+ArrowLeft')
        wait(lambda: read()['path'] == str(home) and not read()['busy'] and ui()['nameFilterText'] == query
             and not search(), 'Back restores the local filter without restarting a search')

    def reader():
        pid = read().get('search_pid')
        if pid and (start := process_start(pid)):
            return pid, start

    def reaped(child):
        pid, start = child
        wait(lambda: process_start(pid) != start, 'the exact in-flight metadata reader is gone')

    key = page.keyboard.press
    briefs = home/'Briefs'
    briefs.mkdir()
    for relative in ('Budget.txt', 'Briefs/Budget.txt', 'Briefs/Tide.txt', '.Hidden/Tide.txt',
                     'Downloads/Tide.txt', 'Other/remote-url', 'Other/Tide.txt'):
        path = home/relative
        path.parent.mkdir(exist_ok=True)
        path.write_text(relative)
    (home/'Alias').symlink_to(briefs)
    (briefs/'Tide.link').symlink_to(briefs/'Tide.txt')
    policy = desk.run/'config/file-search.json'
    policy.write_text(json.dumps(dict(version=1, locations=['desktop', 'documents'])))
    first = desk.open_app('Files', FILES)
    wait(lambda: focused() and ui().get('nameFilterButton') and not read()['busy'], 'Files is ready')
    type_query('Tide')
    wait(lambda: ui()['searchBelow'].get('enabled') and not search() and not read()['rows'], 'no local matches')
    assert not read()['search_pid']
    shot('01-filter.png')
    record('Current-folder filtering stays local and offers Search Subfolders without clearing Tide')
    desk.click_settled(FILES, lambda: ui()['searchBelow'], 'search the same name in subfolders')
    nested = [('Tide.txt', 'Briefs')]
    expect('Tide', nested)
    shot('02-results.png')
    record('Only Briefs/Tide.txt is shown. Hidden, link, session and excluded locations stay out')
    policy.write_text(json.dumps(dict(version=1, locations=['desktop', 'documents', 'downloads'])))
    expect('Tide', nested + [('Tide.txt', 'Downloads')])
    policy.write_text(json.dumps(dict(version=1, locations=['desktop', 'documents'])))
    expect('Tide', nested)
    record('Changing live location settings updates the scope in both directions')
    desk.click_settled(FILES, lambda: search()['reveal'], 'Show in Folder')
    wait(lambda: location(briefs, 'Tide.txt'), 'the nested Tide document is selected')
    shot('03-revealed.png')
    back('Tide')
    record('Show in Folder selects the requested document, then Back restores the original filter')
    type_query('Budget')
    wait(lambda: len(read()['rows']) == 1 and read()['rows'][0]['name'] == 'Budget.txt', 'one local match')
    desk.click_settled(FILES, lambda: ui()['includeSubfolders'], 'expand with a local match')
    duplicates = [('Budget.txt', ''), ('Budget.txt', 'Briefs')]
    expect('Budget', duplicates)
    key('ArrowDown')
    key('ArrowDown')
    wait(lambda: search()['current'] == 1 and search()['viewport']['focused'], 'keyboard selects the nested result')
    key('Meta+Backspace')
    key('Meta+Shift+n')
    page.wait_for_timeout(250)
    assert search()['current'] == 1 and not read()['task_busy'] and not read()['task']
    assert (home/'Budget.txt').read_text() == 'Budget.txt'
    assert (briefs/'Budget.txt').read_text() == 'Briefs/Budget.txt'
    shot('04-duplicates.png')
    key('Enter')
    wait(lambda: location(briefs, 'Budget.txt'), 'Enter targets the correct same-name file')
    back('Budget')
    record('Duplicate names show their parent folders. Mutating shortcuts do not reach the background list')
    type_query('Budget')
    key('Meta+Enter')
    expect('Budget', duplicates)
    (home/'Budget.txt').rename(home/'previous.txt')
    (home/'Budget.txt').write_text('Replacement')
    key('Enter')
    wait(lambda: search().get('state') == 'changed' and search()['results'] == [], 'reject a replaced file')
    assert read()['path'] == str(home)
    shot('05-changed.png')
    desk.click_settled(FILES, lambda: search()['reveal'], 'Search Again')
    expect('Budget', duplicates)
    key('Enter')
    wait(lambda: location(home, 'Budget.txt'), 'a fresh snapshot can target the replacement')
    record('A replacement is rejected until a fresh search and a new selection')
    type_query('Tide')
    key('Control+Enter')
    expect('Tide', nested)
    type_query('NoMatch')
    expect('NoMatch', [])
    key('Escape')
    wait(lambda: not search() and ui()['nameFilterText'] == 'NoMatch' and ui()['nameFilterInput']['focused'],
         'Escape returns to current-folder filtering with the query intact')
    key('Escape')
    wait(lambda: not ui()['nameFilterOpen'] and ui()['nameFilterText'] == '', 'second Escape clears the filter')
    record('Both keyboard scope shortcuts, an empty result and two-step Escape work')
    bulk = home/'Bulk'
    bulk.mkdir()
    for i in range(8192):
        (bulk/f'Record-{i:04}.txt').touch()
    type_query('Record')
    key('Meta+Enter')
    wait(lambda: search().get('state') == 'limited' and len(search()['results']) == 64, 'bounded result warning')
    shot('06-limit.png')
    record('A large fixture shows the search limit and no more than 64 results')
    key('Control+r')
    child = wait(reader, 'an in-flight metadata reader to cancel')
    key('Escape')
    wait(lambda: not search() and ui()['nameFilterText'] == 'Record' and not read()['search_pid'], 'search is dismissed')
    reaped(child)
    key('Control+Enter')
    child = wait(reader, 'an in-flight reader for a superseded query')
    type_query('Tide')
    expect('Tide', nested)
    reaped(child)
    assert not read()['search_pid']
    record('Escape and a superseding query retire the exact in-flight workers without publishing stale rows')
    key('Control+r')
    child = wait(reader, 'a last search before closing the Files window')
    key('Meta+w')
    wait(lambda: not desk.window(FILES) and not process_start(first['pid']), 'Files closes without an open reader')
    reaped(child)
    launch = next(row for row in SESSION['read'](desk.run/'application-service-state.json')['launches']
                  if row['pid'] == first['pid'] and row['desktop_id'] == FILES+'.desktop')
    assert launch['exit_code'] == 0
    log = (desk.run/'applications'/launch['instance']/'output.log').read_text()
    assert not any(marker in log for marker in ('Traceback', 'CRITICAL', 'ERROR', 'FileSearchResults.qml', 'Files.qml:'))
    record('Window close reaps the active search and Files exits cleanly with no QML errors')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, help='new evidence directory')
    parser.add_argument('--chinese', action='store_true')
    args = parser.parse_args()
    out = (args.output or verification_root(ROOT)/f'files-subfolder-search-{time.time_ns()}').resolve()
    out.mkdir(mode=0o700, parents=True)

    def digests():
        files = ['files/main.py', 'files/Files.qml', 'files/scan.py', 'files/menu_translations.py',
                 'files/FileSearchResults.qml', 'files/folder_search.py', 'files/folder_search_worker.py',
                 'scripts/file_search_worker.py', 'scripts/verify-files-subfolder-search.py']
        return {name: hashlib.sha256((ROOT/name).read_bytes()).hexdigest() for name in files}

    result = dict(passed=False, checks=[], screenshots={}, sources=digests(), chinese=args.chinese)
    try:
        with tempfile.TemporaryDirectory(dir=out) as base:
            env = dict(XDG_DATA_DIRS=str(Path(base)/'empty'), LC_ALL='zh_CN.UTF-8' if args.chinese else 'C.UTF-8')
            with desktop(Path(base), extra_env=env) as (desk, page):
                result['core'] = desk.session['compositor_build']['sha256']
                result['chromium'] = page.context.browser.version
                exercise(desk, page, Path(base)/'home', out, result)
        assert result['sources'] == digests(), 'Files sources changed during verification'
        result['passed'] = True
    finally:
        (out/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(out, flush=True)


if __name__ == '__main__':
    main()
