"""Build a private compatibility view of a verified Debian Orca runtime."""
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]
ENTRY_PATCH = ROOT / 'dependencies/orca/session-scoped-entry.patch'
PATCHES = (
    ROOT / 'dependencies/orca/43.1-guard-inactive-event-logs.patch',
    ROOT / 'dependencies/orca/43.1-guard-inactive-key-logs.patch',
    ROOT / 'dependencies/orca/43.1-guard-inactive-dispatch-logs.patch',
    ROOT / 'dependencies/orca/43.1-serialize-focus-speech-and-shutdown.patch',
    ROOT / 'dependencies/orca/43.1-responsive-startup-and-shutdown.patch',
    ROOT / 'dependencies/orca/43.1-protect-qt-focus-speech-from-delayed-keys.patch',
    ROOT / 'dependencies/orca/43.1-avoid-name-queries-during-event-flood.patch',
)
PACKAGES = Path('usr/lib/python3/dist-packages')
ORCA = PACKAGES / 'orca'
EVENT_MANAGER = ORCA / 'event_manager.py'
INPUT_EVENT = ORCA / 'input_event.py'
DEFAULT_SCRIPT = ORCA / 'scripts/default.py'
QT_SCRIPT = ORCA / 'scripts/toolkits/Qt/script.py'
SCRIPT = ORCA / 'script.py'
ORCA_MAIN = ORCA / 'orca.py'
ORCA_ENTRY = Path('usr/bin/orca')
STOCK_HASHES = {
    ORCA_ENTRY: 'd49f3d51a53688359d41b7d143ba3730d2e0ac8c032a3b72532c11f982011561',
    EVENT_MANAGER: '7285f888219df2236c1607975928099c7a94ac8b7a834fab5f46384570e6ff06',
    INPUT_EVENT: 'eb02d1feac8ec108a654e3a686b42b5c563b9d2559984eb6d4bf76bf62cb7f01',
    DEFAULT_SCRIPT: '69eb01e1813f0c1b3a92baca11829ca402a8bdd232a458ab3551c887254cdac7',
    QT_SCRIPT: '3788ebb85b7f37cac127b944cd5d583e1c224fdd960e664104a9161b5e6f8f08',
    SCRIPT: '3d73f552a1f9126d3fec4ec9ea53c91a91898475c53dcdb061dedd8b223bf55a',
    ORCA_MAIN: 'b1f318ceeaeb044afec19552e8caa72a5682dfa37797e68a547f5b36488f27f9',
}
PATCHED_HASHES = {
    ORCA_ENTRY: '940f4badb27647e8cdb6689d2cf042f9e858de3b3465618faf18d76bb382fc85',
    EVENT_MANAGER: '25fa1cc903f7afa651baee420a3071cde3136546da55678b5e8a17da5555e521',
    INPUT_EVENT: '9d5be11de8c7c1160d8ab52ee1eee8e57d446228083305a32881e5d46146ff78',
    DEFAULT_SCRIPT: '0c448269b09065db01a60b45537141286959a3b07af034c9b23fa5dda2304200',
    QT_SCRIPT: '92c4e49b580cb844d015c01ca669c210678288cbb7c3f3e85f74baca25ec23d4',
    SCRIPT: '1a00add5e109adad83ff9483c8e5b3e88a9baa7ad7e47ad848997bd4e54c5bc7',
    ORCA_MAIN: 'dc3139b4428ad1df4315fdb678b76fe63f9d5fa7251ad84dc8ac908c02814e09',
}
RUNTIME_DIRECTORIES = (
    Path('etc'), ORCA_ENTRY.parent, Path('usr/share'), Path('usr/lib/x86_64-linux-gnu'),
    Path('usr/lib/speech-dispatcher-modules'),
)


@dataclass(frozen=True)
class RuntimeRecipe:
    version: str
    patches: tuple[Path, ...]
    stock: dict[Path, str]
    patched: dict[Path, str]


RECIPES = (
    RuntimeRecipe('43.1-1', PATCHES, STOCK_HASHES, PATCHED_HASHES),
    RuntimeRecipe(
        '48.1-1+deb13u2~bpo12+1',
        (
            ROOT / 'dependencies/orca/48.1-main-loop-sigterm.patch',
            ROOT / 'dependencies/orca/48.1-interrupt-speech-on-qt-window-change.patch',
        ),
        {
            ORCA_ENTRY: '2f1397daab24946da66cd8321b81dd26b1757d6b8118a2802f889db85a2d1021',
            ORCA_MAIN: 'c48b87206d8bbe08abf4c1e0603680bc88ea65218203d3602a2ae89bc95f48dc',
            DEFAULT_SCRIPT: 'a00ffb60f6bea89094bb4f493bc17096254f2a7a3546241f10958db27efb5eb3',
            QT_SCRIPT: '17b59b73be64565efdfbd3d48058a325dfe3ff3b7efe0b95db91f0b648471699',
        },
        {
            ORCA_ENTRY: '93a835cc4efe5fb6f6978af8aa71f4e69706b121a9d3cbfc8c1d38d9be724175',
            ORCA_MAIN: 'ecbbb69b4b05e8fd9a034a1fbfbb8d5584ccd12730194f2ea704d34fc7adb168',
            DEFAULT_SCRIPT: '44cf7696f102ac311cdf92f6f9a792b31b258539f999ef17d1c2be5aa1df5341',
            QT_SCRIPT: '2fd22ae961af272e2e361003df4b2df2bd55ddedd61e2b9ab0f4a87343d234f4',
        },
    ),
)


