"""Install Luma's interactive Wayland terminal in an isolated session."""
import hashlib
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

from application_model import install_fixture_entry

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'org.luma.Terminal'
PATCHED_FOOT = ROOT / '.local/terminal-ime/bin/foot'
VTE_RUNTIME = Path('.local/terminal-vte')
VTE_LIBRARY = VTE_RUNTIME/'usr/lib/x86_64-linux-gnu/libvte-2.91.so.0'
VTE_TYPELIB = VTE_LIBRARY.parent/'girepository-1.0/Vte-2.91.typelib'
VTE_PACKAGES = Path('dependencies/terminal-vte-packages.sha256')
VTE_HASHES = (
    '454a35369c100d4829a789089494836fb05b71fcf744d7d3e6edb618a99ec282',
    '943eed83fd181905d4eac7095840b1e3104971bda6b841681a747a8f9e3b4d6f',
)


def verify_vte_terminal(root=ROOT):
    lock = root/VTE_PACKAGES
    installed = root/VTE_RUNTIME/'packages.sha256'
    if (not (root/VTE_LIBRARY).is_file() or not (root/VTE_TYPELIB).is_file()
            or not installed.is_file() or installed.read_bytes() != lock.read_bytes()):
        raise ValueError('Prepare the locked VTE runtime with scripts/bootstrap-vte-terminal.sh')
    runtime = root/VTE_RUNTIME
    if runtime.is_symlink():
        raise ValueError('Invalid bundled VTE runtime path')
    for path, expected in zip((VTE_LIBRARY, VTE_TYPELIB), VTE_HASHES):
        source = (root/path).resolve(strict=True)
        if not source.is_relative_to(runtime.resolve()) or hashlib.sha256(source.read_bytes()).hexdigest() != expected:
            raise ValueError(f'Locked VTE artifact differs: {path.name}')
    return dict(backend='vte', package_lock_sha256=hashlib.sha256(lock.read_bytes()).hexdigest())


def install_terminal(run, environment, *, backend='foot'):
    command = ['/usr/bin/env']
    if backend == 'vte':
        executable = '/usr/bin/python3'
        compat = ROOT/'.local/compat/usr'
        target_lib = ROOT/VTE_LIBRARY.parent
        compat_lib = compat/'lib/x86_64-linux-gnu'
        library_search = [str(target_lib), str(compat_lib)]
        if inherited := environment.get('LD_LIBRARY_PATH'):
            library_search.append(inherited)
        data_dirs = (environment.get('XDG_DATA_DIRS') or '/usr/local/share:/usr/share').split(os.pathsep)
        if '/usr/share' not in data_dirs:
            data_dirs.append('/usr/share')
        command.extend([
            'GDK_BACKEND=wayland',
            'XDG_DATA_DIRS=' + os.pathsep.join(data_dirs),
            'LD_LIBRARY_PATH=' + os.pathsep.join(library_search),
            f'GI_TYPELIB_PATH={target_lib/"girepository-1.0"}:{compat_lib/"girepository-1.0"}',
            f'PYTHONPATH={compat/"lib/python3/dist-packages"}',
        ])
        program = [executable, '-B', ROOT/'scripts/luma-terminal.py']
    else:
        executable = str(PATCHED_FOOT) if os.access(PATCHED_FOOT, os.X_OK) else shutil.which(
            'foot', path=environment.get('PATH', os.defpath))
        if not executable:
            return
        roots = environment.get('XDG_CONFIG_DIRS') or '/etc/xdg'
        command.append(f'XDG_CONFIG_DIRS={ROOT / "ui"}:{roots}')
        program = [executable, '--app-id='+APP_ID, '--title=Luma Terminal']
    if not environment.get('FONTCONFIG_FILE'):
        fontconfig = ET.Element('fontconfig')
        font_root = Path(environment['LUMA_FONT_PROFILE'])
        for family in ('fonts-noto-cjk', 'fonts-dejavu-core', 'emoji'):
            ET.SubElement(fontconfig, 'dir').text = str(font_root / family)
        ET.SubElement(fontconfig, 'include', ignore_missing='yes').text = '/etc/fonts/fonts.conf'
        ET.SubElement(fontconfig, 'cachedir', prefix='xdg').text = 'fontconfig'
        config = run / 'terminal-fonts.conf'
        config.write_bytes(b'<?xml version="1.0"?>\n<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">\n'
                           + ET.tostring(fontconfig, encoding='UTF-8') + b'\n')
        command.append(f'FONTCONFIG_FILE={config}')
    home = Path(environment.get('HOME') or Path.home())
    command += [*program, f'--working-directory={home}']
    install_fixture_entry(environment['XDG_DATA_HOME'], APP_ID+'.desktop', 'Luma Terminal',
                          command, visible=True, keywords=('command line', 'shell', '终端', 'zhongduan'),
                          try_exec=executable, icon=ROOT/'ui/icons/terminal.png',
                          desktop_actions=(('new-window', 'New Window', command),))
