#!/usr/bin/env python3
"""Use the real Launcher to rank localized application names and keywords."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import time

from application_model import install_fixture_entry
from control_client import ControlClient
from validation import path_identity, wait
from validation_remote import RemoteInput


ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'org.luma.LauncherProbe'
EXACT = APP_ID + '.desktop'
PREFIX = 'org.luma.SearchPrefix.desktop'
KEYWORD = 'org.luma.SearchKeyword.desktop'
COMMENT = 'org.luma.SearchComment.desktop'
HIDDEN = 'org.luma.SearchHidden.desktop'
CHINESE = 'org.luma.SearchChinese.desktop'
MIXED = 'org.luma.SearchMixed.desktop'
LITERAL = 'org.luma.SearchLiteral.desktop'
HAN_NAME = 'org.luma.SearchHanName.desktop'
TRADITIONAL = 'org.luma.SearchTraditional.desktop'

spec = importlib.util.spec_from_file_location('session_validation', ROOT/'scripts/verify-session-profile.py')
helpers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helpers)


def exercise(desk, record):
    run = desk.run

    def shell():
        return helpers.read(run/'shell-state.json')

    def install(identity, name, extra, *, visible=True):
        command = [ROOT/'.local/venv/bin/python', ROOT/'tests/clients/launcher_probe.py']
        if identity == CHINESE:
            command.append('pinyin-target')
        is_probe = identity in (EXACT, CHINESE)
        path = install_fixture_entry(run/'data', identity, name, command if is_probe else ['/bin/true'],
                                     visible=visible, app_ids=[APP_ID] if is_probe else ())
        with path.open('a') as entry:
            entry.write(extra)
        return path

    install(EXACT, 'Default label', 'Name[fr_CA]=Café Lumascope\nGenericName[fr]=Classeur Carter\n'
            'Keywords=unlocalizedonly;\nKeywords[fr]=wenjian;zoom\\;plan;viewer;\n')
    install(PREFIX, 'Café Lumascope Viewer', 'GenericName=Photo library\n')
    install(KEYWORD, 'Aardvark', 'Keywords=cafe lumascope;viewer;\n')
    install(COMMENT, 'Aardwolf', 'Comment=Help with cafe lumascope viewer\n')
    install(HIDDEN, 'Hidden', 'Keywords=cafe lumascope;hiddenalias;\n', visible=False)
    chinese_entry = install(CHINESE, 'Atlas Editor', 'Name[zh_CN]=重庆地图\n')
    install(MIXED, 'Studio 绿洲', '')
    install(LITERAL, 'Chongqingditu', '')
    install(HAN_NAME, '音乐播放器', '')
    install(TRADITIONAL, '文件瀏覽器', '')

    def open_launcher():
        wait(lambda: shell().get('application_service_ready'), 'ready application directory')
        desk.send('keydown', 'Super_L', 'key', 'F6', 'keyup', 'Super_L')
        wait(lambda: shell().get('switcher_ui', {}).get('dock_focus') == 'launcher', 'trusted keyboard entry to Launcher')
        desk.send('key', 'space')
        wait(lambda: shell().get('switcher_ui', {}).get('catalog_popup_native_focused'), 'real Launcher popup focus')

    open_launcher()
    targets = {EXACT, PREFIX, KEYWORD, COMMENT, CHINESE, MIXED, LITERAL, HAN_NAME, TRADITIONAL}
    wait(lambda: targets <= {e['desktop_id'] for e in shell().get('application_catalog', [])}, 'localized fixture catalog')

    def search(query, expected):
        desk.send('key', 'ctrl+a')
        desk.send('type', '--clearmodifiers', query)
        view = wait(lambda: (s if (s := shell()).get('catalog_query') == query else None), 'real search edit')
        actual = [entry['desktop_id'] for entry in view['filtered_catalog']]
        assert actual == expected, (query, actual, expected)
        return view['filtered_catalog']

    first = search('CaFe lumascope', [EXACT, PREFIX, KEYWORD, COMMENT])
    assert first[0]['name'] == 'Café Lumascope'
    record('accent-insensitive exact name ranks above prefix, keyword and comment')
    second = search('lumascope cafe', [EXACT, PREFIX, KEYWORD, COMMENT])
    assert [e['id'] for e in first] == [e['id'] for e in second]
    moved = search('viewer cafe lumascope', [PREFIX, EXACT, KEYWORD, COMMENT])
    assert {e['desktop_id']: e['id'] for e in first} == {e['desktop_id']: e['id'] for e in moved}
    record('search terms can be reordered and results can move without changing application identities')
    search('wenjian carter', [EXACT])
    search('zoom;plan', [EXACT])
    record('localized keyword, generic name and escaped semicolon are searchable')
    search('unlocalizedonly', [])
    search('hiddenalias', [])
    record('non-selected locale keyword and NoDisplay entry are absent')
    search('org.luma.SearchComment.desktop', [COMMENT])
    record('older desktop-ID lookup remains available')
    for query, identity in (('biji', 'Notes'), ('shezhi', 'Settings'), ('wenjian manager', 'Files')):
        search(query, ['org.luma.'+identity+'.desktop'])
    record('built-in Notes, Settings and Files have usable pinyin search aliases')
    results = search('chongqingditu', [LITERAL, CHINESE])
    assert [row['name'] for row in results] == ['Chongqingditu', 'Atlas Editor']
    search('chong qing di tu', [LITERAL, CHINESE])
    record('phrase-aware pinyin finds a localized Chinese name while a literal match ranks first')
    search('cqdt', [CHINESE])
    search('yybfq', [HAN_NAME])
    search('yinyuebofangqi', [HAN_NAME])
    search('wenjianliulanqi', [TRADITIONAL])
    record('initials and full pinyin find installed Simplified and Traditional labels without manual search keywords')
    for query in ('studio lvzhou', 'studio luzhou', 'studio lz'):
        result, = search(query, [MIXED])
        assert result['name'] == 'Studio 绿洲'
    record('mixed Latin and Han names support both v and u input and keep their original label')
    search('cafe lumascope', [EXACT, PREFIX, KEYWORD, COMMENT])
    desk.send('key', 'Return')
    target = wait(lambda: desk.window(APP_ID), 'exact result launches the real Qt client')
    wait(lambda: desk.window(APP_ID)['active'] and not shell()['catalog_popup_visible'], 'exact result receives focus')
    launches = helpers.read(run/'application-service-state.json')['launches']
    assert [item['desktop_id'] for item in launches] == [EXACT]
    assert launches[0]['pid'] == target['pid']
    desk.send('type', '--clearmodifiers', 'ranked-search')
    probe = run/'applications'/launches[0]['instance']/'probe.json'
    wait(lambda: helpers.read(probe).get('windows', [{}])[0].get('text') == 'ranked-search', 'exact result receives text')
    record('Return launches only the highest-ranked target and the real client receives keyboard input')

    open_launcher()
    before, = search('cqdt', [CHINESE])
    temporary = chinese_entry.with_suffix('.tmp')
    temporary.write_text(chinese_entry.read_text().replace('Name[zh_CN]=重庆地图', 'Name[zh_CN]=重庆公交'))
    temporary.replace(chinese_entry)
    wait(lambda: shell().get('filtered_catalog') == [] and shell()['catalog_query'] == 'cqdt',
         'an installed translation change removes its old pronunciation from the open query')
    after, = search('cqgj', [CHINESE])
    assert after['id'] == before['id'] and after['entry_fingerprint'] == before['entry_fingerprint']
    record('changing a translated label replaces live aliases without changing the launch identity')
    desk.send('key', 'Return')
    launched = wait(lambda: next((item for item in helpers.read(run/'application-service-state.json').get('launches', [])
                                  if item['desktop_id'] == CHINESE and item['state'] == 'running'), None),
                    'generated alias launches the original desktop-file target')
    wait(lambda: any(w['pid'] == launched['pid'] and w['active'] for w in desk.state()['windows'])
         and not shell()['catalog_popup_visible'], 'the selected application is focused')
    launched_probe = run/'applications'/launched['instance']/'probe.json'
    assert helpers.read(launched_probe)['argv'] == ['pinyin-target']
    record('a pinyin result uses the original desktop-file ID and command arguments')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    args = parser.parse_args()
    base = ROOT/'.local/verification'/f'launcher-search-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}'
    home, run = base/'home', base/'session'
    home.mkdir(parents=True, mode=0o700)
    sources = [Path(__file__), ROOT/'shell/main.py', ROOT/'shell/Shell.qml', ROOT/'scripts/desktop_catalog.py',
               ROOT/'scripts/application_model.py', ROOT/'scripts/application_service.py', ROOT/'scripts/run-session.py',
               ROOT/'scripts/validation_remote.py', ROOT/'scripts/verify-session-profile.py',
               ROOT/'tests/clients/launcher_probe.py', ROOT/'shell/catalog_search.py', ROOT/'scripts/launcher_pinyin.py',
               ROOT/'shell/search-requirements.txt']
    hashes = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sources if p.exists()}
    result = dict(passed=False, checks=[], source_sha256=hashes,
                  input_mode='authenticated RFB' if args.remote_input else 'native XTEST')
    paths = [Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock')]
    before = [path_identity(path) for path in paths]

    def record(name):
        result['checks'].append(dict(name=name, passed=True))
        print(name, flush=True)

    try:
        locale = dict(LC_ALL='', LC_MESSAGES='fr_CA.UTF-8', LANG='C.UTF-8', XDG_DATA_DIRS=str(base/'system-data'))
        with helpers.launch(run, home, None, remote=args.remote_input, demo=False, extra_env=locale) as (_, session):
            result['running_core_sha256'] = session['compositor_build']['sha256']
            with ControlClient(session['runtime']) as control:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    exercise(helpers.Desktop(run, session, control, remote), record)
                finally:
                    if remote:
                        remote.close(control)
        assert [path_identity(path) for path in paths] == before
        record('isolated session cleans up and the reference display stays intact')
        result['passed'] = True
    except Exception as error:
        result['error'] = repr(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')
        print(base, flush=True)


if __name__ == '__main__':
    main()
