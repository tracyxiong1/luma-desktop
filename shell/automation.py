"""Review and track a bounded sequence of existing desktop actions."""
from dataclasses import replace
from datetime import datetime
import json
import re
from unicodedata import normalize

from actions import canonical_u64
from catalog_search import search_text
from profile_record import read_private_json, write_private_json
from system_actions import Choice, LOCK, QUIET_OFF, QUIET_ON, RESTORE, SHOW


MAX_STEPS = 6
MAX_INPUT = 512
HISTORY_LIMIT = 20
HISTORY_STATUSES = {'ready', 'running', 'completed', 'canceled', 'failed', 'interrupted'}
SEPARATORS = re.compile(
    r'(?:\s*[,;]\s*|\s+)(?:and\s+then|then)\s+'
    r'|(?:\s*[,;。]\s*)?\s*(?:然后|接着)\s*'
    r'|\s*[,;。]+\s*', re.IGNORECASE
)
SWITCH = re.compile(r'(?:switch to (?:desktop|workspace)\s+|切换到?\s*(?:桌面|工作区)\s*)([0-9]+)')
SWITCH_BY_NAME = re.compile(r'switch to (?:desktop|workspace)|切换到?\s*(?:桌面|工作区)')
QUOTED_NAME = re.compile(r'("(?:[^"\\]|\\.)*")')
CREATE = Choice('', 'Create Desktop', 'create')
PHRASES = {
    'create desktop': CREATE, 'create a new desktop': CREATE, 'new desktop': CREATE,
    'create workspace': CREATE, 'create a workspace': CREATE, 'new workspace': CREATE,
    '新建桌面': CREATE, '创建桌面': CREATE, '新建工作区': CREATE, '创建工作区': CREATE,
    'show desktop': SHOW, 'show the desktop': SHOW, '显示桌面': SHOW,
    'restore windows': RESTORE, 'restore the windows': RESTORE, '恢复窗口': RESTORE,
    'lock screen': LOCK, 'lock the screen': LOCK, 'lock session': LOCK,
    '锁屏': LOCK, '锁定屏幕': LOCK,
    'turn on do not disturb': QUIET_ON, 'enable do not disturb': QUIET_ON,
    '开启勿扰': QUIET_ON, '开启勿扰模式': QUIET_ON,
    'turn off do not disturb': QUIET_OFF, 'disable do not disturb': QUIET_OFF,
    '关闭勿扰': QUIET_OFF, '关闭勿扰模式': QUIET_OFF,
}


def instruction_parts(text):
    parts = ['']
    fragments = QUOTED_NAME.split(text.strip())
    for index, fragment in enumerate(fragments):
        if index % 2:
            parts[-1] += fragment
        else:
            fragment = normalize('NFKC', fragment)
            if index == len(fragments) - 1:
                fragment = fragment.rstrip('.。')
            separated = SEPARATORS.split(fragment)
            parts[-1] += separated[0]
            parts.extend(separated[1:])
    return [part.strip() for part in parts]


def workspace_key(text):
    return normalize('NFC', text.strip().casefold())


def switch_by_name(part, entries, step):
    quoted = QUOTED_NAME.search(part)
    if (quoted is None or quoted.end() != len(part)
            or not SWITCH_BY_NAME.fullmatch(search_text(part[:quoted.start()]))):
        return None, f'Step {step} could not be interpreted.'
    try:
        key = workspace_key(json.loads(quoted[0]))
    except ValueError:
        return None, f'Step {step} has an invalid quoted desktop name.'
    matches = [entry for entry in entries if key and workspace_key(entry['name']) == key]
    if not matches:
        return None, f'Step {step} names an unavailable desktop.'
    if len(matches) > 1:
        ids = ', '.join(entry['id'] for entry in matches)
        return None, f'Step {step} matches multiple desktops. Use one of these desktop numbers: {ids}.'
    entry, = matches
    label, identity = entry['name'], entry['id']
    numbered = f'Desktop {identity}'
    display = numbered if label == numbered else f'{label} ({numbered})'
    return Choice('', f'Switch to {display}', 'switch', identity, workspace_name=label), ''


