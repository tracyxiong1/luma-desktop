"""Install Luma's interactive Wayland terminal in an isolated session."""
import os
from pathlib import Path
import shutil
import xml.etree.ElementTree as ET

from application_model import install_fixture_entry

ROOT = Path(__file__).resolve().parents[1]
APP_ID = 'org.luma.Terminal'
PATCHED_FOOT = ROOT / '.local/terminal-ime/bin/foot'


def install_terminal(run, environment):
    foot = str(PATCHED_FOOT) if os.access(PATCHED_FOOT, os.X_OK) else shutil.which(
        'foot', path=environment.get('PATH', os.defpath))
    if not foot:
        return
    roots = environment.get('XDG_CONFIG_DIRS') or '/etc/xdg'
    command = ['/usr/bin/env', f'XDG_CONFIG_DIRS={ROOT / "ui"}:{roots}']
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
    command += [foot, '--app-id='+APP_ID, '--title=Luma Terminal', f'--working-directory={home}']
    install_fixture_entry(environment['XDG_DATA_HOME'], APP_ID+'.desktop', 'Luma Terminal',
                          command, visible=True, keywords=('command line', 'shell', '终端', 'zhongduan'),
                          try_exec=foot, icon=ROOT/'ui/icons/terminal.png',
                          desktop_actions=(('new-window', 'New Window', command),))
