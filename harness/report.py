"""Self-contained, local benchmark reports. Raw session data stays in verification/."""
from collections import defaultdict
from html import escape
import hashlib
import json
import os
import platform
from pathlib import Path
from statistics import median

from .checkpoint import replace_text
from .criteria import CI_SUITES, compare, gate, leaderboard, validate_clock_evidence
from .evaluate import PEERS, check_pair_motion, grid_tail, status, validate_pane
from .exports import csv_exports
from .metrics import STALL_MS, UNITS, number, percentile, summarize
from .sensitivity import paired_sensitivity
from .travel import finite_numbers, pane_stability


LABELS = ('未见异常', '发现问题', '证据不足')
NAMES = {
    'keyboard': '按键到画布', 'pointer': '鼠标按下到画布', 'pointer-release': '鼠标释放到画布',
    'motion': '连续滚动间隔', 'stalls': '滚动停顿', 'sharpness': '高清恢复（像素稳定）',
    'lossless': '切回无损模式', 'cpu': '空闲 CPU', 'pss': '空闲 PSS', 'redraw': '空闲重绘',
    'downlink': '空闲下行', 'connect': '连接到点击确认', 'detection_s': '检测断线',
    'after_detection_s': '检测后到连接', 'recovery_s': '中断到连接', 'reconnect_input': '中断到菜单响应',
    'reconnect_rate': '断线恢复率', 'workflow': '工作流一次成功率', 'startup': '启动到首次操作确认',
    'input_accuracy': '输入正确率', 'agent_tasks': '脚本协作任务成功率', 'handoff': '批准到 CLI 接手',
    'reclaim': '收回控制（上界）', 'crash_free': '无崩溃会话率',
    'notch': '单次滚轮响应', 'traffic': '滚动下行', 'first_change': '滚动首变',
    'cold_wheel': '首次滚轮送达', 'travel': '网页收到六段指定滚轮行程', 'exact': '回到原位 4 秒时像素一致',
    'drain': '截止后确认传输结束', 'tail_traffic': '截止后下行', 'settled_exact': '传输结束后像素一致',
    'component_cpu': '进程空闲 CPU', 'component_pss': '进程空闲 PSS',
    'web_key': '网页按键到画布', 'web_pointer': '网页鼠标按下到画布',
    'precision_valid': '精确滚动通过率', 'precision_wheel': '网页收到首次滚轮',
    'precision_guest': '网页首次位移', 'precision_mark': '查看器首次确认位移',
    'precision_gap': '段内最长画面间隔（含起止）', 'precision_restore': '往返后像素恢复确认',
}


def environment():
    cpu = next((line.split(':', 1)[1].strip() for line in Path('/proc/cpuinfo').read_text().splitlines()
                if line.startswith('model name') and ':' in line), platform.machine())
    cpus = sorted(os.sched_getaffinity(0))
    # Compare operator overrides without copying the process environment into a report.
    settings = ('MALLOC_MMAP_THRESHOLD_', 'MALLOC_ARENA_MAX', 'GLIBC_TUNABLES', 'LP_NUM_THREADS',
                'GALLIUM_DRIVER', 'LUMA_REMOTE_POINTER_REDRAW', 'LUMA_REMOTE_KEY_REDRAW')
    settings += tuple(key for key in ('QML_DISK_CACHE_PATH', 'QML_DISK_CACHE', 'QML_DISABLE_DISK_CACHE',
                                      'QML_FORCE_DISK_CACHE', 'QT_WAYLAND_FRAME_CALLBACK_TIMEOUT')
                      if key in os.environ)
    overrides = json.dumps({key: os.getenv(key) for key in settings}).encode()
    return dict(cpu=cpu, logical_cpus=len(cpus), cpu_affinity=cpus, kernel=platform.release(),
                libc=' '.join(platform.libc_ver()), tuning_sha256=hashlib.sha256(overrides).hexdigest(),
                machine=platform.machine(), profile='release', software_gl=os.getenv('LIBGL_ALWAYS_SOFTWARE'),
                quota=Path('/sys/fs/cgroup/cpu.max').read_text().strip() if Path('/sys/fs/cgroup/cpu.max').is_file() else None)