def parse_steps(text, state):
    if not text.strip():
        return (), 'Try “show desktop then restore windows”.'
    if len(text) > MAX_INPUT:
        return (), 'Use 512 characters or fewer.'
    parts = instruction_parts(text)
    if len(parts) > MAX_STEPS:
        return (), 'Use up to six steps.'
    steps = []
    for index, part in enumerate(parts, 1):
        command = search_text(part)
        choice = PHRASES.get(command)
        if choice is None:
            if match := SWITCH.fullmatch(command):
                if not canonical_u64(match[1]):
                    return (), f'Step {index} could not be interpreted.'
                choice = Choice('', f'Switch to Desktop {match[1]}', 'switch', match[1])
            else:
                choice, error = switch_by_name(part, state.get('entries', ()), index)
                if choice is None:
                    return (), error
        steps.append(replace(choice, key=f'system:automation.{index}'))
    return tuple(steps), ''


def step_status(index, applied, status):
    if index < applied:
        return 'Applied'
    if status == 'canceled':
        return 'Canceled'
    if index == applied:
        return {'ready': 'Next', 'running': 'Running', 'failed': 'Failed',
                'interrupted': 'Interrupted'}.get(status, 'Pending')
    return 'Not run' if status in ('failed', 'interrupted') else 'Pending'


def valid_history_entry(entry):
    if not isinstance(entry, dict) or set(entry) != {'steps', 'status', 'applied', 'time', 'error'}:
        return False
    steps, status, applied = entry['steps'], entry['status'], entry['applied']
    return (isinstance(steps, list) and 0 < len(steps) <= MAX_STEPS
            and all(isinstance(step, str) and 0 < len(step) <= MAX_INPUT for step in steps)
            and isinstance(status, str) and status in HISTORY_STATUSES
            and type(applied) is int and 0 <= applied <= len(steps)
            and (applied == len(steps)) == (status == 'completed')
            and isinstance(entry['time'], str) and len(entry['time']) <= 32
            and isinstance(entry['error'], str) and len(entry['error']) <= MAX_INPUT)


