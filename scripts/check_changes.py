#!/usr/bin/env python3
"""Check the proposed tree against the last accepted revision without importing its code."""
import argparse
import ast
from collections import Counter
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]


def path_edits(source):
    """Count actual mutations, not comments, read-only checks, or changed indentation."""
    edits = Counter()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr not in {'insert', 'append', 'extend', 'remove', 'clear', 'pop'}:
                continue
            target = node.func.value
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.Delete)):
            targets = getattr(node, 'targets', None) or [node.target]
            if not any(ast.unparse(t).split('[', 1)[0] == 'sys.path' for t in targets):
                continue
            edits[ast.unparse(node)] += 1
            continue
        else:
            continue
        if ast.unparse(target) == 'sys.path':
            edits[ast.unparse(node)] += 1
    return edits


def messages(interface, kind):
    for message in interface.findall(kind):
        arguments = tuple(tuple(arg.get(k) for k in ('name', 'type', 'interface', 'enum', 'allow-null'))
                          for arg in message.findall('arg'))
        yield (message.get('name'), message.get('type'), int(message.get('since', 1)), arguments)


def protocol_errors(before, after):
    """Wayland opcodes are assigned separately in request and event order."""
    old, new = ET.fromstring(before), ET.fromstring(after)
    if old.get('name') != new.get('name'):
        yield 'protocol name changed'
    interfaces = {entry.get('name'): entry for entry in new.findall('interface')}
    for interface in old.findall('interface'):
        name = interface.attrib['name']
        updated = interfaces.get(name)
        if updated is None:
            yield f'{name} removed'
            continue
        version, current = int(interface.attrib['version']), int(updated.attrib['version'])
        if current < version:
            yield f'{name} version decreased'
        for kind in ('request', 'event'):
            previous, proposed = list(messages(interface, kind)), list(messages(updated, kind))
            if proposed[:len(previous)] != previous:
                yield f'{name} changed existing {kind} signatures or opcodes'
            for message, _, since, _ in proposed[len(previous):]:
                if not version < since <= current:
                    yield f'{name}.{message} needs a new interface version and matching since'
        enums = {enum.get('name'): enum for enum in updated.findall('enum')}
        for enum in interface.findall('enum'):
            key = enum.attrib['name']
            changed = enums.get(key)
            if changed is None or changed.get('bitfield') != enum.get('bitfield'):
                yield f'{name}.{key} removed or changed bitfield'
                continue
            entries = {item.get('name'): item.get('value') for item in changed.findall('entry')}
            for item in enum.findall('entry'):
                if entries.get(item.get('name')) != item.get('value'):
                    yield f'{name}.{key} changed existing entry {item.get("name")}'


def errors(path, before, after):
    if path.suffix in ('.patch', '.diff') and after is not None:
        yield 'third-party patches may be retired, not added or edited'
    if path.parts[0] == 'protocols' and path.suffix == '.xml' and before is not None:
        if after is None:
            yield 'existing protocol removed'
        else:
            yield from protocol_errors(before, after)
    if path.suffix == '.py' and path.parts[0] != 'tests' and after is not None:
        if path.parent == Path('scripts') and path.name.startswith(('verify-', 'measure-')):
            return
        for edit in path_edits(after) - path_edits(before or b''):
            yield 'new runtime sys.path mutation: ' + edit


def check(root, base):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=root)

    base = git('rev-parse', '--verify', '--end-of-options', base + '^{commit}').decode().strip()
    changed = git('diff', '--name-status', '--no-renames', '-z', base, '--').decode().split('\0')
    index = None
    for status, name in zip(changed[::2], changed[1::2]):
        path = Path(name)
        if path.suffix in ('.patch', '.diff', '.py', '.xml'):
            if (root/path).is_symlink():
                yield f'{name}: expected a regular source file'
                continue
            before = None if status == 'A' else git('show', f'{base}:{name}')
            after = None if status == 'D' else (root/path).read_bytes()
            for error in errors(path, before, after):
                yield f'{name}: {error}'
        if status == 'A' and path.parent == Path('docs/verification') and path.suffix == '.md':
            if index is None:
                paths = ['HANDOFF.md', 'docs/guide.md', 'README.md', 'docs/verification/README.md',
                         'docs/progress/status.md', 'docs/progress/features.csv']
                paths += [str(p.relative_to(root)) for p in (root/'docs/tasks').glob('*.md')]
                index = '\n'.join((root/p).read_text() for p in paths if (root/p).is_file())
                # A comparison spanning a handoff rotation may include notes
                # whose only index moved to one of the linked history pages.
                archives = (root/'docs/progress').glob('*-through-*.md')
                linked = [p for p in archives if p.is_file() and not p.is_symlink()
                          and re.search(r'\]\((?:docs/progress/)?' + re.escape(p.name) + r'[#)]', index)]
                index += ''.join('\n' + p.read_text() for p in linked)
            if not re.search(r'(?:^|[(/;\s])' + re.escape(path.name) + r'(?=[#)\s;,]|$)', index):
                yield f'{name}: link this verification from the progress, task or handoff index'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', help='commit to compare with the checkout, including files added with git add')
    problems = list(check(ROOT, parser.parse_args().base))
    if problems:
        raise SystemExit('\n'.join(problems))
    print('No new dependency patches, protocol breaks, runtime path edits or unindexed verification notes')


if __name__ == '__main__':
    main()