def digest(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def verify_output(output, base, links, directories, patched_modules):
    for path, children in directories.items():
        directory = output / path
        if (not directory.is_dir() or directory.is_symlink()
                or {child.name for child in directory.iterdir()} != children):
            raise ValueError(f'Conflicting runtime directory: {directory}')
    for path in links:
        target = output / path
        if not target.is_symlink() or target.readlink() != base / path:
            raise ValueError(f'Conflicting runtime link: {target}')
    for path, expected in patched_modules.items():
        patched = output / path
        if patched.is_symlink() or not patched.is_file() or digest(patched) != expected:
            raise ValueError(f'Conflicting Orca file: {patched}')
    if not os.access(output / ORCA_ENTRY, os.X_OK):
        raise ValueError(f'Orca entry point is not executable: {output / ORCA_ENTRY}')


def find_recipe(base):
    entry = digest(base / ORCA_ENTRY)
    return next((recipe for recipe in RECIPES if recipe.stock[ORCA_ENTRY] == entry), None)


def mismatched_source(base, recipe):
    return next((base / path for path, expected in recipe.stock.items()
                 if not (base / path).is_file() or digest(base / path) != expected), None)


def prepare(base, output, recipe):
    if source := mismatched_source(base, recipe):
        raise ValueError(f'Expected Debian Orca {recipe.version} source at {source}')

    for path in RUNTIME_DIRECTORIES:
        if not (base / path).is_dir():
            raise ValueError(f'Missing Orca runtime directory: {base / path}')
    for path in ('usr/bin/speech-dispatcher', 'etc/speech-dispatcher/modules/espeak-ng.conf',
                 'usr/lib/speech-dispatcher-modules/sd_espeak-ng'):
        if not (base / path).is_file():
            raise ValueError(f'Missing Orca runtime file: {base / path}')
    # Expand directories containing patched files and link untouched subtrees.
    expanded = {parent for path in recipe.patched for parent in path.parents
                if parent in RUNTIME_DIRECTORIES or parent.is_relative_to(PACKAGES)}
    links = [path for path in RUNTIME_DIRECTORIES if path not in expanded]
    for parent in sorted(expanded):
        for source in (base / parent).iterdir():
            path = parent / source.name
            if path.name != '__pycache__' and path not in expanded and path not in recipe.patched:
                links.append(path)

    directories = defaultdict(set)
    for path in (*links, *recipe.patched):
        while path != Path('.'):
            directories[path.parent].add(path.name)
            path = path.parent

    if output.exists() or output.is_symlink():
        verify_output(output, base, links, directories, recipe.patched)
        return True

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.orca-runtime-', dir=output.parent) as temp:
        staged = Path(temp) / 'runtime'
        for directory in directories:
            (staged / directory).mkdir(parents=True, exist_ok=True)
        for path in links:
            (staged / path).symlink_to(base / path)
        for path in recipe.patched:
            shutil.copyfile(base / path, staged / path)
        (staged / ORCA_ENTRY).chmod(0o755)
        for path in (*recipe.patches, ENTRY_PATCH):
            patch = subprocess.run(
                ['patch', '--batch', '--forward', '--fuzz=0', '--no-backup-if-mismatch', '-p1', '-i', str(path)],
                cwd=staged if path == ENTRY_PATCH else staged / PACKAGES,
                capture_output=True, text=True, check=False)
            if patch.returncode:
                raise ValueError(f'Could not apply {path.name}: {patch.stdout.strip()} {patch.stderr.strip()}')
        verify_output(staged, base, links, directories, recipe.patched)
        if not output.exists() and not output.is_symlink():
            try:
                staged.rename(output)
                return False
            except OSError:
                if not output.exists() and not output.is_symlink():
                    raise
        verify_output(output, base, links, directories, recipe.patched)
        return True


def prepare_if_stock(base, output):
    recipe = find_recipe(base)
    if recipe is None or mismatched_source(base, recipe) is not None:
        return base
    prepare(base, output, recipe)
    return output
