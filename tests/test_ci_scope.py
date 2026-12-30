from fnmatch import fnmatchcase
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / '.github/ci/select-suite.py'
planner = runpy.run_path(str(SCRIPT))
select = planner['select']
devbox_check = planner['devbox_check']
MAIN = 'refs/heads/main'


class ScopeTest(unittest.TestCase):
    def test_devbox_release_gate_and_branch_dry_runs(self):
        for ref in ('refs/tags/v0.1.0-beta.1', 'refs/tags/v12.34.56-rc.789', 'refs/tags/v0.1.0'):
            self.assertTrue(devbox_check('push', ref, []))
            self.assertFalse(devbox_check('workflow_dispatch', ref, []))
            self.assertEqual(select('push', ref, ['README.md']), 'full')
        for ref in ('refs/tags/v0.1', 'refs/tags/v0.1.0-preview.1', 'refs/tags/v0.1.0-beta.0',
                    'refs/tags/v00.1.0', 'refs/tags/v0.1.0-rc.01', 'refs/tags/v0.1.0-beta.2/extra',
                    'refs/tags/v0.1.0-preview.1a', 'refs/tags/v0.1.0-preview.1/extra'):
            self.assertFalse(devbox_check('push', ref, ['scripts/package_devbox.py']))
        for event, ref in (('push', MAIN), ('pull_request', 'refs/pull/5/merge')):
            self.assertFalse(devbox_check(event, ref, ['README.md', 'docs/devbox.md']))
            for path in ('scripts/devbox_launcher.py', 'scripts/install-devbox.sh', 'scripts/package_devbox.py',
                         'scripts/release.py', 'scripts/release_channels.py', 'harness/cli.py',
                         'dependencies/devbox-sources.sha256', '.github/ci/build-devbox.sh',
                         '.github/ci/verify-devbox.py', '.github/workflows/publish-devbox.yml'):
                self.assertEqual(select(event, ref, [path]), 'full')
                self.assertTrue(devbox_check(event, ref, [path]))

    def test_docs_only(self):
        for event in ('push', 'pull_request'):
            self.assertEqual(select(event, MAIN, ['README.md', 'CHANGELOG.md', 'docs/decisions/test.md']), 'docs')
            for code in ('docs/images/desktop.png', 'docs/tool.py', 'scripts/old.py', 'other.md',
                         'shell/new\nfile.py', 'tests/fixtures/control-v1.json', 'remote/video.js'):
                self.assertEqual(select(event, MAIN, ['docs/new.md', code]), 'smoke')

    def test_workflow_changes(self):
        for path in ('.github/workflows/ci.yml', '.github/rulesets/main.json', 'scripts/check-ci.sh',
                     'scripts/check-desktop-release.sh', 'scripts/verify-remote-release-bundle.py',
                     'scripts/ci_desktop.py', 'scripts/verify-viewer-selection.py',
                     'scripts/verify-desktop-handoff.py', 'scripts/verify-codex-collaboration.py',
                     'scripts/verify-viewer-tools.py',
                     'scripts/verify-agent-desktop.py'):
            self.assertEqual(select('push', MAIN, [path]), 'full')
            self.assertEqual(select('pull_request', 'refs/pull/42/merge', [path]), 'full')

    def test_desktop_qt_cache_covers_its_inputs_without_the_separate_qt5_client(self):
        root = SCRIPT.parents[2]
        shell = runpy.run_path(str(root / 'scripts/qt_runtime.py'))['BUILD_INPUTS']
        frontend = runpy.run_path(str(root / 'scripts/fcitx_qt5.py'))['INPUTS']
        keys = []
        for workflow, consumers in (('ci.yml', 2), ('linux-applications.yml', 1)):
            config = (root / '.github/workflows' / workflow).read_text()
            entries = [line.strip() for line in config.splitlines() if 'key: qt-bookworm-' in line]
            self.assertEqual(len(entries), consumers)
            keys.extend(entries)
        self.assertEqual(len(set(keys)), 1)
        patterns = re.findall(r"'([^']+)'", keys[0])
        matched = {path for path in (*shell, *frontend) if any(fnmatchcase(path, p) for p in patterns)}
        self.assertEqual(matched, set(shell))

    def test_application_probes_follow_the_desktop_plan(self):
        paths = ('scripts/verify-chromium-paste-menu.py', 'scripts/verify-chrome-text-roundtrip.py',
                 'scripts/verify-launch-token.py', 'scripts/verify-gtk3-runtime.py',
                 'tests/clients/launch_token_probe.c', 'tests/clients/dbus_launcher_probe.py',
                 'scripts/selection_fixture.py', 'scripts/validation_protocols.py', 'scripts/validation_remote.py',
                 'scripts/validation_dock.py', 'scripts/verify-session-profile.py', 'scripts/validation_apps.py',
                 'scripts/verify-editor-paste.py', 'scripts/verify-shell-frame.py', 'tests/clients/selection_protocol.c')
        for event, ref in (('push', MAIN), ('pull_request', 'refs/pull/42/merge')):
            expected = select(event, ref, ['scripts/ci_desktop.py'])
            for path in paths:
                with self.subTest(event=event, path=path):
                    self.assertEqual(select(event, ref, ['docs/guide.md', path]), expected)

    def test_application_code_alone_selects_full_on_pr_and_main(self):
        core = 'crates/luma-compositor/src/'
        modules = ('clipboard_copy.rs', 'clipboard_snapshot.rs', 'focus.rs', 'modal.rs', 'gtk_shell.rs',
                   'handlers/xdg_shell.rs', 'handlers/text_input/children.rs', 'ime_gate.rs', 'ime_gate/echo.rs',
                   'launch_intents.rs', 'launch_intents/service_activation.rs', 'protected_paste/bindings.rs',
                   'state/input_popup_wire/virtual_modifiers.rs', 'remote_text_input.rs', 'window_owners/native.rs',
                   'xwayland.rs', 'switcher_input.rs', 'xdg_activation.rs', 'remote_seat_events.rs',
                   'render.rs', 'render/backdrop.rs', 'render/backdrop_blur.frag')
        paths = ('scripts/application_environment.py', 'scripts/application_service.py', 'scripts/application_dbus.py',
                 'scripts/fcitx_xim.py', 'scripts/launch-ime.py', 'scripts/run-session.py', 'ime/xim.cpp',
                 'shell/launch_actions.py', 'shell/main.py', 'shell/Shell.qml',
                 'scripts/wallpaper.py', 'shell/WallpaperWindow.qml', 'ui/Luma/WallpaperImage.qml',
                 'remote/viewer.js', 'remote/text-input.js', 'remote/transport.py',
                 'scripts/verify-transport.py', 'remote/rfb_capture.py',
                 'dependencies/smithay/new-clipboard.patch', *(core + name for name in modules))
        for event, ref in (('push', MAIN), ('pull_request', 'refs/pull/42/merge')):
            for path in paths:
                with self.subTest(event=event, path=path):
                    self.assertEqual(select(event, ref, [path]), 'full')
            self.assertEqual(select(event, ref, [core + 'frame_trace.rs', 'docs/ci.md']), 'smoke')

    def test_chrome_wheel_changes_alone_run_the_2x_browser_on_pr_and_main(self):
        core = 'crates/luma-compositor/src/'
        paths = ('remote/wheel-input.js', core + 'pointer_focus.rs', core + 'remote_seat.rs',
                 core + 'scrolling.rs', core + 'scrolling/preview.rs', core + 'scrolling/preview/policy.rs')
        for event, ref in (('push', MAIN), ('pull_request', 'refs/pull/42/merge')):
            for path in paths:
                with self.subTest(event=event, path=path):
                    self.assertEqual(select(event, ref, [path]), 'full')

    def test_full_coverage_without_a_normal_diff(self):
        docs = ['docs/guide.md']
        for event in ('workflow_dispatch', 'schedule'):
            self.assertEqual(select(event, MAIN, docs), 'full')
        self.assertEqual(select('push', 'refs/tags/v1.0', docs), 'full')
        self.assertEqual(select('push', MAIN, docs, forced=True), 'full')
        self.assertEqual(select('push', MAIN, []), 'full')

    def test_pr_keeps_the_deleted_code_path_after_a_docs_followup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}

            def git(*args):
                subprocess.run(['git', '-c', 'user.name=CI', '-c', 'user.email=ci@example.invalid', *args],
                               cwd=root, env=env, check=True, stdout=subprocess.DEVNULL)

            def plan(event, base):
                output = root / '.git/output'
                output.write_text('')
                ref = 'refs/pull/123/merge' if event == 'pull_request' else MAIN
                subprocess.run([sys.executable, '-B', SCRIPT, base], cwd=root, check=True,
                               stdout=subprocess.DEVNULL,
                               env=dict(env, GITHUB_EVENT_NAME=event, GITHUB_REF=ref,
                                        GITHUB_OUTPUT=str(output), FORCED='false'))
                return output.read_text()

            git('init', '-q')
            old = root / 'helper.py'
            old.write_text('print(1)\n')
            git('add', '.')
            git('commit', '-qm', 'Base')
            (root / 'docs').mkdir()
            old.rename(root / 'docs/example.md')
            git('add', '-A')
            git('commit', '-qm', 'Move code into documentation')
            (root / 'README.md').write_text('Description\n')
            git('add', '.')
            git('commit', '-qm', 'Docs follow-up')
            self.assertEqual(plan('push', 'HEAD^'), 'suite=docs\n')
            self.assertEqual(plan('pull_request', 'HEAD~2'), 'suite=smoke\n')
            self.assertEqual(plan('schedule', 'HEAD^'), 'suite=full\n')
            self.assertEqual(plan('workflow_dispatch', 'HEAD^'), 'suite=full\n')

            # A fork contribution is tested as the proposed merge, not just
            # its tip. An independent base update must not hide the changes.
            git('checkout', '-qb', 'contribution')
            (root / '.github').mkdir()
            (root / '.github/CODEOWNERS').write_text('/scripts/ @owner\n')
            git('add', '.')
            git('commit', '-qm', 'Review changes to scripts')
            (root / 'README.md').write_text('New introduction\n')
            git('commit', '-qam', 'Documentation follow-up')
            git('checkout', '-qb', 'updated-base', 'HEAD~2')
            (root / 'docs/guide.md').write_text('New guide\n')
            git('add', '.')
            git('commit', '-qm', 'Advance base')
            git('merge', '--no-ff', '-qm', 'Test merge', 'contribution')
            self.assertEqual(plan('pull_request', 'HEAD^1'), 'suite=full\n')
            self.assertEqual(plan('pull_request', 'HEAD^2'), 'suite=docs\n')
