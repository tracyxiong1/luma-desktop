"""Postconditions for the JSON-lines desktop client. No input is replayed here."""


class Unavailable(Exception):
    """Only fixed reason codes may appear in responses to the caller."""


FILE_KEYS = {'Control+c': ('clipboard_copy',), 'Control+x': ('clipboard_cut',),
             'Control+v': ('copy', 'move', 'paste')}


def automatic(request, app):
    key = request.get('key') if request['action'] == 'key' else None
    if app.get('kind') == 'files':
        if key == 'Enter' and app.get('modal') in ('mkdir', 'rename') and app.get('focus') == 'destination':
            return {'result': (app['modal'],)}
        if isinstance(key, str) and key in FILE_KEYS and app.get('focus') == 'listing':
            return {'result': FILE_KEYS[key]}
    if app.get('kind') == 'notes' and app.get('dirty') and not app.get('modal'):
        if key == 'Control+s' or (request['action'] == 'click' and request.get('control') == 'notes:saveNote'):
            return {'result': 'new_or_dialog'}
    return None


def conditions(request, before=None):
    """Validate before dispatch, including timeouts on requests with side effects."""
    timeout = request.get('timeout_ms', 5000)
    if type(timeout) is not int or not 0 <= timeout <= 15000:
        raise Unavailable('invalid_timeout')
    if before is None:
        condition = request.get('until')
    elif 'wait' in request:
        condition = request['wait']
    else:
        return automatic(request, before['app'])
    if not isinstance(condition, dict) or not condition:
        raise Unavailable('invalid_condition')
    for key, value in condition.items():
        if key == 'result':
            valid = before is not None and value == 'new' and before['app'].get('kind') in ('notes', 'files')
        elif key in ('busy', 'dirty'):
            valid = type(value) is bool
        elif key == 'window':
            valid = value is None or type(value) is int
        elif key in ('selected_row', 'selection_count'):
            valid = type(value) is int and value >= (-1 if key == 'selected_row' else 0)
        elif key in ('modal', 'focus', 'preview', 'selected_name'):
            valid = value is None or isinstance(value, str)
        else:
            valid = key in ('app', 'app_id', 'desktop_id', 'control', 'mode', 'workspace',
                            'path', 'document') and isinstance(value, str) and bool(value)
        if not valid:
            raise Unavailable('invalid_condition')
    return condition


def request_result(app, prior):
    """A decision follows its own batch even if another job has since finished."""
    receipt = app.get('conflict_result')
    if (prior.get('kind') == 'files' and prior.get('modal') == 'conflict' and receipt
            and receipt.get('id') == (prior.get('operation') or {}).get('id')):
        return receipt
    return app.get('result')


def outcome(condition, current, before=None):
    app = current['app']
    window = current['window'] or {}
    receipt = None
    if before is not None:
        prior = before['app']
        origin = before['window']
        if prior.get('kind') in ('notes', 'files'):
            receipt = receipt_outcome(condition.get('result'), app, window, prior, origin)
            if receipt in ('needs_decision', 'observed'):
                return receipt
            if 'result' in condition and receipt not in ('success', 'failed'):
                return None
    for key, expected in condition.items():
        if key == 'result':
            continue
        if key == 'control':
            if expected not in current['controls']:
                return None
            continue
        if key == 'desktop_id':
            if not any(a.get('desktop_id') == expected and window.get('id') in a['window_ids']
                       for a in current['applications']):
                return None
            continue
        if key in ('mode', 'workspace'):
            actual = current[key]
        elif key in ('window', 'app_id'):
            actual = window.get('id' if key == 'window' else key)
        else:
            actual = app.get('kind' if key == 'app' else key, object())
        if actual != expected:
            return None
    if receipt == 'failed':
        return 'failed'
    return 'success' if 'result' in condition else 'observed'


def receipt_outcome(expected, app, window, prior, origin):
    if (app.get('kind') != prior['kind'] or app.get('slot') != prior.get('slot')
            or app.get('tab') != prior.get('tab')):
        return None
    if expected == 'new_or_dialog' and app.get('modal') == 'save':
        return 'observed' if window.get('parent') == origin['id'] else None
    if window.get('id') != origin['id'] and window.get('id') != origin.get('parent'):
        return None
    if (expected and app.get('modal') == 'save' and app.get('focus') == 'replace'
            and prior.get('focus') != 'replace'):
        return 'needs_decision'
    pending = (prior.get('operation') or {}).get('id')
    deciding = prior.get('modal') == 'conflict'
    result = request_result(app, prior) or {}
    if app.get('modal') == 'conflict':
        if not deciding:
            return 'needs_decision'
        # Two consecutive prompts may appear without a frame in between.
        if (pending and pending == (app.get('operation') or {}).get('id')
                and app.get('conflict_item') and app['conflict_item'] != prior.get('conflict_item')):
            return 'needs_decision'
        # An unrelated batch may already be prompting. Only an exact match
        # for the previous decision can finish this wait.
        if not pending or result.get('id') != pending:
            return None
    if isinstance(expected, tuple) and result.get('operation') not in expected:
        return None
    if not result.get('id') or result['id'] == (prior.get('result') or {}).get('id'):
        return None
    # A decision continues its batch. For any other input, a pre-existing
    # job finishing is not evidence that the input took effect.
    if deciding:
        if not expected or result['id'] != pending:
            return None
    elif result['id'] == pending:
        return None
    # Clipboard publication is synchronous even while an unrelated worker
    # runs. An explicit busy=false condition is checked separately by outcome.
    if app.get('busy') and not deciding and result.get('operation') not in ('clipboard_copy', 'clipboard_cut'):
        return None
    return {'success': 'success', 'error': 'failed'}.get(result.get('status'))
