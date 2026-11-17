#!/usr/bin/env python3
"""Actual held flock reservations across the document user namespace."""
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time
import traceback
from display_lease import DisplayLease,user_key

ROOT=Path(__file__).resolve().parents[1]
BASE='aaa860cee29a8f3944be5b7a7936dbb8f7882627'
CODE='''import importlib.util,json,os,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('owned_lease',sys.argv[1]);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
with module.DisplayLease(380,390)as lease:
 print(json.dumps(dict(pid=os.getpid(),uid=os.getuid(),display=lease.number,uid_map=Path('/proc/self/uid_map').read_text())),flush=True)
 sys.stdin.readline()
'''


def main():
    run=ROOT/'.local/verification'/f'display-lease-namespace-{time.strftime("%Y%m%d-%H%M%S")}-{os.getpid()}';run.mkdir(parents=True)
    paths=[Path(__file__),ROOT/'scripts/display_lease.py'];digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    result=dict(scope='real pre-server descriptor locks; no X server or display is started',checks=[],sources={str(p.relative_to(ROOT)):digest(p)for p in paths},children=[])
    children=[]
    def child(source):
        p=subprocess.Popen(['/usr/bin/unshare','--user','--map-root-user','--mount','--propagation','private',sys.executable,'-c',CODE,str(source)],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=dict(os.environ,LUMA_DISPLAY_LEASE_UID=user_key()))
        children.append(p);return p
    def ready(p):
        assert select.select([p.stdout],[],[],10)[0],'original lease child readiness'
        line=p.stdout.readline()
        if not line:raise RuntimeError(p.stderr.read().decode())
        value=json.loads(line);result['children'].append(value);return value
    def close(p):
        out,err=p.communicate(b'close\n',timeout=5);assert p.returncode==0,err
    def check(name,**values):result['checks'].append(dict(name=name,passed=True,**values));print(name,flush=True)
    try:
        old=run/'old-display-lease.py';old.write_bytes(subprocess.check_output(['git','show',BASE+':scripts/display_lease.py']))
        result.update(baseline_commit=BASE,baseline_sha256=digest(old),child_code=CODE)
        with DisplayLease(380,390)as parent:
            assert not os.path.lexists('/tmp/.X11-unix/X'+str(parent.number))and not os.path.lexists('/tmp/.X'+str(parent.number)+'-lock')
            legacy=child(old);previous=ready(legacy);close(legacy)
            assert previous['uid']==0 and previous['display']==parent.number,(previous,parent.number)
            check('published old UID key selects the same display despite the ordinary user holding its actual pre-server reservation',parent=parent.number,old=previous)
            batch=[child(ROOT/'scripts/display_lease.py')for _ in range(8)];current=[ready(p)for p in batch]
            numbers=[v['display']for v in current]
            assert len(set([parent.number,*numbers]))==9 and all(v['uid']==0 for v in current)
            check('eight actual root-mapped namespaces honor the same user reservation before any server or socket exists',parent=parent.number,children=numbers,key=user_key())
            for p in batch:close(p)
            for number in numbers:
                with DisplayLease(number,number+1):pass
            check('all original namespace owners exit and their exact descriptor reservations become available')
        result['passed']=True
    except BaseException:result.update(passed=False,error=traceback.format_exc());print(result['error'],flush=True)
    finally:
        for p in children:
            if p.poll()is None:p.kill()
            p.communicate(timeout=5)
        result['all_children_reaped']=all(p.poll()is not None for p in children)
        result['sources_unchanged']=all(digest(p)==result['sources'][str(p.relative_to(ROOT))]for p in paths)
        result['passed']=result.get('passed',False)and result['all_children_reaped']and result['sources_unchanged']
        (run/'result.json').write_text(json.dumps(result,indent=2)+'\n');print(run,flush=True)
    return 0 if result['passed']else 1


if __name__=='__main__':raise SystemExit(main())
