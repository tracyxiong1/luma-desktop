"""Ordinary Qt Widgets QFileDialog client using the actual portal platform theme."""
import json
import os
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'scripts'))
from qt_runtime import preload_python_gui
preload_python_gui()
from PySide6.QtCore import QTimer,Qt
from PySide6.QtWidgets import QApplication,QWidget,QVBoxLayout,QPushButton,QLabel,QFileDialog

app=QApplication(sys.argv);app.setApplicationName('Portal Qt probe');app.setDesktopFileName('org.luma.PortalQt')
destination=Path(sys.argv[1]);initial=sys.argv[2]
root=QWidget();root.setWindowTitle('Qt portal client');root.resize(420,160)
layout=QVBoxLayout(root);button=QPushButton('Open using the standard portal',root);layout.addWidget(button)
label=QLabel('No file selected',root);label.setTextFormat(Qt.PlainText);layout.addWidget(label)
close=QPushButton('Close',root);layout.addWidget(close);close.clicked.connect(root.close)
state=dict(pid=os.getpid(),pending=False,result=None)
def choose():
    state['pending']=True
    files,selected=QFileDialog.getOpenFileNames(root,'Qt native portal request',initial,'Text (*.txt)')
    state.update(pending=False,result=files,filter=selected);label.setText(', '.join(Path(file).name for file in files))
button.clicked.connect(choose)
previous=None
def record():
    global previous
    def box(widget):
        point=widget.mapTo(root,widget.rect().topLeft());return dict(x=point.x(),y=point.y(),width=widget.width(),height=widget.height())
    margins=root.windowHandle().frameMargins()if root.windowHandle()else None
    value=dict(state,open=box(button),close=box(close),label=box(label),visible=root.isVisible(),frame=dict(left=margins.left(),top=margins.top())if margins else{})
    if value==previous:return
    temporary=destination.with_suffix('.tmp');temporary.write_text(json.dumps(value,ensure_ascii=True));temporary.replace(destination);previous=value
timer=QTimer();timer.timeout.connect(record);timer.start(50);root.show();app.exec();record()
