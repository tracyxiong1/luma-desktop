"""Worker-side durable launch deduplication. This is not an execution authority.

Only the application's worker opens this database. The compositor never does
disk I/O. UUID tombstones survive hot-cache reclamation; an unknown execution
outcome is never converted into permission to retry Popen.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import time

U64_MAX = 2**64 - 1


class JournalError(RuntimeError):
    pass


class JournalConflict(JournalError):
    """A normal rejected identity, not an unavailable database."""


def number(value):
    if (not isinstance(value, str) or not value.isascii() or not value.isdecimal()
            or value != str(int(value)) or not 0 < int(value) <= U64_MAX):
        raise JournalConflict('Invalid journal generation')
    return int(value)


class ApplicationJournal:
    def __init__(self, path, core_epoch, worker_generation, incarnation):
        number(worker_generation)
        self.path = Path(path)
        self.core_epoch, self.worker_generation = core_epoch, worker_generation
        self.prefix = f'{core_epoch}:{worker_generation}:'
        self.db = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            directory = self.path.parent.lstat()
            if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid():
                raise JournalError('Unsafe application journal directory')
            self.path.parent.chmod(0o700)
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    raise JournalError('Unsafe application journal file')
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            self.db = sqlite3.connect(self.path, timeout=1, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            if self.db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise JournalError('Application journal WAL is unavailable')
            self.db.execute('PRAGMA synchronous=FULL')
            self.db.execute('PRAGMA foreign_keys=ON')
            self.db.executescript('''
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS plans(
                    core_epoch TEXT NOT NULL, shell_generation TEXT NOT NULL, action_id TEXT NOT NULL,
                    worker_generation TEXT NOT NULL, plan_sequence TEXT NOT NULL, plan_id TEXT NOT NULL,
                    instance TEXT NOT NULL, desktop_id TEXT NOT NULL, entry_fingerprint TEXT NOT NULL,
                    mode TEXT NOT NULL, phase TEXT NOT NULL, launch_id TEXT, claim_id TEXT,
                    execution_mode TEXT, execution_state TEXT, result TEXT,
                    terminal INTEGER NOT NULL DEFAULT 0, created_ns TEXT NOT NULL,
                    PRIMARY KEY(core_epoch,shell_generation,action_id), UNIQUE(core_epoch,plan_id));
                CREATE INDEX IF NOT EXISTS plans_instance ON plans(core_epoch,worker_generation,instance);
                CREATE TABLE IF NOT EXISTS instances(
                    core_epoch TEXT NOT NULL, worker_generation TEXT NOT NULL, instance TEXT NOT NULL,
                    desktop_id TEXT NOT NULL, instance_generation TEXT, pid INTEGER, start_ticks TEXT,
                    process_handle_generation TEXT, phase TEXT NOT NULL,
                    spawn_attempted INTEGER NOT NULL DEFAULT 0, retired INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(core_epoch,worker_generation,instance));
            ''')
            with self.transaction():
                version = self.meta('version')
                if version not in (None, '1'):
                    raise JournalError('Unsupported application journal version')
                self.set_meta('version', '1')
                old = self.meta(self.prefix+'incarnation')
                if old is not None and old != incarnation:
                    raise JournalError('Application journal worker cannot be resumed by another incarnation')
                self.set_meta(self.prefix+'incarnation', incarnation)
                for key in ('plan_high_water', 'slot_high_water'):
                    if self.meta(self.prefix+key) is None:
                        self.set_meta(self.prefix+key, '0')
                for key in ('journal_plans', 'journal_instances', 'retired_plans', 'retired_instances'):
                    if self.meta(key) is None:
                        self.set_meta(key, '0')
            self.refresh_stats()
        except (sqlite3.Error, OSError, ValueError, JournalError) as error:
            self.close()
            if isinstance(error, JournalError):
                raise
            raise JournalError(f'Application journal unavailable: {type(error).__name__}') from error

    @contextmanager
    def transaction(self):
        try:
            self.db.execute('BEGIN IMMEDIATE')
            yield
            self.db.execute('COMMIT')
        except Exception as error:
            try:
                self.db.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            if isinstance(error, sqlite3.Error):
                raise JournalError(f'Application journal transaction failed: {type(error).__name__}') from error
            raise

    def meta(self, key):
        row = self.db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.db.execute('INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str(value)))

    def increment(self, key, *, bounded=False):
        raw = self.meta(key) or '0'
        try:
            value = int(raw)
        except (ValueError, TypeError) as error:
            raise JournalError('Invalid application journal counter') from error
        if raw != str(value) or value < 0 or (bounded and value > U64_MAX):
            raise JournalError('Invalid application journal counter')
        if bounded and value >= U64_MAX:
            raise JournalConflict('Application journal identity counter exhausted')
        self.set_meta(key, value+1)
        return value+1

    def refresh_stats(self):
        try:
            self.stats = {key: int(self.meta(key) or '0') for key in
                          ('journal_plans', 'journal_instances', 'retired_plans', 'retired_instances')}
            self.stats.update({key: self.meta(self.prefix+key) for key in ('plan_high_water', 'slot_high_water')})
        except (sqlite3.Error, ValueError, TypeError) as error:
            raise JournalError('Application journal counters unavailable') from error

    def action(self, shell_generation, action_id):
        try:
            row = self.db.execute('SELECT * FROM plans WHERE core_epoch=? AND shell_generation=? AND action_id=?',
                                  (self.core_epoch, shell_generation, action_id)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as error:
            raise JournalError('Application journal action lookup failed') from error

    def plan(self, plan_id):
        try:
            row = self.db.execute('SELECT * FROM plans WHERE core_epoch=? AND plan_id=? AND worker_generation=?',
                                  (self.core_epoch, plan_id, self.worker_generation)).fetchone()
            return dict(row) if row else None
        except sqlite3.Error as error:
            raise JournalError('Application journal plan lookup failed') from error

    def instance(self, instance):
        row = self.db.execute('SELECT * FROM instances WHERE core_epoch=? AND worker_generation=? AND instance=?',
                              (self.core_epoch, self.worker_generation, instance)).fetchone()
        return dict(row) if row else None

    def reserve(self, shell_generation, action_id, desktop_id, fingerprint, instance, mode):
        number(shell_generation)
        with self.transaction():
            old = self.action(shell_generation, action_id)
            if old:
                if old['desktop_id'] != desktop_id or old['entry_fingerprint'] != fingerprint:
                    raise JournalConflict('Application prepare identity conflicts with its original target')
                return old, False
            sequence = self.increment(self.prefix+'plan_high_water', bounded=True)
            plan_id = f'{int(self.worker_generation):016x}{sequence:016x}'
            if instance is None:
                slot = self.increment(self.prefix+'slot_high_water', bounded=True)
                instance = f'{int(self.worker_generation):016x}{slot:016x}'
                self.db.execute('INSERT INTO instances(core_epoch,worker_generation,instance,desktop_id,phase) VALUES(?,?,?,?,?)',
                                (self.core_epoch, self.worker_generation, instance, desktop_id, 'reserved'))
                self.increment('journal_instances')
            else:
                original = self.instance(instance)
                if not original or original['retired'] or original['desktop_id'] != desktop_id:
                    raise JournalConflict('Application instance is not an active journal identity')
            self.db.execute('''INSERT INTO plans(core_epoch,shell_generation,action_id,worker_generation,
                plan_sequence,plan_id,instance,desktop_id,entry_fingerprint,mode,phase,created_ns)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''', (self.core_epoch, shell_generation, action_id,
                self.worker_generation, str(sequence), plan_id, instance, desktop_id, fingerprint,
                mode, 'reserved', str(time.monotonic_ns())))
            self.increment('journal_plans')
        self.refresh_stats()
        return self.plan(plan_id), True

    def adopt(self, instance, desktop_id, pid, start_ticks, process_handle_generation):
        with self.transaction():
            old = self.instance(instance)
            if old:
                if (old['retired'] or (old['desktop_id'],old['pid'],old['start_ticks']) != (desktop_id,pid,start_ticks)):
                    raise JournalConflict('Adopted application identity was already retired or replaced')
                return
            self.db.execute('''INSERT INTO instances(core_epoch,worker_generation,instance,desktop_id,pid,
                start_ticks,process_handle_generation,phase,spawn_attempted) VALUES(?,?,?,?,?,?,?,?,1)''',
                (self.core_epoch,self.worker_generation,instance,desktop_id,pid,start_ticks,process_handle_generation,'adopt_requested'))
            self.increment('journal_instances')
        self.refresh_stats()

    def update_plan(self, plan_id, phase, **values):
        if not set(values) <= {'launch_id','claim_id','execution_mode','execution_state','result'}:
            raise JournalError('Invalid journal plan update')
        with self.transaction():
            old = self.plan(plan_id)
            if not old or old['terminal']:
                raise JournalConflict('launch_plan_retired')
            for key in ('launch_id','claim_id','execution_mode'):
                if key in values and old[key] not in (None, values[key]):
                    raise JournalConflict('Application claim identity changed')
            values = dict(values, phase=phase)
            self.db.execute('UPDATE plans SET '+','.join(key+'=?' for key in values)+' WHERE core_epoch=? AND plan_id=?',
                            (*values.values(), self.core_epoch, plan_id))

    def update_instance(self, instance, phase, **values):
        if not set(values) <= {'instance_generation','pid','start_ticks','process_handle_generation'}:
            raise JournalError('Invalid journal instance update')
        with self.transaction():
            old = self.instance(instance)
            if not old or old['retired']:
                raise JournalConflict('Application instance is retired')
            for key, value in values.items():
                if old[key] not in (None,value):
                    raise JournalConflict('Application process identity changed')
            values = dict(values, phase=phase)
            self.db.execute('UPDATE instances SET '+','.join(key+'=?' for key in values)
                            +' WHERE core_epoch=? AND worker_generation=? AND instance=?',
                            (*values.values(),self.core_epoch,self.worker_generation,instance))

    def spawn_attempt(self, plan_id):
        with self.transaction():
            plan = self.plan(plan_id)
            if not plan or plan['terminal'] or plan['phase'] != 'claim_granted' or plan['execution_mode'] != 'spawn_once':
                raise JournalConflict('No original claimed execution is recorded')
            instance = self.instance(plan['instance'])
            if not instance or instance['retired'] or instance['spawn_attempted']:
                raise JournalConflict('The original application spawn attempt cannot be retried')
            self.db.execute('UPDATE instances SET spawn_attempted=1,phase=? WHERE core_epoch=? AND worker_generation=? AND instance=?',
                            ('spawn_attempted',self.core_epoch,self.worker_generation,plan['instance']))
            self.db.execute('UPDATE plans SET phase=? WHERE core_epoch=? AND plan_id=?', ('spawn_attempted',self.core_epoch,plan_id))

    def finish(self, plan_id, launch_id, result):
        with self.transaction():
            plan = self.plan(plan_id)
            if not plan or plan['launch_id'] != launch_id:
                raise JournalConflict('Application finish identity mismatch')
            if plan['terminal']:
                return
            self.db.execute('UPDATE plans SET terminal=1,phase=?,result=?,execution_state=? WHERE core_epoch=? AND plan_id=?',
                            ('retired',json.dumps(result,sort_keys=True),result.get('execution_state'),self.core_epoch,plan_id))
            self.increment('retired_plans')
        self.refresh_stats()

    def retire_instance(self, instance):
        with self.transaction():
            row = self.instance(instance)
            if row and not row['retired']:
                self.db.execute('UPDATE instances SET retired=1,phase=? WHERE core_epoch=? AND worker_generation=? AND instance=?',
                                ('retired',self.core_epoch,self.worker_generation,instance))
                self.increment('retired_instances')
        self.refresh_stats()

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None
