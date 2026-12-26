#!/usr/bin/env python3
"""Verify current-folder name filtering with local or authenticated RFB input."""
import argparse
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import traceback

from capture import capture
from control_client import ControlClient
from releasectl import Releases
from validation import wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP = runpy.run_path(str(ROOT/'scripts/verify-application-recovery.py'))
HELPERS, FILES = APP['helpers'], APP['FILES']

REVIEW = ('Review folder', 'Review 2.txt', 'Review 10.txt')


def exercise(desk, home, record, *, screenshot, worktree):
    destination = home/'Drop'
    destination.mkdir()
    (home/REVIEW[0]).mkdir()
    (home/REVIEW[0]/'Child.txt').write_text('Nested file')
    (home/REVIEW[0]/'CAFÉ').write_text('Composed name used as the paste source')
    for name in (*REVIEW[1:], 'Other.txt', 'Cafe\u0301 [draft].txt', 'Straße.txt'):
        (home/name).write_text(name)
    for index in range(64):
        (home/f'Notes {index:02d}.txt').touch()
    desk.open_app('Files', FILES)
    APP['expect_tabs'](desk.run, [home], 0)

    def state():
        return APP['files_state'](desk.run)

    def view():
        return state().get('ui', {})

    def names(snapshot):
        return tuple(row['name'] for row in snapshot['rows'])

    def selection(snapshot):
        return {snapshot['rows'][i]['name'] for i in snapshot['selected_rows']}

    def current_reader(snapshot):
        return next(event['pid'] for event in reversed(snapshot['events']) if event['event'] == 'reader_started')

    def box(name):
        return wait(lambda: (value := view().get(name, {})).get('width') and value, f'Files shows {name}')

    def ready(query, ordered=None):
        return wait(lambda: not (snapshot := state())['busy']
                    and (ui := snapshot.get('ui', {})).get('nameFilterText') == query
                    and ui.get('generation') == snapshot['generation']
                    and (ordered is None or names(snapshot) == tuple(ordered)) and snapshot,
                    f'Files presents the current results for {query!r}')

    def filter_names(query, ordered=None, *, paste=False):
        previous = view().get('nameFilterText', '')
        desk.send('key', 'ctrl+f')
        wait(lambda: (ui := view()).get('nameFilterInput', {}).get('focused')
             and ui['nameFilterSelection'] == previous, 'the filter field focuses and selects the current query')
        if paste:
            desk.send('key', 'ctrl+v')
        else:
            desk.send('type', '--clearmodifiers', '--', query)
        return ready(query, ordered)

    initial = ready('')
    if worktree:
        filter_names('Review', REVIEW)
        field, clear = box('nameFilterInput'), box('clearQuery')
        assert field['x'] < clear['x'] and clear['x'] + clear['width'] <= field['x'] + field['width']
        desk.click(desk.window(FILES), clear)
        ready('', names(initial))
        wait(lambda: view()['nameFilterInput'].get('focused') and not view()['clearQuery'],
             'clearing the query keeps the field ready for typing')
        desk.send('key', 'Escape')
        wait(lambda: not view()['nameFilterOpen'], 'Escape dismisses the cleared filter')
        record('inline clear restores all rows without closing the filter')
    desk.send('key', 'Home', 'key', 'ctrl+a')
    wait(lambda: len(state()['selected_rows']) == len(initial['rows']), 'the original list selects all items')
    filtered = filter_names('rEvIeW', REVIEW)
    assert selection(filtered) == set(REVIEW) and current_reader(filtered) == current_reader(initial)
    record('literal case-folded filtering projects the current rows without restarting their directory watcher')

    one = filter_names('Review 2', (REVIEW[1],))
    assert selection(one) == {REVIEW[1]}
    restored = filter_names('Review', REVIEW)
    assert selection(restored) == {REVIEW[1]}
    record('narrowing removes excluded items from the selection and broadening does not select them again')

    desk.send('key', 'ctrl+1')
    wait(lambda: view().get('iconView') and view()['nameFilterOpen'], 'the grid is filtered in the same window')
    assert selection(ready('Review', REVIEW)) == {REVIEW[1]}
    desk.send('key', 'ctrl+2')
    wait(lambda: not view()['iconView'], 'the corresponding filtered list returns')
    if screenshot:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-name-filter.png',
                desk.session['host_window'])
    # The view flag changes before Qt repositions the inline toolbar. The
    # old center can hit the adjacent sort picker. Click exactly once.
    before, arrow = desk.window(FILES), box('descending')
    desk.click_settled(FILES, lambda: view().get('descending'), 'the list sort arrow settles')
    desc = (REVIEW[0], REVIEW[2], REVIEW[1])
    try:
        wait(lambda: state()['descending'] and names(state()) == desc, 'descending order updates the filtered view')
    except AssertionError:
        metrics = desk.control.request('metrics')
        (desk.run/'sort-failure.json').write_text(json.dumps(dict(
            before=before, arrow=arrow, after=desk.window(FILES), ui=view(), rows=names(state()),
            descending=state()['descending'], outputs=desk.state()['outputs'],
            pointer={k:v for k,v in metrics.items() if k.startswith('pointer_')},
        ), indent=2)+'\n')
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'sort-failure.png',
                desk.session['host_window'])
        raise
    desk.send('key', 'ctrl+t')
    APP['expect_tabs'](desk.run, [home, home], 1)
    assert len(ready('')['rows']) == len(initial['rows']) and not view()['nameFilterOpen']
    desk.send('key', 'ctrl+shift+Tab')
    APP['expect_tabs'](desk.run, [home, home], 0)
    assert selection(ready('Review', desc)) == {REVIEW[1]}
    assert view()['nameFilterOpen']
    record('list and grid share one projection, and each tab restores its own filter and sort')

    (home/'Review 11.txt').write_text('New matching file')
    (home/'Nonmatching.png').write_text('Other new file')
    observed = (REVIEW[0], 'Review 11.txt', REVIEW[2], REVIEW[1])
    assert selection(ready('Review', observed)) == {REVIEW[1]}
    (home/'Review 11.txt').rename(home/'Gone.txt')
    ready('Review', desc)
    record('directory changes insert and remove only live matching items in the existing sort order')

    # Copy an actual composed Unicode filename through the isolated Wayland
    # clipboard. The validation drivers' direct typing is ASCII-only.
    source = home/REVIEW[0]
    APP['navigate'](desk, source)
    APP['expect_tabs'](desk.run, [source, home], 0)
    ready('')
    item = wait(lambda: next((row['geometry'] for row in view()['visibleRows'] if row['name'] == 'CAFÉ'), None),
                'the composed filename is visible in the nested folder')
    desk.click(desk.window(FILES), item)
    wait(lambda: selection(state()) == {'CAFÉ'}, 'the real filename is selected')
    desk.send('key', 'F2')
    wait(lambda: view()['operationVisible'] and view()['operationKind'] == 'rename'
         and view()['destinationText'] == 'CAFÉ' and view()['destination']['focused'], 'the rename editor exposes the source')
    desk.send('key', 'ctrl+a', 'key', 'ctrl+c', 'key', 'Escape')
    wait(lambda: not view()['operationVisible'], 'the rename dialog closes without changing the source')
    desk.send('key', 'alt+Left')
    APP['expect_tabs'](desk.run, [home, home], 0)
    assert selection(ready('Review', desc)) == {REVIEW[1]}
    filter_names('CAFÉ', ('Cafe\u0301 [draft].txt',), paste=True)
    filter_names('[draft]', ('Cafe\u0301 [draft].txt',))
    filter_names('STRASSE', ('Straße.txt',))
    filter_names('no-such-file', ())
    assert view()['emptyListingText'] == 'No matching names' and not state()['selected_rows']
    if worktree:
        wait(lambda: view()['emptyFolderArtVisible'] and not view()['emptyBands'], 'empty search replaces bands')
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-no-match.png',
                    desk.session['host_window'])
    desk.send('key', 'Escape')
    full = ready('')
    if worktree:
        assert not view()['emptyFolderArtVisible']
        record('empty search clears the row bands and Escape removes the empty state')
    assert 'Gone.txt' in names(full) and 'Nonmatching.png' in names(full)
    assert not view()['nameFilterOpen'] and view()['listingFocused']
    assert names(full)[:2] == (REVIEW[0], destination.name) and full['descending']
    record('Unicode and punctuation use literal matching, and Escape restores the complete ordered folder')

    filter_names('Review 2', (REVIEW[1],))
    desk.send('key', 'Return', 'key', 'ctrl+a')
    wait(lambda: selection(state()) == {REVIEW[1]} and view()['listingFocused'], 'Select All acts on visible results')
    desk.send('key', 'space')
    wait(lambda: view()['previewOpened'] and view()['previewTextLength'] > 0, 'Quick Preview opens the matching text file')
    desk.send('key', 'ctrl+f')
    wait(lambda: view()['previewFindOpen'] and not view()['nameFilterInput']['focused'],
         'the preview receives Ctrl+F while its folder filter stays in place')
    desk.send('key', 'Escape')
    wait(lambda: not view()['previewFindOpen'], 'Escape closes the preview search')
    desk.send('key', 'Escape')
    wait(lambda: not view()['previewVisible'] and view()['listingFocused'], 'the original filtered list regains focus')
    ready('Review 2', (REVIEW[1],))
    record('Ctrl+F in Quick Preview opens its own Find field and preserves the folder filter')

    desk.send('key', 'ctrl+c')
    APP['navigate'](desk, destination)
    APP['expect_tabs'](desk.run, [destination, home], 0)
    ready('', ())
    assert not view()['nameFilterOpen']
    desk.send('key', 'ctrl+v')
    copied = destination/REVIEW[1]
    wait(copied.is_file, 'the actual Clipboard copy writes the matching file')
    ready('', (REVIEW[1],))
    assert copied.read_bytes() == (home/REVIEW[1]).read_bytes()
    record('copy uses only the visible selection and navigation starts the next folder with a cleared filter')

    filter_names('No match', ())
    desk.send('key', 'Return')
    wait(lambda: view()['listingFocused'], 'the empty filtered list takes keyboard focus')
    desk.send('key', 'alt+Left')
    APP['expect_tabs'](desk.run, [home, home], 0)
    assert selection(ready('Review 2', (REVIEW[1],))) == {REVIEW[1]}
    assert view()['nameFilterOpen'] and view()['listingFocused']
    desk.send('key', 'alt+Right')
    APP['expect_tabs'](desk.run, [destination, home], 0)
    assert not selection(ready('No match', ()))
    wait(lambda: view()['emptyListingText'] == 'No matching names' and view()['listingFocused'],
         'the restored empty list reports no matches and retains keyboard focus')
    record('Back and Forward restore each visit’s filter, selection and keyboard focus')

    desk.send('key', 'ctrl+w')
    APP['expect_tabs'](desk.run, [home], 0)
    assert len(ready('')['rows']) == len(initial['rows']) + 2 and not view()['nameFilterOpen']
    desk.send('key', 'ctrl+shift+T' if desk.remote else 'ctrl+shift+t')
    APP['expect_tabs'](desk.run, [destination, home], 0)
    assert not selection(ready('No match', ()))
    desk.send('key', 'alt+Left')
    APP['expect_tabs'](desk.run, [home, home], 0)
    assert selection(ready('Review 2', (REVIEW[1],))) == {REVIEW[1]}
    record('reopening a tab restores its filter, distinct history views and original tab order')

    APP['navigate'](desk, source)
    APP['expect_tabs'](desk.run, [source, home], 0)
    ready('')
    desk.send('key', 'alt+Right')
    APP['expect_tabs'](desk.run, [source, home], 0)
    ready('')
    desk.send('key', 'alt+Left')
    APP['expect_tabs'](desk.run, [home, home], 0)
    ready('Review 2', (REVIEW[1],))
    desk.send('key', 'Escape')
    assert len(ready('')['rows']) == len(initial['rows']) + 2 and not view()['nameFilterOpen']
    record('a new branch clears the filter for the new visit and discards the old Forward view')

    if desk.remote:
        desk.remote.configure_output(640, 480, 1.5)
        frame = wait(lambda: (ui := view()).get('scale') == 1.5 and ui['resizeFrame']['width'] <= 640
                     and not desk.window(FILES)['layout_pending'] and ui['resizeFrame'],
                     'Files fits the settled fractional output')
        window = desk.window(FILES)
        corner = next(handle for handle in frame['handles'] if handle['name'] == 'bottomRight')
        offset = window['geometry_offset']
        x = round((window['x']-offset['x']+frame['origin']['x']+corner['x']+corner['w']/2)*1.5)
        y = round((window['y']-offset['y']+frame['origin']['y']+corner['y']+corner['h']/2)*1.5)
        desk.send('mousemove', x, y, 'mousedown', 1)
        try:
            wait(lambda: view()['resizeFrame']['lastRequest'] == {'edges': corner['edges'], 'sent': True},
                 'Files starts a real interactive resize')
            wait(lambda: desk.control.request('metrics').get('pointer_resize_window') == window['id'],
                 'the compositor accepts the Files resize before the first motion')
            desk.send('mousemove', x-round((frame['width']-400)*1.5), y-round((frame['height']-235)*1.5))
            wait(lambda: view().get('shortBrowser'), 'the remote window reaches the short layout')
        finally:
            desk.send('mouseup', 1)
    else:
        subprocess.run(['xdotool', 'windowsize', '--sync', str(desk.session['host_window']), '360', '220'],
                       env=desk.env, check=True, timeout=5)
    wait(lambda: view().get('shortBrowser') and not desk.window(FILES)['layout_pending'],
         'Files settles in the short layout')
    for _ in range(4):
        window = desk.window(FILES)
        button = box('nameFilterButton')
        offset = window['geometry_offset']
        output = desk.state()['outputs'][0]
        area = output['work_area']
        # The compositor fits a minimum-height surface into an even shorter work area.
        fit = min(1, area['width']/window['width'], area['height']/window['height'])
        origin = {
            axis: max(area[axis], min(window[axis], area[axis]+area[extent]-window[extent]*fit))
            if fit < 1 else window[axis]
            for axis, extent in (('x', 'width'), ('y', 'height'))
        }
        desk.send('mousemove',
                  round((origin['x']+(button['x']+button['width']/2-offset['x'])*fit)*output['scale']),
                  round((origin['y']+(button['y']+button['height']/2-offset['y'])*fit)*output['scale']))
        try:
            wait(lambda: view().get('nameFilterHovered'), 'the pointer reaches the visible filter button', 1)
            break
        except AssertionError:
            # Layout can finish one frame after the window reports the short size.
            continue
    else:
        capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-short-filter-hit.png',
                desk.session['host_window'])
        (desk.run/'files-short-filter-hit.json').write_text(json.dumps({
            'window': window, 'ui': view(), 'outputs': desk.state()['outputs'],
        }, indent=2) + '\n')
        raise AssertionError('The short toolbar never presents the filter button under its reported coordinates')
    desk.send('click', 1)
    wait(lambda: view()['nameFilterInput'].get('focused'), 'the short toolbar opens and focuses its filter')
    desk.send('type', '--clearmodifiers', '--', 'Review 2')
    ready('Review 2', (REVIEW[1],))
    shelf = view()
    editor = shelf['nameFilterInput']
    assert not shelf['addressVisible'] and editor['width'] > 30
    assert editor['x'] + editor['width'] <= shelf['resizeFrame']['width']
    if worktree:
        desk.send('type', '--clearmodifiers', '--', 'zzz')
        ready('Review 2zzz', ())
        wait(lambda: (ui := view())['emptyListingText'] == 'No matching names'
             and not ui['emptyFolderArtVisible'] and not ui['emptyBands'], 'short empty result keeps text only')
        if screenshot:
            capture(desk.session['display'], desk.session['xauthority'], desk.run/'files-short-no-match.png',
                    desk.session['host_window'])
        record('short empty results preserve the text without an illustration')
    desk.send('key', 'ctrl+l')
    wait(lambda: view()['addressVisible'] and view()['address']['focused'] and not view()['nameFilterOpen'],
         'the address shortcut restores its field in the short toolbar')
    assert len(ready('')['rows']) == len(initial['rows']) + 2
    record('the short toolbar exposes a usable filter and Ctrl+L returns to the full address field')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--screenshot', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    base = Path(tempfile.mkdtemp(prefix='files-name-filter-', dir=ROOT/'.local/verification'))
    home, run, profile = (base/name for name in ('home', 'session', 'profile'))
    home.mkdir()
    product, bundle, launch = ROOT, None, HELPERS.launch
    if args.installed_bundle:
        product, bundle, launch = HELPERS.installed_launch(*args.installed_bundle)
    result = dict(passed=False, remote_input=args.remote_input, checks=[])
    if bundle:
        result['bundle'] = {key: bundle[key] for key in ('name', 'commit', 'profile')}
    paths = [(product, name) for name in ('files/main.py', 'files/Files.qml', 'scripts/filename_jump.py')]
    paths.extend((ROOT, 'scripts/'+name) for name in ('verify-files-name-filter.py', 'verify-session-profile.py'))

    def hashes():
        return {name: hashlib.sha256((folder/name).read_bytes()).hexdigest() for folder, name in paths}

    result['sources'] = hashes()

    def record(name):
        result['checks'].append(name)
        print(name, flush=True)

    try:
        with launch(run, home, profile, remote=args.remote_input, demo=False,
                    extra_args=('--profile', 'release')) as (_, session), ControlClient(session['runtime']) as control:
            result['core'] = session['compositor_build']['sha256']
            if bundle:
                assert Path('/proc', str(session['compositor_pid']), 'exe').resolve(strict=True) == (
                    product/'target'/bundle['profile']/'luma-compositor')
            remote = RemoteInput(session, run, control) if args.remote_input else None
            try:
                exercise(HELPERS.Desktop(run, session, control, remote), home, record, screenshot=args.screenshot, worktree=not args.installed_bundle)
            finally:
                if remote:
                    remote.close(control)
        result['sources_unchanged'] = result['sources'] == hashes()
        assert result['sources_unchanged']
        if bundle:
            store, name = args.installed_bundle
            assert Releases(Path(store)).validate(name) == (product, bundle)
            result['sealed_after_run'] = True
        result['passed'] = True
    except Exception:
        result['error'] = traceback.format_exc()
        print(result['error'], flush=True)
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(base, flush=True)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
