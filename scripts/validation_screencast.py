"""Select the product root and launcher for ScreenCast integration checks."""
from pathlib import Path

from releasectl import Releases, SYSTEM_ROOT


def add_bundle_arguments(parser):
    parser.add_argument('--installed-bundle', nargs=2, metavar=('STORE', 'NAME'))
    parser.add_argument('--system-launcher', type=Path, metavar='PATH',
                        help='use the installed Debian launcher and its active system bundle')


def select_bundle(parser, options, root):
    if not options.installed_bundle:
        if options.system_launcher:
            parser.error('--system-launcher requires --installed-bundle STORE NAME')
        return root, None, None
    store, name = options.installed_bundle
    system_launcher = options.system_launcher
    if system_launcher:
        system_launcher = system_launcher.resolve(strict=True)
        system_root = system_launcher.parent.parent/SYSTEM_ROOT.relative_to('/usr')
        releases = Releases(Path(store), system_root)
        if not name.startswith('system:') or releases.state()['active'] != name:
            parser.error('activate the selected system bundle before running this check')
    else:
        releases = Releases(Path(store))
    product_root, installed = releases.validate(name)
    if system_launcher:
        launcher = [str(system_launcher), '--store', str(releases.store), 'launch', '--']
    else:
        launcher = ['/usr/bin/python3', '-EBs', str(product_root/'scripts/releasectl.py'), '--store',
                    str(releases.store), 'launch', '--bundle', name, '--']
    return product_root, launcher, installed
