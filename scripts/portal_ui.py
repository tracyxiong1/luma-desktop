"""Enter the chooser with parent-death supervision before importing Qt."""
import ctypes
import os
from pathlib import Path
import sys

parent=os.getppid()
if ctypes.CDLL(None).prctl(1,9,0,0,0)or os.getppid()!=parent:raise SystemExit(1)
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'files'))
from chooser import main
raise SystemExit(main())