def replay_grid(report):
    # The settled HD probe uses 90 ms RTT. Its normalized stall-rate
    # denominator preserves the input duration in minutes.
    rows = {(m['key'], m['scope']): m for m in report['metrics']}
    for (key, scope), item in rows.items():
        if key != 'motion':
            continue
        first, = rows['first_change', scope]['values']
        stalls = rows['stalls', scope]
        gaps = item['values']
        if first < 89 or stalls['count'] != sum(g > STALL_MS for g in gaps):
            raise ValueError('inconsistent settled grid measurements')
        grid_tail(report, scope, first, round(stalls['total'] * 60000, 6), gaps)


def read_baseline(path):
    if path.is_dir():
        path /= 'report.json'
    data = json.loads(path.read_text())
    if (not isinstance(data, dict) or data.get('schema') != 2 or not data.get('environment')
            or not isinstance(data.get('reports'), list) or not data['reports']
            or not isinstance(data.get('summary'), list) or data.get('complete') is not True
            or not all(isinstance(row, dict) for row in data['summary'] + data['reports'])):
        raise ValueError('expected a complete benchmark report.json (schema 2)')
    error = 'invalid benchmark measurements'
    try:
        host = data['environment']
        if (not isinstance(host, dict) or not all(host.get(k) for k in ('cpu', 'logical_cpus', 'kernel'))
                or type(host['logical_cpus']) is not int or host['logical_cpus'] < 1
                or (data.get('selection') is not None and not isinstance(data['selection'], str))
                or not data.get('started_utc') or data['planned'] != len(data['reports'])):
            raise ValueError('incomplete probe selection')
        # Compute statistics from measurements again. Never trust a saved
        # delta, diagnosis or gate decision when applying a new baseline.
        for index, report in enumerate(data['reports'], 1):
            if (report.get('execution') not in ('passed', 'failed', 'unknown')
                    or not isinstance(report.get('source'), str)
                    or not all(isinstance(report.get(k), str) and report[k] for k in ('probe', 'scenario'))
                    or not isinstance(report.get('command'), list)
                    or not all(isinstance(arg, str) for arg in report['command'])
                    or any(not isinstance(report.get(k), dict) for k in ('checkout_before', 'checkout_after'))
                    or any(not isinstance(report.get(k), list) for k in ('samples', 'issues', 'metrics', 'missing'))):
                raise ValueError('incomplete report')
            if (not all(isinstance(s, list) for s in report['samples'])
                    or not all(isinstance(m, str) for m in report['issues'] + report['missing'])):
                raise ValueError('invalid diagnostic rows')
            if report.get('luma_order') is not None and (
                    type(report['luma_order']) is not int or report['luma_order'] not in (1, 2)):
                raise ValueError('invalid pair order')
            if report.get('peer') is not None and not isinstance(report['peer'], str):
                raise ValueError('invalid peer')
            if 'page_travel' in report:
                for name, trace in report['page_travel'].items():
                    if (report.get('peer') not in PEERS.values() or name not in ('Luma', report['peer'])
                            or not trace['wheel'] or not finite_numbers(trace['wheel'])
                            or trace['positions'] is not None and not finite_numbers(trace['positions'])):
                        raise ValueError('invalid page travel')
                    if 'pane_stability' in trace and not pane_stability(trace['pane_stability']):
                        raise ValueError('invalid pane stability')
            if 'novnc_quality' in report and (type(report['novnc_quality']) is not int
                                              or not 0 <= report['novnc_quality'] <= 9
                                              or report.get('peer') == PEERS['kasm']):
                raise ValueError('invalid noVNC quality')
            if 'shell_qml_seeded' in report and type(report['shell_qml_seeded']) is not bool:
                raise ValueError('invalid Shell QML seed status')
            cycles = report.get('scroll_cycles', 1)
            if type(cycles) is not int or (cycles != 1 and (cycles != 4 or report.get('peer') != PEERS['wayvnc'])):
                raise ValueError('invalid scroll cycle count')
            try:
                validate_clock_evidence(report)
            except ValueError as exc:
                # A completed run can be unusable if a single paced trial
                # drifted. Point to that trial without logging private paths.
                error = f'invalid benchmark measurements at probe {index} (scroll clock): {exc}'
                raise
            if report.get('scroll_pane') is not None:
                validate_pane(report['scroll_pane'])
            if type(report.get('interrupted_attempts', 0)) is not int or report.get('interrupted_attempts', 0) < 0:
                raise ValueError('invalid interruption count')
            native_idle = (report.get('peer') == PEERS['wayvnc'] and report.get('peer_resources')
                           and report['execution'] == 'passed' and not report['missing'])
            if native_idle and report.get('guest_background') not in ('disabled', 'default'):
                raise ValueError('missing Wayland guest background policy')
            if 'guest_age_s' in report or native_idle:
                ages = report.get('guest_age_s')
                if not isinstance(ages, dict) or set(ages) != {'Luma', report.get('peer')}:
                    raise ValueError('unmatched guest ages')
                for endpoint in ages:
                    age = number(ages, endpoint)
                    if native_idle and age == 0:
                        raise ValueError('missing Wayland guest age')
            seen = set()
            for item in report['metrics']:
                metric = (item['key'], item['scope'])
                if (item['key'] not in NAMES or not isinstance(item['scope'], str) or metric in seen
                        or item['unit'] != UNITS.get(item['key'], 'ms')):
                    raise ValueError('invalid metric')
                seen.add(metric)
                if item['unit'] in ('%', '/min'):
                    count, total = number(item, 'count'), number(item, 'total')
                    if (not total or 'values' in item or type(count) is not int
                            or item['unit'] == '%' and (type(total) is not int or count > total)):
                        raise ValueError('invalid counts')
                else:
                    if not isinstance(item['values'], list) or not item['values']:
                        raise ValueError('empty samples')
                    for i in range(len(item['values'])):
                        number(item['values'], i)
            if (report['probe'] == 'grid' and '--settle-grid' in report['command']
                    and report['execution'] == 'passed'):
                replay_grid(report)
            if report['scenario'] == 'pair' and report['execution'] == 'passed':
                check_pair_motion(report)
        data['summary'] = summarize(data['reports'])
        json.dumps(data, allow_nan=False)
    except (KeyError, TypeError, ValueError, IndexError, AttributeError, ArithmeticError) as exc:
        raise ValueError(error) from exc
    return data


