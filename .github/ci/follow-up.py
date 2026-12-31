"""Reconcile failures from trusted main runs. No checkout of PR code or artifact extraction."""
import json
import os
import re
import subprocess

REPO = 'tracyxiong1/luma-desktop'
URL = f'https://github.com/{REPO}'
TITLES = {'desktop': '[CI] Desktop test failures',
          'applications': '[CI] Linux app compatibility failures'}
# Keep updating and reopening existing trackers without renaming them.
LEGACY_TITLES = {'desktop': '[CI] Desktop checks · 待跟进的失败',
                 'applications': '[CI] Linux 应用兼容性 · 待跟进的失败'}
WORKFLOWS = {'desktop': 'ci.yml', 'applications': 'linux-applications.yml'}
LABELS = {'failed': '检查失败', 'timeout': '超时', 'intermittent': '首次失败，复测通过',
          'reproduced': '连续两次失败', 'incomplete': '准备或报告异常',
          'unavailable': '安装包不可用或校验失败', 'limited': '密钥环弹窗影响初始焦点'}
NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}')
MARK = '<!-- luma-ci-v1 '


def api(path, method='GET', data=None):
    command = ['gh', 'api', '--hostname', 'github.com', '--method', method, f'repos/{REPO}/{path}']
    if data is not None:
        command += ['--input', '-']
    result = subprocess.run(command, input=json.dumps(data) if data else None, text=True,
                            capture_output=True, timeout=30)
    if result.returncode:
        raise RuntimeError(f'GitHub API {method} {path.split("?")[0]} failed')
    return json.loads(result.stdout)


def tracked_issue(domain):
    titles = {TITLES[domain], LEGACY_TITLES[domain]}
    page = 1
    while True:
        items = api('issues?state=all&creator=github-actions%5Bbot%5D&per_page=100&page=' + str(page))
        for issue in items:
            if ('pull_request' not in issue and issue['title'] in titles
                    and issue['user']['login'] == 'github-actions[bot]' and (issue.get('body') or '').startswith(MARK)):
                return issue
        if len(items) < 100:
            return None
        page += 1


def has_ci_label(labels):
    return any(label['name'].casefold() == 'ci' for label in labels)


def label_tracker(issue):
    # Save the report first so a label failure can be retried on the next update.
    if issue['state'] != 'open' or has_ci_label(issue['labels']):
        return
    if not has_ci_label(api('labels?per_page=100')):
        try:
            api('labels', 'POST', dict(name='ci', color='1D76DB', description='Continuous integration'))
        except RuntimeError:
            # The other workflow may have created it, or it was on a later page.
            api('labels/ci')
    # Add only our label so concurrent triage cannot lose a maintainer's labels.
    labels = api(f"issues/{int(issue['number'])}/labels", 'POST', dict(labels=['ci']))
    if not has_ci_label(labels):
        raise RuntimeError('Missing ci label on tracking issue')


def previous_green(domain, number):
    # Ordinary pushes may have exercised only docs or smoke. Use only a
    # scheduled, first-attempt full run as a comparison point.
    runs = api(f'actions/workflows/{WORKFLOWS[domain]}/runs?branch=main&event=schedule&status=success&per_page=50')
    return next((r['head_sha'] for r in runs['workflow_runs']
                 if r['run_number'] < number and r['run_attempt'] == 1
                 and re.fullmatch('[0-9a-f]{40}', r['head_sha'])), None)


def read_state(issue):
    if not issue:
        return {}, {}
    header = issue['body'].splitlines()[0]
    state = json.loads(header[len(MARK):].removesuffix(' -->'))
    if (not isinstance(state['observed'], dict) or not isinstance(state['pending'], dict)
            or any(not NAME.fullmatch(key) or type(value) is not int or value < 1
                   for key, value in state['observed'].items())):
        raise ValueError('Invalid CI tracking state')
    for name, (first, last, status) in state['pending'].items():
        if (name not in state['observed'] or type(first) is not int or type(last) is not int
                or not 0 < first <= last or status not in LABELS):
            raise ValueError('Invalid CI tracking entry')
    return state['observed'], state['pending']


