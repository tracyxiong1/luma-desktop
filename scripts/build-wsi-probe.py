#!/usr/bin/env python3
"""Build an isolated WSI scheduling module against a sealed Qt SDK."""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import subprocess

from qt_runtime import runtime_libraries, validate_build

ROOT=Path(__file__).resolve().parents[1]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--qt-work-dir',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    work=args.qt_work_dir.resolve();output=args.output.resolve()
    output.parent.mkdir(parents=True,exist_ok=True)
    sdk=work/'sdk/include';wheel=runtime_libraries()
    validate_build(work/'runtime',wheel)
    source=ROOT/'tests/clients/wsi_queue_gate.cpp'
    libraries=[work/'runtime/lib/libQt6Gui.so.6.11.3',wheel/'libQt6Core.so.6']
    command=['/usr/bin/c++','-std=c++17','-fPIC','-shared','-O2']
    for directory in ('','QtCore','QtGui','QtCore/6.11.3','QtCore/6.11.3/QtCore',
                      'QtGui/6.11.3','QtGui/6.11.3/QtGui'):
        command+=['-I',str(sdk/directory)]
    depfile=Path(str(output)+'.d')
    subprocess.run(command+['-M','-MF',str(depfile),str(source)],check=True,capture_output=True)
    dependencies=shlex.split(depfile.read_text().replace('\\\n',' ').split(': ',1)[1])
    digest=lambda p:hashlib.sha256(Path(p).read_bytes()).hexdigest()
    tracked={name:digest(name)for name in dependencies}
    tracked.update({str(p):digest(p)for p in [*libraries,Path('/usr/bin/c++'),work/'runtime/build.json']})
    # Use the exact WSI layout header used by this sealed WaylandClient build.
    original=work/'qtbase-everywhere-src-6.11.3/src/gui/kernel/qwindowsysteminterface_p.h'
    sdk_header=sdk/'QtGui/6.11.3/QtGui/qpa/qwindowsysteminterface_p.h'
    assert digest(original)==digest(sdk_header)
    compile_command=command+['-MD','-MF',str(depfile),'-o',str(output),str(source),
        *map(str,libraries),'-ldl','-Wl,-rpath,'+str(work/'runtime/lib')+':'+str(wheel)]
    result=subprocess.run(compile_command,capture_output=True,text=True)
    Path(str(output)+'.compile.log').write_text(result.stdout+result.stderr)
    if result.returncode:raise RuntimeError(result.stderr)
    assert all(digest(n)==value for n,value in tracked.items())
    manifest=dict(command=compile_command,elf_sha256=digest(output),
        source_sha256={str(p.relative_to(ROOT)):digest(p)for p in [source,Path(__file__).resolve()]},
        libraries={str(p):digest(p)for p in libraries},dependencies_sha256=tracked,inputs_unchanged=True,
        layout_header=dict(source=str(original),sdk=str(sdk_header),sha256=digest(original)),
        qt_build_manifest_sha256=digest(work/'runtime/build.json'))
    Path(str(output)+'.build.json').write_text(json.dumps(manifest,indent=2)+'\n')
    print(json.dumps(dict(elf_sha256=manifest['elf_sha256'],headers=len(dependencies),inputs_unchanged=True)))


if __name__=='__main__':main()