def build_label(reports):
    revisions = {str(r['checkout_before']['head'])[:12] + ('*' if r['checkout_before'].get('dirty') else '')
                 for r in reports if r.get('checkout_before', {}).get('head')}
    binaries = {str(r['core'])[:12] for r in reports if r.get('core')}
    return ' · '.join(f'{name} {", ".join(sorted(values))}' for name, values in
                      (('Git', revisions), ('Core', binaries)) if values)


def input_phases(reports):
    """Split out the first of each device's events without dropping it from the score."""
    groups = defaultdict(list)
    for report in reports:
        for item in report['metrics']:
            if item['key'] in ('web_key', 'web_pointer'):
                groups[item['scope'], item['key']].append(item['values'])
    phases = []
    for (scope, key), trials in groups.items():
        first = [trial[0] for trial in trials]
        rest = sorted(value for trial in trials for value in trial[1:])
        phases.append(dict(scope=scope, key=key, runs=len(first), first_median=median(first),
                           first_max=max(first), rest_median=median(rest), rest_p95=percentile(rest, 95),
                           all_p95=percentile(sorted(first + rest), 95)))
    return phases


def publish(directory, started, reports, host=None, baseline=None, *, planned=None, selection=None, strict=False,
            summary_path=None):
    for report in reports:
        report['diagnosis'] = ('clear', 'flagged', 'inconclusive')[status(report)]
    document = dict(schema=2, started_utc=started, environment=host, stall_ms=STALL_MS, selection=selection,
                    planned=planned or len(reports), complete=planned is None or len(reports) == planned,
                    reports=reports, summary=summarize(reports))
    if baseline:
        document['baseline_utc'] = baseline.get('started_utc')
        document['baseline_build'] = build_label(baseline['reports'])
        compare(document, baseline, exploratory=not strict)
    if document['complete']:
        if strict:
            document['gate'] = gate(document, baseline, ci=selection in CI_SUITES)
        if selection in ('peers', 'wayvnc'):
            document['leaderboard'] = leaderboard(document)
            if document['leaderboard']['checks'] and all(r['execution'] == 'passed' for r in reports):
                document['input_phases'] = input_phases(reports)
            if sensitivity := paired_sensitivity(reports, document['leaderboard']):
                document['sensitivity'] = sensitivity
    exports = csv_exports(document)
    files = [(directory / name, text) for name, text in exports.items()]
    files.append((directory / 'index.html', '\n'.join(render(document, downloads=exports))))
    if summary_path is not None and document['complete']:
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        public = dict(schema=1, code=document['gate']['code'], checks=document['gate']['checks'])
        files.append((summary_path, json.dumps(public, indent=2, allow_nan=False)))
    # A complete report prevents resume. Commit it after every requested export
    # so a failed final write can be retried from the recorded exit receipts.
    files.append((directory / 'report.json', json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False)))
    for path, text in files:
        replace_text(path, text + '\n')
    return document