def update(domain, outcomes, number, run, sha):
    if (not outcomes or len(outcomes) > 240 or not re.fullmatch('[0-9a-f]{40}', sha)
            or any(not NAME.fullmatch(key) or value not in (*LABELS, 'passed') for key, value in outcomes.items())):
        raise ValueError('Invalid CI observations')
    issue = tracked_issue(domain)
    observed, pending = read_state(issue)
    # A newer smoke run cannot supersede an extended check it did not run.
    outcomes = {key: result for key, result in outcomes.items() if number > observed.get(key, 0)}
    if not outcomes or (not issue and all(result == 'passed' for result in outcomes.values())):
        return
    observed.update(dict.fromkeys(outcomes, number))
    resolved = []
    for key, result in outcomes.items():
        if result == 'passed':
            if pending.pop(key, None):
                resolved.append(key)
        else:
            first = pending[key][0] if key in pending else run
            pending[key] = [first, run, result]

    state = json.dumps(dict(observed=observed, pending=pending), sort_keys=True, separators=(',', ':'))
    header = f'{MARK}{state} -->'
    if not resolved and all(result == 'passed' for result in outcomes.values()):
        # Retain the last failure/recovery links, including on closed issues.
        # Advance only the hidden per-check counters so a delayed failure
        # cannot undo a newer successful observation.
        body = header + '\n' + issue['body'].split('\n', 1)[1]
        issue = api(f"issues/{int(issue['number'])}", 'PATCH', dict(body=body))
        label_tracker(issue)
        return
    lines = [header, f'[本轮检查]({URL}/actions/runs/{run}) · [提交 `{sha[:9]}`]({URL}/commit/{sha})', '']
    if pending:
        green = previous_green(domain, number)
        if green and green != sha:
            lines += [f'[自最近一次定时首轮通过以来的变更]({URL}/compare/{green}...{sha})。'
                      '此范围仅用于排查。', '']
        lines += ['| 检查项 | 最近结果 | 首次失败 | 最近失败 |', '|---|---|---|---|']
        for key, (first, last, status) in sorted(pending.items()):
            lines.append(f'| `{key}` | {LABELS[status]} | [记录]({URL}/actions/runs/{first}/attempts/1) '
                         f'| [记录]({URL}/actions/runs/{last}/attempts/1) |')
        lines += ['', '请检查原始报告和复测结果，区分应用回归、环境问题和用例不稳定。'
                  '诊断性复测不会清除首次失败。']
    if resolved:
        lines += ['', '本轮首次执行通过的原失败项有 ' + '、'.join(f'`{key}`' for key in sorted(resolved)) + '。']
    lines += ['', '自动维护。后续独立运行首次通过相同检查后移除该项，全部恢复后关闭。请在评论中记录排查结论。']
    body = '\n'.join(lines)
    if len(body) > 65000:
        raise ValueError('Tracking report too large')
    if issue:
        issue = api(f"issues/{int(issue['number'])}", 'PATCH', dict(body=body, state='open' if pending else 'closed'))
    else:
        issue = api('issues', 'POST', dict(title=TITLES[domain], body=body))
    label_tracker(issue)


def desktop(env):
    plan = env['PLAN']
    if env['SOURCE'] != 'success':
        return {'source': 'failed'}
    if plan not in ('smoke', 'full'):
        raise ValueError('Unexpected desktop plan')
    result = json.loads(env['OUTCOMES'] or '{}')
    if not isinstance(result, dict):
        raise ValueError('Invalid desktop report')
    expected = 'success' if all(status == 'passed' for status in result.values()) else 'failure'
    if not result or env['DESKTOP'] != expected:
        result = {'desktop-' + plan: 'incomplete'}
    else:
        # A full run includes the entire quick suite. The reverse is not true.
        result['desktop-smoke'] = 'passed'
        result['desktop-' + plan] = 'passed'
    result['source'] = 'passed'
    result['portable'] = 'passed' if env['PORTABLE'] == 'success' else 'failed'
    # A green desktop run may have skipped the optional installer entirely.
    if env.get('DEVBOX_REQUESTED') == 'true':
        result['devbox'] = {'success': 'passed', 'failure': 'failed'}.get(env['DEVBOX'], 'incomplete')
    if env['BASELINE'] != 'success' and all(value == 'passed' for value in result.values()):
        result['baseline'] = 'incomplete'
    elif env['BASELINE'] == 'success':
        result['baseline'] = 'passed'
    return result


def applications(env):
    plan = env['PLAN']
    shards = {'full': 4, 'quick': 1}[plan]
    outputs = json.loads(env['OUTCOMES'] or '{}')
    result = {}
    for index in range(shards):
        group = f'apps-{plan}-{index}'
        data = json.loads(outputs.get(f'shard{index}') or '{}')
        if not data:
            result[group] = 'incomplete'
            continue
        if not isinstance(data, dict) or result.keys() & data.keys():
            raise ValueError('Invalid application group')
        result.update(data)
        result[group] = 'passed'
    # Upload, setup and validation errors can occur outside the case driver.
    passed = all(value == 'passed' for value in result.values())
    if env['APPLICATIONS'] == 'success' and passed:
        result['apps-' + plan] = 'passed'
        if plan == 'full':
            # Full coverage includes every quick case. A healthy nightly run
            # also verifies a previously broken quick environment.
            result['apps-quick'] = result['apps-quick-0'] = 'passed'
    elif passed:
        result['apps-' + plan] = 'incomplete'
    return result


def main(env):
    if (env['GITHUB_REPOSITORY'] != REPO or env['GITHUB_REF'] != 'refs/heads/main'
            or env['GITHUB_EVENT_NAME'] not in ('push', 'schedule', 'workflow_dispatch')
            or env['GITHUB_RUN_ATTEMPT'] != '1'):
        return
    domain = env.get('DOMAIN', 'desktop')
    outcomes = {'desktop': desktop, 'applications': applications}[domain](env)
    update(domain, outcomes, int(env['GITHUB_RUN_NUMBER']), int(env['GITHUB_RUN_ID']), env['GITHUB_SHA'])


if __name__ == '__main__':
    main(os.environ)
