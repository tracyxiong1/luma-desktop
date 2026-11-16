#!/usr/bin/env python3
"""Offscreen observer ABI/lifetime guards only; no native Dock entry is fabricated."""
import argparse,ctypes,gc,json,os,sys,threading,traceback
from pathlib import Path
p=argparse.ArgumentParser();p.add_argument('--prefix',type=Path,required=True);p.add_argument('--out',type=Path,required=True);a=p.parse_args()
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'scripts'))
import qt_runtime
qt_runtime.PREFIX=a.prefix
selected,metadata=qt_runtime.prepare(os.environ,'luma')
if os.environ.get('LUMA_SHELL_OBSERVER_CHILD') != str(a.prefix.resolve()):
 selected['LUMA_SHELL_OBSERVER_CHILD']=str(a.prefix.resolve())
 os.execve(sys.executable,[sys.executable,*sys.argv],selected)
os.environ.clear();os.environ.update(selected)
os.environ.update(QT_QPA_PLATFORM='offscreen',LUMA_SHELL_INPUT_RECEIPTS='1')
qt_runtime.preload_python_gui()
from PySide6.QtCore import QObject,Slot,QCoreApplication,QEvent,QMetaObject,Qt,Q_ARG
from PySide6.QtGui import QGuiApplication,QWindow
import shiboken6
app=QGuiApplication([])
lib=ctypes.CDLL(str(a.prefix/'lib/libQt6WaylandClient.so.6'),mode=os.RTLD_GLOBAL|os.RTLD_NOW)
signatures={'luma_input_install':([],ctypes.c_bool),'luma_input_remove':([],ctypes.c_bool),'luma_input_diagnostics':([],ctypes.c_char_p),
 'luma_dock_entry_observe_v1':([ctypes.c_void_p,ctypes.c_void_p],ctypes.c_bool),
 'luma_dock_entry_unobserve_v1':([ctypes.c_void_p],ctypes.c_bool),
 'luma_dock_entry_consume_v1':([ctypes.c_void_p,ctypes.c_uint64,ctypes.POINTER(ctypes.c_uint64),ctypes.POINTER(ctypes.c_uint64)],ctypes.c_bool)}
for name,(args,ret) in signatures.items():fn=getattr(lib,name);fn.argtypes=args;fn.restype=ret
class Receiver(QObject):
 def __init__(self):super().__init__();self.notices=[]
 @Slot('qulonglong')
 def nativeDockEntry(self,notice):self.notices.append(notice)
def ptr(obj):return shiboken6.getCppPointer(obj)[0]
def destroy(obj):
 if obj is not None and shiboken6.isValid(obj):
  obj.deleteLater();QCoreApplication.sendPostedEvents(None,QEvent.Type.DeferredDelete)
def diag():return json.loads(lib.luma_input_diagnostics())['dock_entry']
a.out.mkdir(exist_ok=False)
result={'source_sha256':__import__('hashlib').sha256(Path(__file__).read_bytes()).hexdigest(),'scope':'Actual offscreen C ABI/observer QObject lifetime guards, no Wayland enter/entry token/receipt, no GUI focus or authority claim','metadata':metadata,'checks':[],'passed':False}
objects=[]
def check(name,**detail):result['checks'].append({'name':name,'passed':True,**detail})
def consume(root,handle):
 shell=ctypes.c_uint64(999);entry=ctypes.c_uint64(888)
 ok=lib.luma_dock_entry_consume_v1(ptr(root),handle,ctypes.byref(shell),ctypes.byref(entry))
 return ok,shell.value,entry.value
