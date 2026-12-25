"""Profile-local consent and daily application durations."""
import os
from datetime import date, timedelta
from pathlib import Path
import sqlite3
import stat
import time

from session_profile import DIRECTORY_FLAGS, check_directory


UNIDENTIFIED = 'unidentified'
RETENTION_DAYS = 30
LAUNCH_GRACE_SECONDS = 15 * 60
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
                        allowed_on TEXT NOT NULL DEFAULT '',
                        grace_started INTEGER NOT NULL DEFAULT 0
                    ) WITHOUT ROWID
                """)
            # Old bundles use explicit column lists. Serialize migration between
            # Settings and the launch service when first opening an old profile.
            if not self.has_grace_column():
                with self.db:
                    self.db.execute('BEGIN IMMEDIATE')
                    if not self.has_grace_column():
                        self.db.execute('ALTER TABLE usage_launch_limits ADD COLUMN grace_started INTEGER NOT NULL DEFAULT 0')
        except BaseException:
            self.db.close()
            raise

    def has_grace_column(self):
        return any(row[1] == 'grace_started' for row in self.db.execute('PRAGMA table_info(usage_launch_limits)'))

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

    def launch_limits(self, today=None, *, only_app=None, now=None):
        now = time.time() if now is None else now
        day = today or date.fromtimestamp(now)
        limits = {}
        for app, name, minutes, allowed_on, started, reached in self.db.execute("""
                SELECT rule.app, rule.name, rule.minutes, rule.allowed_on, rule.grace_started,
                       COALESCE(usage.milliseconds, 0) >= rule.minutes * 60000
                           AND (SELECT enabled FROM consent WHERE id = 1)
                FROM usage_launch_limits AS rule
                LEFT JOIN durations AS usage ON usage.app = rule.app AND usage.day = :day
                WHERE :app IS NULL OR rule.app = :app
                ORDER BY rule.app
            """, dict(day=day.isoformat(), app=only_app)):
            temporary = (started > 0 and 0 <= now - started < LAUNCH_GRACE_SECONDS
                         and date.fromtimestamp(started) == day)
            allowed = allowed_on == day.isoformat() or temporary
            limits[app] = dict(name=name, minutes=minutes, exception=allowed, temporary=temporary,
                               blocked=bool(reached) and not allowed)
        return limits

    def allow_launch_briefly(self, app):
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            now = time.time()
            if self.launch_limits(only_app=app, now=now).get(app, {}).get('blocked', False):
                self.db.execute("UPDATE usage_launch_limits SET grace_started = ?, allowed_on = '' WHERE app = ?",
                                (int(now), app))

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
                self.db.execute('UPDATE usage_launch_limits SET allowed_on = ?, grace_started = 0 WHERE app = ?',
                                (day, app))
            else:
                self.db.execute("UPDATE usage_launch_limits SET allowed_on = '', grace_started = 0 WHERE app = ?", (app,))

    def launch_blocked(self, app, today=None):
        return self.launch_limits(today, only_app=app).get(app, {}).get('blocked', False)
