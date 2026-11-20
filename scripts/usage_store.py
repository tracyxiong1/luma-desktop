"""Profile-local consent and daily application durations."""
import os
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import stat

from session_profile import DIRECTORY_FLAGS, check_directory


UNIDENTIFIED = 'unidentified'
RETENTION_DAYS = 30


class UsageStore:
    def __init__(self, root):
        root = Path(root)
        root.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(root, DIRECTORY_FLAGS)
        name = 'application-usage.sqlite3'
        try:
            check_directory(directory)
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o600, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                    raise ValueError('Invalid application usage store')
            finally:
                os.close(fd)
        finally:
            os.close(directory)
        self.db = sqlite3.connect(root/name, timeout=0.1)
        try:
            self.db.execute('PRAGMA secure_delete = ON')
            version, = self.db.execute('PRAGMA user_version').fetchone()
            if version == 0:
                self.initialize()
            elif version != 1:
                raise ValueError('Unsupported application usage store')
        except BaseException:
            self.db.close()
            raise

    def initialize(self):
        self.db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS consent (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
                generation INTEGER NOT NULL
            );
            INSERT OR IGNORE INTO consent VALUES (1, 0, 0);
            CREATE TABLE IF NOT EXISTS durations (
                day TEXT NOT NULL,
                app TEXT NOT NULL,
                name TEXT NOT NULL,
                milliseconds INTEGER NOT NULL CHECK (milliseconds > 0),
                PRIMARY KEY (day, app)
            ) WITHOUT ROWID;
            PRAGMA user_version = 1;
            COMMIT;
        """)

    def close(self):
        self.db.close()

    def mode(self):
        enabled, generation = self.db.execute('SELECT enabled, generation FROM consent WHERE id = 1').fetchone()
        return bool(enabled), generation

    def enable(self, enabled):
        with self.db:
            self.db.execute('UPDATE consent SET enabled = ?, generation = generation + 1 '
                            'WHERE id = 1 AND enabled != ?', (enabled, enabled))

    def clear(self):
        with self.db:
            self.db.execute('UPDATE consent SET generation = generation + 1 WHERE id = 1')
            self.db.execute('DELETE FROM durations')

    def record(self, generation, samples):
        with self.db:
            self.db.executemany("""
                INSERT INTO durations (day, app, name, milliseconds)
                SELECT ?, ?, ?, ? FROM consent WHERE id = 1 AND enabled = 1 AND generation = ?
                ON CONFLICT(day, app) DO UPDATE SET
                    milliseconds = milliseconds + excluded.milliseconds, name = excluded.name
            """, (sample + (generation,) for sample in samples))

    def prune(self, today):
        cutoff = (today - timedelta(days=RETENTION_DAYS - 1)).isoformat()
        with self.db:
            self.db.execute('DELETE FROM durations WHERE day < ?', (cutoff,))

    def report(self, days, today=None):
        today = today or date.today()
        since = (today - timedelta(days=days - 1)).isoformat()
        return [{'id': app, 'name': name, 'milliseconds': total}
                for app, name, total in self.db.execute("""
                    SELECT app, MAX(name), SUM(milliseconds) AS total
                    FROM durations WHERE day BETWEEN ? AND ? GROUP BY app
                    ORDER BY total DESC, app
                """, (since, today.isoformat()))]
