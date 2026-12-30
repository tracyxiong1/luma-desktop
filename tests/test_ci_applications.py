"""A successful job must identify the exact cases that it exercised."""
from collections import Counter
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import ci_applications as apps

ROOT = Path(__file__).resolve().parents[1]
SHA = '3' * 40
follow = runpy.run_path(str(ROOT / '.github/ci/follow-up.py'))


class ApplicationPlanTests(unittest.TestCase):
    def test_shards_partition_expected_coverage_and_keep_each_package_on_one_runner(self):
        shards = [apps.cases('full', i) for i in range(4)]
        cases = [case for shard in shards for case in shard]
        self.assertEqual(len({case.name for case in cases}), len(cases))
        self.assertEqual(Counter(case.script for case in cases),
                         {apps.WINDOWS: 114, apps.EDITOR: 16, apps.WORKFLOW: 11,
                          apps.REPLACEMENT: 1, apps.MEASURE: 2})
        self.assertEqual(sum(len({case.package for case in shard}) for shard in shards), 107)
        self.assertEqual({case.args[0] for case in cases if case.script == apps.WINDOWS}, apps.entries().keys())
        self.assertEqual({case.name for case in apps.cases('quick', 0)}, apps.QUICK)
        self.assertTrue(apps.QUICK.issubset({case.name for case in cases}))
        self.assertEqual([case.script for case in cases if case.package == 'wps-office'], [apps.WINDOWS] * 4)
        self.assertEqual({case.args for case in cases if case.script == apps.EDITOR},
                         {('--editor', name, '--scale', scale) + (('--with-ime',) if scale == '2' else ())
                          for name in apps.EDITORS for scale in ('1', '2')})
        for plan, shard in [('unknown', 0), ('quick', 1), ('full', 4), ('full', -1)]:
            with self.assertRaises(ValueError):
                apps.cases(plan, shard)

    def test_office_launchers_share_the_complete_workflow_installation(self):
        office = {'libreoffice-' + app for app in ('writer', 'calc', 'impress', 'base', 'math', 'draw')}
        groups = [i for i in range(4) if office.intersection(apps.packages('full', i))]
        self.assertEqual(len(groups), 1)
        self.assertTrue(office.issubset(apps.packages('full', groups[0])))
        self.assertIn('workflow-libreoffice-1x', {c.name for c in apps.cases('full', groups[0])})
        self.assertIn('libreoffice-writer', apps.packages('quick', 0))
        self.assertNotIn('libreoffice-impress', apps.packages('quick', 0))

    def test_only_totem_needs_the_local_tracker_service(self):
        for plan, shard in [('quick', 0), *(('full', i) for i in range(apps.SHARDS))]:
            packages = apps.packages(plan, shard)
            self.assertEqual('totem' in packages, 'tracker-miner-fs' in packages)

    def test_vendor_archives_are_locked_and_belong_to_the_plan(self):
        packages = {item['package'] for item in apps.entries().values()}
        rows = (ROOT / '.github/ci/apps-vendors.txt').read_text().splitlines()
        self.assertEqual(len({line.split()[0] for line in rows}), 8)
        for line in rows:
            name, digest, *urls = line.split()
            self.assertIn(name, packages)
            self.assertRegex(digest, '^[a-f0-9]{64}$')
            self.assertGreaterEqual(len(set(urls)), 2 if name == 'linuxqq' else 1)
            for url in urls:
                self.assertTrue(url.startswith('https://') and url.endswith('.deb'))

    def test_vendor_download_checks_hash_and_package_name_before_publication(self):
        download = runpy.run_path(str(ROOT / '.github/ci/apps-download.py'))['download']
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            content = b'fake package'
            expected = hashlib.sha256(content).hexdigest()

            urls = ['https://example.test/one', 'https://example.test/two']

            def fetch(command, *, check, timeout):
                self.assertTrue(check)
                self.assertIn('=https', command)
                self.assertEqual(command[-1], urls[0])
                Path(command[-2]).write_bytes(content)

            with patch('subprocess.run', fetch), patch('subprocess.check_output', return_value='linuxqq'):
                with self.assertRaises(ValueError):
                    download('linuxqq', '0' * 64, urls, folder)
                with self.assertRaises(ValueError):
                    download('code', expected, urls, folder)
                self.assertFalse(list(folder.iterdir()))
                download('linuxqq', expected, urls, folder)
                self.assertEqual((folder/'linuxqq.deb').read_bytes(), content)

    def test_vendor_network_retry_discards_partial_files_and_checks_the_mirror(self):
        download = runpy.run_path(str(ROOT / '.github/ci/apps-download.py'))['download']
        urls = ['https://example.test/one', 'https://example.test/two']
        content = b'verified mirror'
        expected = hashlib.sha256(content).hexdigest()

        def fetch(command, *, check, timeout):
            archive = Path(command[-2])
            self.assertFalse(archive.exists())
            if command[-1] == urls[0]:
                archive.write_bytes(b'partial')
                raise subprocess.TimeoutExpired('curl', timeout)
            self.assertEqual(command[-1], urls[1])
            archive.write_bytes(content)

        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'), patch(
                'subprocess.check_output', return_value='linuxqq'):
            folder = Path(tmp)
            with patch('subprocess.run', side_effect=subprocess.CalledProcessError(28, 'curl')) as failed:
                with self.assertRaises(subprocess.CalledProcessError):
                    download('linuxqq', expected, urls, folder)
                self.assertEqual(failed.call_count, 2)
            with patch('subprocess.run', fetch):
                with self.assertRaises(ValueError):
                    download('linuxqq', '0' * 64, urls, folder)
                self.assertFalse(list(folder.iterdir()))
                download('linuxqq', expected, urls, folder)
                self.assertEqual((folder / 'linuxqq.deb').read_bytes(), content)

    def test_windows_require_every_check_and_keep_the_known_prompt_visible(self):
        case = apps.Case('window-chromium', 'chromium', apps.WINDOWS, ('chromium',))
        row = dict(id='chromium', stage='complete', backend='wayland', status='passed', first_buffer_s=3.2,
                   checks=apps.entries()['chromium']['checks'], missing=[])

        def check(change, status='passed'):
            summary = dict.fromkeys(('passed', 'failed', 'limited'), 0)
            summary[status] = 1
            return apps.completion(case, [json.dumps(row | change), json.dumps(summary)])

        self.assertEqual(check({})['status'], 'passed')
        for change in [dict(backend='x11'), dict(checks={}), dict(stage='close'), dict(error='bad'),
                       dict(id='firefox'), dict(first_buffer_s=float('nan')), dict(status='limited')]:
            with self.assertRaises(ValueError):
                check(change)
        limited = dict(status='limited', external_prompt=True, missing=['initial_focus'],
                       checks=row['checks'] | {'initial_focus': False})
        self.assertEqual(check(limited, 'limited')['status'], 'limited')
        with self.assertRaises(ValueError):
            check(limited)
        detail = check(dict(status='failed', stage='untrusted', startup='private-value'), 'failed')
        self.assertEqual(detail, dict(status='failed', location=apps.WINDOWS + ' unknown'))

    def test_failed_vendor_does_not_skip_other_downloads_or_install_an_unverified_package(self):
        prepare = runpy.run_path(str(ROOT / '.github/ci/apps-download.py'))['main']
        fetch = Mock(side_effect=[TimeoutError(), None])
        with tempfile.TemporaryDirectory() as tmp, patch('builtins.print'), patch(
                'sys.stdin', io.StringIO('linuxqq\nobsidian\nxterm\n')), patch.dict(prepare.__globals__, download=fetch):
            folder = Path(tmp)
            prepare(folder)
            self.assertEqual([call.args[0] for call in fetch.call_args_list], ['linuxqq', 'obsidian'])
            self.assertEqual((folder / 'unavailable').read_text().splitlines(), ['linuxqq'])
            self.assertEqual((folder / 'packages').read_text().splitlines(), ['xterm'])

    def test_diagnosis_excludes_untrusted_titles_and_private_paths(self):
        tail = ('File "/private/home/secrets/verify-editor-paste.py", line 39, in paste\n'
                'CI_EDITOR_SAVE marked-empty paste readback unchanged\n'
                'CI_EDITOR_START no-window https://private\n'
                'File "/private/home/token", line 3\n')
        self.assertEqual(apps.diagnosis(apps.EDITOR, tail),
                         'verify-editor-paste.py:39 marked-empty paste readback unchanged')
        self.assertEqual(apps.diagnosis(apps.WINDOWS, 'No usable sandbox for private-value'),
                         'verify-linux-windows.py sandbox-unavailable')

    def test_qt_save_diagnosis_reports_only_known_stages_and_results(self):
        for detail in ('latin replace readback partial', 'mixed append readback unchanged'):
            tail = 'CI_EDITOR_SAVE ' + detail
            self.assertEqual(apps.diagnosis(apps.WORKFLOW, tail), apps.WORKFLOW + ' ' + detail)
            self.assertEqual(apps.diagnosis(apps.EDITOR, tail), apps.EDITOR)
            for invalid in (tail + ' private-value', tail.replace('readback', 'private-value'),
                            tail.replace('latin', 'mixed').replace('append', 'replace')):
                self.assertEqual(apps.diagnosis(apps.WORKFLOW, invalid), apps.WORKFLOW)

    def test_isolation_requires_unprivileged_offline_read_only_execution(self):
        with patch('os.geteuid', return_value=1001) as uid, patch('socket.if_nameindex',
                return_value=[(1, 'lo')]) as network, patch('os.statvfs', return_value=Mock(f_flag=os.ST_RDONLY)) as fs:
            self.assertTrue(apps.isolated())
            uid.return_value = 0
            self.assertFalse(apps.isolated())
            uid.return_value = 1001
            network.return_value.append((2, 'eth0'))
            self.assertFalse(apps.isolated())
            network.return_value.pop()
            fs.side_effect = [Mock(f_flag=os.ST_RDONLY), Mock(f_flag=0)]
            self.assertFalse(apps.isolated())
            fs.side_effect = [Mock(f_flag=os.ST_RDONLY)] * 2 + [FileNotFoundError('/sys/block')]
            self.assertFalse(apps.isolated())

    @patch.object(apps, 'isolated', return_value=True)
    def test_preflight_requires_pidfd_and_a_complete_session_without_exposing_its_logs(self, isolated):
        driver = Mock()
        driver.desktop.return_value = nullcontext()
        with patch.dict('sys.modules', validation_apps=driver), patch('builtins.print') as output:
            with patch('os.pidfd_open', side_effect=PermissionError('Operation not permitted /private/token')):
                self.assertEqual(apps.probe(), 1)
            driver.desktop.assert_not_called()
            self.assertIn('pidfd', str(output.call_args))
            driver.desktop.side_effect = RuntimeError('No usable sandbox /private/token')
            self.assertEqual(apps.probe(), 1)
            self.assertIn('sandbox-unavailable', str(output.call_args))
            self.assertNotIn('/private/token', str(output.call_args_list))
            driver.desktop.side_effect = None
            self.assertEqual(apps.probe(), 0)
            self.assertEqual(driver.desktop.call_args.kwargs, dict(x11=True, ime=True))

    def test_exact_completion_and_metrics(self):
        cases = {c.name: c for i in range(4) for c in apps.cases('full', i)}
        examples = {
            'paste-code-2x': ['CI_EDITOR code text empty marked-empty marked-text'],
            'workflow-kate-2x': ['{"workflow":"kate","scale":2,"passed":true}'],
            'x11-replacement': ['passed delayed', 'passed interrupted', 'passed expired', 'passed late'],
            'measure-2x': [json.dumps(dict.fromkeys(apps.METRICS, n)) for n in (1, 3, 2)] +
                          [json.dumps(dict(median=dict.fromkeys(apps.METRICS, 2)))],
        }
        for name, lines in examples.items():
            apps.completion(cases[name], lines)
            with self.assertRaises((IndexError, ValueError, KeyError)):
                apps.completion(cases[name], lines[:-1])
            with self.assertRaises((IndexError, ValueError, KeyError)):
                apps.completion(cases[name], lines + ['stale'])
        with self.assertRaises(ValueError):
            apps.completion(cases['workflow-kate-1x'], examples['workflow-kate-2x'])

    def test_repeat_does_not_hide_first_failure_and_requires_every_result(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, GITHUB_RUN_ID='42',
                GITHUB_RUN_ATTEMPT='1', GITHUB_STEP_SUMMARY=''), patch.object(apps.reports, 'VERIFY', Path(tmp)):
            root = Path(tmp) / 'out'
            calls = []

            def run(case, logs, driver):
                failed = case.name == 'window-firefox' and logs.name == 'apps-quick-0'
                calls.append((case.name, logs))
                return dict(name=case.name, seconds=1, status='failed' if failed else 'passed', location='')

            with patch.object(apps, 'run_case', run):
                code = apps.execute('quick', 0, root, SHA, unavailable=['code'])
            self.assertEqual(code, 1)
            self.assertEqual(sum(name == 'window-firefox' for name, _ in calls), 2)
            self.assertEqual(sum(name == 'paste-code-2x' for name, _ in calls), 0)
            self.assertEqual(len(calls), len(apps.QUICK))
            result = apps.outcomes('quick', 0, root, SHA)
            self.assertEqual(result['window-firefox'], 'intermittent')
            self.assertEqual(result['paste-code-2x'], 'unavailable')
            with self.assertRaises(ValueError):
                apps.outcomes('quick', 0, root, '4' * 40)
            for prefix in ('', 'recheck-'):
                file = root / (prefix + 'apps-quick-0') / 'report.json'
                info = json.loads(file.read_text())
                for change in [dict(results=[]), dict(failures=info['failures'] + 1), dict(attempt='2'), dict(run='1')]:
                    file.write_text(json.dumps(info | change))
                    with self.assertRaises(ValueError):
                        apps.outcomes('quick', 0, root, SHA)
                file.write_text(json.dumps(info))

    def test_tracking_handles_partial_matrix_without_clearing_unobserved_cases(self):
        data = dict(shard0='{"window-google-chrome":"passed"}', shard2='{"paste-code-2x":"reproduced"}')
        env = dict(OUTCOMES=json.dumps(data), PLAN='full', APPLICATIONS='failure')
        result = follow['applications'](env)
        self.assertEqual(result['apps-full-1'], 'incomplete')
        self.assertEqual(result['apps-full-3'], 'incomplete')
        self.assertEqual(result['paste-code-2x'], 'reproduced')
        self.assertNotIn('window-firefox', result)
        with self.assertRaises(ValueError):
            follow['applications'](env | dict(OUTCOMES=json.dumps(data | dict(shard3=data['shard0']))))
        result = follow['applications'](env | dict(PLAN='quick'))
        self.assertEqual(result['apps-quick'], 'incomplete')
        self.assertNotIn('apps-full-3', result)
        self.assertNotIn('paste-code-2x', result)

    def test_healthy_full_matrix_proves_recovery_after_failed_quick_setup(self):
        data = {f'shard{n}': json.dumps({f'window-app-{n}': 'passed'}) for n in range(4)}
        result = follow['applications'](dict(PLAN='full', OUTCOMES=json.dumps(data), APPLICATIONS='success'))
        self.assertEqual(result['apps-quick'], 'passed')
        self.assertEqual(result['apps-quick-0'], 'passed')

    def test_extra_workflow_is_offline_and_not_required_by_baseline(self):
        runner = (ROOT / '.github/ci/apps-run.sh').read_text()
        for flag in ('--unshare-net', '--unshare-user', '--unshare-pid', '--clearenv', '--cap-drop ALL',
                     '--ro-bind "$PWD" /luma', '--ro-bind "$RUNNER_TEMP/apps-root" /'):
            self.assertIn(flag, runner)
        for path in apps.WEBKIT_SYSFS:
            self.assertIn(f'--ro-bind {path} {path}', runner)
        for flag in ('--privileged', '--no-sandbox', 'WEBKIT_DISABLE_SANDBOX', 'GITHUB_TOKEN', 'GITHUB_ENV', 'GITHUB_OUTPUT'):
            self.assertNotIn(flag, runner)
        rootfs = (ROOT / '.github/ci/apps-rootfs.sh').read_text()
        self.assertIn('--network=none', rootfs)
        self.assertIn('dpkg-deb -x', rootfs)
        workflow = (ROOT / '.github/workflows/linux-applications.yml').read_text()
        checks, writer = workflow.split('\n  application-follow-up:\n')
        self.assertNotIn('issues: write', checks)
        self.assertNotIn('github.token', checks)
        self.assertNotIn('pull_request_target', workflow)
        self.assertIn("github.ref == 'refs/heads/main'", writer)
        self.assertIn("github.run_attempt == 1", writer)
        self.assertNotIn('download-artifact', writer)
        self.assertIn('fail-fast: false', checks)
        self.assertIn('apps-run.sh scripts/ci_applications.py probe', checks)
        self.assertIn('bash .github/ci/apps-rootfs.sh', checks)
        self.assertLess(checks.index('apps-host.sh'), checks.index('apps-download.py'))
        host = (ROOT / '.github/ci/apps-host.sh').read_text()
        self.assertIn('check_namespaces "$launcher"', host)
        self.assertIn('profile luma-ci-bwrap /usr/local/libexec/luma-ci/bwrap', host)
        self.assertNotIn('sysctl', host)
        self.assertNotIn('sudo', runner)
        self.assertNotIn('continue-on-error', checks)
        self.assertNotIn('linux-applications', (ROOT / '.github/workflows/ci.yml').read_text())
