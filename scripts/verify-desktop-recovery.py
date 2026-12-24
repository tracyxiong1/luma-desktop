#!/usr/bin/env python3
"""Reopen Files and a local document through the public desktop launcher."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import runpy
import tempfile

from control_client import ControlClient
from validation import wait
from validation_remote import RemoteInput

ROOT = Path(__file__).resolve().parents[1]
documents = runpy.run_path(str(ROOT/'scripts/verify-document-recovery.py'))
apps = documents['recovery']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    launcher = [str(ROOT/'luma'), 'desktop', '--low-bandwidth']
    if args.installed_bundle:
        launcher += ['--installed-bundle', *args.installed_bundle]
    base = Path(tempfile.mkdtemp(prefix='desktop-recovery-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    home, profile = base/'home', base/'profile'
    home.mkdir(mode=0o700)
    path = home/'中文.txt'
    title = 'Luma 中文'
    path.write_text(title, encoding='utf-8')
    report = dict(launcher=launcher, passed=False)
    for stage in ('original', 'return'):
        run = base/stage
        with apps.helpers.launch(run, home, profile, launcher=launcher, demo=False,
                                 restore_apps=True, restore_documents=True) as (_, session), \
                ControlClient(session["runtime"]) as control, ExitStack() as cleanup:
            remote = RemoteInput(session, run, control)
            cleanup.callback(remote.close, control)
            desk = apps.helpers.Desktop(run, session, control, remote)
            if stage == 'original':
                documents['install_reader'](base, profile)
                files = desk.open_app('Files', apps.FILES)
                reader = documents['open_document'](desk, files, path)
                wait(lambda: apps.saved(profile/'state/applications.json', {apps.FILES_ID}),
                     'Files checkpoint')
                wait(lambda: [d.content.uris[0] for d in documents['checkpoint'](
                    profile/'state/document-recovery.json')] == [path.as_uri()], 'document checkpoint')
            else:
                files = wait(lambda: desk.window(apps.FILES), 'Files restored without input')
                reader = wait(lambda: next((w for w in documents['document_windows'](control)
                                            if w['title'] == title), None), 'document restored without input')
            report[stage] = dict(files=files['pid'], reader=reader['pid'], title=reader['title'])
    assert all(report['original'][app] != report['return'][app] for app in ('files', 'reader'))
    report['passed'] = True
    (base/'result.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')


if __name__ == '__main__':
    main()