class Automation:
    def __init__(self, history_path=None):
        self.draft = None
        self.steps = ()
        self.error = ''
        self.generation = 0
        self.index = 0
        self.status = 'draft'
        self.pending = ''
        self.history_path = history_path
        self.history = []
        self.history_index = 0
        self.history_error = ''
        self.history_writable = True
        if history_path is not None:
            try:
                value = read_private_json(history_path, 128 * 1024)
                if (not isinstance(value, dict) or value.get('version') != 1
                        or not isinstance(entries := value.get('entries'), list)
                        or len(entries) > HISTORY_LIMIT or not all(map(valid_history_entry, entries))):
                    raise ValueError('Invalid automation history')
                self.history = entries
            except FileNotFoundError:
                pass
            except (OSError, ValueError, RecursionError):
                self.history_error = 'Saved plan history could not be read.'
                self.history_writable = False

    def save_progress(self, *, new=False):
        if new:
            self.history.insert(0, dict(steps=[step.name for step in self.steps],
                                        time=datetime.now().strftime('%Y-%m-%d %H:%M')))
            del self.history[HISTORY_LIMIT:]
        self.history[0].update(status=self.status, applied=self.index, error=self.error)
        if self.history_path is not None and self.history_writable:
            try:
                write_private_json(self.history_path, dict(version=1, entries=self.history))
                self.history_error = ''
            except OSError:
                self.history_error = 'Plan history could not be saved.'

    def edit(self, text):
        if self.pending or self.draft == text:
            return
        self.cancel()
        self.draft = text
        self.steps, self.error = (), ''
        self.history_index = 0
        self.status = 'draft'
        self.index = 0
        self.generation += 1

    def review(self, state, quiet_revision='', *, lock_available=False):
        if self.status != 'draft':
            return
        steps, error = parse_steps(self.draft or '', state)
        if error or not steps or self.unavailable(state, steps, quiet_revision, lock_available=lock_available):
            return
        self.steps = steps
        self.status = 'ready'
        self.save_progress(new=True)

    def cancel(self):
        if self.status == 'ready':
            self.status = 'canceled'
            self.save_progress()

    def next_step(self, quiet_revision=''):
        if self.status != 'ready':
            return None
        step = self.steps[self.index]
        if step.quiet is None:
            return step
        return replace(step, quiet_revision=quiet_revision) if quiet_revision else None

    def submitted(self, action_id):
        self.pending = action_id
        self.status = 'running'
        self.save_progress()

    def reply(self, action_id, accepted, error=''):
        if not self.pending or self.pending != action_id:
            return
        self.pending = ''
        if not accepted:
            self.status = 'failed'
            self.error = error or 'The current step failed.'
        else:
            self.index += 1
            self.status = 'completed' if self.index == len(self.steps) else 'ready'
        self.save_progress()

    def disconnected(self):
        if self.status in ('ready', 'running'):
            self.status = 'interrupted'
            self.save_progress()
        self.pending = ''

    @staticmethod
    def unavailable(state, steps, quiet_revision, *, lock_available, reviewed=False):
        desktops = {item['id']: item['name'] for item in state.get('entries', [])}
        missing = next((step.destination for step in steps
                        if step.operation == 'switch' and step.destination not in desktops), '')
        if missing:
            return f'Desktop {missing} ' + ('was closed.' if reviewed else 'is unavailable.')
        if reviewed and any(step.workspace_name and desktops.get(step.destination) != step.workspace_name
                            for step in steps):
            return 'The reviewed desktop was renamed. Edit the plan and review it again.'
        new_desktops = sum(step.operation == CREATE.operation for step in steps)
        if new_desktops and len(desktops) + new_desktops > state.get('limit', 0):
            return 'The desktop limit would be exceeded.'
        if not quiet_revision and any(step.quiet is not None for step in steps):
            return 'Do Not Disturb is unavailable.'
        if not lock_available and any(step.operation == LOCK.operation for step in steps):
            return 'Lock Screen is unavailable.'
        return ''

    def observe(self, state, quiet_revision='', *, lock_available=False):
        if not state.get('revision') or self.status != 'ready':
            return
        error = self.unavailable(state, (self.steps[self.index],), quiet_revision,
                                 lock_available=lock_available, reviewed=True)
        if error:
            self.status = 'failed'
            self.error = error
            self.save_progress()

    def browse(self, offset):
        if self.draft == '' and offset in (-1, 1):
            self.history_index = max(0, min(self.history_index + offset, len(self.history) - 1))

    def history_view(self):
        index, total = self.history_index, len(self.history)
        view = dict(status='history', canReview=False, applied=0, steps=[], historyIndex=index,
                    historyCount=total, summary=self.history_error or 'Type instructions to review a new plan.')
        if total:
            record = self.history[index]
            status, applied = record['status'], record['applied']
            if status in ('ready', 'running'):
                status = 'interrupted'
            summary = (f'{index + 1}/{total} · {status.capitalize()} · '
                       f'{applied} of {len(record["steps"])} applied')
            detail = record['error'] or ('Check the desktop.' if status == 'interrupted' else '')
            summary += f' · {record["time"]}'
            if detail:
                summary += ' · ' + detail
            if self.history_error:
                summary += ' · ' + self.history_error
            view.update(summary=summary, applied=applied, historyStatus=status,
                        steps=[dict(name=name, status=step_status(row, applied, status))
                               for row, name in enumerate(record['steps'])])
        return view

    def view(self, state, quiet_revision='', *, lock_available=False):
        if self.draft == '':
            return self.history_view()
        error = self.error
        steps = self.steps
        if self.status == 'draft' and self.draft is not None:
            steps, error = parse_steps(self.draft or '', state)
            error = error or self.unavailable(state, steps, quiet_revision, lock_available=lock_available)
        total = len(steps)
        count = f'{self.index} of {total} steps applied.'
        summary = {
            'draft': error,
            'ready': count + ' Confirm the next step below.',
            'running': count + ' Applying the current step.',
            'completed': count,
            'canceled': count + ' Remaining steps canceled.',
            'failed': count + ' ' + error,
            'interrupted': count + ' Connection lost. Check the desktop before starting a new plan.',
        }[self.status]
        return {
            'status': self.status, 'summary': summary, 'applied': self.index,
            'canReview': self.status == 'draft' and bool(total) and not error,
            'steps': [{'name': step.name, 'status': step_status(index, self.index, self.status)}
                      for index, step in enumerate(steps)],
        }