def fmt(value):
    if value is None:
        return '—'
    if isinstance(value, (float, int)):
        return f'{value:,.2f}'.rstrip('0').rstrip('.')
    return escape(str(value))


def resource_progress(resources):
    """Count ties using the original measurements, before display rounding."""
    met = sum(row['gap'] <= 0 for row in resources)
    return f'{met}/{len(resources)}'


def table(headers, rows):
    yield '<div class="scroll"><table><thead><tr>'
    yield ''.join(f'<th>{header}</th>' for header in headers) + '</tr></thead><tbody>'
    for row in rows:
        yield '<tr>' + ''.join(f'<td>{fmt(value)}</td>' for value in row) + '</tr>'
    yield '</tbody></table></div>'


def comparison_row(row):
    if 'delta' not in row:
        verdict = '不可比'
    elif row.get('reference_only'):
        verdict = '对照端'
    else:
        verdict = '超出容差' if row['regression'] else '通过'
    pct = row.get('delta_pct')
    change = f'{pct:+.1f}%' if pct is not None and row['unit'] != '%' else None
    return [NAMES[row['key']], row['scope'], row['stat'], row.get('baseline'), row['value'],
            row.get('delta'), row['unit'], change, row.get('limit'), verdict]


def input_timing_table(reports, *, steps):
    paced = any(r.get('scroll_clock') == 'paced' for r in reports)
    yield '<details><summary>检查实际输入节奏</summary>'
    if paced:
        yield '<p>双方均按 25 Hz 的目标时刻派发，单步最多追回 8 ms。换向间隔至少 40 ms。相对目标时刻的迟到 P95 不得超过 40 ms，最大值不得超过 150 ms。</p>'
    else:
        yield '<p>两端使用相同的 JS 定时器。主线程繁忙会延后输入，迟到不补发。</p>'
    duration = (steps - 1) * 40
    yield f'<p>每端 {steps} 次输入，换向 {steps // 20 - 1} 次。首末输入应间隔 {duration:,} 至 {duration * 1.05:,.0f} ms。下表单位为 ms。</p>'
    fields = ['min_ms', 'p95_ms', 'max_ms', 'active_ms', 'sample_after_release_ms']
    titles = ['轮次', '端', '最短间隔', '间隔 P95', '最长间隔', '首末输入', '松手后采样']
    if paced:
        fields.extend(['reversal_min_ms', 'lateness_p95_ms', 'lateness_max_ms'])
        titles.extend(['最短换向间隔', '迟到 P95', '最长迟到'])
    rows = []
    for i, trial in enumerate(reports, 1):
        for side, timing in trial.get('wheel_timing', {}).items():
            if isinstance(timing, dict):
                rows.append([i, side, *(timing.get(k) for k in fields)])
    yield from table(titles, rows)
    yield '</details>'


