"""Observe the actual Qt, GTK, and Chromium input fixtures."""
import json


def editor_state(run, toolkit, window):
    if toolkit != 'chromium':
        path = run/('qt-ime.json' if toolkit == 'qt' else 'gtk-state.json')
        return json.loads(path.read_text()) if path.is_file() else {}

    title = window['title'] if window else ''
    composing = 'Luma Chromium composing | '
    if title.startswith(composing):
        return {'preedit': title.removeprefix(composing), 'text': None}
    if title != 'Luma Chromium |' and not title.startswith('Luma Chromium | '):
        return {'preedit': '', 'text': None}

    decoder = json.JSONDecoder()
    for line in reversed((run/'chromium.log').read_text(errors='replace').splitlines()):
        _, marker, data = line.partition('LUMA_PROBE_INPUT ')
        if marker:
            try:
                event, _ = decoder.raw_decode(data)
            except json.JSONDecodeError:
                continue
            if event['type'] == 'input' and event['target'] == 'entry':
                return {'preedit': '', 'text': event['value']}
    return {'preedit': '', 'text': None}
