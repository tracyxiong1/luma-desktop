"""Exercise checkpoint recovery using local synthetic verifier output."""
from contextlib import redirect_stderr, redirect_stdout
import fcntl
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from harness import cli


class BenchmarkResume(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = self.root / '.local/harness'
        self.runs = self.root / '.local/verification'
        self.scripts = self.root / 'scripts'
        self.scripts.mkdir()
        self.latency = self.scripts / 'measure-latency.py'
        self.latency.write_text('fixture')
        (self.scripts / 'measure-preview-scroll.py').write_text('fixture')
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(patch.object(cli, 'ROOT', self.root))
        self.enterContext(patch.object(cli, 'RUNS', self.runs))
        self.git = dict(head='version', dirty=False)
        self.host = dict(cpu='workstation', logical_cpus=4, kernel='Linux')
        self.enterContext(patch.object(cli, 'checkout', return_value=self.git))
        self.enterContext(patch.object(cli, 'environment', return_value=self.host))
        self.calls = []
        self.interrupt, self.failed = set(), set()
        self.enterContext(patch.object(cli.subprocess, 'run', side_effect=self.verify))

    def verify(self, args, *, stdout, pass_fds, **kwargs):
        lock, = pass_fds
        self.assertGreaterEqual(lock, 0)
        with (self.store / 'bench.lock').open() as other:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.calls.append(args[args.index("python"):])
        n = len(self.calls)
        if 'scripts/measure-preview-scroll.py' in args:
            # An unfinished pair cannot certify a successful measurement.
            directory = self.runs / f'scroll-pair-{n}'
            data = dict(luma=dict(order=n))
        else:
            directory = self.runs / f'latency-{n}'
            kind = args[args.index('--input-kind') + 1]
            samples = [dict(sequence=i, trusted=True, latency_ms=40 + n, start_ms=i * 100,
                            observed_ms=i * 100 + 40 + n) for i in range(100)]
            case = dict(samples=samples, scale=2, name='rtt20-50mbps', summary=dict(count=100, p95_ms=40 + n),
                        propagation_rtt_ms=20, bits_per_second_each_direction=50_000_000,
                        relay_bytes_during_samples=dict(up=1, down=1))
            data = dict(passed=True, input_kind=kind, samples_per_case=100, cases=[case],
                        browser_family='chromium', backend='headless', viewer_mode='hd', background_load=False,
                        links=['rtt20-50mbps'], scales=[2], browser='123', compositor_build=dict(sha256='aaa'))
        directory.mkdir()
        stdout.write((str(directory) + '\n').encode())
        if n not in self.failed:
            (directory / 'result.json').write_text(json.dumps(data))
        if n in self.interrupt:
            raise KeyboardInterrupt
        return SimpleNamespace(returncode=7 if n in self.failed else 0)

    def test_matrix_preview_matches_every_planned_probe(self):
        import shlex

        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli.main(['peer-matrix', '--dry-run']), 0)
        self.assertFalse(self.store.exists())
        commands, sizes = [], []
        for line in out.getvalue().splitlines():
            program, *args = shlex.split(line, comments=True)
            self.assertEqual(program, './luma')
            group = StringIO()
            with redirect_stdout(group):
                self.assertEqual(cli.main([*args, '--dry-run']), 0)
            rows = group.getvalue().splitlines()
            sizes.append(len(rows))
            commands.extend(shlex.split(row.split(' && ', 1)[1]) for row in rows)
        self.assertEqual(sizes, [24, 8, 4, 8, 8, 12, 12, 24, 12, 12, 4])
        self.assertEqual(len(commands), 128)
        self.assertEqual(sum('--peer-resources' in cmd for cmd in commands), 56)
        self.assertEqual(sum('--luma-first' in cmd for cmd in commands), 64)
        self.assertEqual(sum('--local-guest' not in cmd for cmd in commands), 28)
        self.assertEqual(sum('--scroll-clock' in cmd and cmd[cmd.index('--scroll-clock') + 1] == 'paced'
                             for cmd in commands), 72)
        self.assertEqual(sum('--novnc-quality' in cmd and cmd[cmd.index('--novnc-quality') + 1] == '0'
                             for cmd in commands), 8)
        self.assertEqual(sum('--line-wheel' in cmd for cmd in commands), 8)
        self.assertEqual(sum('--xfce' in cmd for cmd in commands), 48)
        self.assertEqual([sum('--peer' in cmd and cmd[cmd.index('--peer') + 1] == peer for cmd in commands)
                          for peer in ('x11vnc', 'kasm', 'wayvnc')], [36, 32, 24])
        self.assertFalse(self.calls)
        self.interrupt.add(1)
        with self.assertRaises(KeyboardInterrupt):
            cli.main(['peer-matrix'])
        plan, = self.store.glob('bench-*/plan.json')
        identity = json.loads(plan.read_text())['identity']
        self.assertEqual(identity['selection'], 'peer-matrix')
        self.assertEqual([cmd for _, cmd in identity['commands']], commands)

    @patch('harness.peer_matrix.GROUPS', (('lines', 'peers --repeat 1'), ('sway', 'wayvnc --repeat 2')))
    def test_matrix_resumes_without_dropping_an_earlier_failure(self):
        self.failed.add(1)
        self.interrupt.add(4)
        with self.assertRaises(KeyboardInterrupt):
            cli.main(['peer-matrix'])
        output, = self.store.glob('bench-*')
        self.assertFalse((output / 'matrix.json').exists())
        self.assertTrue(cli.read_baseline(output / '01-lines')['complete'])
        self.assertFalse(json.loads((output / '02-sway/report.json').read_text())['complete'])
        self.rejected(output, 'peers')
        resume = ['peer-matrix', '--resume', str(output)]
        with self.assertRaises(SystemExit):
            cli.main([*resume, '--dry-run'])
        error = StringIO()
        with patch.object(cli, 'checkout', return_value=dict(self.git, head='other')), redirect_stderr(error), \
                self.assertRaises(SystemExit):
            cli.main(resume)
        self.assertIn('peer-matrix: error:', error.getvalue())
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(cli.main(resume), 1)
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.calls[3], self.calls[4])
        first = cli.read_baseline(output / '01-lines')
        second = cli.read_baseline(output / '02-sway')
        self.assertEqual(first['reports'][0]['exit_code'], 7)
        self.assertEqual(second['reports'][1]['interrupted_attempts'], 1)
        summary = json.loads((output / 'matrix.json').read_text())
        self.assertEqual([g['pairs'] for g in summary['groups']], [2, 2])
        self.assertEqual(summary['rank']['excluded'], [1, 2])
        self.assertEqual(summary['code'], 1)
        with self.assertRaises(SystemExit):
            cli.main(resume)
        self.assertEqual(len(self.calls), 5)

    @patch('harness.peer_matrix.GROUPS', (('lines', 'peers --repeat 1'),))
    def test_matrix_final_export_can_resume_without_another_launch(self):
        with patch('harness.peer_matrix.rank_documents', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            cli.main(['peer-matrix'])
        output, = self.store.glob('bench-*')
        self.assertFalse((output / 'matrix.json').exists())
        self.assertEqual(cli.main(['peer-matrix', '--resume', str(output)]), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(json.loads((output / 'matrix.json').read_text())['code'], 2)

    @patch('harness.peer_matrix.GROUPS', (('lines', 'peers --repeat 1'), ('sway', 'wayvnc --repeat 2')))
    def test_matrix_rejects_changed_evidence_in_a_finished_group(self):
        self.interrupt.add(3)
        with self.assertRaises(KeyboardInterrupt):
            cli.main(['peer-matrix'])
        output, = self.store.glob('bench-*')
        (self.runs / 'scroll-pair-1/result.json').write_text('{}')
        with self.assertRaises(SystemExit):
            cli.main(['peer-matrix', '--resume', str(output)])
        self.assertEqual(len(self.calls), 3)
        self.assertFalse((output / 'matrix.json').exists())

    def stop(self, number, *flags):
        self.interrupt.add(number)
        with self.assertRaises(KeyboardInterrupt):
            cli.main(['bench', *flags])
        output, = self.store.glob('bench-*')
        return output

    def rejected(self, output, *flags):
        old = {p: p.read_bytes() for p in output.rglob('*') if p.is_file()}
        calls = len(self.calls)
        with self.assertRaises(SystemExit) as caught:
            cli.main(['bench', *flags, '--resume', str(output)])
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(len(self.calls), calls)
        self.assertEqual({p: p.read_bytes() for p in output.rglob('*') if p.is_file()}, old)

    def test_repeated_interruptions_do_not_replace_results_or_logs(self):
        output = self.stop(2, 'latency')
        old = json.loads((output / 'report.json').read_text())
        self.assertFalse(old['complete'])
        with self.assertRaises(ValueError):
            cli.read_baseline(output)
        self.stop(3, 'latency', '--resume', str(output))
        self.assertEqual(cli.main(['bench', 'latency', '--resume', str(output)]), 0)
        current = cli.read_baseline(output)
        self.assertEqual(current['started_utc'], old['started_utc'])
        self.assertEqual(current['reports'][:1], old['reports'])
        self.assertEqual(current['reports'][1]['interrupted_attempts'], 2)
        self.assertEqual([c[-1] for c in self.calls], ['keyboard', 'pointer', 'pointer', 'pointer'])
        self.assertEqual(len(list(output.rglob('probe.log'))), 4)
        self.rejected(output, 'latency')

    def test_failure_before_first_publication_is_kept_even_without_raw_json(self):
        self.failed.add(1)
        with patch.object(cli, 'publish', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            cli.main(['bench', 'latency'])
        output, = self.store.glob('bench-*')
        self.assertFalse((output / 'report.json').exists())
        self.assertEqual(cli.main(['bench', 'latency', '--resume', str(output)]), 1)
        self.assertEqual([c[-1] for c in self.calls], ['keyboard', 'pointer'])
        self.assertEqual(cli.read_baseline(output)['reports'][0]['exit_code'], 7)

    def test_wrong_plan_environment_build_and_raw_data_are_refused(self):
        output = self.stop(2, 'latency')
        self.rejected(output, 'latency', '--repeat', '2')
        self.rejected(output, 'keyboard', '--repeat', '2')
        self.rejected(output, 'latency', '--dry-run')
        with patch.dict(self.host, logical_cpus=2):
            self.rejected(output, 'latency')
        with patch.dict(self.git, head='other'):
            self.rejected(output, 'latency')
        self.latency.write_text('different probe')
        self.rejected(output, 'latency')
        self.latency.write_text('fixture')
        (self.runs / 'latency-1/result.json').write_text('{}')
        self.rejected(output, 'latency')

    def test_resume_rejects_a_second_edit_in_a_dirty_viewer(self):
        self.git['dirty'] = True
        page = self.root / 'remote/index.html'
        page.parent.mkdir()
        page.write_text('first working copy')
        output = self.stop(2, 'latency')
        page.write_text('second working copy')
        self.rejected(output, 'latency')
        page.write_text('first working copy')
        self.assertEqual(cli.main(['bench', 'latency', '--resume', str(output)]), 2)
        self.assertEqual(len(self.calls), 3)

    def test_exit_without_checkpoint_is_never_retried(self):
        self.failed.add(1)
        with patch.object(cli.checkpoint, 'record', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            cli.main(['bench', 'latency'])
        output, = self.store.glob('bench-*')
        self.assertEqual(cli.main(['bench', 'latency', '--resume', str(output)]), 1)
        first = cli.read_baseline(output)['reports'][0]
        self.assertTrue(first['recovered_exit'])
        self.assertNotIn('host_load_1m', first)
        self.assertEqual(first['exit_code'], 7)
        self.assertEqual([c[-1] for c in self.calls], ['keyboard', 'pointer'])

    def test_qml_seed_is_read_from_the_right_session_without_copying_the_manifest(self):
        for folder, kind in (('', 'latency'), ('', 'resources'), ('session', 'apps'), ('session', 'agent'),
                             ('session', 'reliability'), ('live', 'grid'), ('live', 'pair'), ('live', 'precision')):
            directory = self.root / kind
            self.assertIsNone(cli.shell_qml_seeded(directory, kind))
            manifest = directory / folder / 'session.json'
            manifest.parent.mkdir(parents=True)
            for raw in ('{', '[]', '{}', '{"shell_qml_seeded":1}'):
                manifest.write_text(raw)
                self.assertIsNone(cli.shell_qml_seeded(directory, kind))
            for value in (False, True):
                manifest.write_text(json.dumps(dict(shell_qml_seeded=value, unrelated='private')))
                self.assertIs(cli.shell_qml_seeded(directory, kind), value)

    def test_qml_seed_survives_replay_and_rejects_non_boolean_markers(self):
        with patch.object(cli, 'shell_qml_seeded', side_effect=[True, False]):
            cli.main(['bench', 'latency'])
        output, = self.store.glob('bench-*')
        data = cli.read_baseline(output)
        self.assertEqual([r['shell_qml_seeded'] for r in data['reports']], [True, False])
        for value in ('已', '未'):
            self.assertIn(f'此会话{value}预置 Shell QML 缓存', (output / 'index.html').read_text())
        data['reports'][0]['shell_qml_seeded'] = 'false'
        (output / 'report.json').write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            cli.read_baseline(output)

    def test_load_is_diagnostic_and_optional(self):
        readings = [(2.25, 1, 1), (5.5, 2, 1), OSError(), OSError()]
        with patch.object(cli.os, 'getloadavg', side_effect=readings):
            cli.main(['bench', 'latency'])
        output, = self.store.glob('bench-*')
        first, second = cli.read_baseline(output)['reports']
        self.assertEqual(first['host_load_1m'], dict(before=2.25, after=5.5))
        self.assertNotIn('host_load_1m', second)
        self.assertIn('主机一分钟平均负载', (output/'index.html').read_text())
        self.assertNotIn('host_load_1m', cli.read_baseline(output)['environment'])

    def test_resume_checks_qt_workspace_selection_and_manifest(self):
        builds = self.root / '.local/qt-wayland-builds'
        candidate = builds / 'build-test/runtime'
        candidate.mkdir(parents=True)
        info = candidate / 'build.json'
        info.write_text('one')
        selection = builds / 'workspace-selection'
        selection.write_text(str(self.root / '.local/qt-wayland') + '\nbuild-test\n')
        with patch.dict(os.environ, LUMA_QT_RUNTIME_PREFIX='', LUMA_ENV_ROOT=''):
            output = self.stop(1, 'keyboard')
            info.write_text('two')
            self.rejected(output, 'keyboard')
            info.write_text('one')
            with patch.dict(os.environ, LUMA_QT_RUNTIME_PREFIX=str(self.root / 'qt')):
                self.rejected(output, 'keyboard')
            selection.unlink()
            self.rejected(output, 'keyboard')

    def test_saved_baseline_and_completed_prefix_cannot_change(self):
        reference = dict(started_utc='2026', reports=[], summary=[], environment={})
        with patch.object(cli, 'read_baseline', return_value=reference):
            output = self.stop(2, 'latency', '--baseline', 'base')
            self.rejected(output, 'latency')
            with patch.dict(reference, environment=dict(cpu='other')):
                self.rejected(output, 'latency', '--baseline', 'base')
            (output / 'completed-001.json').unlink()
            self.rejected(output, 'latency', '--baseline', 'base')

    def test_final_export_interruption_republishes_without_repeating_the_probe(self):
        replace = Path.replace

        def interrupt(path, target):
            if target.name == 'metrics.csv':
                raise KeyboardInterrupt
            return replace(path, target)

        with patch.object(Path, 'replace', interrupt), self.assertRaises(KeyboardInterrupt):
            cli.main(['bench', 'keyboard'])
        output, = self.store.glob('bench-*')
        self.assertEqual(cli.main(['bench', 'keyboard', '--resume', str(output)]), 0)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(cli.read_baseline(output)['complete'])
        for name in ('metrics.csv', 'index.html'):
            self.assertTrue((output / name).is_file())
        self.rejected(output, 'keyboard')

    def test_single_probe_and_last_checkpoint_can_resume(self):
        output = self.stop(1, 'keyboard')
        with patch.object(cli, 'publish', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            cli.main(['bench', 'keyboard', '--resume', str(output)])
        self.assertEqual(cli.main(['bench', 'keyboard', '--resume', str(output)]), 0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(list(output.rglob('probe.log'))), 2)

    def test_kasm_keeps_both_orders_and_never_splices_a_partial_pair(self):
        flags = ['peers', '--kasm']
        output = self.stop(10, *flags)
        self.rejected(output, *flags, '--novnc-quality', '0')
        self.assertEqual(cli.main(['bench', *flags, '--resume', str(output)]), 2)
        self.assertEqual(len(self.calls), 13)
        self.assertEqual(self.calls[9], self.calls[10])
        self.assertTrue(all('--luma-first' in command for command in self.calls[-3:]))
        saved = cli.read_baseline(output)
        self.assertEqual([r['probe'] for r in saved['reports']], ['pair', 'x11vnc', 'kasm'] * 4)
        self.assertEqual(len({r['sha256'] for r in saved['reports']}), 12)
        self.assertNotIn('scroll-pair-10/', json.dumps(saved['reports']))
