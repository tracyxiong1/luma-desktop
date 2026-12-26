"""Bind legacy script entries to their own Luma package."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def site_packages():
    import site
    prefix = ROOT/'.local/venv'
    if Path(sys.prefix).resolve() != prefix:
        raise RuntimeError('Use the bundled desktop interpreter')
    # Use the same private layout as releasectl without loading build settings
    # on every worker launch. Check Python's install scheme once at staging.
    locations = {Path(path) for path in site.getsitepackages([str(prefix)])}
    candidates = [path for path in locations if path.name == 'site-packages' and path.parent.parent == prefix/'lib']
    if len(candidates) != 1:
        raise RuntimeError('Unexpected private Python install layout')
    location = candidates[0]
    if location.resolve(strict=True) != location:
        raise RuntimeError('Use the bundled desktop interpreter')
    return location


def activate():
    # Limit discovery to this package. Never add src or a second installation
    # to the search path for unrelated dependencies of the legacy entries.
    location = site_packages() if (ROOT/'bundle.json').is_file() else ROOT/'src'
    expected = location/'luma/__init__.py'
    if not expected.is_file() or expected.resolve() != expected:
        raise ImportError('Missing Luma application package')
    if 'luma' in sys.modules:
        if getattr(sys.modules['luma'], '__file__', None) != str(expected):
            raise ImportError('Luma application package came from another installation')
        return
    spec = spec_from_file_location('luma', expected)
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    try:
        spec.loader.exec_module(package)
    except BaseException:
        del sys.modules[spec.name]
        raise


if __name__ == '__main__':
    if not ROOT.name.startswith('.build-stage-') or (ROOT/'bundle.json').exists():
        raise SystemExit('Use a private release staging tree')
    # This pure Python package has no install hooks. Relocate the archived
    # package as a unit so a missing installation cannot fall back to src.
    import sysconfig
    location = site_packages()
    if location != Path(sysconfig.get_path('purelib')):
        raise SystemExit('Unexpected private Python install layout')
    destination = location/'luma'
    if destination.exists() or destination.is_symlink():
        raise SystemExit('The producer environment already contains a Luma package')
    (ROOT/'src/luma').rename(destination)