def paired_configuration(document):
    # The first attempt may have exited before it produced any measurements.
    sway = document.get('selection') == 'wayvnc'
    if any(r.get('wheel_timing') for r in document['reports']):
        yield from input_timing_table(document['reports'], steps=480 if sway else 120)
    config = next((r for r in document['reports'] if r.get('wheel_unit')), None)
    if not config:
        yield '<p>本组没有可核对的滚轮配置。</p>'
        return
    mode = '固定行程' if config.get('fixed_travel') else '原生平滑滚动'
    peer = 'Xfce' if config.get('peer_desktop') else '独立 X11'
    if sway:
        peer = 'WayVNC · Sway · scroll_factor 2/3 · 30 FPS 上限'
    if config.get('scroll_clock') == 'paced':
        mode += ' · 25 Hz 定时输入，rAF 采样'
    elif config.get('scroll_clock') == 'timer':
        mode += ' · 40 ms 定时器输入，rAF 采样'
    elif sway:
        mode += ' · rAF 输入和采样'
    if config.get('wheel_unit') == 'pixel':
        mode += ' · 每步 50 px'
    else:
        mode += ' · 连续每步 3 行，单次 60 px'
    yield f'<p>Chrome 卡片 · {mode} · 对照端 {peer} · 2× · 4 Mbps · RTT 90 ms。每项取 Luma 各组中最差的值，对照同项最快或流量最少的对手。结论只适用于本次实测范围。</p>'
    quality = config.get('novnc_quality')
    if type(quality) is int:
        yield f'<p>使用 noVNC 的对照端请求画质等级 {quality}。实际编码由服务器决定。'
        if document.get('selection') == 'wayvnc':
            yield 'Sway 将滚轮轴值乘以 2/3。双方各连续输入 480 次，正反共 24 段。来宾网页每段收到的滚轮增量绝对值须为 2,400 CSS 像素。该组独立计分。'
        yield '</p>'
    policy = config.get('guest_background')
    if policy in ('default', 'disabled'):
        choice = '使用浏览器默认设置' if policy == 'default' else '关闭'
        yield f'<p>两端客体 Chrome 的后台联网和组件更新均{choice}。该配置会影响空闲 CPU 和内存，须按相同设置对照。</p>'
    pane = config.get('scroll_pane')
    if isinstance(pane, list) and len(pane) == 5:
        yield f'<p>卡片区域 {fmt(pane[0])} × {fmt(pane[1])} CSS 像素，内容可见宽度 {fmt(pane[2])}，文档高度 {fmt(pane[4])}。</p>'


