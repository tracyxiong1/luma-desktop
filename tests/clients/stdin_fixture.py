#!/usr/bin/env python3
"""Exec an owned validation client with a private FIFO as its normal stdin."""
import os
import sys

fifo,program,*arguments=sys.argv[1:]
descriptor=os.open(fifo,os.O_RDWR)
os.dup2(descriptor,0)
if descriptor!=0:os.close(descriptor)
os.execv(program,[program,*arguments])
