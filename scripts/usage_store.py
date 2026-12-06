"""Profile-local consent and daily application durations."""
import os
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import stat

from session_profile import DIRECTORY_FLAGS, check_directory


UNIDENTIFIED = 'unidentified'
RETENTION_DAYS = 30
MAX_REMINDER_MINUTES = 24 * 60
SETTINGS = 'org.luma.Settings.desktop'


def can_limit_launches(app):
    return app != SETTINGS and app.endswith('.desktop')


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
            # This auxiliary table leaves the version-one history layout readable by older bundles.
            if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'usage_reminders'").fetchone() is None:
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS usage_reminders (
                        app TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        minutes INTEGER NOT NULL CHECK (minutes BETWEEN 1 AND 1440),
                        notified_on TEXT NOT NULL DEFAULT ''
                    ) WITHOUT ROWID
                """)
            if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'usage_launch_limits'").fetchone() is None:
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS usage_launch_limits (
                        app TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        minutes INTEGER NOT NULL CHECK (minutes BETWEEN 1 AND 1440),
                        allowed_on TEXT NOT NULL DEFAULT ''
                    ) WITHOUT ROWID
                """)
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

    def reminders(self):
        return {app: dict(name=name, minutes=minutes, notified_on=notified_on)
                for app, name, minutes, notified_on in self.db.execute(
                    'SELECT app, name, minutes, notified_on FROM usage_reminders ORDER BY app')}

    def set_reminder(self, app, minutes):
        if (app == UNIDENTIFIED or not app.endswith('.desktop') or type(minutes) is not int
                or not 0 <= minutes <= MAX_REMINDER_MINUTES):
            raise ValueError('Invalid application usage reminder')
        with self.db:
            if not minutes:
                self.db.execute('DELETE FROM usage_reminders WHERE app = ?', (app,))
                return
            row = self.db.execute('SELECT name FROM durations WHERE app = ? ORDER BY day DESC LIMIT 1',
                                  (app,)).fetchone()
            if row is None:
                row = self.db.execute('SELECT name FROM usage_reminders WHERE app = ?', (app,)).fetchone()
            if row is None:
                raise ValueError('Unknown application')
            self.db.execute("""
                INSERT INTO usage_reminders (app, name, minutes) VALUES (?, ?, ?)
                ON CONFLICT(app) DO UPDATE SET name = excluded.name, minutes = excluded.minutes
            """, (app, row[0], minutes))

    def claim_reminder(self, generation, today):
        with self.db:
            return self.db.execute("""
                UPDATE usage_reminders SET notified_on = :day
                WHERE app = (
                    SELECT r.app
                    FROM usage_reminders AS r
                    JOIN durations AS d ON d.app = r.app AND d.day = :day
                    WHERE r.notified_on < :day AND d.milliseconds >= r.minutes * 60000
                      AND EXISTS (SELECT 1 FROM consent WHERE id = 1 AND enabled = 1 AND generation = :generation)
                    ORDER BY r.app
                    LIMIT 1
                )
                RETURNING app, name, minutes
            """, dict(day=today.isoformat(), generation=generation)).fetchone()

    def launch_limits(self, today=None, *, only_app=None):
        today = (today or date.today()).isoformat()
        return {app: dict(name=name, minutes=minutes, exception=bool(exception), blocked=bool(blocked))
                for app, name, minutes, exception, blocked in self.db.execute("""
                    SELECT rule.app, rule.name, rule.minutes, rule.allowed_on >= :day,
                           rule.allowed_on < :day AND COALESCE(usage.milliseconds, 0) >= rule.minutes * 60000
                               AND (SELECT enabled FROM consent WHERE id = 1)
                    FROM usage_launch_limits AS rule
                    LEFT JOIN durations AS usage ON usage.app = rule.app AND usage.day = :day
                    WHERE :app IS NULL OR rule.app = :app
                    ORDER BY rule.app
                """, dict(day=today, app=only_app))}

    def set_launch_limit(self, app, minutes):
        if not can_limit_launches(app) or type(minutes) is not int or not 0 <= minutes <= MAX_REMINDER_MINUTES:
            raise ValueError('Invalid application launch limit')
        with self.db:
            if not minutes:
                self.db.execute('DELETE FROM usage_launch_limits WHERE app = ?', (app,))
                return
            row = self.db.execute('SELECT name FROM durations WHERE app = ? ORDER BY day DESC LIMIT 1',
                                  (app,)).fetchone()
            if row is None:
                row = self.db.execute('SELECT name FROM usage_launch_limits WHERE app = ?', (app,)).fetchone()
            if row is None:
                raise ValueError('Unknown application')
            self.db.execute("""
                INSERT INTO usage_launch_limits (app, name, minutes) VALUES (?, ?, ?)
                ON CONFLICT(app) DO UPDATE SET name = excluded.name, minutes = excluded.minutes
            """, (app, row[0], minutes))

    def set_launch_exception(self, app, allowed, today=None):
        day = (today or date.today()).isoformat()
        with self.db:
            if allowed:
                self.db.execute('UPDATE usage_launch_limits SET allowed_on = ? WHERE app = ? AND allowed_on < ?',
                                (day, app, day))
            else:
                self.db.execute("UPDATE usage_launch_limits SET allowed_on = '' WHERE app = ?", (app,))

    def launch_blocked(self, app, today=None):
        return self.launch_limits(today, only_app=app).get(app, {}).get('blocked', False)
