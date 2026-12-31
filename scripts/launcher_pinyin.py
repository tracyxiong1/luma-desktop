"""Build pronunciation aliases in the application worker, off the Qt event loop."""
from functools import lru_cache
from importlib.util import module_from_spec, spec_from_file_location
from itertools import groupby
import json
from pathlib import Path
import re
import subprocess
import sys
import sysconfig
from unicodedata import name as character_name, normalize

ROOT = Path(__file__).resolve().parents[1]


@lru_cache(maxsize=1)
def converter():
    # The supervisor uses the system Python. Load only this pinned package
    # from the project venv, without changing imports for other services.
    venv = str(ROOT / '.local/venv')
    site = Path(sysconfig.get_path('purelib', scheme='venv', vars={'base': venv}))
    requirement = (ROOT/'shell/search-requirements.txt').read_text().split()[0]
    package, version = requirement.split('==', 1)
    source = site / package / '__init__.py'
    if not source.is_file() or not (site / f'{package}-{version}.dist-info').is_dir():
        return None
    spec = spec_from_file_location(package, source)
    module = module_from_spec(spec)
    sys.modules[package] = module
    try:
        spec.loader.exec_module(module)
    except (ImportError, OSError, ValueError):
        sys.modules.pop(package, None)
        return None
    return module.lazy_pinyin


def han(character):
    return (character == '〇' or character_name(character, '').startswith(
        ('CJK UNIFIED IDEOGRAPH-', 'CJK COMPATIBILITY IDEOGRAPH-')))


@lru_cache(maxsize=1024)
def pinyin_forms(label):
    label = normalize('NFKC', label)
    if not any(map(han, label)) or (convert := converter()) is None:
        return None
    full, alternate, initials = [], [], []
    for chinese, characters in groupby(label, key=han):
        piece = ''.join(characters)
        if chinese:
            syllables = convert(piece, v_to_u=True)
            full.extend(syllables)
            alternate.extend(syllable.replace('ü', 'v') for syllable in syllables)
            initials.append(''.join(syllable[0] for syllable in syllables))
        else:
            words = re.findall(r'[^\W_]+', piece)
            full.extend(words)
            alternate.extend(words)
            initials.extend(words)
    return ' '.join(full), ' '.join(initials), ' '.join(alternate) if alternate != full else ''


def catalog_forms(labels, cached):
    """Keep the active aliases in the supervisor, release the full phrase dictionary after each batch."""
    result = {label: cached[label] for label in labels if label in cached}
    missing = [label for label in labels if label not in result and any(map(han, normalize('NFKC', label)))]
    if not missing:
        return result
    try:
        # Names go only through a private pipe. Use the same pinned package,
        # normalization and phrase-aware conversion as the in-process path.
        child = subprocess.run([sys.executable, '-I', '-B', __file__, '--batch'],
                               input=json.dumps(missing).encode('ascii'), capture_output=True,
                               check=True, timeout=5)
        forms = json.loads(child.stdout)
        if not isinstance(forms, list) or len(forms) != len(missing):
            raise ValueError('incomplete pronunciation batch')
        for name, form in zip(missing, forms):
            if form is None:
                result[name] = None
            elif isinstance(form, list) and len(form) == 3 and all(isinstance(part, str) for part in form):
                result[name] = tuple(form)
            else:
                raise ValueError('invalid pronunciation aliases')
    except (OSError, subprocess.SubprocessError, ValueError):
        result.update((name, pinyin_forms(name)) for name in missing)
    return result


if __name__ == '__main__':
    if sys.argv[1:] == ['--batch']:
        print(json.dumps([pinyin_forms(label) for label in json.load(sys.stdin)]))
    elif converter() is None:
        raise SystemExit('Pinned launcher Pinyin dependency is unavailable. Install shell/search-requirements.txt in .local/venv.')
