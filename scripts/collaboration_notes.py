"""Project active Notes metadata, with an explicit opt-in for reading the editor."""
import json
import math
from pathlib import Path

from collaboration_files import receive

SOCKET_NAME = 'notes-context.sock'


def _rects(active, chrome, modal, pending):
    if modal == 'discard':
        candidates = {k: chrome.get(k) for k in ('discardNote', 'cancelDiscard', 'saveBeforeClose')}
    elif modal:
        return {}
    else:
        candidates = {k: chrome.get(k) for k in ('newNoteWindow', 'recoverNoteWindows', 'compactActions')}
        if pending:
            candidates['recoverNote'] = chrome.get('recoverNote')
        else:
            for k in ('noteEditor', 'newNote', 'openNote', 'saveNote', 'saveAsNote', 'reloadNote', 'compareNote'):
                candidates[k] = chrome.get(k)
            candidates['findNote'] = chrome.get('findNote') or chrome.get('compactFind')
            find = chrome.get('find', {})
            candidates.update(findQuery=find.get('field'), findPrevious=find.get('previous'),
                              findNext=find.get('next'), dismissFind=find.get('dismiss'))
        for k in ('close', 'minimize', 'fullscreen'):
            candidates[k] = chrome['chrome'].get(k)

    controls = {}
    for name, box in candidates.items():
        if not isinstance(box, dict) or not box.get('enabled', True) or not box.get('visible', True):
            continue
        rect = {k: box.get(k) for k in ('x', 'y', 'width', 'height')}
        if not all(type(v) is int or type(v) is float and math.isfinite(v) for v in rect.values()):
            continue
        if all(0 <= rect[axis] < rect[axis] + rect[span] <= active[span]
               for axis, span in (('x', 'width'), ('y', 'height'))):
            controls['notes:' + name] = rect
    return controls


def context(directory, active, *, read=False):
    """Match the current launch and exactly one active Qt root, or publish nothing."""
    if (not active or active.get('app_id') != 'org.luma.Probe' or not active.get('pid')
            or not active.get('active') or not active.get('launch_instance_generation')):
        return {}, {}
    try:
        launches = json.loads((directory/'application-service-state.json').read_bytes())['launches']
        instance, = [row['instance'] for row in launches if row['desktop_id'] == 'org.luma.Notes.desktop'
                     and row['pid'] == active['pid'] and active['id'] in row['window_ids']
                     and row['instance_generation'] == active['launch_instance_generation']]
        if not instance or instance == '..' or Path(instance).name != instance:
            return {}, {}
        folder = directory/'applications'/instance
        if folder.is_symlink():
            return {}, {}
        models = (json.loads(path.read_bytes()) for path in folder.glob('ime*.json') if not path.is_symlink())
        model, = [value for value in models if value['note'].get('target')]
        app, controls = _project(active, model['note'], model['chrome'])
        if read and app.get('focus') == 'editor':
            note = receive(folder, SOCKET_NAME, active['pid'])
            if (note['slot'] == app['slot'] and note['name'] == app['document'] and note['dirty'] == app['dirty']
                    and note['width'] == active['width'] and note['height'] == active['height']
                    and isinstance(note['text'], str) and len(note['text']) <= 8192):
                app['content'] = dict(text=note['text'], truncated=note['truncated'] is True)
        return app, controls
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        # A window can be switching, resizing, closing or running an older Notes build.
        return {}, {}


def _project(active, note, chrome):
    target = note['target']
    if (target not in ('editor', 'find', 'other', 'save', 'open', 'discard', 'compare', 'menu')
            or type(note.get('slot')) is not int or type(note.get('dirty')) is not bool
            or not isinstance(note.get('name'), str) or '/' in note['name']):
        return {}, {}
    modal = target if target in ('save', 'open', 'discard', 'compare', 'menu') else None
    focus = target if target in ('editor', 'find') else 'other'
    if modal in ('save', 'open'):
        # Qt announces FileDialog.visible before the compositor presents its
        # child. Never satisfy a dialog wait with the old parent's coordinates.
        if not active.get('modal_hint') or not active.get('parent'):
            return {}, {}
        if modal == 'save' and note.get('dialog_focus') in ('name', 'replace'):
            focus = note['dialog_focus']
    else:
        titlebar = chrome.get('chrome', {})
        if (not titlebar.get('active') or titlebar.get('caption') != active.get('title')
                or chrome.get('noteSize') != dict(width=active['width'], height=active['height'])
                or active.get('parent') or active.get('blocked_by') or active.get('modal_hint')):
            return {}, {}
    app = dict(kind='notes', slot=note['slot'], focus=focus, modal=modal, document=note['name'], dirty=note['dirty'])
    result = note.get('result')
    if (isinstance(result, dict) and type(result.get('id')) is int
            and result.get('status') in ('success', 'error')
            and result.get('code') in ('saved', 'save_failed', 'save_conflict', 'invalid_note')):
        app['result'] = {k: result[k] for k in ('id', 'status', 'code')}
    return app, _rects(active, chrome, modal, note.get('pending'))
