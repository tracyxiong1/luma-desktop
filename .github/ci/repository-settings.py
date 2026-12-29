"""Check the upstream settings. Run locally from trusted main, never from a PR or Actions."""
import argparse
import json
import os
from pathlib import Path
import subprocess

REPO = 'tracyxiong1/luma-desktop'
RULESETS = Path(__file__).resolve().parents[1] / 'rulesets'
FORK = '/actions/permissions/fork-pr-contributor-approval'
FORK_POLICY = {'approval_policy': 'all_external_contributors'}


def github(cli):
    version = subprocess.check_output([cli, '--version'], text=True)
    if not version.startswith('gh version '):
        raise SystemExit('Select the official GitHub CLI with --gh /path/to/gh')

    def api(route, method='GET', data=None):
        command = [cli, 'api', '--hostname', 'github.com', '--method', method,
                   '-H', 'X-GitHub-Api-Version: 2026-03-10', f'repos/{REPO}{route}']
        if data is not None:
            command.extend(['--input', '-'])
        response = subprocess.run(command, input=json.dumps(data) if data is not None else None,
                                  text=True, stdout=subprocess.PIPE, check=True)
        return json.loads(response.stdout) if response.stdout.strip() else None

    return api


def matches(actual, expected):
    """Ignore server-added metadata and rule order. Extra checks and bypass actors count as drift."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and matches(actual[k], v) for k, v in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        remaining = actual.copy()
        for item in expected:
            found = next((v for v in remaining if matches(v, item)), None)
            if found is None:
                return False
            remaining.remove(found)
        return True
    return type(actual) is type(expected) and actual == expected


def plan(api):
    repo = api('')
    if (repo['full_name'] != REPO or repo['default_branch'] != 'main' or repo['private']
            or not repo['permissions']['admin']):
        raise SystemExit('Expected the public upstream repository, main and repository admin access')
    checks = api('/commits/main/check-runs?check_name=baseline&filter=latest')['check_runs']
    if (len(checks) != 1 or checks[0]['app']['id'] != 15368 or checks[0]['conclusion'] != 'success'):
        raise SystemExit('Wait for one successful GitHub Actions baseline on the current main commit')
    existing = api('/rulesets?includes_parents=false&per_page=100')
    changes = []
    for file in ('main.json', 'review.json'):
        rule = json.loads((RULESETS / file).read_text())
        if file == 'review.json' and rule['bypass_actors'][0]['actor_id'] != repo['owner']['id']:
            raise SystemExit('The review exception must match the current repository owner')
        current = [item['id'] for item in existing if item['name'] == rule['name']]
        if not current:
            changes.append(('/rulesets', 'POST', rule))
        elif len(current) != 1 or not matches(api(f'/rulesets/{current[0]}'), rule):
            raise SystemExit(f"Review conflicting rules manually before continuing: {rule['name']}")
    if api(FORK)['approval_policy'] != FORK_POLICY['approval_policy']:
        changes.append((FORK, 'PUT', FORK_POLICY))
    if not repo['allow_auto_merge']:
        changes.append(('', 'PATCH', {'allow_auto_merge': True}))
    return changes


def configure(api, apply):
    changes = plan(api)
    for route, method, data in changes:
        print(method, REPO + route, data.get('name', data))
        if apply:
            api(route, method, data)
    if changes and not apply:
        raise SystemExit('Read-only check. No changes made.')
    if changes and plan(api):
        raise SystemExit('Incomplete configuration. Check the repository settings before retrying.')
    print('Verified both rulesets, fork workflow approval and opt-in auto-merge.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gh', default='gh', help='path to the official GitHub CLI')
    parser.add_argument('--apply', choices=[REPO], help='apply missing settings to this repository')
    args = parser.parse_args()
    if os.getenv('GITHUB_ACTIONS'):
        raise SystemExit('Do not give repository administration access to CI')
    configure(github(args.gh), args.apply is not None)