def decisions(document):
    if board := document.get('leaderboard'):
        code = board['code']
        title = '同机交互对标' if board.get('resources') else '同机对标'
        yield f'<article><h2 class="s{code}">{title} · {("目标达成", "未达目标", "证据不足")[code]}</h2>'
        yield from paired_configuration(document)
        if board['checks']:
            yield from table(['指标', '统计量', 'Luma', *board['checks'][0]['peers'], '目标上限', '单位', '结果'], [
                [NAMES[c['key']], c['stat'], c['value'], *c['peers'].values(), c['limit'], c['unit'],
                 '达标' if c['passed'] else '超出'] for c in board['checks']])
        if stats := document.get('sensitivity'):
            yield '<details><summary>结果对轮次波动的敏感度</summary>'
            yield (f'<p>按对手及先测顺序，以整轮配对为单位有放回抽样 {stats["reps"]:,} 次，'
                   f'其中 {stats["all_rate"]:.1%} 同时达成全部目标。余量为目标上限减实测值，正值代表达标。'
                   '区间覆盖中间 95% 的重采样结果，跨零表示结论对样本波动敏感。'
                   '仅供评估这批数据，不参与准出判定。</p>')
            yield from table(['指标', '统计量', '实测余量', '下界', '上界', '单位', '重采样达标比例'], [
                [NAMES[c['key']], c['stat'], c['margin'], c['low'], c['high'], c['unit'],
                 f"{c['pass_rate']:.1%}"] for c in stats['items']])
            yield '</details>'
        if phases := document.get('input_phases'):
            yield '<details><summary>首个按键和首次点击</summary>'
            yield ('<p>每轮首个按键会在网页上新建标记。按键和鼠标按下各测 24 次，'
                   '分别列出第 1 次和后 23 次的延迟，单位为 ms。正式目标计入全部输入。</p>')
            yield from table(['配对 · 受测端', '输入', '轮数', '首个中位数', '首个最大值', '其余中位数', '其余 P95', '全部 P95'], [
                [p['scope'], NAMES[p['key']], p['runs'], p['first_median'], p['first_max'], p['rest_median'],
                 p['rest_p95'], p['all_p95']] for p in phases])
            yield '</details>'
        if resources := board.get('resources'):
            yield f'<h3>空闲资源对照 · {resource_progress(resources)} 项达到同组最低水平</h3>'
            if document.get('selection') == 'wayvnc':
                yield '<p>计入 Luma 会话管理器及子进程，对端计入独立的会话总线、Sway、WayVNC 和 websockify。两端都在轮到自己时启动原生 Wayland 客体。</p>'
            yield ('<p>完成相同操作后静置 4 秒，再测 15 秒。统计桌面服务与客体 Chrome 的进程树，排除查看器和中继。'
                   '差值为 Luma 各组均值的最大值减去对照端最低均值。按未舍入的差值判断，小于或等于零即达标。'
                   '不同桌面的常驻服务存在差异，空闲资源目标单独统计，不计入交互准出。</p>')
            yield from table(['指标', 'Luma', *resources[0]['peers'], '对照最低', '差值', '单位', '资源目标'], [
                [NAMES[c['key']], c['value'], *c['peers'].values(), c['lowest'], c['gap'], c['unit'],
                 '达标' if c['gap'] <= 0 else '超出'] for c in resources])
            if all(r.get('guest_age_s') for r in document['reports']):
                yield '<details><summary>采样开始时客体 Chrome 已运行多久</summary>'
                yield '<p>各端在轮到自己时启动浏览器，退出后再测下一端。运行时长差异可能影响后台 CPU 和共享内存分摊。</p>'
                yield from table(['配对', '先测', 'Luma 秒', '对照秒'], [
                    [r['peer'], 'Luma' if r['luma_order'] == 1 else r['peer'],
                     r['guest_age_s']['Luma'], r['guest_age_s'][r['peer']]] for r in document['reports']])
                yield '</details>'
        for note in board['failures'] + board['missing']:
            yield f'<p>{fmt(note)}</p>'
        yield '</article>'
    if verdict := document.get('gate'):
        code = verdict['code']
        title = '版本防退化' if document.get('leaderboard') else '准出'
        yield f'<article><h2 class="s{code}">{title} · {("通过", "未通过", "证据不足")[code]}</h2>'
        if document.get('leaderboard'):
            yield '<p>此项检查相对基线的退化。整体验收还需通过同机对标。</p>'
        if verdict['checks']:
            yield from table(['指标', '场景', '统计量', '实测', '预算', '单位', '结果'], [
                [NAMES[c['key']], c['scope'], c['stat'], c['value'], c['limit'], c['unit'],
                 '通过' if c['passed'] else '超出'] for c in verdict['checks']])
        for note in verdict['missing']:
            yield f'<p>{fmt(note)}</p>'
        yield '</article>'
    if 'baseline_utc' in document:
        yield '<article><h2>版本对比</h2>'
        yield f"<p>基线 {fmt(document['baseline_utc'])} · {fmt(document['baseline_build'])}</p>"
        yield '<p>差值为本次减基线，百分比指标的差值用百分点表示。成功率不得低于基线，其余指标不得超过上限。</p>'
        if 'gate' not in document:
            yield '<p>仅用于优化分析，允许包含尚未提交的代码。准出需要完整且干净的构建记录。</p>'
        for reason in document.get('comparison_missing', ()):
            yield f'<p>对比证据不足　{fmt(reason)}</p>'
        if any(row.get('reference_only') for row in document['summary']):
            yield '<p>对照端的版本间波动仅供参考。同机对标仍以本轮最快对手为准。</p>'
        yield from table(['指标', '场景', '统计量', '基线', '本次', '差值', '单位', '相对变化', '准出界限', '判定'],
                         map(comparison_row, document['summary']))
        yield '</article>'


def scroll_rows(report):
    # Legacy per-probe summaries can include post-release repaints.
    # Use exactly the intervals scored by the gate when available.
    motion = {m['scope']: sorted(m['values']) for m in report['metrics'] if m['key'] == 'motion'}
    for row in report['samples']:
        if not isinstance(row, list) or len(row) != 6 or not isinstance(row[0], str):
            yield row
            continue
        scope = f"{report['peer']} · {row[0]}" if report.get('peer') else row[0]
        if gaps := motion.get(scope):
            yield [row[0], row[1], percentile(gaps, 95), gaps[-1], median(gaps), len(gaps) + 1]
        else:
            yield row