try:
 assert lib.luma_input_install()
 root=QWindow();other=QWindow();receiver=Receiver();bad=QObject();objects.extend([root,other,receiver,bad])
 assert not lib.luma_dock_entry_observe_v1(ptr(root),ptr(bad))
 assert not lib.luma_dock_entry_observe_v1(ptr(bad),ptr(receiver))
 foreign=[];thread=threading.Thread(target=lambda:foreign.append(lib.luma_dock_entry_observe_v1(ptr(root),ptr(receiver))));thread.start();thread.join();assert foreign==[False]
 assert not diag()['observer'];check('wrong Qt types/slot and foreign thread cannot install an observer')
 assert lib.luma_dock_entry_observe_v1(ptr(root),ptr(receiver))
 assert lib.luma_dock_entry_observe_v1(ptr(root),ptr(receiver))
 assert not lib.luma_dock_entry_observe_v1(ptr(other),ptr(receiver))
 assert diag()['observer'];check('same exact root/receiver registration is idempotent and live-root substitution is rejected')
 receiver_other=Receiver();objects.append(receiver_other)
 assert lib.luma_dock_entry_observe_v1(ptr(other),ptr(receiver_other))
 assert diag()['observers']==2
 assert not lib.luma_dock_entry_observe_v1(ptr(root),ptr(receiver_other))
 assert not lib.luma_dock_entry_unobserve_v1(ptr(bad))
 check('two independent exact native QWindow and receiver registrations coexist; root and receiver substitution are rejected')
 assert consume(root,0)==(False,0,0) and consume(root,1)==(False,0,0)
 value=2**53+17
 assert QMetaObject.invokeMethod(receiver,'nativeDockEntry',Qt.ConnectionType.DirectConnection,Q_ARG('qulonglong',value))
 assert receiver.notices==[value] and consume(root,value)==(False,0,0)
 check('synthetic Qt Slot preserves uint64 while all non-native handles remain rejected',synthetic_notice=value)
 destroy(receiver);assert diag()['observers']==1;receiver=None
 receiver2=Receiver();objects.append(receiver2)
 assert not lib.luma_dock_entry_unobserve_v1(ptr(receiver2))
 assert lib.luma_dock_entry_observe_v1(ptr(root),ptr(receiver2))
 destroy(root);root=None;assert diag()['observers']==1
 check('actual receiver/root destruction automatically clears native observers without Python access to dead wrappers')
 assert lib.luma_dock_entry_unobserve_v1(ptr(receiver_other))
 assert not diag()['observer']
 assert lib.luma_dock_entry_observe_v1(ptr(other),ptr(receiver2))
 assert lib.luma_dock_entry_unobserve_v1(ptr(receiver2))
 assert lib.luma_dock_entry_unobserve_v1(ptr(receiver2))
 assert not diag()['observer'] and diag()['live']==0
 capacity=[]
 for _ in range(8):
  w,r=QWindow(),Receiver();objects.extend([w,r]);capacity.append((w,r))
  assert lib.luma_dock_entry_observe_v1(ptr(w),ptr(r))
 overflow,overflow_receiver=QWindow(),Receiver();objects.extend([overflow,overflow_receiver])
 assert diag()['observers']==8
 assert not lib.luma_dock_entry_observe_v1(ptr(overflow),ptr(overflow_receiver))
 destroy(capacity[3][1]);assert diag()['observers']==7
 assert lib.luma_dock_entry_observe_v1(ptr(overflow),ptr(overflow_receiver))
 assert diag()['observers']==8 and diag()['live']==0
 for w,r in capacity:
  if shiboken6.isValid(r):assert lib.luma_dock_entry_unobserve_v1(ptr(r))
 assert lib.luma_dock_entry_unobserve_v1(ptr(overflow_receiver))
 assert diag()['observers']==0
 check('native observer capacity is bounded at eight; exact receiver destruction releases only its own slot')
 assert lib.luma_input_remove()
 check('explicit unobserve is idempotent and bridge removal succeeds with no retained observer')
 result['checks_completed']=True
except BaseException:result['error']=traceback.format_exc()
finally:
 (a.out/'maps.txt').write_text(Path('/proc/self/maps').read_text())
 try:
  for obj in objects:destroy(obj)
  objects.clear();obj=None;root=None;other=None;receiver=None;receiver2=None;bad=None;gc.collect()
  destroy(app);app=None;gc.collect();result['normal_qt_teardown_completed']=True
 except BaseException:result['teardown_error']=traceback.format_exc()
 result['passed']=bool(result.get('checks_completed') and not result.get('error') and result.get('normal_qt_teardown_completed'))
 (a.out/'result.json').write_text(json.dumps(result,indent=2)+'\n')
print(json.dumps({'out':str(a.out),'passed':result['passed'],'checks':len(result['checks'])}))
raise SystemExit(0 if result['passed'] else 1)
