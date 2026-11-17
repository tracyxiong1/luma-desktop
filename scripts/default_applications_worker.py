"""Bounded default preference reader/writer; never executes an application."""
import ctypes
import json
import os
import resource
import sys

parent=os.getppid()
if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:raise SystemExit(1)
from default_applications_model import handle


def main():
    resource.setrlimit(resource.RLIMIT_CPU,(5,5))
    resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    resource.setrlimit(resource.RLIMIT_NOFILE,(64,64))
    try:
        raw=sys.stdin.buffer.readline(16385)
        if len(raw)>16384:raise ValueError('The preference request is too large')
        result=handle(json.loads(raw),os.environ)
    except Exception as error:result=dict(status='error',message=str(error)[:256])
    print(json.dumps(result,ensure_ascii=True),flush=True)


if __name__=='__main__':main()