def page_travel(reports):
    rows, setup_rows = [], []
    differing = missing = 0
    for index, report in enumerate(reports, 1):
        for endpoint, trace in report.get('page_travel', {}).items():
            if setup := trace.get('pane_stability'):
                setup_rows.append([index, report['peer'], endpoint, setup['initial_changes'],
                                   setup['changes'], setup['extra_ms']])
            wheel, samples = trace['wheel'], trace['positions']
            observed = sum(map(abs, samples)) if samples is not None else None
            if samples is None:
                match = '缺少有效采样'
                missing += 1
            elif wheel != samples:
                match = '分段不同'
                differing += 1
            else:
                match = '分段一致'
            rows.append([index, report['peer'], endpoint, sum(map(abs, wheel)), observed, match])
    if setup_rows:
        changed = sum(row[4] > 0 for row in setup_rows)
        yield (f'<details><summary>输入前画面稳定检查 · {len(setup_rows)} 个端点记录，'
               f'{changed} 个检测到变化</summary>')
        yield ('<p>首次观察截至计时达到 250 ms 后采到的第一帧。画面变化后从最新一帧重新计满 250 ms。'
               '额外等待从首次观察结束算起，发生在正式滚动之前。旧记录无此数据。</p>')
        yield from table(['序号', '配对', '受测端', '首次观察变化帧数', '累计变化帧数', '额外等待 ms'], setup_rows)
        yield '</details>'
    if rows:
        yield (f'<details><summary>客体页面滚动行程 · {len(rows)} 个端点记录，'
               f'{differing} 个分段不同，{missing} 个缺少采样</summary>')
        yield ('<p>滚轮事件与页面位置分别按方向分段，表中列出各段绝对值之和。'
               '位置采样可能错过折返点，分段不同不能单独证明丢步。'
               '对标仍按收到的滚轮事件核对行程，位置采样仅用于诊断。</p>')
        yield from table(['序号', '配对', '受测端', '滚轮事件 CSS px', '位置采样 CSS px', '逐段核对'], rows)
        yield '</details>'


