"""Track the current application's exported menu without blocking the Shell."""
import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, Property, QProcess, QProcessEnvironment, QTimer, Signal, Slot

from preference_watch import PreferenceWatch


ROOT = Path(__file__).resolve().parents[1]
GTK_WORKER = ROOT/'scripts/gtk_menu_worker.py'
DBUS_WORKER = ROOT/'scripts/dbus_menu_worker.py'
COMPAT = ROOT/'.local/compat/usr/lib'
MAX_REPLY = 128 * 1024
LOADING_NOTICE_DELAY_MS = 180


class ApplicationMenu(QObject):
    changed = Signal()
    preparationSlow = Signal(str)

    def __init__(self, desktop):
        super().__init__(desktop)
        self.desktop = desktop
        self.target = None
        self.process = None
        self.rows = []
        self.revision = ''
        self.structure = ''
        self.worker_generation = 0
        self.prepared = {}
        self.next_preparation = 0
        self.actions = set()
        self.delay = QTimer(self, singleShot=True, interval=100)
        self.delay.timeout.connect(self.start)
        owner_file = os.environ.get('LUMA_APPMENU_REGISTRAR_FILE')
        self.registrar = os.environ.get('LUMA_APPMENU_REGISTRAR')
        if owner_file:
            self.registrar_path = Path(owner_file)
            self.registrar_watch = PreferenceWatch(self, self.registrar_path)
            self.registrar_watch.changed.connect(self.sync_registrar)
            self.sync_registrar()
        desktop.changed.connect(self.sync)

    def sync_registrar(self):
        try:
            owner = self.registrar_path.read_text().strip()
        except OSError:
            owner = ''
        self.registrar = owner if owner.startswith(':') else None
        self.sync()

    @Property('QVariantList', notify=changed)
    def entries(self):
        return self.rows

    @Property(str, notify=changed)
    def generation(self):
        return f'{self.worker_generation}:{self.revision}' if self.revision else ''

    @Property(str, notify=changed)
    def topology(self):
        return f'{self.worker_generation}:{self.structure}' if self.structure else ''

    @Property('QVariantMap', notify=changed)
    def preparation(self):
        return self.prepared

    @Property(str, notify=changed)
    def window(self):
        return self.target['window'] if self.target else ''

    def sync(self):
        current = self.desktop.menuInfo
        dbus_menu = current.get('dbus_menu')
        endpoint = dbus_menu or current.get('gtk_menu')
        owner = current.get('x11_owner')
        pid = owner['pid'] if owner else current.get('pid')
        registrar = self.registrar
        if not endpoint and registrar and owner and current.get('x11_id'):
            dbus_menu = endpoint = dict(registrar=registrar, x11_id=current['x11_id'])
        target = dict(endpoint, pid=pid, window=current['window']) if endpoint and pid else None
        if target and dbus_menu:
            target['dbus_menu'] = True
        if target and owner:
            target.update(start_ticks=owner['start_ticks'], binding=owner['binding'])
        if target == self.target:
            return
        self.close()
        self.target = target
        self.changed.emit()
        if target:
            self.delay.start()

    def start(self):
        if not self.target:
            return
        self.worker_generation += 1
        process = QProcess(self)
        self.process = process
        environment = QProcessEnvironment.systemEnvironment()
        environment.insert('PYTHONPATH', str(COMPAT/'python3/dist-packages'))
        environment.insert('GI_TYPELIB_PATH', str(COMPAT/'x86_64-linux-gnu/girepository-1.0'))
        environment.insert('LD_LIBRARY_PATH', str(COMPAT/'x86_64-linux-gnu'))
        process.setProcessEnvironment(environment)
        process.setStandardErrorFile(QProcess.nullDevice())
        process.readyReadStandardOutput.connect(lambda: self.receive(process))
        process.finished.connect(lambda *_: self.ended(process))
        process.errorOccurred.connect(lambda error: self.ended(process) if error == QProcess.FailedToStart else None)
        worker = DBUS_WORKER if self.target.get('dbus_menu') else GTK_WORKER
        process.start('/usr/bin/python3', [str(worker), json.dumps(self.target)])

    def receive(self, process):
        if process is not self.process:
            return
        if process.bytesAvailable() > MAX_REPLY:
            self.close()
            self.changed.emit()
            return
        try:
            while process.canReadLine():
                reply = json.loads(bytes(process.readLine()))
                self.rows, self.revision = reply['rows'], reply['revision']
                self.structure = reply['structure']
                self.prepared = reply.get('preparation', {})
                self.actions = set(self.enabled_actions(self.rows))
                self.changed.emit()
        except (KeyError, TypeError, ValueError):
            self.close()
            self.changed.emit()

    @staticmethod
    def enabled_actions(rows):
        for row in rows:
            if row['kind'] == 'submenu':
                yield from ApplicationMenu.enabled_actions(row['children'])
            elif row['kind'] == 'action' and row['enabled']:
                yield row['action']

    @Slot(str, str, int, result=bool)
    def activate(self, window, revision, index):
        if (not self.process or self.desktop.menuInfo.get('window') != window or window != self.window
                or revision != self.generation or index not in self.actions):
            return False
        return self.send(index)

    @Slot(str, int, result=str)
    def prepare(self, window, index):
        if not self.target or not self.target.get('dbus_menu') or window != self.window:
            return ''
        self.next_preparation += 1
        token = str(self.next_preparation)
        if not self.send(index, prepare=token):
            return ''
        QTimer.singleShot(LOADING_NOTICE_DELAY_MS, self, lambda: self.preparationSlow.emit(token))
        return token

    @Slot(str)
    def dismiss(self, window):
        if window == self.window and self.target and self.target.get('dbus_menu'):
            self.send(0, dismiss=True)

    def send(self, index, *, prepare='', dismiss=False):
        if not self.process or self.process.state() != QProcess.Running:
            return False
        payload = (json.dumps(dict(revision=self.revision, index=index, prepare=prepare, dismiss=dismiss))+'\n').encode()
        return self.process.write(payload) == len(payload)

    def ended(self, process):
        process.deleteLater()
        if process is self.process:
            self.process = None
            self.reset_rows()
            self.changed.emit()

    def close(self):
        self.delay.stop()
        old, self.process = self.process, None
        if old is not None:
            old.kill()
        self.reset_rows()

    def reset_rows(self):
        self.rows, self.revision, self.structure = [], '', ''
        self.prepared = {}
        self.actions.clear()

    def shutdown(self):
        process = self.process
        self.close()
        if process is not None:
            process.waitForFinished(500)
