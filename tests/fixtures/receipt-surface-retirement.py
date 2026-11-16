import builtins,json,os,signal,ctypes
from pathlib import Path
root=Path(GATE)
original_import=builtins.__import__
def importing(name,*args,**kwargs):
 result=original_import(name,*args,**kwargs)
 if name=='open_content'and hasattr(result,'OpenContent')and not getattr(result,'_retirement_probe',False):
  result._retirement_probe=True;original=result.OpenContent.__init__
  def init(self,browser):
   original(self,browser)
   from PySide6.QtCore import QTimer
   from PySide6.QtGui import QGuiApplication
   app=QGuiApplication.instance();app.setQuitOnLastWindowClosed(False)
   lib=ctypes.CDLL('libQt6WaylandClient.so.6',mode=os.RTLD_NOLOAD)
   lib.luma_input_diagnostics.restype=ctypes.c_char_p
   def diag():return json.loads(lib.luma_input_diagnostics())
   window_holder=[];before_fresh=[]
   def finish_fresh():
    if not(root/'fresh-arm').exists():return
    value=diag()
    if value['matched']<=before_fresh[0]['matched']:return
    fresh_timer.stop()
    (root/'fresh-completed.json').write_text(json.dumps(dict(pid=os.getpid(),input=value)))
    app.setQuitOnLastWindowClosed(True)
   fresh_timer=QTimer(self);fresh_timer.setInterval(10);fresh_timer.timeout.connect(finish_fresh)
   def complete():
    value=diag();(root/'completed.json').write_text(json.dumps(dict(pid=os.getpid(),input=value)))
    if RECREATE:
     before_fresh.append(value)
     window=window_holder[0];window.create();window.show();window.requestUpdate();fresh_timer.start()
    else:app.quit()
   def retire():
    if not(root/'arm').exists():return
    windows=[w for w in app.topLevelWindows()if w.isVisible()and w.title().endswith('Files')]
    if len(windows)!=1:return
    timer.stop();window=windows[0];window_holder.append(window)
    (root/'held.json').write_text(json.dumps(dict(pid=os.getpid(),title=window.title(),input=diag())))
    os.kill(os.getpid(),signal.SIGSTOP)
    window.destroy()
    (root/'destroyed.json').write_text(json.dumps(dict(pid=os.getpid(),title=window.title())))
    QTimer.singleShot(500,complete)
   timer=QTimer(self);timer.setInterval(10);timer.timeout.connect(retire);timer.start();self._retirement_probe_timer=timer
  result.OpenContent.__init__=init
 return result
builtins.__import__=importing
