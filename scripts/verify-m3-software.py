#!/usr/bin/env python3
"""Run the short M3 software matrix against one sealed desktop bundle."""

import argparse
from pathlib import Path

from software_matrix import run_matrix


def case_lanes(flatpak_fixture=None):
    flatpak = ('--flatpak-fixture', str(flatpak_fixture)) if flatpak_fixture else ()
    search, applications, documents, recovery, terminal, actions = [], [], [], [], [], []
    open_with = []
    for mode in ('native', 'rfb'):
        remote = ('--remote-input',) if mode == 'rfb' else ()
        search.extend((
            (f'{mode}-launcher-search', 'verify-launcher-search.py', remote),
            (f'{mode}-file-search', 'verify-file-search.py', (*remote, '--short-results')),
        ))
        applications.extend((
            (f'{mode}-gtk4-menu', 'verify-gtk4-application-menu.py', remote),
            (f'{mode}-gtk4-xwayland-menu', 'verify-gtk4-application-menu.py',
             (*remote, '--xwayland', '--typeahead-confirmation')),
            (f'{mode}-notification-center', 'verify-notifications.py', (*remote, '--center')),
            (f'{mode}-notification-recovery', 'verify-notifications.py', (*remote, '--recovery')),
        ))
        documents.extend((
            (f'{mode}-compact-preview', 'verify-preview-mixed-dpi.py', (*remote, '--compact-toolbar')),
            (f'{mode}-preview-switching', 'verify-files.py',
             (*remote, '--preview-burst', '--preview-link-target', '--preview-pdf-target',
              '--preview-neighbors', '--preview-password', '--preview-animation')),
            (f'{mode}-preview-text-wrap', 'verify-files.py', (*remote, '--preview-text-find')),
            (f'{mode}-document-permissions', 'verify-document-permission-persistence.py', (*remote, *flatpak)),
            (f'{mode}-document-logout', 'verify-document-permission-persistence.py',
             (*remote, *flatpak, '--stock-restriction-recovery', '--exit-before-recovery')),
        ))
        recovery.extend((
            (f'{mode}-session-bus-recovery', 'verify-core-recovery.py', ('--session-bus-only', mode)),
            (f'{mode}-logind-recovery', 'verify-logind-core-recovery.py', remote),
            (f'{mode}-logind-resume-output', 'verify-logind-resume-output.py', remote),
        ))
        terminal.append((f'{mode}-terminal-launcher', 'verify-terminal-launcher.py', remote))
        actions.append((f'{mode}-system-actions', 'verify-system-actions.py', remote))
        open_with.extend((
            (f'{mode}-preview-open-with', 'verify-open-with.py', (*remote, '--preview-open-with')),
            (f'{mode}-open-with-keyboard', 'verify-open-with.py', (*remote, '--chooser-keyboard', '--compact-chooser')),
        ))
    actions.append(('native-system-actions-compact', 'verify-system-actions.py',
                    ('--short-output', '--short-height', '240')))
    for backend in ('wayland', 'x11'):
        recovery.append((f'chromium-{backend}-recovery', 'verify-chromium-document-recovery.py',
                         ('--backend', backend)))
    clipboard = (
        ('native-clipboard-keyboard', 'verify-clipboard-history.py', ('--keyboard',)),
        ('native-clipboard-png', 'verify-clipboard-history.py', ('--images',)),
        ('native-clipboard-formatting', 'verify-clipboard-history.py', ('--formatting',)),
        ('rfb-clipboard-isolation', 'verify-clipboard-history.py', ('--remote-input',)),
    )
    return search, applications, documents, recovery, clipboard, terminal, actions, open_with


def main():
    names = tuple(case[0] for lane in case_lanes() for case in lane)
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='Available checks: ' + ', '.join(names),
    )
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'), required=True)
    parser.add_argument('--report', type=Path, help='new directory for the summary and individual logs')
    parser.add_argument('--jobs', type=int, help='limit the number of matrix lanes running concurrently')
    parser.add_argument('--flatpak-fixture', type=Path, metavar='DIR',
                        help='use the prepared original Flatpak installation for document permission checks')
    parser.add_argument('--case', action='append', choices=names, metavar='NAME',
                        help='repeat to select multiple checks')
    args = parser.parse_args()
    if args.jobs is not None and args.jobs < 1:
        parser.error('--jobs must be positive')
    lanes = case_lanes(args.flatpak_fixture.resolve(strict=True) if args.flatpak_fixture else None)

    return run_matrix('M3', __file__, parser, args, lanes)


if __name__ == '__main__':
    raise SystemExit(main())
