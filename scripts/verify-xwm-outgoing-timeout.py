#!/usr/bin/env python3
"""Check X11 acknowledgement deadlines without expiring unrelated selections."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import runpy
import tempfile
import time

from control_client import ControlClient
from releasectl import Releases
from selection_fixture import SelectionFixture, build_client
from validation import path_identity, wait
from validation_remote import RemoteInput
from x11_selection_client import X11Selection

ROOT = Path(__file__).resolve().parents[1]
SESSION = runpy.run_path(str(ROOT/'scripts/verify-session-profile.py'))
SELECTION = runpy.run_path(str(ROOT/'scripts/verify-selection-requestor-close.py'))
REFERENCE = (Path('/tmp/.X11-unix/X1'), Path('/tmp/.X1-lock'))
TIMEOUT = 10
HTML = 'text/html'
MARKDOWN = 'text/markdown'
PRIMARY = 'application/x-luma-primary-timeout'
PAYLOADS = {
    HTML: b'<p>Wayland clipboard ready</p>\n' * 17000,
    MARKDOWN: b'## Independent Markdown clipboard\n' * 16000,
    PRIMARY: bytes(range(256)) * 2048,
}


def cases(desk, fixture, raw, record, evidence, baseline):
    _, clipboard = SELECTION['offer_formats'](desk, fixture, raw,
                                             {mime: PAYLOADS[mime] for mime in (HTML, MARKDOWN)})
    _, primary = SELECTION['offer_formats'](desk, fixture, raw, {PRIMARY: PAYLOADS[PRIMARY]}, 'PRIMARY')
    requestor = raw.create('X11 recipient waiting between reads')

    def start(target, mime, generation, field):
        return SELECTION['start_transfer'](raw, fixture, requestor, target, mime, generation, field)

    prop_a, a = start('CLIPBOARD', HTML, clipboard, '_LUMA_HTML')
    began = time.monotonic()
    prop_c, c = start('PRIMARY', PRIMARY, primary, '_LUMA_PRIMARY')
    raw.delete(requestor, prop_c)
    wait(lambda: SELECTION['property_event'](raw, requestor, prop_c), 'primary first data property')
    stored_primary = raw.property_value(requestor, prop_c)
    assert stored_primary[:2] == (raw.atom(PRIMARY), 8) and stored_primary[2] == PAYLOADS[PRIMARY][:65536]
    primary_published = time.monotonic()

    prop_b, b = start('CLIPBOARD', MARKDOWN, clipboard, '_LUMA_MARKDOWN')
    progress_began = time.monotonic()
    time.sleep(5.5)
    assert all(SELECTION['jobs'](fixture)[job]['active'] for job in (a,b,c))
    raw.delete(requestor, prop_b)
    wait(lambda: SELECTION['property_event'](raw, requestor, prop_b), 'progressing Markdown chunk')
    first_chunk = raw.property_value(requestor, prop_b)
    assert first_chunk[:2] == (raw.atom(MARKDOWN), 8)
    assert first_chunk[2] == PAYLOADS[MARKDOWN][:65536]
    header = raw.property_value(requestor, prop_a)

    if baseline:
        time.sleep(max(0, primary_published+TIMEOUT+.6-time.monotonic()))
        state = SELECTION['jobs'](fixture)
        evidence['after_window'] = {'seconds': time.monotonic()-began, 'clipboard': state[a], 'primary': state[c]}
        assert all(state[job]['active'] and state[job]['blocked'] for job in (a,c))
        record('a live requestor still holds both blocked pipes beyond the X11 reply interval')
        return

    def retired():
        state = SELECTION['jobs'](fixture)
        return all(not state[job]['active'] for job in (a,c))
    wait(retired, 'stalled X11 header and data writers retire', TIMEOUT+2)
    elapsed = time.monotonic()-began
    assert TIMEOUT-1 <= elapsed < TIMEOUT+3, elapsed
    state = SELECTION['jobs'](fixture)
    assert all(state[job]['error'] and not state[job]['done'] for job in (a,c))
    assert raw.property_value(requestor, prop_a) == header
    assert raw.property_value(requestor, prop_c) == stored_primary
    evidence['retired'] = {'seconds': elapsed, 'clipboard': state[a], 'primary': state[c]}
    record('unacknowledged header and data expire without overwriting X11 properties')

    time.sleep(max(0, progress_began+TIMEOUT+.35-time.monotonic()))
    survivor = SELECTION['jobs'](fixture)[b]
    assert survivor['active'] and survivor['blocked']
    tail = PAYLOADS[MARKDOWN][len(first_chunk[2]):]
    evidence['survivor_age_seconds'] = time.monotonic()-progress_began
    evidence['surviving'] = SELECTION['finish_transfer'](raw, requestor, MARKDOWN, prop_b, tail)
    record('acknowledging one property renews only that transfer and preserves all its bytes')

    raw.delete(requestor, prop_a)
    raw.delete(requestor, prop_c)
    again, _ = start('CLIPBOARD', HTML, clipboard, '_LUMA_HTML')
    assert again == prop_a
    evidence['retry'] = SELECTION['finish_transfer'](raw, requestor, HTML, again, PAYLOADS[HTML])
    assert raw.take(31, lambda event: event.requestor == requestor) is None
    assert not raw.errors
    record('the same window can re-request the expired property through a fresh transfer')

    check_delayed_batch(fixture, raw, requestor, clipboard, prop_a, prop_b, record, evidence)


def check_delayed_batch(fixture, raw, requestor, generation, prop_a, prop_b, record, evidence):
    table_name = '_LUMA_TIMEOUT_BATCH'
    table = raw.atom(table_name)
    multiple = raw.atom('ATOM_PAIR')
    html_only = [raw.atom(HTML), prop_a]
    announced_requestor = raw.create('X11 batch requestor waiting after notification')
    before = set(SELECTION['jobs'](fixture))

    def blocked_html(status):
        return next((job for job in status['send']['transfers'] if job['id'] not in before
                     and job['source_generation'] == generation and job['active'] and job['blocked']), None)

    raw.change(announced_requestor, table, multiple, html_only, 32)
    raw.convert(announced_requestor, 'MULTIPLE', property_name=table_name)
    announced = wait(lambda: SELECTION['notice_for'](raw, announced_requestor, 'CLIPBOARD', 'MULTIPLE'),
                     'the first batch is announced')
    assert announced.property == table
    stopped_after_notice = fixture.wait(blocked_html, 'the announced batch writer blocks')
    fixture.command('hold-send', MARKDOWN)
    before = set(SELECTION['jobs'](fixture))
    pairs = [raw.atom(HTML), prop_a, raw.atom(MARKDOWN), prop_b]
    raw.change(requestor, table, multiple, pairs, 32)
    raw.convert(requestor, 'MULTIPLE', property_name=table_name)
    wait(lambda: SELECTION['property_event'](raw, requestor, prop_a), 'early HTML INCR header')
    header = raw.property_value(requestor, prop_a)
    assert header[:2] == (raw.atom('INCR'), 32)

    first = fixture.wait(blocked_html, 'early HTML pipe blocks while the second source is held')
    began = time.monotonic()
    time.sleep(TIMEOUT + .5)
    assert SELECTION['notice_for'](raw, requestor, 'CLIPBOARD', 'MULTIPLE') is None
    state = SELECTION['jobs'](fixture)
    expired = state[stopped_after_notice['id']]
    assert not expired['active'] and expired['error'] and not expired['done']
    assert state[first['id']]['active']
    evidence['announced_batch_timeout'] = expired
    record('an announced batch expires while a separate unannounced batch stays alive')
    assert raw.property_value(requestor, prop_a) == header
    assert raw.property_value(requestor, prop_b) == (0, 0, b'')
    fixture.command('resume-send')
    reply = wait(lambda: SELECTION['notice_for'](raw, requestor, 'CLIPBOARD', 'MULTIPLE'), 'batch announced')
    assert reply.property == table
    assert raw.property_value(requestor, table) == (raw.atom('ATOM_PAIR'), 32, pairs)
    wait(lambda: SELECTION['property_event'](raw, requestor, prop_b), 'later Markdown header')
    time.sleep(.3)
    assert SELECTION['jobs'](fixture)[first['id']]['active']
    evidence['batch'] = {
        'waiting_seconds': time.monotonic()-began,
        HTML: SELECTION['finish_transfer'](raw, requestor, HTML, prop_a, PAYLOADS[HTML]),
        MARKDOWN: SELECTION['finish_transfer'](raw, requestor, MARKDOWN, prop_b, PAYLOADS[MARKDOWN]),
    }
    raw.delete(requestor, table)
    assert raw.take(31, lambda event: event.requestor == requestor) is None
    record('MULTIPLE starts its acknowledgement window only when the aggregate notice is sent')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--remote-input', action='store_true')
    parser.add_argument('--expect-unbounded-wait', action='store_true')
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    args = parser.parse_args()
    options = {}
    package = None
    if args.installed_bundle:
        store, name = args.installed_bundle
        releases = Releases(Path(store))
        product, package = releases.validate(name)
        options = dict(session_root=product, launcher=['/usr/bin/python3', str(ROOT/'scripts/releasectl.py'),
                                                       '--store', str(releases.store), 'launch', '--bundle', name, '--'])
    base = Path(tempfile.mkdtemp(prefix='selection-outgoing-timeout-', dir=ROOT/'.local/verification'))
    print(base, flush=True)
    run, home = base/'session', base/'home'
    home.mkdir(mode=0o700)
    before = tuple(map(path_identity, REFERENCE))
    result = dict(passed=False, remote=args.remote_input, baseline=args.expect_unbounded_wait,
                  bundle_commit=package and package['commit'], checks=[], evidence={})

    def record(check):
        result['checks'].append(check)
        print(check, flush=True)

    try:
        binary = build_client(base/'build')
        with SESSION['launch'](run, home, None, remote=args.remote_input, demo=False,
                               extra_args=('--with-x11',), **options) as (_, session):
            result['compositor_build'] = session['compositor_build']
            with ControlClient(session['runtime']) as control, SelectionFixture(binary, session, run) as fixture, \
                    closing(X11Selection(session['xwayland_display'], session['xwayland_authority'])) as raw:
                remote = RemoteInput(session, run, control) if args.remote_input else None
                try:
                    desktop = SESSION['Desktop'](run, session, control, remote)
                    cases(desktop, fixture, raw, record, result['evidence'], args.expect_unbounded_wait)
                finally:
                    if remote:
                        remote.close(control)
        assert before == tuple(map(path_identity, REFERENCE))
        if package:
            assert releases.validate(name)[1] == package
        result['passed'] = True
    except Exception as error:
        result['error'] = str(error)
        raise
    finally:
        (base/'result.json').write_text(json.dumps(result, indent=2)+'\n')


if __name__ == '__main__':
    main()
