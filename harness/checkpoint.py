"""Local checkpoints for one ordered benchmark, under the benchmark lock."""
import hashlib
import json
from pathlib import Path
import tempfile


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def replace_text(path, text):
    """Publish a complete artifact without overwriting a neighboring temporary file."""
    stream = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(text)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def write(path, value):
    replace_text(path, json.dumps(value, allow_nan=False) + '\n')


def record(output, index, report):
    # The report shown to the user can lag this checkpoint if rendering
    # was interrupted. A completed failed probe must remain in the sample.
    write(output / f'completed-{index:03}.json', dict(index=index, report=report, digest=digest(report)))


def slot(output, index, name, size):
    return output if size == 1 else output / f'{index:03}-{name}'


def attempt(folder, prior):
    return folder / f'attempt-{prior + 1}' if prior else folder


def next_attempt(folder):
    # Keep the interrupted logs and their verification directories intact.
    # Only a probe without a known exit may restart, always from its first input.
    prior = 0
    while True:
        current = attempt(folder, prior)
        if current.is_symlink():
            raise ValueError('unexpected probe directory')
        if (current / 'probe.exit').exists():
            if not (current / 'probe.log').is_file() or not (current / 'probe.start').is_file():
                raise ValueError('missing probe evidence')
            return current, prior
        if not (current / 'probe.log').exists():
            return current, prior
        prior += 1


def restore(output, identity, runs):
    reports = []
    commands = identity['commands']
    saved = json.loads((output / 'plan.json').read_text())
    if saved['identity'] != identity:
        raise ValueError('resume requires the same checkout, build, probes, environment and baseline')
    started = saved['started_utc']
    files = sorted(output.glob('completed-*.json'), key=lambda path: int(path.stem.removeprefix('completed-')))
    if len(files) > len(commands):
        raise ValueError('too many checkpoints')
    for i, path in enumerate(files, 1):
        entry = json.loads(path.read_text())
        row = entry['report']
        name, command = commands[i - 1]
        if (path.name != f'completed-{i:03}.json' or entry['index'] != i or digest(row) != entry['digest']
                or row['probe'] != name or row['command'] != command
                or row['checkout_before'] != identity['checkout'] or row['checkout_after'] != identity['checkout']
                or any(row[k] != v for k, v in identity['inputs'][name].items())):
            raise ValueError(f'inconsistent benchmark checkpoint {i}')
        folder = attempt(slot(output, i, name, len(commands)), row.get('interrupted_attempts', 0))
        if not (folder / 'probe.log').is_file() or json.loads((folder / 'probe.exit').read_text()) != row['exit_code']:
            raise ValueError(f'missing or inconsistent exit evidence at probe {i}')
        source = Path(row['source'])
        if (source.name != 'result.json' or not source.resolve().is_relative_to(runs.resolve())
                and source != folder / 'result.json'):
            raise ValueError('invalid local checkpoint path')
        actual = hashlib.sha256(source.read_bytes()).hexdigest() if source.is_file() else None
        if actual != row.get('sha256'):
            raise ValueError(f'raw measurement changed at probe {i}')
        reports.append(row)
    aggregate = output / 'report.json'
    if aggregate.exists():
        previous = json.loads(aggregate.read_text())
        if previous['complete']:
            raise ValueError('benchmark already complete')
        if (previous['started_utc'] != started or previous['planned'] != len(commands)
                or len(previous['reports']) > len(reports)
                or any({k: v for k, v in row.items() if k != 'diagnosis'} != reports[i]
                       for i, row in enumerate(previous['reports']))):
            raise ValueError('inconsistent partial benchmark report')
    return started, reports


def open_run(store, resume, identity, started, runs):
    if resume is None:
        output = Path(tempfile.mkdtemp(dir=store, prefix='bench-'))
        write(output / 'plan.json', dict(identity=identity, started_utc=started))
        return output, started, []
    output = resume.expanduser().absolute()
    if output.is_symlink() or output.resolve().parent != store.resolve() or not output.name.startswith('bench-'):
        raise ValueError('resume expects a local benchmark directory in this checkout')
    try:
        started, reports = restore(output, identity, runs)
    except (KeyError, TypeError, IndexError, AttributeError) as error:
        raise ValueError('invalid local checkpoint') from error
    return output, started, reports