def render(document, *, downloads=()):
    reports = document['reports']
    yield """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Luma Desktop · 基准测试</title>
<style>
body{font:15px/1.6 system-ui;color:#132f40;background:#f2f5f6;max-width:1120px;margin:3% auto;padding:1em}
article,details{background:white;padding:1.3em;margin:.9em 0;border-radius:12px;overflow-wrap:anywhere}
summary{cursor:pointer;font-weight:600}h1,h2{line-height:1.25;margin:.4em 0}h2{font-size:18px}
.scroll{overflow:auto}table{width:100%;text-align:right;font-variant-numeric:tabular-nums;border-collapse:collapse}
td,th{padding:.56em .7em;border-bottom:1px solid #e4ebee;white-space:nowrap}th{background:#eff4f6}
td:first-child,th:first-child{text-align:left}td:first-child{font-weight:550}
small,p{color:#496477}.s0{color:#147253}.s1{color:#ad321d}.s2{color:#90520b}
</style><h1>Luma Desktop · 基准测试</h1>"""
    passed = sum(r['execution'] == 'passed' for r in reports)
    yield f"<p>{fmt(document['started_utc'])} · 已采集 {len(reports)}/{document['planned']} · 脚本通过 {passed}</p>"
    if downloads:
        yield '<p>' + '　'.join(f'<a href="{name}" download>{label}</a>' for name, label in
                              [('metrics.csv', '下载指标 CSV'), ('targets.csv', '下载目标 CSV')]
                              if name in downloads) + '</p>'
    if not document['complete']:
        yield '<p class="s2">本次采集尚未完成，不具备准出条件。</p>'
    if any(r.get('scenario') == 'precision' for r in reports):
        yield ('<p>精确滚动从查看器派发首次输入开始计时。网页位移不含画面回传。查看器连续两次采样确认起点标记移走后，'
               '以第一次采样为可见位移时刻。回清确认包括固定的 1,840 ms 等待和静置检查。'
               '有手势失败的运行只计通过率，不参与耗时汇总。</p>')
    interruptions = sum(r.get('interrupted_attempts', 0) for r in reports)
    if interruptions:
        yield f'<p>续跑时保留了 {interruptions} 次未完成的尝试。已完成的探针按原顺序计入统计，含退出失败的探针。</p>'
    flags = sum(status(r) == 1 for r in reports)
    gaps = sum(status(r) == 2 for r in reports)
    if flags or gaps:
        yield (f'<p class="s{1 if flags else 2}">探针发现问题 {flags} 次，证据不足 {gaps} 次。'
               '计时汇总包含正常退出但发现异常的脚本，排除执行失败的脚本。已记录的失败尝试仍计入成功率。</p>')
    if host := document['environment']:
        yield f"<p>{fmt(host['cpu'])} · {fmt(host['logical_cpus'])} 逻辑核 · {fmt(host['kernel'])} · Release</p>"
    if build := build_label(reports):
        yield f'<p>本次 {fmt(build)}{" · * 含未提交改动" if "*" in build else ""}</p>'
    yield from decisions(document)
    yield from page_travel(reports)
    yield f'<p>延迟以毫秒计。滚动停顿指连续画面间隔超过 {STALL_MS} ms，首变单列。小于 20 个样本时仅展示实测值或中位数和最大值。</p>'
    for kind, title in (('ms', '响应与流畅度'), ('other', '正确性、停顿与资源')):
        rows = []
        for item in document['summary']:
            if (kind == 'ms') != (item['unit'] == 'ms'):
                continue
            fields = [NAMES.get(item['key'], item['key']), item['scenario'] + ' · ' + item['scope']]
            if kind == 'ms':
                n = item['n']
                fields.extend([n, item['value'] if n < 20 else item['p50'], item['p95'] if n >= 20 else None,
                               item['p99'] if n >= 100 else None, item['maximum']])
            else:
                sample = item.get('n')
                if 'count' in item:
                    sample = f"{item['count']} / {fmt(item['total'] if item['unit']=='%' else item['total']*60)}"
                    if item['unit'] == '/min':
                        sample += ' s'
                fields.extend([sample, item['value'], item['unit']])
            rows.append(fields)
        if rows:
            yield f'<article><h2>{title}</h2>'
            headers = ['指标', '场景'] + (['样本', 'P50', 'P95', 'P99', '最大'] if kind == 'ms'
                                       else ['样本或分子 / 分母', '结果', '单位'])
            yield from table(headers, rows)
            yield '</article>'
    yield '<h2>执行记录</h2>'
    for r in reports:
        code = status(r)
        label = r.get('probe') or r.get('scenario') or '未知'
        yield f'<details{" open" if code else ""}><summary class="s{code}">{fmt(label)} · {LABELS[code]} · {fmt(r["execution"])}</summary>'
        if r.get('interrupted_attempts'):
            yield f'<p>此探针在续跑前有 {fmt(r["interrupted_attempts"])} 次未完成的尝试。原始日志保留在本地。</p>'
        if isinstance(load := r.get('host_load_1m'), dict):
            yield (f'<p>主机一分钟平均负载　开始 {fmt(load.get("before"))}，结束 {fmt(load.get("after"))}。'
                   '该值覆盖整台机器，仅用于解释波动。</p>')
        if 'shell_qml_seeded' in r:
            yield '<p>此会话' + ('已' if r['shell_qml_seeded'] else '未') + '预置 Shell QML 缓存。</p>'
        if r.get('probe_log'):
            yield f'<p>探针退出码 {fmt(r.get("exit_code"))}　原始日志 <code>{fmt(r["probe_log"])}</code></p>'
        if r['samples']:
            yield from table(['样本', '首变 ms', '连续 P95 ms', '最长间隔 ms', '连续中位数 ms', '画面变化次数'], scroll_rows(r))
        if r.get('release_clock') and r.get('scroll_pane') and r['execution'] == 'passed' and not r['missing']:
            yield from table(['样本', '最后可见变化到末次滚轮派发 ms'],
                             [[side, clock['tail_ms']] for side, clock in r['release_clock'].items()])
        for message in r['issues'] + r['missing']:
            yield f'<p>{fmt(message)}</p>'
        if r['execution'] == 'unknown':
            yield '<p>未取得最终执行结果，不能确认所有断言通过。</p>'
        if r.get('peer'):
            yield f"<p>{fmt(r['peer'])} · Luma 顺序 {fmt(r.get('luma_order'))} · {fmt(r.get('guest_browser'))} · {fmt(r.get('packages'))}</p>"
        yield f"<small>{fmt(r['source'])}<br>SHA-256 {fmt(r.get('sha256'))}</small></details>"
    yield '</html>'
